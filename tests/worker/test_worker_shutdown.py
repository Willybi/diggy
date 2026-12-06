"""Pure helpers of workers/shutdown.py (graceful drain stop on deploy)."""
import os
import sys
from unittest.mock import MagicMock

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "../../server")
if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)

from workers import shutdown  # noqa: E402


class _DictRedis:
    def __init__(self):
        self.store = {}
        self.ttl = {}

    def set(self, key, value, ex=None):
        self.store[key] = value
        self.ttl[key] = ex

    def exists(self, key):
        return int(key in self.store)


def test_mark_then_check_round_trip(monkeypatch):
    client = _DictRedis()
    redis_mod = MagicMock()
    redis_mod.from_url.return_value = client
    monkeypatch.setitem(sys.modules, "redis", redis_mod)

    check = shutdown.make_shutdown_check("celery@a", redis_url="redis://x")
    assert check() is False
    assert shutdown.mark_shutting_down(client, "celery@a") is True
    assert check() is True
    assert client.ttl["worker:shutdown:celery@a"] == shutdown.SHUTDOWN_FLAG_TTL


def test_flag_is_per_node(monkeypatch):
    client = _DictRedis()
    redis_mod = MagicMock()
    redis_mod.from_url.return_value = client
    monkeypatch.setitem(sys.modules, "redis", redis_mod)

    shutdown.mark_shutting_down(client, "celery@other")
    assert shutdown.make_shutdown_check("celery@a", redis_url="redis://x")() is False


def test_unusable_hostname_never_stops():
    assert shutdown.make_shutdown_check(None)() is False
    assert shutdown.make_shutdown_check("")() is False
    assert shutdown.make_shutdown_check(MagicMock())() is False
    assert shutdown.mark_shutting_down(MagicMock(), None) is False


def test_mark_swallows_redis_errors():
    client = MagicMock()
    client.set.side_effect = ConnectionError("down")
    assert shutdown.mark_shutting_down(client, "celery@a") is False
