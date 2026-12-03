"""Tests for beatport.auth (E3 L1) — no network, fake Redis + fake HTTP."""

import json
import logging

import pytest
from beatport import auth as auth_mod
from beatport.auth import (
    API_BASE,
    LOCK_KEY,
    STATUS_KEY,
    TOKEN_KEY,
    BeatportAuth,
    BeatportAuthError,
    BeatportCircuitOpen,
)

USERNAME = "djsecretuser"
PASSWORD = "hunter2-very-secret"
CLIENT_ID = "cid-123"


# ---------------------------------------------------------------- fakes


class FakeRedis:
    def __init__(self):
        self.kv = {}
        self.hashes = {}

    def get(self, key):
        return self.kv.get(key)

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.kv:
            return None
        self.kv[key] = value
        return True

    def delete(self, key):
        self.kv.pop(key, None)

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def hset(self, key, mapping):
        self.hashes.setdefault(key, {}).update(mapping)


class BrokenRedis:
    def __getattr__(self, name):
        def _raise(*a, **kw):
            raise ConnectionError("redis down")

        return _raise


class FakeResp:
    def __init__(self, status=200, body=None, text="", headers=None):
        self.status_code = status
        self._body = body
        self.text = text
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeHttp:
    """Scripted Beatport: counts calls, configurable failures."""

    def __init__(self):
        self.calls = []
        self.login_ok = True
        self.refresh_ok = True
        self.n_tokens = 0

    def get(self, url, params=None, allow_redirects=True, timeout=None):
        self.calls.append(("GET", url))
        if url == f"{API_BASE}/docs/":
            return FakeResp(text='<script src="/static/main.js"></script>')
        if url == "https://api.beatport.com/static/main.js":
            return FakeResp(text=f"x={{API_CLIENT_ID: '{CLIENT_ID}'}}")
        if url == f"{API_BASE}/auth/o/authorize/":
            if params["client_id"] != CLIENT_ID:
                return FakeResp(status=400, body={"error": "invalid_client"})
            return FakeResp(
                status=302,
                headers={"Location": f"{API_BASE}/auth/o/post-message/?code=abc"},
            )
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url, json=None, params=None, timeout=None):
        self.calls.append(("POST", url, (params or {}).get("grant_type")))
        if url == f"{API_BASE}/auth/login/":
            if self.login_ok and json == {"username": USERNAME, "password": PASSWORD}:
                return FakeResp(body={"username": USERNAME})
            return FakeResp(status=401, body={"detail": "bad"})
        if url == f"{API_BASE}/auth/o/token/":
            grant = params["grant_type"]
            if grant == "refresh_token" and not self.refresh_ok:
                return FakeResp(status=400, body={"error": "invalid_grant"})
            self.n_tokens += 1
            return FakeResp(
                body={
                    "access_token": f"AT-{self.n_tokens}",
                    "refresh_token": f"RT-{self.n_tokens}",
                    "expires_in": 36000,
                }
            )
        raise AssertionError(f"unexpected POST {url}")

    def count(self, kind):
        if kind == "login":
            return sum(1 for c in self.calls if c[1] == f"{API_BASE}/auth/login/")
        if kind == "refresh":
            return sum(1 for c in self.calls if len(c) == 3 and c[2] == "refresh_token")
        if kind == "docs":
            return sum(1 for c in self.calls if c[1] == f"{API_BASE}/docs/")
        raise ValueError(kind)


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("BEATPORT_USERNAME", USERNAME)
    monkeypatch.setenv("BEATPORT_PASSWORD", PASSWORD)
    monkeypatch.setenv("BEATPORT_AUTH_COOLDOWN_SECONDS", "3600")
    monkeypatch.setattr(auth_mod, "_report_sentry", lambda msg: None)
    auth_mod._reset_memory_store()
    yield
    auth_mod._reset_memory_store()


