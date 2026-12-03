"""Beatport API v4 authentication (E3, lot L1).

Since 2026-11-07 Cloudflare puts a JavaScript challenge in front of the whole
www.beatport.com site, which killed the HTML scraping in ``beatport/client.py``.
The official API (``https://api.beatport.com/v4``) is NOT behind that challenge
but requires an OAuth bearer token. This module owns that token: it logs in,
refreshes, stores and shares it across processes. The flow is borrowed from the
open-source beets-beatport4 plugin (MIT) and was validated by a POC:

  1. client_id: GET ``{API_BASE}/docs/`` → for each ``src=...js`` of the page,
     GET it and regex ``API_CLIENT_ID: '(.*)'``.
  2. login: POST ``{API_BASE}/auth/login/`` with ``{"username", "password"}``
     (the Beatport USERNAME, not the e-mail) → 200 + JSON carrying ``username``.
  3. GET ``{API_BASE}/auth/o/authorize/`` (no redirect follow) → ``code`` in
     the query string of the ``Location`` header.
  4. POST ``{API_BASE}/auth/o/token/`` (authorization_code) → access/refresh.
  5. refresh: POST ``{API_BASE}/auth/o/token/`` (refresh_token grant).

Storage (Redis, shared by the api + both workers):
  * ``beatport:token``        JSON {access_token, refresh_token, expires_at,
                               client_id, obtained_at} — no TTL;
  * ``beatport:client_id``    scraped client_id, TTL 7 days (re-scraped when the
                               token endpoint answers ``invalid_client``);
  * ``beatport:auth:status``  hash with the ``status()`` fields.
When Redis is unreachable every operation falls back to a module-level
in-memory store (warning logged once per process) — the LOCAL tools run without
Redis. Every write is mirrored in memory so a Redis blip keeps a warm copy.

Concurrency: a renewal (refresh or login) runs under ``lock:beatport_auth``
(``SET NX EX 60``, conditional release — the ``tasks/catalog.py`` pattern). A
process that does not get the lock polls (≤ 10 s) for the new token instead of
logging in a second time.

Circuit breaker: a refused login opens the circuit for
``BEATPORT_AUTH_COOLDOWN_SECONDS`` (default 3600): no network call is attempted
while it is open (``BeatportCircuitOpen``), which protects the account against
being hammered with a bad password. A success closes it.

The module is SYNCHRONOUS (``requests``); async callers go through
``run_in_executor``. Secrets (password, access/refresh tokens) never reach logs,
exceptions, ``status()`` or Sentry; the username is masked (``ab***``).
"""

import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import requests

logger = logging.getLogger(__name__)

API_BASE = "https://api.beatport.com/v4"
_API_HOST = "https://api.beatport.com"
REDIRECT_URI = f"{API_BASE}/auth/o/post-message/"

REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")

# Renew when the access token expires in less than this (observed lifetime 36000s).
REFRESH_MARGIN_SECONDS = 600
HTTP_TIMEOUT = 30
CLIENT_ID_TTL = 7 * 24 * 3600
# Renewal lock: one refresh/login at a time across all processes.
LOCK_KEY = "lock:beatport_auth"
LOCK_TTL = 60
# A process that did not get the lock waits this long for the holder's token.
LOCK_WAIT_SECONDS = 10.0
LOCK_POLL_INTERVAL = 0.5

TOKEN_KEY = "beatport:token"
CLIENT_ID_KEY = "beatport:client_id"
STATUS_KEY = "beatport:auth:status"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Redis socket timeouts: fail fast so a Redis outage never stalls a caller.
_REDIS_TIMEOUT = 1.0

class BeatportAuthError(Exception):
    """Credentials missing, login refused, or refresh + re-login impossible."""


class BeatportCircuitOpen(BeatportAuthError):
    """The circuit breaker is open: no network call was attempted."""


def _cooldown_seconds() -> float:
    try:
        return float(os.environ.get("BEATPORT_AUTH_COOLDOWN_SECONDS", "3600"))
    except ValueError:
        return 3600.0


def _mask(username: str | None) -> str:
    """Mask a username for logs: 2 first characters + ``***``."""
    if not username:
        return "***"
    return f"{username[:2]}***"


def _iso(epoch) -> str | None:
    if epoch in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _report_sentry(message: str) -> None:
    """Best-effort Sentry message (no-op when Sentry is absent/uninitialised)."""
    try:
        import sentry_sdk

        sentry_sdk.capture_message(message, level="error")
    except Exception:  # noqa: BLE001 — observability must never break auth
        pass


