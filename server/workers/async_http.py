"""Shared async HTTP client for worker tasks.

Provides rate-limited, retrying HTTP methods for all external APIs.
Replaces synchronous `requests` calls in pipeline tasks.

Usage:
    from workers.async_http import HttpPool

    async def my_task():
        pool = HttpPool()
        async with pool:
            data = await pool.deezer_get("/track/123")
            found = await pool.beatport_api_get(
                "/catalog/search/", {"q": "test", "type": "tracks"}
            )
"""

import asyncio
import logging
import os
import sys
from datetime import datetime, timezone

import httpx
from workers.rate_limiter import RateLimiter

logger = logging.getLogger(__name__)

DEEZER_API = "https://api.deezer.com"
REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")

# Configurable via env vars
HTTP_TIMEOUT = float(os.environ.get("HTTP_TIMEOUT", "20.0"))
HTTP_CONNECT_TIMEOUT = float(os.environ.get("HTTP_CONNECT_TIMEOUT", "10.0"))
HTTP_MAX_CONNECTIONS = int(os.environ.get("HTTP_MAX_CONNECTIONS", "20"))

# Retry config
MAX_RETRIES = 3
RETRY_BACKOFF = [1.0, 2.0, 4.0]

# E3 — Beatport API v4 daily call budget. Every HTTP request sent to the API
# (the 401 replay included) increments a per-UTC-day Redis counter shared by the
# api and both workers; past the cap the call is refused BEFORE reaching
# Beatport. The token belongs to a personal Beatport account: a runaway drain
# must never be what gets it flagged. Read at call time, so an `.env` change
# only needs a worker recreate, not a code deploy.
BEATPORT_DAILY_CAP_DEFAULT = 15000
BEATPORT_DAILY_KEY = "beatport:api_calls:{day}"
_BEATPORT_DAILY_KEY_TTL = 2 * 24 * 3600

# Redis socket timeouts: fail fast so a Redis outage never stalls a drain.
_REDIS_TIMEOUT = 1.0

# Warn once per process when the daily counter falls open (Redis unreachable).
_daily_cap_warned = False


class DeezerHTTPError(Exception):
    """Deezer API returned a non-200 status (after retries).

    Lets callers distinguish an API failure from a legitimate empty result,
    so entries are not marked as searched during a Deezer outage.
    """

    def __init__(self, status_code: int, path: str):
        self.status_code = status_code
        self.path = path
        super().__init__(f"Deezer API returned {status_code} on {path}")


class BeatportHTTPError(Exception):
    """Beatport returned a non-200 status (outage, 5xx, unexpected 4xx).

    Twin of :class:`DeezerHTTPError`: lets callers distinguish an API failure
    from a legitimate empty result, so entries are not marked as searched during
    a Beatport outage.
    """

    def __init__(self, status_code: int, path: str):
        self.status_code = status_code
        self.path = path
        super().__init__(f"Beatport returned {status_code} on {path}")


class BeatportStopError(BeatportHTTPError):
    """A Beatport failure that must STOP the whole drain, not just one row.

    The three subclasses below are run-wide conditions (rate limited, no usable
    token, daily budget spent): the next row would fail the same way — or, for a
    429, keep hammering an API that already asked us to back off. They stay
    ``BeatportHTTPError`` subclasses on purpose, so every existing caller that
    catches ``BeatportHTTPError`` (the batch, the local tools) already treats
    them as an outage: no ``_mark_searched``, the row stays E1-eligible.

    ``short_circuit`` is True when the error was raised WITHOUT any network
    call, because an earlier call of the same :class:`HttpPool` had already
    tripped the stop — the batch counts those rows as ``skipped``.
    """

    reason = "stopped"

    def __init__(self, status_code: int, path: str, *, short_circuit: bool = False):
        super().__init__(status_code, path)
        self.short_circuit = short_circuit


class BeatportRateLimited(BeatportStopError):
    """Beatport answered 429. Never retried in a loop: the drain stops."""

    reason = "rate_limited"