@pytest.fixture
def env():
    redis, http, clock = FakeRedis(), FakeHttp(), Clock()
    auth = BeatportAuth(redis_client=redis, http=http, clock=clock, sleep=lambda s: None)
    return auth, redis, http, clock


# ---------------------------------------------------------------- tests


def test_has_credentials(env, monkeypatch):
    auth = env[0]
    assert auth.has_credentials()
    monkeypatch.setenv("BEATPORT_PASSWORD", "")
    assert not auth.has_credentials()


def test_nominal_login_chain(env):
    auth, redis, http, clock = env
    token = auth.get_access_token()
    assert token == "AT-1"
    urls = [c[1] for c in http.calls]
    assert urls == [
        f"{API_BASE}/docs/",
        "https://api.beatport.com/static/main.js",
        f"{API_BASE}/auth/login/",
        f"{API_BASE}/auth/o/authorize/",
        f"{API_BASE}/auth/o/token/",
    ]
    stored = json.loads(redis.kv[TOKEN_KEY])
    assert stored["client_id"] == CLIENT_ID
    assert stored["expires_at"] == clock.t + 36000
    assert redis.kv[auth_mod.CLIENT_ID_KEY] == CLIENT_ID
    assert LOCK_KEY not in redis.kv  # lock released
    # Cached: no further call.
    n = len(http.calls)
    assert auth.get_access_token() == "AT-1"
    assert len(http.calls) == n


def test_refresh_before_expiry(env):
    auth, redis, http, clock = env
    auth.get_access_token()
    clock.t += 36000 - 500  # inside the 600s margin
    assert auth.get_access_token() == "AT-2"
    assert http.count("refresh") == 1
    assert http.count("login") == 1  # no second login
    assert auth.status()["last_refresh_at"] is not None


def test_refresh_refused_falls_back_to_login(env):
    auth, redis, http, clock = env
    auth.get_access_token()
    http.refresh_ok = False
    clock.t += 36000
    assert auth.get_access_token() == "AT-2"
    assert http.count("login") == 2
    st = auth.status()
    assert st["consecutive_failures"] == 0
    assert st["circuit_open_until"] is None


def test_login_refused_opens_circuit(env):
    auth, redis, http, clock = env
    http.login_ok = False
    with pytest.raises(BeatportAuthError) as exc:
        auth.get_access_token()
    assert not isinstance(exc.value, BeatportCircuitOpen)
    assert PASSWORD not in str(exc.value)
    st = auth.status()
    assert st["circuit_open_until"] is not None
    assert st["consecutive_failures"] == 1

    n = len(http.calls)
    with pytest.raises(BeatportCircuitOpen):
        auth.get_access_token()
    assert len(http.calls) == n  # no network call while open


def test_circuit_closes_after_cooldown(env):
    auth, redis, http, clock = env
    http.login_ok = False
    with pytest.raises(BeatportAuthError):
        auth.get_access_token()
    http.login_ok = True
    clock.t += 3601
    assert auth.get_access_token() == "AT-1"
    st = auth.status()
    assert st["circuit_open_until"] is None
    assert st["consecutive_failures"] == 0


def test_invalidate_then_refresh(env):
    auth, redis, http, clock = env
    token = auth.get_access_token()
    auth.invalidate("some-other-token")  # not ours: no-op
    assert auth.get_access_token() == token
    auth.invalidate(token)
    assert auth.get_access_token() == "AT-2"
    assert http.count("refresh") == 1


def test_refresh_public_api(env):
    auth, redis, http, clock = env
    res = auth.refresh()  # no token yet → login
    assert res["action"] == "login"
    assert res["expires_at"] == clock.t + 36000
    res = auth.refresh()
    assert res["action"] == "refresh"
    res = auth.refresh(force_login=True)
    assert res["action"] == "login"
    assert http.count("login") == 2


def test_missing_credentials(env, monkeypatch):
    auth, redis, http, clock = env
    monkeypatch.setenv("BEATPORT_USERNAME", "")
    with pytest.raises(BeatportAuthError):
        auth.get_access_token()
    assert http.calls == []
    assert auth.status()["circuit_open_until"] is None


