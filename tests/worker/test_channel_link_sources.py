"""Tests for the C14.d L4 source clients.

  * ``workers.artist_channel_resolve``: ``wikidata_links_by_deezer_ids`` (SPARQL
    parsing, chunk cap), ``musicbrainz_links_by_deezer_id`` / ``_by_mbid``
    (404 / 503-retry / success), ``discogs_links`` (no token / 429 / success).
  * ``workers.youtube``: ``fetch_channels_info`` and ``resolve_channel_refs``.

Network is a tiny in-process fake client (same pattern as
test_artist_channel_resolve.py) and ``sleep`` is a recorder — zero real network,
zero wall time.
"""
import asyncio
import os
import sys

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

import pytest  # noqa: E402
from workers.artist_channel_resolve import (  # noqa: E402
    DISCOGS_429_WAIT,
    MUSICBRAINZ_503_BACKOFF,
    WIKIDATA_SPARQL,
    ChannelResolveHTTPError,
    discogs_links,
    musicbrainz_links_by_deezer_id,
    musicbrainz_links_by_mbid,
    wikidata_links_by_deezer_ids,
)
from workers.youtube import (  # noqa: E402
    YouTubeHTTPError,
    YouTubeQuotaError,
    fetch_channels_info,
    resolve_channel_refs,
)

_UC1 = "UC" + "a" * 22
_UC2 = "UC" + "b" * 22
_UC3 = "UC" + "c" * 22


class _FakeResp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, handler):
        self._handler = handler
        self.calls = []

    async def get(self, url, params=None, headers=None):
        self.calls.append((url, params or {}, headers or {}))
        return self._handler(url, params or {})


class _Sleeps:
    def __init__(self):
        self.delays = []

    async def __call__(self, delay):
        self.delays.append(delay)


def _run(coro):
    return asyncio.run(coro)


def _seq_handler(responses):
    """Return the responses in order, one per call."""
    it = iter(responses)

    def handler(url, params):
        return next(it)

    return handler


# ── Wikidata ──────────────────────────────────────────────────────────────────


def _b(deezer, channel=None, mbid=None, discogs=None, soundcloud=None):
    row = {"deezer": {"type": "literal", "value": deezer}}
    for key, val in (
        ("channel", channel),
        ("mbid", mbid),
        ("discogs", discogs),
        ("soundcloud", soundcloud),
    ):
        if val is not None:
            row[key] = {"type": "literal", "value": val}
    return row


class TestWikidataLinks:
    def test_parses_and_folds_cartesian_rows(self):
        bindings = [
            _b("1", _UC1, "mb-1", "111", "sc-1"),
            _b("1", _UC2, "mb-1", "111", "sc-1"),  # 2nd P2397 → kept
            _b("1", _UC1, "mb-1", "111", "sc-1"),  # duplicate row → deduped
            _b("2"),  # item without any link
        ]
        client = _FakeClient(
            lambda url, params: _FakeResp(200, {"results": {"bindings": bindings}})
        )
        sleeps = _Sleeps()
        out = _run(
            wikidata_links_by_deezer_ids(["1", "2", "3"], client=client, sleep=sleeps)
        )
        assert out == {
            "1": {
                "youtube_ids": [_UC1, _UC2],
                "mbid": "mb-1",
                "discogs_id": "111",
                "soundcloud": "sc-1",
            },
            "2": {"youtube_ids": [], "mbid": None, "discogs_id": None, "soundcloud": None},
        }
        url, params, headers = client.calls[0]
        assert url == WIKIDATA_SPARQL
        for prop in ("P2722", "P2397", "P434", "P1953", "P3040"):
            assert prop in params["query"]
        assert "sparql-results+json" in headers["Accept"]
        assert len(sleeps.delays) == 1

    def test_chunk_capped_at_40(self):
        client = _FakeClient(
            lambda url, params: _FakeResp(200, {"results": {"bindings": []}})
        )
        ids = [str(i) for i in range(100)]
        _run(
            wikidata_links_by_deezer_ids(
                ids, client=client, sleep=_Sleeps(), chunk_size=100
            )
        )
        assert len(client.calls) == 3  # 40 + 40 + 20
        assert client.calls[0][1]["query"].count('"') == 80

    def test_empty_ids_no_call(self):
        client = _FakeClient(lambda url, params: pytest.fail("no call expected"))
        assert _run(wikidata_links_by_deezer_ids([], client=client)) == {}

    def test_non_200_raises(self):
        client = _FakeClient(lambda url, params: _FakeResp(500))
        with pytest.raises(ChannelResolveHTTPError):
            _run(wikidata_links_by_deezer_ids(["1"], client=client, sleep=_Sleeps()))


# ── MusicBrainz ───────────────────────────────────────────────────────────────

