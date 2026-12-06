"""Tests for ``HttpPool.beatport_api_get`` — the Beatport API v4 transport (E3).

Replaces the L1f tests of the curl_cffi thread-local sessions behind the dead
HTML scraper (``beatport_get``, removed: Cloudflare blocks www.beatport.com
since 2026-11-07). No network: the HTTP transport is an ``httpx.MockTransport``,
``beatport.auth`` is a fake, the daily counter is an in-memory async Redis.

Covered: bearer + params on the wire, daily call counter (key/TTL, cap,
fail-open), 401 → invalidate + exactly one replay, 429 → ``BeatportRateLimited``
without retry + run-wide short-circuit, token failure → ``BeatportAuthUnavailable``,
plain non-200 → ``BeatportHTTPError`` (no run-wide stop).
"""
import asyncio
import contextlib
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

# Make server/ importable so `workers.async_http` resolves (conftest only adds
# server/api).
_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

import workers.async_http as async_http  # noqa: E402
from beatport.auth import BeatportAuthError, BeatportCircuitOpen  # noqa: E402
from workers.async_http import (  # noqa: E402
    BeatportAuthUnavailable,
    BeatportDailyCapReached,
    BeatportHTTPError,
    BeatportRateLimited,
    BeatportStopError,
    HttpPool,
)

API_BASE = "https://api.test/v4"
USER_AGENT = "Mozilla/5.0 (test) Diggy"


class _FakeAuth:
    """``BeatportAuth`` stand-in: hands out tokens in order, records invalidations."""

    def __init__(self, tokens=("tok-1", "tok-2"), error: Exception | None = None):
        self._tokens = list(tokens)
        self.error = error
        self.invalidated: list[str] = []

    def get_access_token(self) -> str:
        if self.error is not None:
            raise self.error
        return self._tokens[0]

    def invalidate(self, token: str) -> None:
        self.invalidated.append(token)
        if self._tokens and self._tokens[0] == token and len(self._tokens) > 1:
            self._tokens.pop(0)


class _FakeLimiter:
    """No pacing; an optional semaphore reproduces the real concurrency cap."""

    def __init__(self, concurrency: int | None = None):
        self._sem = asyncio.Semaphore(concurrency) if concurrency else None

    def acquire(self, source):
        return self._ctx()

    @contextlib.asynccontextmanager
    async def _ctx(self):
        if self._sem is None:
            yield
            return
        async with self._sem:
            yield


class _FakeAsyncRedis:
    def __init__(self, start: dict | None = None, fail: bool = False):
        self.store = dict(start or {})
        self.ttl: dict[str, int] = {}
        self.fail = fail

    async def incr(self, key):
        if self.fail:
            raise ConnectionError("redis down")
        self.store[key] = self.store.get(key, 0) + 1
        return self.store[key]

    async def expire(self, key, seconds):
        self.ttl[key] = seconds

    async def aclose(self):
        pass


def _today_key():
    return "beatport:api_calls:" + datetime.now(timezone.utc).strftime("%Y%m%d")


@pytest.fixture
def make_pool(monkeypatch):
    monkeypatch.delenv("BEATPORT_DAILY_REQUEST_CAP", raising=False)

    def _make(responses, auth=None, redis=None, limiter=None):
        """``responses``: list of (status, json) served in order (last repeats)."""
        auth = auth or _FakeAuth()
        requests: list[httpx.Request] = []

        def handler(request):
            requests.append(request)
            status, body = responses[min(len(requests) - 1, len(responses) - 1)]
            return httpx.Response(status, json=body)

        monkeypatch.setattr(
            async_http,
            "_beatport_auth_module",
            lambda: SimpleNamespace(
                API_BASE=API_BASE,
                USER_AGENT=USER_AGENT,
                get_auth=lambda: auth,
                BeatportAuthError=BeatportAuthError,
            ),
        )
        pool = HttpPool(limiter or _FakeLimiter())
        pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        # MockTransport: no socket is ever opened, nothing to close.
        pool._bp_redis = redis if redis is not None else _FakeAsyncRedis()
        return SimpleNamespace(pool=pool, auth=auth, requests=requests)

    return _make


