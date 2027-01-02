import unittest
from importlib.metadata import version
from pathlib import Path
from unittest import mock

import httpx
import vcr
from mopidy.models import Track

from mopidy_soundcloud import Extension
from mopidy_soundcloud.soundcloud import (
    SoundCloudClient,
    ThrottlingClient,
    readable_url,
)

local_path = Path(__file__).parent.resolve()
my_vcr = vcr.VCR(
    serializer="yaml",
    cassette_library_dir=str(local_path / "fixtures"),
    record_mode="once",
    match_on=["method", "scheme", "host", "port", "path", "query"],
    decode_compressed_response=True,
    filter_headers=["Authorization"],
)


def mock_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


class ApiTest(unittest.TestCase):
    @my_vcr.use_cassette("sc-login.yaml")
    def setUp(self):
        config = Extension().get_config_schema()
        config["auth_token"] = "3-35204-970067440-lVY4FovkEcKrEGw"  # noqa: S105
        config["explore_songs"] = 10
        self.api = SoundCloudClient({"soundcloud": config, "proxy": {}})

    def test_sets_user_agent(self):
        agent = f"mopidy-soundcloud/{version('mopidy-soundcloud')} Mopidy/"
        assert agent in self.api.http_client.headers["user-agent"]

    def test_public_client_no_token(self):
        token_key = "authorization"  # noqa: S105
        assert token_key not in self.api.public_stream_client.headers

    def test_get_logs_http_error(self):
        for handler in (
            lambda _: httpx.Response(500),
            mock.Mock(side_effect=httpx.ReadTimeout("Kaboom")),
        ):
            self.api.http_client = mock_client(handler)
            with self.assertLogs("mopidy_soundcloud", "ERROR") as logs:
                assert self.api._get("me") == {}
            assert "SoundCloud API request failed" in logs.output[0]

    def test_get_logs_invalid_json(self):
        self.api.http_client = mock_client(lambda _: httpx.Response(200, text="<html>"))

        with self.assertLogs("mopidy_soundcloud", "ERROR") as logs:
            assert self.api._get("me") == {}

        assert "SoundCloud API returned invalid JSON" in logs.output[0]

    def test_public_stream_url(self):
        self.api.public_stream_client = mock_client(
            lambda _: httpx.Response(200, json={"url": "https://example.com/a.mp3"})
        )

        url = self.api._get_public_stream_url("https://example.com/stream/progressive")

        assert url == "https://example.com/a.mp3"

    def test_failed_public_stream_falls_back_to_api(self):
        page_url = "https://soundcloud.com/a/b"
        progressive_url = "https://example.com/stream/progressive"
        self.api.public_client_id = "abc"
        self.api.http_client = mock_client(
            lambda _: httpx.Response(302, headers={"Location": "https://example.com/b"})
        )
        for response in (
            httpx.ReadTimeout("Kaboom"),
            httpx.Response(500),
            httpx.Response(200, text="<html>"),
            httpx.Response(200, json={}),
        ):
            self.api.public_stream_client = mock_client(
                mock.Mock(
                    side_effect=[
                        httpx.Response(200, text=f'"{progressive_url}"'),
                        response,
                    ]
                )
            )
            # The cache key includes the stream URL.
            stream_url = f"https://api.soundcloud.com/tracks/{id(response)}/stream"

            url = self.api.get_streamable_url("public", page_url, stream_url)

            assert url == "https://example.com/b"

    def test_close_closes_both_clients(self):
        self.api.close()

        assert self.api.http_client.is_closed
        assert self.api.public_stream_client.is_closed

    def test_throttles_head_requests(self):
        client = ThrottlingClient(
            burst_length=3,
            burst_window=1,
            wait_window=10,
            transport=httpx.MockTransport(lambda _: httpx.Response(302)),
        )
        url = "https://api.soundcloud.com/tracks/13158665/stream"

        responses = [client.head(url) for _ in range(4)]

        assert [r.status_code for r in responses] == [302, 302, 302, 429]
        assert (
            responses[-1].reason_phrase == "Client throttled to 3.0 requests per second"
        )
        assert client.get(url).status_code == 302

    def test_resolves_string(self):
        _id = self.api.parse_track_uri("soundcloud:song.38720262")
        assert _id == "38720262"

    @my_vcr.use_cassette("sc-login-error.yaml")
    def test_responds_with_error(self):
        with mock.patch("mopidy_soundcloud.soundcloud.logger.error") as d:
            config = Extension().get_config_schema()
            config["auth_token"] = "1-fake-token"  # noqa: S105
            _ = SoundCloudClient({"soundcloud": config, "proxy": {}}).user
            d.assert_called_once_with(
                'Invalid "auth_token" used for SoundCloud authentication!'
            )

    @my_vcr.use_cassette("sc-login.yaml")
    def test_returns_username(self):
        user = self.api.user.get("username")
        assert user == "Nick Steel 3"

    @my_vcr.use_cassette("sc-resolve-track.yaml")
    def test_resolves_object(self):
        trackc = {}
        trackc["uri"] = "soundcloud:song.38720262"
        track = Track(**trackc)

        id_ = self.api.parse_track_uri(track)
        assert id_ == "38720262"

    @my_vcr.use_cassette("sc-resolve-track-none.yaml")
    def test_resolves_unknown_track_to_none(self):
        track = self.api.get_track("s38720262")
        assert track is None

    @my_vcr.use_cassette("sc-resolve-track.yaml")
    def test_resolves_track(self):
        track = self.api.get_track("13158665")
        assert isinstance(track, Track)
        assert track.uri == "soundcloud:song/Munching at Tiannas house.13158665"

    @my_vcr.use_cassette("sc-resolve-http.yaml")
    def test_resolves_http_url(self):
        track = self.api.resolve_url("https://soundcloud.com/bbc-radio-4/m-w-cloud")[0]
        assert isinstance(track, Track)
        assert (
            track.uri
            == "soundcloud:song/That Mitchell and Webb Sound The Cloud.122889665"
        )

    @my_vcr.use_cassette("sc-resolve-set.yaml")
    def test_resolves_set_url(self):
        expected_tracks = [
            "01 Dash And Blast",
            "02 We Flood Empty Lakes",
            "03 A Song For Starlit Beaches",
            "04 Illuminate My Heart, My Darling",
        ]
        tracks = self.api.resolve_url(
            "https://soundcloud.com/yndihalda/sets/dash-and-blast"
        )
        assert len(tracks) == 4
        for i, _ in enumerate(expected_tracks):
            assert isinstance(tracks[i], Track)
            assert tracks[i].name == expected_tracks[i]
            assert tracks[i].length > 500
            assert len(tracks[i].artists) == 1
            assert next(iter(tracks[i].artists)).name == "yndi halda"

    @my_vcr.use_cassette("sc-liked.yaml")
    def test_get_user_likes(self):
        tracks = self.api.get_likes()
        assert len(tracks) == 3
        assert isinstance(tracks[0], Track)
        assert tracks[1].name == "Pelican - Deny The Absolute"

    @my_vcr.use_cassette("sc-stream.yaml")
    def test_get_user_stream(self):
        tracks = self.api.get_user_stream()
        assert len(tracks) == 10
        assert isinstance(tracks[0], Track)
        assert tracks[2].name == "JW Ep 20- Jeremiah Watkins"

    @my_vcr.use_cassette("sc-following.yaml")
    def test_get_followings(self):
        users = self.api.get_followings()
        assert len(users) == 10
        assert users[0] == ("Young Legionnaire", "992503")
        assert users[1] == ("Tall Ships", "1710483")
        assert users[8] == ("Pelican Song", "27945548")
        assert users[9] == ("sleepmakeswaves", "1739693")

    @my_vcr.use_cassette("sc-user-tracks.yaml")
    def test_get_user_tracks(self):
        expected_tracks = [
            "The Wait",
            "The Cliff (Palms Remix)",
            "The Cliff (Justin Broadrick Remix)",
            "The Cliff (Vocal Version)",
            "Pelican - The Creeper",
            "Pelican - Lathe Biosas",
            "Pelican - Ephemeral",
            "Pelican - Deny the Absolute",
            "Pelican - Immutable Dusk",
            "Pelican - Strung Up From The Sky",
        ]

        tracks = self.api.get_tracks(27945548)
        for i, _ in enumerate(expected_tracks):
            assert isinstance(tracks[i], Track)
            assert tracks[i].name == expected_tracks[i]
            assert tracks[i].length > 500
            assert len(tracks[i].artists) == 1

    @my_vcr.use_cassette("sc-set.yaml")
    def test_get_set(self):
        tracks = self.api.get_set("10961826")
        assert len(tracks) == 1
        assert isinstance(tracks[0], dict)

    @my_vcr.use_cassette("sc-set-invalid.yaml")
    def test_get_invalid_set(self):
        tracks = self.api.get_set("blahblahrubbosh")
        assert tracks == []

    @my_vcr.use_cassette("sc-sets.yaml")
    def test_get_sets(self):
        sets = self.api.get_sets()
        assert len(sets) == 2
        name, set_id, tracks = sets[1]
        assert name == "Pelican"
        assert set_id == "10961826"
        assert len(tracks) == 1

    def test_readeble_url(self):
        assert readable_url('"@"Barsuk      Records') == "Barsuk Records"
        assert readable_url("_Barsuk 'Records'") == "_Barsuk Records"

    @my_vcr.use_cassette("sc-resolve-track-id.yaml")
    def test_resolves_stream_track(self):
        self.api._update_public_client_id = mock.Mock()
        track = self.api.get_track("13158665", True)  # noqa: FBT003
        assert isinstance(track, Track)
        assert track.uri == (
            "https://cf-media.sndcdn.com/fxguEjG4ax6B.128.mp3?Policy="
            "eyJTdGF0ZW1lbnQiOlt7IlJlc291cmNlIjoiKjovL2NmLW1lZGlhLnNu"
            "ZGNkbi5jb20vZnhndUVqRzRheDZCLjEyOC5tcDMqIiwiQ29uZGl0aW9u"
            "Ijp7IkRhdGVMZXNzVGhhbiI6eyJBV1M6RXBvY2hUaW1lIjoxNjUxNzky"
            "Mzg1fX19XX0_&Signature=OGBst0oQOjHEf3TnH7IJbKipFi3zmWB9b"
            "PSjTld5weixfAW6K3z4xglDCbDyt0YRn6fdq6WKIdZR93ngRB2OyBIuP"
            "777YhM45uRxYBZkJMr1KC3NleHmNjVror1XBE-Zsp2Lz6EDOGvYPMno9"
            "nYM0MLiSjStYtMHKu101vhrdn2DpgJf-xLdQW-2UAY-Ls-trnQRfA038"
            "40ebzbNVepPAzum3EeX2CIaislknlEwM40BUD4CVU-4maTCo9QdWOYuq"
            "xXODjJkjSff9M9-OZ49EDzZoPD506pmY8omwqPgeDQ2X5l5I9Y9v7-3b"
            "nmmqF~EkK4ojoX3I1fp89BrOMhTkw__&Key-Pair-Id=APKAI6TU7MMX"
            "M5DG6EPQ"
        )

    @my_vcr.use_cassette("sc-resolve-track-id.yaml")
    def test_unstreamable_track(self):
        track = self.api._get("tracks/13158665")
        track["streamable"] = False
        track = self.api.parse_track(track)
        assert track is None

    def test_parse_fail_reason(self):
        test_reason = "Unknown"
        reason_res = self.api.parse_fail_reason(test_reason)
        assert reason_res == ""

    @my_vcr.use_cassette("sc-search.yaml")
    def test_search(self):
        tracks = self.api.search("the great descent")
        assert len(tracks) == 10
        assert isinstance(tracks[0], Track)
        assert tracks[0].name == "Turn Around (Mix1)"