# ---------------------------------------------------------------------------
# Storage: Redis with an in-memory fallback
# ---------------------------------------------------------------------------

# Module-level fallback store, shared by every BeatportAuth of the process.
_MEMORY_LOCK = threading.Lock()
_MEMORY: dict = {"kv": {}, "expiry": {}, "hash": {}}

# Warn once per process when falling back to memory (Redis unreachable).
_redis_warned = False


def _reset_memory_store() -> None:
    """Clear the in-memory fallback (tests)."""
    global _redis_warned
    with _MEMORY_LOCK:
        _MEMORY["kv"].clear()
        _MEMORY["expiry"].clear()
        _MEMORY["hash"].clear()
    _redis_warned = False


def _warn_fail_open(exc: Exception) -> None:
    global _redis_warned
    if not _redis_warned:
        _redis_warned = True
        logger.warning(
            "Beatport auth storage: Redis unavailable, falling back to "
            "in-process memory: %s",
            type(exc).__name__,
        )


class _Store:
    """Tiny KV/hash facade: Redis first, module memory on any Redis error."""

    def __init__(self, redis_client, clock):
        self._redis = redis_client
        self._clock = clock

    def _client(self):
        if self._redis is None:
            import redis as redis_lib

            self._redis = redis_lib.from_url(
                REDIS_URL,
                socket_connect_timeout=_REDIS_TIMEOUT,
                socket_timeout=_REDIS_TIMEOUT,
                decode_responses=True,
            )
        return self._redis

    @staticmethod
    def _decode(value):
        if isinstance(value, bytes):
            return value.decode("utf-8")
        return value

    # -- memory helpers (caller holds _MEMORY_LOCK) --
    def _mem_get(self, key):
        exp = _MEMORY["expiry"].get(key)
        if exp is not None and exp <= self._clock():
            _MEMORY["kv"].pop(key, None)
            _MEMORY["expiry"].pop(key, None)
            return None
        return _MEMORY["kv"].get(key)

    def _mem_set(self, key, value, ex=None):
        _MEMORY["kv"][key] = value
        if ex is not None:
            _MEMORY["expiry"][key] = self._clock() + ex
        else:
            _MEMORY["expiry"].pop(key, None)

    # -- public API --
    def get(self, key):
        try:
            return self._decode(self._client().get(key))
        except Exception as exc:  # noqa: BLE001 — fail-open
            _warn_fail_open(exc)
        with _MEMORY_LOCK:
            return self._mem_get(key)

    def set(self, key, value, ex=None):
        with _MEMORY_LOCK:
            self._mem_set(key, value, ex)
        try:
            if ex is not None:
                self._client().set(key, value, ex=ex)
            else:
                self._client().set(key, value)
        except Exception as exc:  # noqa: BLE001 — fail-open
            _warn_fail_open(exc)

    def delete(self, key):
        with _MEMORY_LOCK:
            _MEMORY["kv"].pop(key, None)
            _MEMORY["expiry"].pop(key, None)
        try:
            self._client().delete(key)
        except Exception as exc:  # noqa: BLE001 — fail-open
            _warn_fail_open(exc)

    def hgetall(self, key) -> dict:
        try:
            raw = self._client().hgetall(key) or {}
            return {self._decode(k): self._decode(v) for k, v in raw.items()}
        except Exception as exc:  # noqa: BLE001 — fail-open
            _warn_fail_open(exc)
        with _MEMORY_LOCK:
            return dict(_MEMORY["hash"].get(key, {}))

    def hset(self, key, mapping: dict):
        mapping = {k: ("" if v is None else str(v)) for k, v in mapping.items()}
        with _MEMORY_LOCK:
            _MEMORY["hash"].setdefault(key, {}).update(mapping)
        try:
            self._client().hset(key, mapping=mapping)
        except Exception as exc:  # noqa: BLE001 — fail-open
            _warn_fail_open(exc)

    def acquire_lock(self, key, token, ttl) -> bool:
        try:
            return bool(self._client().set(key, token, nx=True, ex=ttl))
        except Exception as exc:  # noqa: BLE001 — fail-open
            _warn_fail_open(exc)
        with _MEMORY_LOCK:
            if self._mem_get(key) is not None:
                return False
            self._mem_set(key, token, ttl)
            return True

    def release_lock(self, key, token) -> None:
        """Release only if we still own the lock (never free a successor's)."""
        try:
            client = self._client()
            if self._decode(client.get(key)) == token:
                client.delete(key)
            return
        except Exception as exc:  # noqa: BLE001 — fail-open
            _warn_fail_open(exc)
        with _MEMORY_LOCK:
            if self._mem_get(key) == token:
                _MEMORY["kv"].pop(key, None)
                _MEMORY["expiry"].pop(key, None)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