async def test_success_sends_bearer_params_and_counts_the_call(make_pool):
    env = make_pool([(200, {"tracks": [{"id": 1}]})])

    data = await env.pool.beatport_api_get(
        "/catalog/search/", {"q": "a b", "type": "tracks", "per_page": 10}
    )

    assert data == {"tracks": [{"id": 1}]}
    (req,) = env.requests
    assert str(req.url).startswith(f"{API_BASE}/catalog/search/")
    assert req.url.params["q"] == "a b"
    assert req.url.params["type"] == "tracks"
    assert req.headers["Authorization"] == "Bearer tok-1"
    # One call → the per-UTC-day counter is at 1, with a 2-day TTL.
    assert env.pool._bp_redis.store[_today_key()] == 1
    assert env.pool._bp_redis.ttl[_today_key()] == 2 * 24 * 3600


async def test_sends_the_browser_user_agent(make_pool):
    """E3 L3 — the API is called with the auth module's browser UA (as in the
    validated POC), never httpx's default python-httpx/x.y."""
    env = make_pool([(401, {}), (200, {"ok": True})])

    await env.pool.beatport_api_get("/catalog/tracks/1/")

    # Both the first call and the 401 replay carry it.
    assert [r.headers["User-Agent"] for r in env.requests] == [USER_AGENT] * 2


async def test_401_invalidates_token_and_replays_once(make_pool):
    env = make_pool([(401, {}), (200, {"results": []})])

    data = await env.pool.beatport_api_get("/catalog/tracks/", {"isrc": "X"})

    assert data == {"results": []}
    assert env.auth.invalidated == ["tok-1"]
    assert [r.headers["Authorization"] for r in env.requests] == [
        "Bearer tok-1",
        "Bearer tok-2",
    ]
    # The replay is a real request: it counts against the daily budget too.
    assert env.pool._bp_redis.store[_today_key()] == 2


async def test_401_after_replay_is_auth_unavailable_and_stops(make_pool):
    env = make_pool([(401, {})])

    with pytest.raises(BeatportAuthUnavailable) as exc:
        await env.pool.beatport_api_get("/catalog/tracks/", {"isrc": "X"})

    assert len(env.requests) == 2  # exactly one replay, never a loop
    assert exc.value.short_circuit is False
    assert isinstance(env.pool.beatport_stop, BeatportAuthUnavailable)


async def test_429_raises_rate_limited_without_retry_and_short_circuits(make_pool):
    env = make_pool([(429, {})])

    with pytest.raises(BeatportRateLimited) as exc:
        await env.pool.beatport_api_get("/catalog/search/", {"q": "x"})
    assert exc.value.status_code == 429
    assert exc.value.short_circuit is False
    assert len(env.requests) == 1  # no retry loop on a 429

    # Every later call of the run is refused WITHOUT touching the network.
    with pytest.raises(BeatportRateLimited) as exc2:
        await env.pool.beatport_api_get("/catalog/search/", {"q": "y"})
    assert exc2.value.short_circuit is True
    assert len(env.requests) == 1


async def test_queued_call_short_circuits_after_sibling_stop(make_pool):
    # Concurrency cap 1: the 2nd call waits on the limiter while the 1st gets a
    # 429; once it acquires, it must NOT send (re-check after the wait).
    env = make_pool([(429, {})], limiter=_FakeLimiter(concurrency=1))

    results = await asyncio.gather(
        env.pool.beatport_api_get("/catalog/search/", {"q": "a"}),
        env.pool.beatport_api_get("/catalog/search/", {"q": "b"}),
        return_exceptions=True,
    )

    assert all(isinstance(r, BeatportRateLimited) for r in results)
    assert sorted(r.short_circuit for r in results) == [False, True]
    assert len(env.requests) == 1


@pytest.mark.parametrize("status", [404, 500, 503])
async def test_other_non_200_is_a_plain_http_error(make_pool, status):
    env = make_pool([(status, {})])

    with pytest.raises(BeatportHTTPError) as exc:
        await env.pool.beatport_api_get("/catalog/releases/1/tracks/")

    assert exc.value.status_code == status
    assert not isinstance(exc.value, BeatportStopError)
    assert env.pool.beatport_stop is None  # a per-row outage, not a run stop


async def test_daily_cap_reached_refuses_before_any_request(make_pool, monkeypatch):
    monkeypatch.setenv("BEATPORT_DAILY_REQUEST_CAP", "2")
    redis = _FakeAsyncRedis(start={_today_key(): 2})
    env = make_pool([(200, {})], redis=redis)

    with pytest.raises(BeatportDailyCapReached) as exc:
        await env.pool.beatport_api_get("/catalog/search/", {"q": "x"})

    assert exc.value.status_code == 0
    assert env.requests == []
    assert isinstance(env.pool.beatport_stop, BeatportDailyCapReached)


