"""Provisioning: the gateway asks, the db builder's SQL answers.

The ordered statements for `create org row -> schema -> tenant DDL -> user -> grants -> settings
-> plan` live in `db/provision/{create-org,drop-org,grants}.sql.in` (owned by the db builder).
This module only substitutes placeholders and executes them in file order on a *privileged*
connection that is not the request-path pool.

Template conventions the db builder must keep (asserted here, not assumed):
  * one statement per line, terminated by `;`
  * `--` comments, stripped
  * placeholders `{{UPPER_SNAKE}}`, all of which must be supplied
  * every DDL statement idempotent (`IF NOT EXISTS` / `IF EXISTS`), so `ensure` is replayable

Interpolation is safe by construction, not by escaping: every value that reaches a template is
either a UUID matched against a regex, an 8-char handle produced by derive_org8, or a
derived hex password. No user-typed string ever reaches this code path.
"""

from __future__ import annotations

import asyncio
import logging
import re
import stat
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.core.db import derive_org8, tenant_password, tenant_schema, tenant_user
from app.core.errors import ApiError, ErrorCode

log = logging.getLogger("kalki.provision")

PLACEHOLDER_RE = re.compile(r"\{\{([A-Z0-9_]+)\}\}")
UUID_STRICT = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ORG_NAME = re.compile(r"^[A-Za-z0-9 .&'-]{2,120}$")
PLAN_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
CREATE_FILE, DROP_FILE, GRANTS_FILE = "create-org.sql.in", "drop-org.sql.in", "grants.sql.in"


def _assert_label(value: str, kind: str) -> str:
    if kind == "org_id" and not UUID_STRICT.fullmatch(value):
        raise ValueError("org id shape")
    if kind == "org8" and not re.fullmatch(r"[a-z0-9]{8}", value):
        raise ValueError("org8 shape")
    if kind == "name" and not ORG_NAME.fullmatch(value):
        raise ValueError("org name shape")
    if kind == "plan" and not PLAN_RE.fullmatch(value):
        raise ValueError("plan shape")
    return value


def render(template: str, values: dict[str, str]) -> list[str]:
    """Fill placeholders and split into statements. Unknown or missing placeholders are fatal."""
    seen: set[str] = set()

    def sub(match: re.Match[str]) -> str:
        key = match.group(1)
        seen.add(key)
        if key not in values:
            raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "Provisioning template is not satisfied.")
        return values[key]

    body = PLACEHOLDER_RE.sub(sub, template)
    stray = set(PLACEHOLDER_RE.findall(body)) | (set(values) - seen)
    if stray:
        raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "Provisioning template is not satisfied.")
    statements: list[str] = []
    buffer: list[str] = []
    for line in body.splitlines():
        stripped = line.split("--", 1)[0].rstrip()
        if not stripped.strip():
            continue
        buffer.append(stripped)
        if stripped.rstrip().endswith(";"):
            statement = "\n".join(buffer).strip().rstrip(";").strip()
            if statement:
                statements.append(statement)
            buffer = []
    if buffer:
        raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "Provisioning template is unterminated.")
    return statements


class SqlTemplateProvisioner:
    """Runs the db builder's files against a privileged connection."""

    def __init__(self, settings: Settings, runner: "StatementRunner") -> None:
        self._s = settings
        self._runner = runner
        self._dir = Path(settings.provision_dir)

    def _read(self, filename: str) -> str:
        path = self._dir / filename
        try:
            info = path.stat()
        except OSError as exc:
            log.error("provision template missing file=%s", filename)
            raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "Provisioning templates are unavailable.") from exc
        # A world-writable DDL template is an injection route into every future tenant.
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            log.error("provision template writable by group/other file=%s", filename)
            raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "Provisioning templates are not safe to run.")
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "Provisioning templates are unavailable.") from exc

    def _values(self, *, org_id: str, org8: str, name: str, plan_id: str = "standard") -> dict[str, str]:
        _assert_label(org_id, "org_id")
        _assert_label(org8, "org8")
        _assert_label(name, "name")
        _assert_label(plan_id, "plan")
        return {
            "ORG_ID": org_id, "ORG8": org8, "SCHEMA": tenant_schema(org8), "TUSER": tenant_user(org8),
            "TPASSWORD": tenant_password(self._s.tenant_db_secret, org8), "ORG_NAME": name,
            "PLAN_ID": plan_id, "CONTROL_SCHEMA": self._s.db_name,
        }

    async def ensure(self, *, org_id: str, org8: str, name: str) -> dict[str, Any]:
        values = self._values(org_id=org_id, org8=org8, name=name)
        executed = 0
        for statement in render(self._read(CREATE_FILE), values) + render(self._read(GRANTS_FILE), values):
            await self._runner.run(statement)
            executed += 1
        return {"org8": org8, "statements": executed, "created": True}

    async def drop(self, *, org8: str) -> dict[str, Any]:
        _assert_label(org8, "org8")
        values = {"ORG8": org8, "SCHEMA": tenant_schema(org8), "TUSER": tenant_user(org8)}
        executed = 0
        for statement in render(self._read(DROP_FILE), values):
            await self._runner.run(statement)
            executed += 1
        return {"org8": org8, "statements": executed, "dropped": True}


class DisabledProvisioner:
    """Boot-without-privileges mode: approval answers 503 instead of half-provisioning."""

    async def ensure(self, *, org_id: str, org8: str, name: str) -> dict[str, Any]:
        raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE,
                       "Provisioning is not configured on this gateway; approval cannot run.")

    async def drop(self, *, org8: str) -> dict[str, Any]:
        raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "Provisioning is not configured on this gateway.")


class StatementRunner:
    """The privileged DDL connection. Kept separate so the request pool never gains CREATE."""

    def __init__(self, settings: Settings, *, factory: Any = None) -> None:
        self._s = settings
        self._factory = factory
        self._conn: Any = None
        self._lock = asyncio.Lock()

    async def run(self, statement: str) -> None:
        async with self._lock:
            conn = await self._connect()
            async with conn.cursor() as cur:
                await cur.execute(statement)
            await conn.commit()

    async def _connect(self) -> Any:
        if self._conn is None:
            if self._factory is not None:
                self._conn = await self._factory()
            else:
                import aiomysql  # noqa: PLC0415

                self._conn = await aiomysql.connect(
                    host=self._s.db_host, port=self._s.db_port, user=self._s.provision_user,
                    password=self._s.provision_password, db=self._s.db_name, autocommit=False,
                    connect_timeout=5, charset="utf8mb4")
        return self._conn

    async def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # pragma: no cover
                pass


def build_provisioner(settings: Settings, *, runner_factory: Any = None) -> Any:
    if not getattr(settings, "provision_user", "") or not getattr(settings, "provision_password", ""):
        return DisabledProvisioner()
    runner = StatementRunner(settings, factory=runner_factory)
    return SqlTemplateProvisioner(settings, runner)


def plan_org_id(seed: str) -> str:
    """Helper for callers that only have the org uuid: guarantees the canonical handle."""
    if not UUID_STRICT.fullmatch(seed):
        raise ValueError("org id shape")
    return derive_org8(seed)