_MB_URL_PAYLOAD = {
    "resource": "https://www.deezer.com/artist/42",
    "relations": [{"target-type": "artist", "artist": {"id": "mb-42"}}],
}
_MB_ARTIST_PAYLOAD = {
    "relations": [
        {"url": {"resource": f"https://www.youtube.com/channel/{_UC1}"}},
        {"url": {"resource": "https://www.youtube.com/@artistvevo"}},
        {"url": {"resource": "https://www.discogs.com/artist/12345-Artist"}},
        {"url": {"resource": "https://soundcloud.com/artist"}},
        {"url": {"resource": "https://www.instagram.com/artist"}},
    ]
}


class TestMusicbrainz:
    def test_success_two_steps(self):
        client = _FakeClient(
            _seq_handler([_FakeResp(200, _MB_URL_PAYLOAD), _FakeResp(200, _MB_ARTIST_PAYLOAD)])
        )
        out = _run(musicbrainz_links_by_deezer_id(42, client=client, sleep=_Sleeps()))
        assert out == {
            "mbid": "mb-42",
            "youtube_urls": [
                f"https://www.youtube.com/channel/{_UC1}",
                "https://www.youtube.com/@artistvevo",
            ],
            "discogs_ids": ["12345"],
            "soundcloud_urls": ["https://soundcloud.com/artist"],
        }
        first_url, first_params, first_headers = client.calls[0]
        assert first_url.endswith("/ws/2/url")
        assert first_params["resource"] == "https://www.deezer.com/artist/42"
        assert first_params["inc"] == "artist-rels"
        assert first_headers["User-Agent"]
        assert client.calls[1][0].endswith("/artist/mb-42")

    def test_404_returns_none(self):
        client = _FakeClient(lambda url, params: _FakeResp(404))
        assert (
            _run(musicbrainz_links_by_deezer_id("42", client=client, sleep=_Sleeps()))
            is None
        )
        assert len(client.calls) == 1

    def test_no_artist_behind_url(self):
        client = _FakeClient(lambda url, params: _FakeResp(200, {"relations": []}))
        assert (
            _run(musicbrainz_links_by_deezer_id("42", client=client, sleep=_Sleeps()))
            is None
        )

    def test_503_retried_then_success(self):
        client = _FakeClient(
            _seq_handler(
                [
                    _FakeResp(503),
                    _FakeResp(503),
                    _FakeResp(200, _MB_ARTIST_PAYLOAD),
                ]
            )
        )
        sleeps = _Sleeps()
        out = _run(musicbrainz_links_by_mbid("mb-42", client=client, sleep=sleeps))
        assert out["youtube_urls"][0].endswith(_UC1)
        assert len(client.calls) == 3
        for wait in MUSICBRAINZ_503_BACKOFF:
            assert wait in sleeps.delays

    def test_503_exhausted_raises(self):
        client = _FakeClient(lambda url, params: _FakeResp(503))
        with pytest.raises(ChannelResolveHTTPError):
            _run(musicbrainz_links_by_mbid("mb-42", client=client, sleep=_Sleeps()))
        assert len(client.calls) == 3  # 1 + 2 retries

    def test_mbid_404(self):
        client = _FakeClient(lambda url, params: _FakeResp(404))
        assert _run(musicbrainz_links_by_mbid("x", client=client, sleep=_Sleeps())) is None


# ── Discogs ───────────────────────────────────────────────────────────────────

_DISCOGS_PAYLOAD = {
    "urls": [
        f"https://www.youtube.com/channel/{_UC2}",
        "https://www.facebook.com/artist",
        "http://youtube.com/user/oldartist",
    ]
}


class TestDiscogs:
    def test_no_token_no_call(self):
        client = _FakeClient(lambda url, params: pytest.fail("no call expected"))
        assert _run(discogs_links("123", client=client, token="")) is None

    def test_success(self):
        client = _FakeClient(lambda url, params: _FakeResp(200, _DISCOGS_PAYLOAD))
        out = _run(discogs_links("123", client=client, token="tok", sleep=_Sleeps()))
        assert out == [
            f"https://www.youtube.com/channel/{_UC2}",
            "http://youtube.com/user/oldartist",
        ]
        url, _params, headers = client.calls[0]
        assert url.endswith("/artists/123")
        assert headers["Authorization"] == "Discogs token=tok"

    def test_429_retried_once(self):
        client = _FakeClient(
            _seq_handler([_FakeResp(429), _FakeResp(200, _DISCOGS_PAYLOAD)])
        )
        sleeps = _Sleeps()
        out = _run(discogs_links("123", client=client, token="tok", sleep=sleeps))
        assert len(out) == 2
        assert DISCOGS_429_WAIT in sleeps.delays

    def test_429_twice_raises_without_token(self):
        client = _FakeClient(lambda url, params: _FakeResp(429))
        with pytest.raises(ChannelResolveHTTPError) as exc:
            _run(discogs_links("123", client=client, token="secret", sleep=_Sleeps()))
        assert "secret" not in str(exc.value)
        assert len(client.calls) == 2

    def test_404_none(self):
        client = _FakeClient(lambda url, params: _FakeResp(404))
        assert (
            _run(discogs_links("123", client=client, token="tok", sleep=_Sleeps()))
            is None
        )


