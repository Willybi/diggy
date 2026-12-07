"""Tests for GET/DELETE /api/admin/dlq — Celery dead-letter queue (D13 L1).

The DLQ is the Redis LIST ``dead_letter`` fed by the task_failure handler of
workers/celery_app.py (LPUSH JSON, newest first). The conftest FakeRedis has no
LIST ops beyond llen, so these tests swap in a dedicated list-backed fake
(override pattern: test_monitoring.broken_redis).
"""
import json

import pytest
import pytest_asyncio
from dependencies import get_redis
from main import app
from models import AdminAuditLog
from sqlalchemy import select


class _ListRedis:
    """Minimal async Redis holding LISTs (llen / lrange / delete / pipeline)."""

    def __init__(self, lists=None):
        self.lists = {k: list(v) for k, v in (lists or {}).items()}

    async def llen(self, key):
        return len(self.lists.get(key, []))

    async def lrange(self, key, start, end):
        items = self.lists.get(key, [])
        return items[start : end + 1] if end >= 0 else items[start:]

    async def delete(self, key):
        return 1 if self.lists.pop(key, None) is not None else 0

    def pipeline(self, transaction=True):
        return _Pipeline(self)


class _Pipeline:
    def __init__(self, redis):
        self._redis = redis
        self._ops = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def llen(self, key):
        self._ops.append(("llen", key))

    def delete(self, key):
        self._ops.append(("delete", key))

    async def execute(self):
        return [await getattr(self._redis, op)(key) for op, key in self._ops]


class _BrokenRedis:
    """Every op raises — Redis unreachable."""

    def __getattr__(self, name):
        def _raise(*args, **kwargs):
            raise ConnectionError("redis down")

        return _raise


def _entry(i):
    return json.dumps(
        {
            "task_id": f"t{i}",
            "task_name": "workers.tasks.crawl_radar",
            "args": [i],
            "kwargs": {"k": i},
            "exception": f"boom {i}",
            "failed_at": f"2026-12-0{i % 9 + 1}T00:00:00+00:00",
        }
    )


@pytest_asyncio.fixture
async def use_redis():
    """Factory: serve the given fake through get_redis for this test only."""
    old = app.dependency_overrides.get(get_redis)

    def _install(fake):
        async def _override():
            yield fake

        app.dependency_overrides[get_redis] = _override
        return fake

    yield _install
    if old is not None:
        app.dependency_overrides[get_redis] = old
    else:
        app.dependency_overrides.pop(get_redis, None)


class TestDlqAuth:
    @pytest.mark.parametrize("method", ["get", "delete"])
    async def test_requires_auth(self, client, method):
        r = await getattr(client, method)("/api/admin/dlq")
        assert r.status_code == 401

    @pytest.mark.parametrize("method", ["get", "delete"])
    async def test_rejected_for_non_admin(self, auth_client, method):
        r = await getattr(auth_client, method)("/api/admin/dlq")
        assert r.status_code == 403


class TestDlqRead:
    async def test_page_nominal(self, admin_client, use_redis):
        # List order = newest first (LPUSH): t0 is the most recent.
        use_redis(_ListRedis({"dead_letter": [_entry(i) for i in range(5)]}))

        r = await admin_client.get("/api/admin/dlq?page=2&page_size=2")
        assert r.status_code == 200
        data = r.json()
        assert data["available"] is True
        assert data["total"] == 5
        assert [i["task_id"] for i in data["items"]] == ["t2", "t3"]
        item = data["items"][0]
        assert item["task_name"] == "workers.tasks.crawl_radar"
        assert item["args"] == [2]
        assert item["kwargs"] == {"k": 2}
        assert item["exception"] == "boom 2"
        assert item["failed_at"].startswith("2026-12-")
        assert item["raw"] is None

    async def test_empty_queue(self, admin_client, use_redis):
        use_redis(_ListRedis())
        r = await admin_client.get("/api/admin/dlq")
        assert r.json() == {"available": True, "total": 0, "items": []}

    async def test_unparsable_entry_rendered_raw(self, admin_client, use_redis):
        use_redis(
            _ListRedis({"dead_letter": [_entry(0), "not json {", json.dumps([1, 2])]})
        )
        r = await admin_client.get("/api/admin/dlq")
        assert r.status_code == 200
        items = r.json()["items"]
        assert items[0]["task_id"] == "t0"
        assert items[1]["raw"] == "not json {"
        assert items[1]["task_id"] is None
        # Valid JSON that is not an object is still not an entry.
        assert items[2]["raw"] == "[1, 2]"

    async def test_redis_down_fail_open(self, admin_client, use_redis):
        use_redis(_BrokenRedis())
        r = await admin_client.get("/api/admin/dlq")
        assert r.status_code == 200
        assert r.json() == {"available": False, "total": None, "items": []}

    async def test_page_size_bounded(self, admin_client, use_redis):
        use_redis(_ListRedis())
        r = await admin_client.get("/api/admin/dlq?page_size=201")
        assert r.status_code == 422


class TestDlqClear:
    async def test_clears_and_audits(self, admin_client, db, use_redis):
        fake = use_redis(
            _ListRedis({"dead_letter": [_entry(i) for i in range(3)], "other": ["x"]})
        )

        r = await admin_client.delete("/api/admin/dlq")
        assert r.status_code == 200
        assert r.json() == {"cleared": 3}
        assert "dead_letter" not in fake.lists
        assert fake.lists["other"] == ["x"]  # only the DLQ key is touched

        rows = (
            await db.execute(
                select(AdminAuditLog).where(AdminAuditLog.action == "clear_dlq")
            )
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0].details == {"cleared": 3}

    async def test_clear_empty_queue(self, admin_client, use_redis):
        use_redis(_ListRedis())
        r = await admin_client.delete("/api/admin/dlq")
        assert r.json() == {"cleared": 0}

    async def test_redis_down_503(self, admin_client, db, use_redis):
        use_redis(_BrokenRedis())
        r = await admin_client.delete("/api/admin/dlq")
        assert r.status_code == 503
        assert "Redis" in r.json()["detail"]
        rows = (
            await db.execute(
                select(AdminAuditLog).where(AdminAuditLog.action == "clear_dlq")
            )
        ).scalars().all()
        assert rows == []