def test_memory_fallback_when_redis_down(caplog):
    http, clock = FakeHttp(), Clock()
    auth = BeatportAuth(redis_client=BrokenRedis(), http=http, clock=clock, sleep=lambda s: None)
    with caplog.at_level(logging.WARNING, logger="beatport.auth"):
        assert auth.get_access_token() == "AT-1"
        assert auth.get_access_token() == "AT-1"
    warnings = [r for r in caplog.records if "Redis unavailable" in r.getMessage()]
    assert len(warnings) == 1
    # Another instance in the same process sees the in-memory token.
    other = BeatportAuth(redis_client=BrokenRedis(), http=FakeHttp(), clock=clock)
    assert other.get_access_token() == "AT-1"


def test_waits_for_other_process_holding_lock(env):
    auth, redis, http, clock = env
    redis.kv[LOCK_KEY] = "someone-else"

    def sleep(_s):
        clock.t += 0.5
        # The other process publishes a fresh token.
        redis.kv[TOKEN_KEY] = json.dumps(
            {"access_token": "AT-other", "refresh_token": "RT", "expires_at": clock.t + 36000,
             "client_id": CLIENT_ID, "obtained_at": clock.t}
        )

    auth._sleep = sleep
    assert auth.get_access_token() == "AT-other"
    assert http.calls == []


def test_lock_holder_never_delivers(env):
    auth, redis, http, clock = env
    redis.kv[LOCK_KEY] = "someone-else"

    def sleep(s):
        clock.t += s

    auth._sleep = sleep
    with pytest.raises(BeatportAuthError):
        auth.get_access_token()
    assert http.calls == []


def test_status_has_exact_keys_and_no_secret(env):
    auth, redis, http, clock = env
    auth.get_access_token()
    http.refresh_ok = False
    clock.t += 36000
    auth.get_access_token()
    st = auth.status()
    assert set(st) == {
        "last_login_at", "last_refresh_at", "last_error", "last_error_at",
        "consecutive_failures", "circuit_open_until", "token_expires_at",
    }
    assert isinstance(st["consecutive_failures"], int)
    dumped = json.dumps(st) + json.dumps(redis.hashes.get(STATUS_KEY, {}))
    for secret in (PASSWORD, "AT-1", "AT-2", "RT-1", "RT-2"):
        assert secret not in dumped
    assert st["token_expires_at"].endswith("+00:00")


def test_username_masked_in_logs(env, caplog):
    auth, redis, http, clock = env
    with caplog.at_level(logging.DEBUG, logger="beatport.auth"):
        auth.get_access_token()
        auth.invalidate("AT-1")
        http.refresh_ok = False
        http.login_ok = False
        with pytest.raises(BeatportAuthError):
            auth.get_access_token()
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "dj***" in text
    for secret in (USERNAME, PASSWORD, "AT-1", "RT-1"):
        assert secret not in text


def test_sentry_reported_on_refused_login(env, monkeypatch):
    auth, redis, http, clock = env
    messages = []
    monkeypatch.setattr(auth_mod, "_report_sentry", messages.append)
    http.login_ok = False
    with pytest.raises(BeatportAuthError):
        auth.get_access_token()
    with pytest.raises(BeatportCircuitOpen):
        auth.get_access_token()
    assert len(messages) == 1
    assert messages[0].startswith("Beatport auth failed:")
    assert PASSWORD not in messages[0]


def test_invalid_client_rescrapes_client_id(env):
    auth, redis, http, clock = env
    redis.kv[auth_mod.CLIENT_ID_KEY] = "stale-cid"
    # Authorize with the stale id yields no code → re-scrape + retry once.
    assert auth.get_access_token() == "AT-1"
    assert redis.kv[auth_mod.CLIENT_ID_KEY] == CLIENT_ID
    assert http.count("login") == 1
    assert http.count("docs") == 1