# ── YouTube: channels.list info ───────────────────────────────────────────────


def _channel_item(cid, title, subs=None, videos="10"):
    stats = {"videoCount": videos}
    if subs is None:
        stats["hiddenSubscriberCount"] = True
    else:
        stats["subscriberCount"] = subs
    return {"id": cid, "snippet": {"title": title}, "statistics": stats}


class TestFetchChannelsInfo:
    def test_parses_and_batches(self):
        ids = [f"UC{i:022d}" for i in range(60)]

        def handler(url, params):
            batch = params["id"].split(",")
            assert params["part"] == "snippet,statistics"
            return _FakeResp(
                200, {"items": [_channel_item(c, f"T{c}", "5") for c in batch]}
            )

        client = _FakeClient(handler)
        out = _run(fetch_channels_info(client, ids, "key"))
        assert len(out) == 60
        assert len(client.calls) == 2  # 50 + 10
        assert out[ids[0]] == {"title": f"T{ids[0]}", "subscribers": 5, "video_count": 10}

    def test_hidden_subscribers_is_zero(self):
        client = _FakeClient(
            lambda url, params: _FakeResp(200, {"items": [_channel_item(_UC1, "A")]})
        )
        out = _run(fetch_channels_info(client, [_UC1], "key"))
        assert out[_UC1]["subscribers"] == 0

    def test_no_key(self):
        client = _FakeClient(lambda url, params: pytest.fail("no call expected"))
        assert _run(fetch_channels_info(client, [_UC1], "")) == {}

    def test_quota_raises(self):
        payload = {"error": {"errors": [{"reason": "quotaExceeded"}]}}
        client = _FakeClient(lambda url, params: _FakeResp(403, payload))
        with pytest.raises(YouTubeQuotaError):
            _run(fetch_channels_info(client, [_UC1], "key"))

    def test_other_error_raises(self):
        client = _FakeClient(lambda url, params: _FakeResp(500))
        with pytest.raises(YouTubeHTTPError):
            _run(fetch_channels_info(client, [_UC1], "key"))


# ── YouTube: refs → UC ids ────────────────────────────────────────────────────


class TestResolveChannelRefs:
    def test_mixed_refs(self):
        def handler(url, params):
            if params.get("forHandle") == "@artist":
                return _FakeResp(200, {"items": [{"id": _UC2}]})
            if params.get("forUsername") == "olduser":
                return _FakeResp(200, {"items": [{"id": _UC3}]})
            return _FakeResp(200, {"items": []})

        client = _FakeClient(handler)
        refs = [
            ("channel_id", _UC1),
            ("handle", "@artist"),
            ("user", "olduser"),
            ("custom", "Unknown"),
            ("handle", "@artist"),  # duplicate → not re-queried
        ]
        mapping, units = _run(resolve_channel_refs(client, refs, "key"))
        assert mapping == {
            ("channel_id", _UC1): _UC1,
            ("handle", "@artist"): _UC2,
            ("user", "olduser"): _UC3,
        }
        # handle 1 + user 1 + custom 2 (forHandle then forUsername)
        assert units == 4
        assert len(client.calls) == 4
        assert {"forHandle": "@Unknown"}.items() <= client.calls[2][1].items()

    def test_custom_resolved_as_handle(self):
        client = _FakeClient(
            lambda url, params: _FakeResp(200, {"items": [{"id": _UC2}]})
        )
        mapping, units = _run(resolve_channel_refs(client, [("custom", "Name")], "key"))
        assert mapping == {("custom", "Name"): _UC2}
        assert units == 1

    def test_no_key_only_channel_ids(self):
        client = _FakeClient(lambda url, params: pytest.fail("no call expected"))
        mapping, units = _run(
            resolve_channel_refs(
                client, [("channel_id", _UC1), ("handle", "@x")], ""
            )
        )
        assert mapping == {("channel_id", _UC1): _UC1}
        assert units == 0

    def test_4xx_ignored_5xx_raises_quota_raises(self):
        client = _FakeClient(lambda url, params: _FakeResp(400))
        mapping, units = _run(resolve_channel_refs(client, [("handle", "@x")], "key"))
        assert mapping == {} and units == 1

        client = _FakeClient(lambda url, params: _FakeResp(503))
        with pytest.raises(YouTubeHTTPError):
            _run(resolve_channel_refs(client, [("handle", "@x")], "key"))

        payload = {"error": {"errors": [{"reason": "quotaExceeded"}]}}
        client = _FakeClient(lambda url, params: _FakeResp(403, payload))
        with pytest.raises(YouTubeQuotaError):
            _run(resolve_channel_refs(client, [("handle", "@x")], "key"))