class BeatportAuthUnavailable(BeatportStopError):
    """No usable bearer token: login/refresh failed, the auth circuit breaker is
    open, or a 401 survived one token renewal. Wraps ``BeatportAuthError`` /
    ``BeatportCircuitOpen`` from ``beatport.auth`` (as ``__cause__``)."""

    reason = "auth_unavailable"


class BeatportDailyCapReached(BeatportStopError):
    """The ``BEATPORT_DAILY_REQUEST_CAP`` budget of the UTC day is spent."""

    reason = "daily_cap"


def _beatport_daily_cap() -> int:
    try:
        return int(
            os.environ.get("BEATPORT_DAILY_REQUEST_CAP", BEATPORT_DAILY_CAP_DEFAULT)
        )
    except ValueError:
        return BEATPORT_DAILY_CAP_DEFAULT


# C15 — share of the daily cap kept for the editorial trend tasks (Beatport
# curation playlists). The hourly enrichment drain and the inline Beatport search
# of crawl_single_playlist build their pool with this reserve, so they stop at
# ``cap - reserve`` and the editorial reads (pool built WITHOUT a reserve) still
# have budget left the same day. Read at call time; <= 0 disables it.
BEATPORT_TRENDS_RESERVE_DEFAULT = 1500


def beatport_trends_reserve() -> int:
    """The ``BEATPORT_TRENDS_RESERVE`` env value (default 1500, never < 0)."""
    try:
        value = int(
            os.environ.get("BEATPORT_TRENDS_RESERVE", BEATPORT_TRENDS_RESERVE_DEFAULT)
        )
    except ValueError:
        value = BEATPORT_TRENDS_RESERVE_DEFAULT
    return max(value, 0)


def _warn_daily_cap_fail_open(exc: Exception) -> None:
    global _daily_cap_warned
    if not _daily_cap_warned:
        _daily_cap_warned = True
        logger.warning(
            "Beatport daily call cap not enforced (Redis unavailable), "
            "failing open: %s",
            type(exc).__name__,
        )


def _beatport_auth_module():
    """``beatport.auth`` (lazy: the ``beatport`` package lives in the api
    package, on ``/app`` in the shared image — same pattern as enrichment.py)."""
    if "/app" not in sys.path:
        sys.path.insert(0, "/app")
    import beatport.auth as auth_mod

    return auth_mod


