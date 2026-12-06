from __future__ import annotations

import datetime as dt
import logging
import re
import string
import time
import unicodedata
from collections.abc import Callable, Iterable
from contextlib import closing
from http import HTTPStatus
from multiprocessing.pool import ThreadPool
from typing import Any
from urllib.parse import quote_plus

import requests
from bs4 import BeautifulSoup
from mopidy import httpclient
from mopidy.models import Album, Artist, Track
from requests import PreparedRequest, Response
from requests.adapters import HTTPAdapter
from requests.exceptions import HTTPError

import mopidy_soundcloud

logger = logging.getLogger(__name__)


def safe_url(uri):
    return quote_plus(unicodedata.normalize("NFKD", uri).encode("ASCII", "ignore"))


def readable_url(uri):
    valid_chars = f"-_.() {string.ascii_letters}{string.digits}"
    safe_uri = unicodedata.normalize("NFKD", uri).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", "".join(c for c in safe_uri if c in valid_chars)).strip()


def get_user_url(user_id):
    return "me" if not user_id else f"users/{user_id}"


def get_requests_session(proxy_config, user_agent, token, public=False):  # noqa: FBT002
    proxy = httpclient.format_proxy(proxy_config)
    full_user_agent = httpclient.format_user_agent(user_agent)

    session = requests.Session()
    if proxy is not None:
        session.proxies.update({"http": proxy, "https": proxy})
    if not public:
        session.headers.update({"user-agent": full_user_agent})
        session.headers.update({"Authorization": f"OAuth {token}"})

    return session


def get_mopidy_requests_session(config, public=False):  # noqa: FBT002
    return get_requests_session(
        proxy_config=config["proxy"],
        user_agent=(
            f"{mopidy_soundcloud.Extension.dist_name}/{mopidy_soundcloud.__version__}"
        ),
        token=config["soundcloud"]["auth_token"],
        public=public,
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


class ThrottlingHttpAdapter(HTTPAdapter):
    def __init__(self, burst_length, burst_window, wait_window):
        super().__init__()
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

    def send(self, request: PreparedRequest, *args: Any, **kwargs: Any) -> Response:
        if request.method == "HEAD" and self._is_too_many_requests():
            resp = requests.Response()
            resp.request = request
            if request.url is not None:
                resp.url = request.url
            resp.status_code = 429
            resp.reason = "Client throttled to {self.rate:.1f} requests per second"
            return resp
        return super().send(request, *args, **kwargs)


class SoundCloudClient:
    public_client_id = None

    def __init__(self, config):
        super().__init__()
        self.explore_songs = config["soundcloud"].get("explore_songs", 25)
        self.http_client = get_mopidy_requests_session(config)
        adapter = ThrottlingHttpAdapter(burst_length=3, burst_window=1, wait_window=10)
        self.http_client.mount("https://api.soundcloud.com/", adapter)

        self.public_stream_client = get_mopidy_requests_session(config, public=True)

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
        query = quote_plus(query.encode("utf-8"))
        search_results = self._get(f"tracks?q={query}", limit=True)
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
        return self.parse_results([self._get(f"resolve?url={uri}")])

    def _get(self, url, limit=None):
        url = f"https://api.soundcloud.com/{url}"
        params = []
        if limit:
            params.insert(0, ("limit", self.explore_songs))
        try:
            with closing(self.http_client.get(url, params=params)) as res:
                logger.debug(f"Requested {res.url}")
                res.raise_for_status()
                return res.json()
        except Exception as e:  # noqa: BLE001
            if (
                isinstance(e, HTTPError)
                and e.response is not None
                and e.response.status_code == HTTPStatus.UNAUTHORIZED
            ):
                logger.error('Invalid "auth_token" used for SoundCloud authentication!')  # noqa: TRY400
            else:
                logger.error(f"SoundCloud API request failed: {e}")  # noqa: TRY400
        return {}

    def sanitize_tracks(self, tracks: Iterable[Track | None]) -> tuple[Track, ...]:
        return tuple(t for t in tracks if t is not None)

    @cache()
    def parse_track(self, data, remote_url=False):  # noqa: C901, FBT002
        if not data:
            return None
        if not data.get("streamable"):
            logger.info(f"{data.get('title')!r} can't be streamed from SoundCloud")
            return None
        if data.get("kind") != "track":
            logger.debug(f"{data.get('title')} is not a track")
            return None

        track_kwargs = {}
        artist_kwargs = {}
        album_kwargs = {}

        if "title" in data:
            label_name = data.get("label_name")
            if not label_name:
                label_name = data.get("user", {}).get("username", "Unknown label")

            track_kwargs["name"] = data["title"]
            artist_kwargs["name"] = label_name
            album_kwargs["name"] = "SoundCloud"

        if "date" in data:
            track_kwargs["date"] = data["date"]

        if remote_url:
            args = (data["sharing"], data["permalink_url"], data["stream_url"])
            track_kwargs["uri"] = self.get_streamable_url(*args)
            if track_kwargs["uri"] is None:
                logger.info(f"{data.get('title')} can't be streamed from SoundCloud")
                return None
        else:
            track_kwargs["uri"] = (
                f"soundcloud:song/{readable_url(data.get('title'))}.{data.get('id')}"
            )

        track_kwargs["length"] = int(data.get("duration", 0))
        track_kwargs["comment"] = data.get("permalink_url", "")

        if artist_kwargs:
            track_kwargs["artists"] = [Artist(**artist_kwargs)]

        if album_kwargs:
            track_kwargs["album"] = Album(**album_kwargs)

        return Track(**track_kwargs)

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
        params = [("client_id", self.public_client_id)]
        return self.public_stream_client.get(progr_stream, params=params)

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
                stream = self._get_public_stream(progressive_urls["stream"])
                if stream.status_code in [401, 403, 429]:
                    self._update_public_client_id()  # refresh public client id once
                    stream = self._get_public_stream(progressive_urls["stream"])

                try:
                    return stream.json()["url"]
                except Exception as e:  # noqa: BLE001
                    logger.info(
                        "Streaming of public song using public client id failed, "
                        "trying with standard app client id.."
                    )
                    logger.debug(
                        f"Caught public client id stream fail:\n{e!s}"
                        f"\n{self.parse_fail_reason(stream.reason)}"
                    )

        # ~quickly yields rate limit errors
        req = self.http_client.head(stream_url)
        if req.status_code == HTTPStatus.FOUND:
            return req.headers.get("Location", None)
        if req.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            logger.warning(
                "SoundCloud daily rate limit exceeded "
                f"{self.parse_fail_reason(req.reason)}"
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
