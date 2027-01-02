from __future__ import annotations

import datetime as dt
import logging
import re
import string
import time
import unicodedata
from collections.abc import Callable, Iterable
from http import HTTPStatus
from importlib.metadata import version
from multiprocessing.pool import ThreadPool
from typing import Any, override
from urllib.parse import quote_plus

import httpx
from bs4 import BeautifulSoup
from mopidy import httpclient
from mopidy.models import Album, Artist, Track

from mopidy_soundcloud import Extension

logger = logging.getLogger(__name__)

# Seconds. Applies to each network operation, not to the full request.
TIMEOUT = 5


def safe_url(uri):
    return quote_plus(unicodedata.normalize("NFKD", uri).encode("ASCII", "ignore"))


def readable_url(uri):
    valid_chars = f"-_.() {string.ascii_letters}{string.digits}"
    safe_uri = unicodedata.normalize("NFKD", uri).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", "".join(c for c in safe_uri if c in valid_chars)).strip()


def get_user_url(user_id):
    return "me" if not user_id else f"users/{user_id}"


def get_httpx_client(config):
    user_agent = f"{Extension.dist_name}/{version(Extension.dist_name)}"
    return ThrottlingClient(
        burst_length=3,
        burst_window=1,
        wait_window=10,
        proxy=httpclient.format_proxy(config["proxy"]),
        headers={
            "user-agent": httpclient.format_user_agent(user_agent),
            "authorization": f"OAuth {config['soundcloud']['auth_token']}",
        },
        follow_redirects=True,
        timeout=TIMEOUT,
    )


def get_public_httpx_client(config):
    return httpx.Client(
        proxy=httpclient.format_proxy(config["proxy"]),
        follow_redirects=True,
        timeout=TIMEOUT,
    )


class cache:  # noqa: N801
    def __init__(
        self,
        ctl: int = 8,
        ttl: int = 3600,
    ) -> None:
        self.cache: dict[tuple[Any, ...], tuple[Any, float]] = {}
        self.ctl = ctl
        self.ttl = ttl
        self._call_count = 1
        self.func: Callable[..., Any] | None = None

    def __call__[**P, R](self, func: Callable[P, R]) -> Callable[P, R]:
        def _memoized(*args: P.args, **kwargs: P.kwargs) -> R:
            self.func = func
            key = (args, tuple(sorted(kwargs.items())))
            now = time.time()
            try:
                value, last_update = self.cache[key]
                age = now - last_update
                if self._call_count >= self.ctl or age > self.ttl:
                    self._call_count = 1
                    raise AttributeError  # noqa: TRY301

                self._call_count += 1

            except (KeyError, AttributeError):
                value = func(*args, **kwargs)
                self.cache[key] = (value, now)
                return value

            except TypeError:
                return func(*args, **kwargs)

            else:
                return value

        return _memoized


class ThrottlingClient(httpx.Client):
    """HTTP client that limits the rate of HEAD requests."""

    def __init__(self, *, burst_length, burst_window, wait_window, **kwargs):
        super().__init__(**kwargs)
        self.max_hits = burst_length
        self.hits = 0
        self.rate = burst_length / burst_window
        self.burst_window = dt.timedelta(seconds=burst_window)
        self.total_window = dt.timedelta(seconds=burst_window + wait_window)
        self.timestamp = dt.datetime.min.replace(tzinfo=dt.UTC)

    def _is_too_many_requests(self):
        now = dt.datetime.now(tz=dt.UTC)
        if now < self.timestamp + self.total_window:
            elapsed = now - self.timestamp
            self.hits += 1
            if (now < self.timestamp + self.burst_window) and (
                self.hits < self.max_hits
            ):
                return False
            logger.debug(
                f"Request throttling after {self.hits} hits in "
                f"{elapsed.microseconds} us "
                f"(window until {self.timestamp + self.total_window})"
            )
            return True
        self.timestamp = now
        self.hits = 0
        return False

    @override
    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        if request.method == "HEAD" and self._is_too_many_requests():
            reason = f"Client throttled to {self.rate:.1f} requests per second"
            return httpx.Response(
                HTTPStatus.TOO_MANY_REQUESTS,
                request=request,
                extensions={"reason_phrase": reason.encode("ascii")},
            )
        return super().send(request, **kwargs)