class HttpPool:
    """Async HTTP client pool with per-source rate limiting and retry."""

    def __init__(
        self, limiter: RateLimiter | None = None, *, beatport_reserve: int = 0
    ):
        self.limiter = limiter or RateLimiter()
        # C15 — calls of the daily Beatport budget this pool leaves untouched:
        # its effective cap is ``cap - reserve`` (see beatport_trends_reserve).
        # The shared counter, its key and the global cap are unchanged; only
        # where THIS pool stops moves. 0 (the default) = the whole cap.
        self.beatport_reserve = max(int(beatport_reserve or 0), 0)
        self._client: httpx.AsyncClient | None = None
        # E3 — run-wide Beatport stop: the FIRST stop condition met by any call
        # of this pool. Every later Beatport call short-circuits without touching
        # the network. A pool lives for one task run, so the next run (the next
        # hourly drain) starts clean.
        self.beatport_stop: BeatportStopError | None = None
        # Lazily-created async Redis client for the daily call counter.
        self._bp_redis = None

    async def __aenter__(self):
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(HTTP_TIMEOUT, connect=HTTP_CONNECT_TIMEOUT),
            follow_redirects=False,
            limits=httpx.Limits(
                max_connections=HTTP_MAX_CONNECTIONS, max_keepalive_connections=10
            ),
        )
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self._client:
            await self._client.aclose()
            self._client = None
        if self._bp_redis is not None:
            try:
                await self._bp_redis.aclose()
            except Exception:
                pass
            self._bp_redis = None
        return False

    async def _request_with_retry(
        self,
        source: str,
        method: str,
        url: str,
        *,
        headers: dict | None = None,
        params: dict | None = None,
        max_retries: int = MAX_RETRIES,
    ) -> httpx.Response:
        """Execute a rate-limited request with exponential backoff retry."""
        last_exc = None
        for attempt in range(max_retries):
            async with self.limiter.acquire(source):
                try:
                    resp = await self._client.request(
                        method, url, headers=headers, params=params
                    )
                    if resp.status_code == 429:
                        wait = RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)]
                        logger.warning(
                            "Rate limited by %s (429), retrying in %.1fs", source, wait
                        )
                        await asyncio.sleep(wait)
                        last_exc = httpx.HTTPStatusError(
                            "429", request=resp.request, response=resp
                        )
                        continue
                    return resp
                except (
                    httpx.ConnectError,
                    httpx.ReadTimeout,
                    httpx.ConnectTimeout,
                ) as e:
                    last_exc = e
                    if attempt < max_retries - 1:
                        wait = RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)]
                        logger.warning(
                            "%s request failed (%s), retry %d in %.1fs",
                            source,
                            e,
                            attempt + 1,
                            wait,
                        )
                        await asyncio.sleep(wait)
        raise last_exc

    # ── Deezer ──

    async def deezer_get(self, path: str, params: dict | None = None) -> dict:
        """GET request to Deezer API, rate-limited + retrying. Returns parsed JSON.

        Raises DeezerHTTPError on any non-200 final response, so callers can
        tell an API failure apart from a valid empty result.
        """
        resp = await self._request_with_retry(
            "deezer", "GET", f"{DEEZER_API}{path}", params=params
        )
        if resp.status_code != 200:
            raise DeezerHTTPError(resp.status_code, path)
        return resp.json()

    # ── Beatport (API v4, E3) ──
    #
    # Since 2026-11-07 Cloudflare challenges every www.beatport.com page, which
    # killed the HTML scraping. The JSON API is not behind that challenge but
    # needs an OAuth bearer token, owned by beatport.auth (lot L1).

    def _stop(self, exc: BeatportStopError) -> BeatportStopError:
        """Record the run-wide stop (first one wins) and return ``exc``."""
        if self.beatport_stop is None:
            self.beatport_stop = exc
            logger.warning(
                "Beatport stopped (%s) on %s: the remaining Beatport calls of "
                "this run are skipped",
                exc.reason,
                exc.path,
            )
        return exc

    def _check_stopped(self, path: str) -> None:
        """Short-circuit (no network) once a stop condition was met."""
        stop = self.beatport_stop
        if stop is not None:
            raise type(stop)(stop.status_code, path, short_circuit=True)

    async def _count_daily_call(self, path: str) -> None:
        """Count one Beatport API request against the UTC-day budget.

        Fail-open: a Redis outage must never stop the drain (the per-second
        rate limiter still bounds it) — warned once per process.
        """
        try:
            if self._bp_redis is None:
                import redis.asyncio as redis_async

                self._bp_redis = redis_async.from_url(
                    REDIS_URL,
                    socket_connect_timeout=_REDIS_TIMEOUT,
                    socket_timeout=_REDIS_TIMEOUT,
                )
            day = datetime.now(timezone.utc).strftime("%Y%m%d")
            key = BEATPORT_DAILY_KEY.format(day=day)
            count = int(await self._bp_redis.incr(key))
            if count == 1:
                await self._bp_redis.expire(key, _BEATPORT_DAILY_KEY_TTL)
        except Exception as exc:  # fail-open: Redis down must not stop the drain
            _warn_daily_cap_fail_open(exc)
            return
        # Same stop (and same "never _mark_searched" semantics) whether the
        # global cap or this pool's reserve-lowered cap is the one reached.
        if count > _beatport_daily_cap() - self.beatport_reserve:
            raise self._stop(BeatportDailyCapReached(0, path))

    async def _beatport_token(self, path: str) -> str:
        """Bearer token from ``beatport.auth``. The call is sync and may refresh
        or log in over the network, so it runs off the event loop."""
        auth_mod = _beatport_auth_module()
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(
                None, auth_mod.get_auth().get_access_token
            )
        except auth_mod.BeatportAuthError as exc:
            # BeatportCircuitOpen is a BeatportAuthError subclass.
            logger.warning("Beatport token unavailable: %s", exc)
            raise self._stop(BeatportAuthUnavailable(401, path)) from exc

    async def _beatport_send(
        self, path: str, params: dict | None, token: str
    ) -> httpx.Response:
        self._check_stopped(path)
        await self._count_daily_call(path)
        async with self.limiter.acquire("beatport"):
            # Re-check after the semaphore/rate wait: a sibling coroutine may
            # have tripped the stop while this one was queued.
            self._check_stopped(path)
            auth_mod = _beatport_auth_module()
            return await self._client.get(
                f"{auth_mod.API_BASE}{path}",
                params=params,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                    # Browser UA, as in the validated POC: httpx would otherwise
                    # announce itself as python-httpx/x.y.
                    "User-Agent": auth_mod.USER_AGENT,
                },
            )

    async def beatport_api_get(self, path: str, params: dict | None = None) -> dict:
        """GET ``{API_BASE}{path}`` on the Beatport API v4. Returns parsed JSON.

        Paced by the shared ``beatport`` limiter (unchanged rate), budgeted by
        the daily call cap, authenticated by ``beatport.auth``. A 401 means the
        token died early (revoked, clock skew): it is invalidated and the call
        replayed ONCE with a fresh token. Raises:
          * ``BeatportRateLimited`` on a 429 — no retry loop, the drain stops;
          * ``BeatportAuthUnavailable`` when no token can be had, or the replay
            answers 401 again;
          * ``BeatportDailyCapReached`` once the daily budget is spent;
          * ``BeatportHTTPError`` on any other non-200 (the caller decides what
            a 404 means, e.g. "this release does not exist").
        Once one of the three stop errors was raised, every later call of this
        pool raises the same type with ``short_circuit=True``, network-free.
        """
        self._check_stopped(path)
        token = await self._beatport_token(path)
        resp = await self._beatport_send(path, params, token)

        if resp.status_code == 401:
            auth = _beatport_auth_module().get_auth()
            await asyncio.get_running_loop().run_in_executor(
                None, auth.invalidate, token
            )
            token = await self._beatport_token(path)
            resp = await self._beatport_send(path, params, token)
            if resp.status_code == 401:
                raise self._stop(BeatportAuthUnavailable(401, path))

        if resp.status_code == 429:
            raise self._stop(BeatportRateLimited(429, path))
        if resp.status_code != 200:
            raise BeatportHTTPError(resp.status_code, path)
        return resp.json()

    # ── Generic ──

    async def get(self, url: str, source: str = "deezer", **kwargs) -> httpx.Response:
        """Generic rate-limited GET request."""
        return await self._request_with_retry(source, "GET", url, **kwargs)

    async def download_image(self, url: str) -> bytes | None:
        """Download an image without rate limiting (direct URLs). Returns bytes or None."""
        try:
            resp = await self._client.get(url, timeout=15.0)
            resp.raise_for_status()
            if len(resp.content) < 1000:  # skip placeholder images
                return None
            return resp.content
        except Exception:
            return None

    async def download_audio(self, url: str) -> bytes | None:
        """Download an audio file (e.g. a Deezer 30s preview MP3) without rate
        limiting (direct CDN URL). Returns bytes, or None on failure/empty.

        Mirror of :meth:`download_image` minus the tiny-file placeholder guard:
        an audio preview has no placeholder equivalent and a short clip is still
        analyzable, so any non-empty body is returned. A longer timeout than the
        image path accommodates the larger payload (~0.5-1 MB).

        Logs the failure reason (type + message) before swallowing it: the caller
        (`_analyze_one`) only sees ``None`` and counts a silent ``errors``, so
        without this the nightly ~50% failure rate is undiagnosable (is it a CDN
        429, a timeout, a reset?). Kept non-raising so one dead preview never
        aborts a batch."""
        try:
            resp = await self._client.get(url, timeout=30.0)
            resp.raise_for_status()
            return resp.content or None
        except Exception as e:
            logger.warning(
                "preview download failed (%s): %s", type(e).__name__, e
            )
            return None
