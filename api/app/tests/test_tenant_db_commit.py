"""Tenant pool writes must commit (pools are autocommit=False).

Regression: taps staged 201 but the row never existed afterwards ? the
borrowed connection's transaction rolled back on release. Fake pool/cursor:
assert commit is awaited on execute/insert, and not required on fetch.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.core.db import MySqlDbPool


class FakeCursor:
    def __init__(self, conn):
        self._conn = conn
        self.rowcount = 1
        self.lastrowid = 42

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, sql, params=()):
        self._conn.executed.append((sql, tuple(params)))

    async def fetchmany(self, n):
        return []


class FakeConn:
    def __init__(self):
        self.executed: list[tuple] = []
        self.commit = AsyncMock()

    def cursor(self, *_a, **_k):
        return FakeCursor(self)


class FakeAcquire:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *a):
        return False


class FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return FakeAcquire(self._conn)


@pytest.mark.asyncio
async def test_tenant_execute_commits():
    conn = FakeConn()
    db = MySqlDbPool(FakePool(conn))
    await db.execute("INSERT INTO taps (id) VALUES (%s)", ("x",))
    conn.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_tenant_insert_commits():
    conn = FakeConn()
    db = MySqlDbPool(FakePool(conn))
    rowid = await db.insert("INSERT INTO t (id) VALUES (%s)", ("y",))
    assert rowid == 42
    conn.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_tenant_fetch_needs_no_commit():
    conn = FakeConn()
    db = MySqlDbPool(FakePool(conn))
    await db.fetch("SELECT id FROM taps")
    conn.commit.assert_not_awaited()