async def test_daily_cap_under_budget_lets_the_call_through(make_pool, monkeypatch):
    monkeypatch.setenv("BEATPORT_DAILY_REQUEST_CAP", "2")
    redis = _FakeAsyncRedis(start={_today_key(): 1})
    env = make_pool([(200, {"ok": True})], redis=redis)

    assert await env.pool.beatport_api_get("/catalog/search/") == {"ok": True}
    assert redis.store[_today_key()] == 2


async def test_daily_counter_fails_open_when_redis_is_down(make_pool, monkeypatch):
    monkeypatch.setenv("BEATPORT_DAILY_REQUEST_CAP", "0")  # would refuse if read
    env = make_pool([(200, {"ok": True})], redis=_FakeAsyncRedis(fail=True))

    assert await env.pool.beatport_api_get("/catalog/search/") == {"ok": True}
    assert len(env.requests) == 1


@pytest.mark.parametrize(
    "error", [BeatportAuthError("login refused"), BeatportCircuitOpen("open")]
)
async def test_token_failure_is_auth_unavailable(make_pool, error):
    env = make_pool([(200, {})], auth=_FakeAuth(error=error))

    with pytest.raises(BeatportAuthUnavailable) as exc:
        await env.pool.beatport_api_get("/catalog/search/")

    assert exc.value.__cause__ is error
    assert env.requests == []
    assert isinstance(env.pool.beatport_stop, BeatportAuthUnavailable)


def test_stop_errors_are_beatport_http_errors():
    # Every existing `except BeatportHTTPError` (batch, local tools) must keep
    # treating them as an outage — never _mark_searched.
    for cls in (BeatportRateLimited, BeatportAuthUnavailable, BeatportDailyCapReached):
        assert issubclass(cls, BeatportHTTPError)
    assert BeatportRateLimited.reason == "rate_limited"
    assert BeatportAuthUnavailable.reason == "auth_unavailable"
    assert BeatportDailyCapReached.reason == "daily_cap"


def test_http_pool_no_longer_exposes_the_html_scraper():
    assert not hasattr(HttpPool, "beatport_get")


# ── C15 — trends reserve ──────────────────────────────────────────────────────


async def test_reserve_lowers_the_effective_cap_of_its_pool(make_pool, monkeypatch):
    """A pool built with a reserve stops at ``cap - reserve`` (same stop type,
    same counter); the call is refused before reaching Beatport."""
    monkeypatch.setenv("BEATPORT_DAILY_REQUEST_CAP", "10")
    redis = _FakeAsyncRedis(start={_today_key(): 7})
    env = make_pool([(200, {})], redis=redis)
    env.pool.beatport_reserve = 3  # effective cap 7

    with pytest.raises(BeatportDailyCapReached):
        await env.pool.beatport_api_get("/catalog/search/")

    assert env.requests == []
    assert redis.store[_today_key()] == 8  # same shared counter, same key


async def test_pool_without_reserve_keeps_the_whole_cap(make_pool, monkeypatch):
    monkeypatch.setenv("BEATPORT_DAILY_REQUEST_CAP", "10")
    redis = _FakeAsyncRedis(start={_today_key(): 7})
    env = make_pool([(200, {"ok": True})], redis=redis)

    assert env.pool.beatport_reserve == 0
    assert await env.pool.beatport_api_get("/catalog/search/") == {"ok": True}
    assert len(env.requests) == 1


def test_reserve_constructor_clamps_negative_to_zero():
    assert HttpPool(_FakeLimiter(), beatport_reserve=-5).beatport_reserve == 0
    assert HttpPool(_FakeLimiter(), beatport_reserve=1500).beatport_reserve == 1500
    assert HttpPool(_FakeLimiter()).beatport_reserve == 0


@pytest.mark.parametrize(
    "env_value, expected",
    [(None, 1500), ("2000", 2000), ("0", 0), ("-3", 0), ("garbage", 1500)],
)
def test_beatport_trends_reserve_env(monkeypatch, env_value, expected):
    if env_value is None:
        monkeypatch.delenv("BEATPORT_TRENDS_RESERVE", raising=False)
    else:
        monkeypatch.setenv("BEATPORT_TRENDS_RESERVE", env_value)
    assert async_http.beatport_trends_reserve() == expected