class SoundCloudClient:
    public_client_id = None

    def __init__(self, config):
        super().__init__()
        self.explore_songs = config["soundcloud"].get("explore_songs", 25)
        self.http_client = get_httpx_client(config)
        self.public_stream_client = get_public_httpx_client(config)

    def close(self):
        self.http_client.close()
        self.public_stream_client.close()

    @property
    @cache()
    def user(self):
        return self._get("me")

    @cache(ttl=10)
    def get_user_stream(self):
        # https://developers.soundcloud.com/docs/api/reference#activities
        tracks = []
        stream = self._get("me/activities", limit=True).get("collection", [])
        for data in stream:
            kind = data.get("origin")
            # multiple types of track with same data
            if kind:
                if kind["kind"] == "track":
                    tracks.append(self.parse_track(kind))
                elif kind["kind"] == "playlist":
                    playlist = kind.get("tracks")
                    if isinstance(playlist, Iterable):
                        tracks.extend(self.parse_results(playlist))

        return self.sanitize_tracks(tracks)

    @cache(ttl=10)
    def get_followings(self, user_id=None):
        user_url = get_user_url(user_id)
        users = []
        playlists = self._get(f"{user_url}/followings", limit=True)
        for playlist in playlists.get("collection", []):
            user_name = playlist.get("username")
            user_id = str(playlist.get("id"))
            logger.debug(f"Fetched user {user_name} with ID {user_id}")
            users.append((user_name, user_id))
        return users

    @cache()
    def get_set(self, set_id):
        # https://developers.soundcloud.com/docs/api/reference#playlists
        playlist = self._get(f"playlists/{set_id}")
        return playlist.get("tracks", [])

    @cache(ttl=10)
    def get_sets(self, user_id=None):
        user_url = get_user_url(user_id)
        playable_sets = []
        for playlist in self._get(f"{user_url}/playlists", limit=True):
            name = playlist.get("title")
            set_id = str(playlist.get("id"))
            tracks = playlist.get("tracks", [])
            logger.debug(f"Fetched set {name} with ID {set_id} ({len(tracks)} tracks)")
            playable_sets.append((name, set_id, tracks))
        return playable_sets

    @cache(ttl=10)
    def get_likes(self, user_id=None):
        # https://developers.soundcloud.com/docs/api/reference#GET--users--id--favorites
        user_url = get_user_url(user_id)
        likes = self._get(f"{user_url}/favorites", limit=True)
        return self.parse_results(likes)

    @cache(ttl=10)
    def get_tracks(self, user_id=None):
        user_url = get_user_url(user_id)
        tracks = self._get(f"{user_url}/tracks", limit=True)
        return self.parse_results(tracks)

    # Public
    @cache()
    def get_track(self, track_id, streamable=False):  # noqa: FBT002
        logger.debug(f"Getting info for track with ID {track_id}")
        try:
            return self.parse_track(self._get(f"tracks/{track_id}"), streamable)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def parse_track_uri(track):
        logger.debug(f"Parsing track {track}")
        if hasattr(track, "uri"):
            track = track.uri
        return track.split(".")[-1]

    def search(self, query):
        # https://developers.soundcloud.com/docs/api/reference#tracks
        search_results = self._get("tracks", params={"q": query}, limit=True)
        tracks = [self.parse_track(track, False) for track in search_results]  # noqa: FBT003
        return self.sanitize_tracks(tracks)

    def parse_results(self, res):
        tracks = []
        logger.debug(f"Parsing {len(res)} result item(s)...")
        for item in res:
            if item["kind"] == "track":
                tracks.append(self.parse_track(item))
            elif item["kind"] == "playlist":
                playlist_tracks = item.get("tracks", [])
                logger.debug(f"Parsing {len(playlist_tracks)} playlist track(s)...")
                tracks.extend(self.parse_track(track) for track in playlist_tracks)
            else:
                logger.warning(f"Unknown item type {item['kind']!r}")
        return self.sanitize_tracks(tracks)

    def resolve_url(self, uri):
        return self.parse_results([self._get("resolve", params={"url": uri})])

    def _get(self, path, params=None, limit=None):
        url = f"https://api.soundcloud.com/{path}"
        params = dict(params or {})
        if limit:
            params["limit"] = self.explore_songs
        try:
            res = self.http_client.get(url, params=params)
            logger.debug(f"Requested {res.url}")
            res.raise_for_status()
        except httpx.HTTPError as e:
            if (
                isinstance(e, httpx.HTTPStatusError)
                and e.response.status_code == HTTPStatus.UNAUTHORIZED
            ):
                logger.error('Invalid "auth_token" used for SoundCloud authentication!')  # noqa: TRY400
            else:
                logger.error(f"SoundCloud API request failed: {e}")  # noqa: TRY400
            return {}

        try:
            return res.json()
        except ValueError as e:
            logger.error(f"SoundCloud API returned invalid JSON: {e}")  # noqa: TRY400
            return {}

    def sanitize_tracks(self, tracks: Iterable[Track | None]) -> tuple[Track, ...]:
        return tuple(t for t in tracks if t is not None)

    @cache()
    def parse_track(self, data, remote_url=False):  # noqa: FBT002
        if not data:
            return None
        if not data.get("streamable"):
            logger.info(f"{data.get('title')!r} can't be streamed from SoundCloud")
            return None
        if data.get("kind") != "track":
            logger.debug(f"{data.get('title')} is not a track")
            return None

        name = None
        artists = []
        album = None

        if "title" in data:
            label_name = data.get("label_name")
            if not label_name:
                label_name = data.get("user", {}).get("username", "Unknown label")

            name = data["title"]
            artists = [Artist(name=label_name)]
            album = Album(name="SoundCloud")

        if remote_url:
            args = (data["sharing"], data["permalink_url"], data["stream_url"])
            uri = self.get_streamable_url(*args)
            if uri is None:
                logger.info(f"{data.get('title')} can't be streamed from SoundCloud")
                return None
        else:
            uri = f"soundcloud:song/{readable_url(data.get('title'))}.{data.get('id')}"

        return Track(
            uri=uri,
            name=name,
            artists=artists,
            album=album,
            date=data.get("date"),
            length=int(data.get("duration", 0)),
            comment=data.get("permalink_url", ""),
        )

    def _update_public_client_id(self):
        """Gets a client id which can be used to stream publicly available tracks"""

        def get_page(url):
            return self.public_stream_client.get(url).content.decode("utf-8")

        public_page = get_page("https://soundcloud.com/")
        regex_str = r'client_id:"([a-zA-Z0-9]{16,})"'
        soundcloud_soup = BeautifulSoup(public_page, "html.parser")
        scripts = soundcloud_soup.find_all("script", attrs={"src": True})
        self.public_client_id = None
        for script in scripts:
            for match in re.finditer(regex_str, get_page(script["src"])):
                self.public_client_id = match.group(1)
                logger.debug(
                    f"Updated SoundCloud public client id to: {self.public_client_id}"
                )
                return

        logger.warning("Failed to update SoundCloud public client id")

    def _get_public_stream(self, progr_stream):
        params = {"client_id": self.public_client_id}
        return self.public_stream_client.get(progr_stream, params=params)

    def _get_public_stream_url(self, progr_stream):
        try:
            stream = self._get_public_stream(progr_stream)
            if stream.status_code in [401, 403, 429]:
                self._update_public_client_id()  # refresh public client id once
                stream = self._get_public_stream(progr_stream)
            stream.raise_for_status()
        except httpx.HTTPError as e:
            logger.debug(f"Public stream request failed: {e}")
            return None

        try:
            return stream.json()["url"]
        except (ValueError, KeyError, TypeError) as e:
            logger.debug(f"Public stream response has no stream URL: {e!r}")
            return None

    @staticmethod
    def parse_fail_reason(reason):
        return "" if reason == "Unknown" else f"({reason})"

    @cache()
    def get_streamable_url(self, sharing, permalink_url, stream_url):  # noqa: C901
        if self.public_client_id is None:
            self._update_public_client_id()

        progressive_urls = {}
        if sharing == "public" and self.public_client_id is not None:
            res = self.public_stream_client.get(permalink_url)

            for html_substring in res.text.split('"'):
                if html_substring.endswith("preview/progressive"):
                    progressive_urls["preview"] = html_substring
                elif html_substring.endswith("stream/progressive"):
                    progressive_urls["stream"] = html_substring

                if progressive_urls.get("preview") and progressive_urls.get("stream"):
                    break

            if progressive_urls.get("stream"):
                public_url = self._get_public_stream_url(progressive_urls["stream"])
                if public_url is not None:
                    return public_url
                logger.info(
                    "Streaming of public song using public client id failed, "
                    "trying with standard app client id.."
                )

        # ~quickly yields rate limit errors
        req = self.http_client.head(stream_url, follow_redirects=False)
        if req.status_code == HTTPStatus.FOUND:
            return req.headers.get("Location", None)
        if req.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            logger.warning(
                "SoundCloud daily rate limit exceeded "
                f"{self.parse_fail_reason(req.reason_phrase)}"
            )
            if progressive_urls.get("preview"):
                logger.info("Playing public preview stream")
                stream = self._get_public_stream(progressive_urls["preview"])
                return stream.json().get("url")

        return None

    def resolve_tracks(self, track_ids):
        """Resolve tracks concurrently emulating browser

        :param track_ids:list of track ids
        :return:list `Track`
        """
        pool = ThreadPool(processes=16)
        tracks = pool.map(self.get_track, track_ids)
        pool.close()
        return self.sanitize_tracks(tracks)