class _InvalidClient(Exception):
    """The token endpoint rejected the client_id (``invalid_client``)."""


class BeatportAuth:
    """Owns the Beatport API v4 bearer token (see the module docstring)."""

    def __init__(self, redis_client=None, http=None, clock=None, sleep=None):
        self._clock = clock or time.time
        self._sleep = sleep or time.sleep
        self._http = http
        self._store = _Store(redis_client, self._clock)
        # Serialises renewals between threads of ONE process (run_in_executor);
        # the Redis lock serialises them across processes.
        self._local_lock = threading.Lock()

    # -- credentials --
    @staticmethod
    def _credentials() -> tuple[str, str]:
        return (
            os.environ.get("BEATPORT_USERNAME", "").strip(),
            os.environ.get("BEATPORT_PASSWORD", ""),
        )

    def has_credentials(self) -> bool:
        username, password = self._credentials()
        return bool(username) and bool(password)

    # -- token record --
    def _load_token(self) -> dict | None:
        raw = self._store.get(TOKEN_KEY)
        if not raw:
            return None
        try:
            tok = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return tok if isinstance(tok, dict) and tok.get("access_token") else None

    def _save_token(self, payload: dict, client_id: str, previous: dict | None):
        now = self._clock()
        try:
            expires_in = float(payload.get("expires_in") or 0)
        except (TypeError, ValueError):
            expires_in = 0.0
        refresh_token = payload.get("refresh_token") or (
            (previous or {}).get("refresh_token")
        )
        record = {
            "access_token": payload["access_token"],
            "refresh_token": refresh_token,
            "expires_at": now + expires_in,
            "client_id": client_id,
            "obtained_at": now,
        }
        self._store.set(TOKEN_KEY, json.dumps(record))
        return record

    def _token_valid(self, tok: dict | None) -> bool:
        if not tok:
            return False
        try:
            expires_at = float(tok.get("expires_at") or 0)
        except (TypeError, ValueError):
            return False
        return expires_at - self._clock() > REFRESH_MARGIN_SECONDS

    # -- circuit breaker --
    def _circuit_open_until(self) -> float | None:
        raw = self._store.hgetall(STATUS_KEY).get("circuit_open_until")
        try:
            until = float(raw) if raw not in (None, "") else None
        except ValueError:
            return None
        if until is not None and until > self._clock():
            return until
        return None

    def _check_circuit(self) -> None:
        until = self._circuit_open_until()
        if until is not None:
            raise BeatportCircuitOpen(
                f"Beatport auth circuit open until {_iso(until)} "
                "(previous login refused)"
            )

    def reset_circuit(self) -> None:
        """Close the circuit (explicit operator action, see scripts/beatport_auth.py)."""
        self._store.hset(STATUS_KEY, {"circuit_open_until": ""})

    def _record_failure(self, reason: str, open_circuit: bool) -> None:
        now = self._clock()
        current = self._store.hgetall(STATUS_KEY)
        try:
            failures = int(current.get("consecutive_failures") or 0)
        except ValueError:
            failures = 0
        mapping = {
            "last_error": reason,
            "last_error_at": now,
            "consecutive_failures": failures + 1,
        }
        if open_circuit:
            mapping["circuit_open_until"] = now + _cooldown_seconds()
        self._store.hset(STATUS_KEY, mapping)

    def _record_success(self, action: str, record: dict) -> None:
        field = "last_login_at" if action == "login" else "last_refresh_at"
        self._store.hset(
            STATUS_KEY,
            {
                field: self._clock(),
                "consecutive_failures": 0,
                "circuit_open_until": "",
                "token_expires_at": record["expires_at"],
            },
        )

    # -- HTTP --
    def _session(self):
        if self._http is not None:
            return self._http
        session = requests.Session()
        session.headers["User-Agent"] = USER_AGENT
        return session

    def _fetch_client_id(self, session) -> str:
        html = session.get(f"{API_BASE}/docs/", timeout=HTTP_TIMEOUT).text
        for src in re.findall(r"src=.(.*?js)", html):
            js = session.get(f"{_API_HOST}{src}", timeout=HTTP_TIMEOUT).text
            found = re.findall(r"API_CLIENT_ID: '(.*?)'", js)
            if found:
                return found[0]
        raise BeatportAuthError("Beatport client_id not found on the API docs page")

    def _get_client_id(self, session, force: bool = False) -> str:
        if not force:
            cached = self._store.get(CLIENT_ID_KEY)
            if cached:
                return cached
        client_id = self._fetch_client_id(session)
        self._store.set(CLIENT_ID_KEY, client_id, ex=CLIENT_ID_TTL)
        return client_id

    def _token_request(self, session, params: dict) -> dict:
        """POST the token endpoint. Errors carry the status/error code only."""
        resp = session.post(
            f"{API_BASE}/auth/o/token/", params=params, timeout=HTTP_TIMEOUT
        )
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if resp.status_code == 200 and body.get("access_token"):
            return body
        error = body.get("error") or "unknown"
        if error == "invalid_client":
            raise _InvalidClient()
        raise BeatportAuthError(
            f"token endpoint refused: HTTP {resp.status_code} ({error})"
        )

    def _do_refresh(self, tok: dict) -> dict:
        session = self._session()
        client_id = tok.get("client_id") or self._get_client_id(session)
        try:
            payload = self._token_request(
                session,
                {
                    "grant_type": "refresh_token",
                    "refresh_token": tok["refresh_token"],
                    "client_id": client_id,
                },
            )
        except _InvalidClient:
            # Stale client_id: drop the cache so the re-login re-scrapes it.
            self._store.delete(CLIENT_ID_KEY)
            raise BeatportAuthError("refresh refused: invalid_client") from None
        return self._save_token(payload, client_id, tok)

    def _authorize_and_exchange(self, session, client_id: str) -> dict:
        resp = session.get(
            f"{API_BASE}/auth/o/authorize/",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT_URI,
            },
            allow_redirects=False,
            timeout=HTTP_TIMEOUT,
        )
        location = resp.headers.get("Location")
        code = parse_qs(urlparse(location).query).get("code", [None])[0] if location else None
        if not code:
            # A wrong client_id surfaces here as a missing redirect/code.
            raise _InvalidClient()
        return self._token_request(
            session,
            {
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": REDIRECT_URI,
                "client_id": client_id,
            },
        )

    def _do_login(self, previous: dict | None) -> dict:
        username, password = self._credentials()
        if not (username and password):
            raise BeatportAuthError(
                "Beatport credentials missing (BEATPORT_USERNAME/BEATPORT_PASSWORD)"
            )
        session = self._session()
        client_id = self._get_client_id(session)
        resp = session.post(
            f"{API_BASE}/auth/login/",
            json={"username": username, "password": password},
            timeout=HTTP_TIMEOUT,
        )
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code != 200 or not isinstance(body, dict) or "username" not in body:
            raise BeatportAuthError(f"login refused: HTTP {resp.status_code}")
        try:
            payload = self._authorize_and_exchange(session, client_id)
        except _InvalidClient:
            # Cached client_id is stale: re-scrape it and retry the OAuth steps
            # once on the same (already logged-in) session — no second password POST.
            self._store.delete(CLIENT_ID_KEY)
            client_id = self._get_client_id(session, force=True)
            try:
                payload = self._authorize_and_exchange(session, client_id)
            except _InvalidClient:
                raise BeatportAuthError(
                    "login refused: OAuth authorize/token rejected the client_id"
                ) from None
        logger.info("Beatport login OK for %s", _mask(username))
        return self._save_token(payload, client_id, previous)

    # -- renewal core --
    def _renew_locked(self, force_login: bool) -> tuple[str, dict]:
        """Refresh (or login) — caller holds the renewal lock."""
        tok = self._load_token()
        if not force_login and tok and tok.get("refresh_token"):
            try:
                record = self._do_refresh(tok)
                self._record_success("refresh", record)
                logger.info("Beatport access token refreshed")
                return "refresh", record
            except (BeatportAuthError, requests.RequestException, KeyError) as exc:
                reason = (
                    str(exc) if isinstance(exc, BeatportAuthError) else type(exc).__name__
                )
                logger.warning("Beatport token refresh failed (%s), re-login", reason)
                self._record_failure(f"refresh failed: {reason}", open_circuit=False)

        if not self.has_credentials():
            reason = "Beatport credentials missing (BEATPORT_USERNAME/BEATPORT_PASSWORD)"
            self._record_failure(reason, open_circuit=False)
            raise BeatportAuthError(reason)

        self._check_circuit()
        try:
            record = self._do_login(tok)
        except (BeatportAuthError, requests.RequestException) as exc:
            reason = (
                str(exc) if isinstance(exc, BeatportAuthError) else type(exc).__name__
            )
            self._record_failure(f"login failed: {reason}", open_circuit=True)
            username, _ = self._credentials()
            logger.error(
                "Beatport login failed for %s: %s — circuit open for %ss",
                _mask(username),
                reason,
                int(_cooldown_seconds()),
            )
            _report_sentry(f"Beatport auth failed: {reason}")
            raise BeatportAuthError(f"Beatport login failed: {reason}") from None
        self._record_success("login", record)
        return "login", record

    def _wait_for_other(self, previous: dict | None) -> dict | None:
        """Poll for a token renewed by the lock holder (another process)."""
        old_access = (previous or {}).get("access_token")
        deadline = self._clock() + LOCK_WAIT_SECONDS
        while self._clock() < deadline:
            self._sleep(LOCK_POLL_INTERVAL)
            tok = self._load_token()
            if tok and tok.get("access_token") != old_access and self._token_valid(tok):
                return tok
            self._check_circuit()
        return None

    def _renew(self, force_login: bool, require_new: bool) -> tuple[str, dict]:
        """Run a renewal under the lock, or wait for the holder's result.

        ``require_new`` = False (get_access_token path): a token renewed by
        someone else meanwhile is good enough, no network call is made.
        """
        with self._local_lock:
            previous = self._load_token()
            if not require_new and self._token_valid(previous):
                return "cached", previous
            lock_token = uuid.uuid4().hex
            if self._store.acquire_lock(LOCK_KEY, lock_token, LOCK_TTL):
                try:
                    if not require_new:
                        # Double-check: renewed between our read and the lock.
                        tok = self._load_token()
                        if self._token_valid(tok):
                            return "cached", tok
                    return self._renew_locked(force_login)
                finally:
                    self._store.release_lock(LOCK_KEY, lock_token)
            tok = self._wait_for_other(previous)
            if tok is None:
                raise BeatportAuthError(
                    "Beatport token renewal in progress elsewhere, no new token "
                    f"after {LOCK_WAIT_SECONDS:.0f}s"
                )
            status = self._store.hgetall(STATUS_KEY)
            try:
                last_login = float(status.get("last_login_at") or 0)
                last_refresh = float(status.get("last_refresh_at") or 0)
            except ValueError:
                last_login = last_refresh = 0.0
            return ("login" if last_login > last_refresh else "refresh"), tok

    # -- public API --
    def get_access_token(self) -> str:
        """Return a valid access token, refreshing/logging in when needed."""
        self._check_circuit()
        tok = self._load_token()
        if self._token_valid(tok):
            return tok["access_token"]
        _, record = self._renew(force_login=False, require_new=False)
        return record["access_token"]

    def invalidate(self, access_token: str) -> None:
        """Mark ``access_token`` expired (the client got a 401 with it)."""
        tok = self._load_token()
        if tok and tok.get("access_token") == access_token:
            tok["expires_at"] = 0
            self._store.set(TOKEN_KEY, json.dumps(tok))
            logger.info("Beatport access token invalidated after a 401")

    def refresh(self, force_login: bool = False) -> dict:
        """Proactive renewal (beat task / OPS script).

        Returns ``{"action": "refresh" | "login", "expires_at": <epoch>}``.
        """
        action, record = self._renew(force_login=force_login, require_new=True)
        return {"action": action, "expires_at": float(record["expires_at"])}

    def status(self) -> dict:
        """Auth health — never contains a token or a password."""
        raw = self._store.hgetall(STATUS_KEY)
        tok = self._load_token()
        try:
            failures = int(raw.get("consecutive_failures") or 0)
        except ValueError:
            failures = 0
        until = self._circuit_open_until()
        return {
            "last_login_at": _iso(raw.get("last_login_at")),
            "last_refresh_at": _iso(raw.get("last_refresh_at")),
            "last_error": raw.get("last_error") or None,
            "last_error_at": _iso(raw.get("last_error_at")),
            "consecutive_failures": failures,
            "circuit_open_until": _iso(until),
            "token_expires_at": _iso(tok.get("expires_at")) if tok else None,
        }


_auth_singleton: BeatportAuth | None = None
_singleton_lock = threading.Lock()


def get_auth() -> BeatportAuth:
    """Process-wide lazy BeatportAuth."""
    global _auth_singleton
    if _auth_singleton is None:
        with _singleton_lock:
            if _auth_singleton is None:
                _auth_singleton = BeatportAuth()
    return _auth_singleton
