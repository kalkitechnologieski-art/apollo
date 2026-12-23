"""Regression: a tenant pool closed under a cached entry must reopen, not wedge.

The idle reaper (or a dead MariaDB during boot) can close a pool while
`TenantPoolRegistry` and `TenantAccess` both cache references to it. Before the
fix every later tenant call failed with RuntimeError "Cannot acquire connection
after closing pool" until the gateway restarted. These tests pin the self-heal:
registry hit path drops closed pools, and TenantAccess re-resolves the store
whenever the registry hands back a different pool object.
"""

from __future__ import annotations

import asyncio

from app.core.config import Settings
from app.core.db import TenantPoolRegistry, derive_org8
from app.services.bootstrap import OrgRepos

ORG_ID = "aaaaaaaa-0000-4000-8000-00000000000a"


class FakeDb:
    def __init__(self) -> None:
        self.closed = False

    async def fetch(self, sql: str, params: tuple = ()) -> list[dict]:
        if self.closed:
            raise RuntimeError("Cannot acquire connection after closing pool")
        return [{"n": 1}]

    async def aclose(self) -> None:
        self.closed = True


def make_registry() -> tuple[TenantPoolRegistry, list[FakeDb]]:
    opened: list[FakeDb] = []

    async def opener(org8: str) -> FakeDb:
        db = FakeDb()
        opened.append(db)
        return db

    settings = Settings.for_tests(KALKI_DB_PORT=1, KALKI_REDIS_URL="redis://127.0.0.1:1/0")
    return TenantPoolRegistry(settings, opener=opener), opened


def run(coro):
    return asyncio.run(coro)


def test_registry_reopens_closed_pool() -> None:
    async def main() -> None:
        reg, opened = make_registry()
        org8 = derive_org8(ORG_ID)
        first = await reg.get(org8)
        assert await first.fetch("SELECT 1") == [{"n": 1}]
        # Simulate the reaper/dead-server closing the pool under the cached entry.
        first.closed = True
        second = await reg.get(org8)
        assert second is not first
        assert len(opened) == 2
        assert await second.fetch("SELECT 1") == [{"n": 1}]

    run(main())


def test_registry_warm_hit_does_not_reopen() -> None:
    async def main() -> None:
        reg, opened = make_registry()
        org8 = derive_org8(ORG_ID)
        first = await reg.get(org8)
        again = await reg.get(org8)
        assert again is first
        assert len(opened) == 1

    run(main())


def test_tenant_access_rebuilds_store_after_pool_close() -> None:
    async def main() -> None:
        reg, opened = make_registry()
        settings = Settings.for_tests(KALKI_DB_PORT=1, KALKI_REDIS_URL="redis://127.0.0.1:1/0")
        access = OrgRepos(reg, settings)
        org8 = derive_org8(ORG_ID)
        store1 = await access.repo(ORG_ID, org8)
        assert await store1._db.fetch("SELECT 1") == [{"n": 1}]
        # Pool closed underneath (reaper fire or MariaDB restart at boot).
        store1._db.closed = True
        store2 = await access.repo(ORG_ID, org8)
        assert store2._db is not store1._db
        assert await store2._db.fetch("SELECT 1") == [{"n": 1}]
        assert len(opened) == 2

    run(main())

