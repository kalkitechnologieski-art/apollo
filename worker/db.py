"""Database access: one control pool, one tenant pool per org, opened as ``kt_<org8>``.

The tenant boundary is structural, not polite (CONTRACT §2):

* The connection is opened with MariaDB user ``kt_<org8>`` against schema
  ``kalki_t_<org8>``. That user has DML on its own schema and *nothing* else. A
  predicate we forget does not leak — it raises ``ER_TABLEACCESS_DENIED``.
* The org8 that names both is validated through ``collectors.validate`` before it
  touches a string. It is the only value in this module that is ever interpolated into
  SQL rather than bound; everything a scraper produced is a bound parameter.
* ``TenantHandle.assert_scope`` is a second, cheap check on the *text* we are about to
  run: if a query names a ``kalki_t_`` schema that is not ours, we refuse to send it.
  Two independent mechanisms, because one of them is a string comparison and could be
  refactored away by someone in a hurry.

The claim path uses ``SELECT ... FOR UPDATE SKIP LOCKED`` over
``(status, next_retry_at)`` — the index ``db/tenant`` documents — so several worker
processes drain one queue without ever handing the same job twice and without
blocking on each other's long-running rows.

Drivers: the worker holds a small **sync** pool and runs it inside
``asyncio.to_thread``. ARQ jobs here also fork subprocesses and read SQLite; a thread
per in-flight job is what lets one 40-second crawl sit in the same 260 MB container as
the queue reader. The api uses the async driver from CONTRACT §1 for its own paths.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence
from urllib.parse import urlsplit

from collectors import validate
from collectors.provenance import Provenance, as_utc, assert_writable
from worker import clock

CONTROL_SCHEMA: str = "kalki_control"
#: Statuses per CONTRACT §6 plus the worker's own retry states.
JOB_STATUS: tuple[str, ...] = ("queued", "running", "done", "failed", "sniped_oom")
#: How many jobs one worker process claims at a time. Two cores, and every claim is
#: followed by network or subprocess work: claiming 50 would just build a queue in RAM.
CLAIM_BATCH: int = 3
#: Retry ladder in seconds. Bounded because a permanently broken row must eventually
#: stop costing us a slot rather than retry forever on a box that cannot afford it.
RETRY_LADDER: tuple[int, ...] = (60, 300, 1800, 7200)
MAX_ATTEMPTS: int = 4
#: How long a claim protects a job. 001 refuses a ``running`` row with no owner
#: (``chk_job_running_lease``) and ``idx_job_lease`` exists because a dead worker's row must come back
#: to the queue on its own: without an expiry the job is stranded in ``running`` forever, which is the
#: one failure mode a queue cannot have on a box this size.
JOB_LEASE_SECONDS: int = 900


class TenantBoundaryViolation(RuntimeError):
    """A statement named a schema other than this handle's. Never executed."""


class Conn(Protocol):
    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]: ...
    def execute(self, sql: str, params: Sequence[Any] = ()) -> int: ...
    def begin(self) -> None: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...


class Pool(Protocol):
    def acquire(self) -> Conn: ...
    def release(self, conn: Conn) -> None: ...


def tenant_schema(org8: str) -> str:
    return f"kalki_t_{validate.org8(org8)}"


def tenant_user(org8: str) -> str:
    return f"kt_{validate.org8(org8)}"


#: HMAC-SHA256(secret, "kt|v1|"+org8) truncated to 40 hex chars — byte-for-byte the rule in
#: ``api/app/core/db.py::tenant_password``, which is what ``db/provision/grants.sql.in`` creates the
#: account with. This is the third copy of that string on the box (python api, python worker, node
#: installer), and the installer's ``self-test`` proves node against the api's version. Keep the three
#: in step: an account whose password is derived a different way does not fail with a clear message, it
#: fails with errno 1045 on the first tenant query the worker runs.
def tenant_password(secret: str, org8: str) -> str:
    org = validate.org8(org8)
    if not secret or len(secret) < 16:
        raise ValueError("KALKI_TENANT_DB_SECRET is too short to derive a tenant password from")
    digest = hmac.new(secret.encode("utf-8"), f"kt|v1|{org}".encode("utf-8"), hashlib.sha256).hexdigest()
    return digest[:40]


# --------------------------------------------------------------------------- #
# statements, as data — so the tests can read them and the source stays reviewable
# --------------------------------------------------------------------------- #

CLAIM_SQL_TEMPLATE = (
    "SELECT id, entity_id, org_id, tier, hop, status, attempt, next_retry_at, cursor_json "
    "FROM {schema}.enrichment_jobs "
    # A lapsed lease is claimable. 001 indexes exactly this (idx_job_lease: status, lease_expires_at)
    # and its own comment calls a running row with an expired lease "the one state that can silently
    # strand a job forever" — a worker killed between claim and finish otherwise parks that lead out
    # of the pipeline until someone notices by hand.
    "WHERE (status IN ('queued', 'sniped_oom') AND next_retry_at <= NOW(6)) "
    "   OR (status = 'running' AND lease_expires_at < NOW(6)) "
    "ORDER BY priority DESC, next_retry_at ASC "
    "LIMIT %s "
    "FOR UPDATE SKIP LOCKED"
)

#: The paired UPDATE that turns a claim into work-in-progress. Separated from the
#: SELECT because a transaction that holds row locks across a network fetch is how a
#: 2-core box turns one slow target into a stalled fleet.
#:
#: The lease columns are not optional decoration. ``chk_job_running_lease`` makes a ``running`` row
#: with no owner unrepresentable, so the statement as first written (status + started_at only) failed
#: with errno 3819 on the first claim of every job, and nothing ran.
#:
#: The WHERE is the claim, not a lookup. ARQ hands one job id to each task, so two workers can be
#: told about the same row; the guard makes the second one's UPDATE affect zero rows, and
#: ``mark_running`` returning 0 is how the caller learns to stand down. A read-then-write without
#: this guard is two workers crawling the same entity at the same time, spending the same caps twice.
MARK_RUNNING_SQL = (
    "UPDATE {schema}.enrichment_jobs SET status = 'running', started_at = NOW(6), "
    "lease_owner = %s, lease_expires_at = DATE_ADD(NOW(6), INTERVAL %s SECOND) "
    "WHERE id = %s AND org_id = %s "
    "AND (status IN ('queued','sniped_oom') OR (status = 'running' AND lease_expires_at < NOW(6)))"
)


def claim_sql(org8: str, limit: int = CLAIM_BATCH) -> tuple[str, tuple[Any, ...]]:
    """Build the claim statement. ``FOR UPDATE SKIP LOCKED`` is not optional here."""
    schema = tenant_schema(org8)
    n = validate.bounded_int(limit, lo=1, hi=50, field="claim_limit")
    return CLAIM_SQL_TEMPLATE.format(schema=schema), (n,)


@dataclass(slots=True)
class TenantHandle:
    """A connection plus the org it is allowed to talk about.

    ``org8`` selects the *schema*; ``org_id`` is the value tenant rows store in their ``org_id``
    column. They are not interchangeable. Every tenant table declares ``org_id CHAR(36)`` and the
    provisioner seeds it from ``{{ORG_ID}}`` (the uuid), so binding org8 here writes an eight-character
    value into a thirty-six-character key: the worker's own reads still match it, and the console's
    reads -- which use the uuid -- find an empty grid. That is why ``open`` takes both and
    ``org_id`` is a required keyword rather than something a call site can omit into the old shape.
    """

    org8: str
    org_id: str
    schema: str
    user: str
    conn: Conn
    statements: list[str] = field(default_factory=list)

    @classmethod
    def open(cls, org8: str, pool: Pool, *, org_id: str) -> "TenantHandle":
        org = validate.org8(org8)
        return cls(
            org8=org,
            org_id=validate.uuid4(org_id, "org_id"),
            schema=tenant_schema(org),
            # The DSN the pool was built with already carries user kt_<org8> and
            # database kalki_t_<org8>; we keep both on the handle so a violation can
            # be attributed to an org instead of to "the pool".
            user=tenant_user(org),
            conn=pool.acquire(),
        )

    # -- guard -------------------------------------------------------------- #

    def assert_scope(self, sql: str) -> None:
        """Refuse any statement that names a different tenant schema."""
        for token in _schema_tokens(sql):
            if token.startswith("kalki_t_") and token != self.schema:
                raise TenantBoundaryViolation(
                    f"handle {self.user} refused a statement targeting {token}"
                )
        if "kalki_control." in sql and "SELECT" not in sql.upper().split("FROM")[0].upper():
            raise TenantBoundaryViolation("tenant handle may not write the control schema")

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        self.assert_scope(sql)
        self.statements.append(sql)
        return self.conn.query(sql, tuple(params))

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        self.assert_scope(sql)
        self.statements.append(sql)
        return self.conn.execute(sql, tuple(params))

    def close(self) -> None:  # pragma: no cover - pool ownership stays with the caller
        return None


def _schema_tokens(sql: str) -> list[str]:
    out: list[str] = []
    for chunk in sql.replace(",", " ").replace("(", " ").replace(")", " ").split():
        if "." in chunk:
            out.append(chunk.split(".")[0].strip("`"))
        elif chunk.startswith("kalki_t_"):
            out.append(chunk.strip("`"))
    return out


# --------------------------------------------------------------------------- #
# job queue
# --------------------------------------------------------------------------- #


def claim_jobs(handle: TenantHandle, limit: int = CLAIM_BATCH) -> list[dict[str, Any]]:
    """Claim up to ``limit`` runnable jobs for this org.

    The rows come back already locked to our transaction: ``mark_running`` must run in
    the same transaction and commit immediately, otherwise the lock is held through the
    enrichment itself — which is precisely the thing SKIP LOCKED exists to avoid.
    """
    sql, params = claim_sql(handle.org8, limit)
    handle.conn.begin()
    try:
        rows = handle.query(sql, params)
        handle.conn.commit()
    except Exception:
        handle.conn.rollback()
        raise
    return rows


def worker_identity() -> str:
    """Who owns a lease — host plus process, inside the column's 64 characters."""
    import os
    import socket

    return f"{socket.gethostname()}:{os.getpid()}"[:64]


def mark_running(
    handle: TenantHandle,
    job_id: str,
    *,
    lease_owner: str | None = None,
    lease_seconds: int = JOB_LEASE_SECONDS,
) -> int:
    """Take the lease. 1 means the caller owns the job; 0 means someone else does.

    Zero is a normal answer, not an error: it is the second worker discovering it lost the race, and
    the caller must return without crawling.
    """
    return handle.execute(
        MARK_RUNNING_SQL.format(schema=handle.schema),
        (validate.free_text(lease_owner or worker_identity(), max_len=64),
         validate.bounded_int(lease_seconds, lo=30, hi=7200, field="lease_seconds"),
         validate.uuid4(job_id, "job_id"), handle.org_id),
    )


def finish_job(
    handle: TenantHandle,
    job_id: str,
    *,
    entity_id: str,
    stage: int,
    cursor_json: str,
    ram_peak_mb: int,
) -> int:
    """Close the job and advance the entity, in one transaction.

    Two statements, because ``enrichment_stage`` lives on ``osint_entities`` (CONTRACT §6, and 001
    defines it there with the 0-4 CHECK). The first version of this function wrote it on the job row,
    where no such column exists — so it failed as drift, and had the column simply been added it would
    have created a second place the stage lives while the console read the first one and saw a lead
    stuck at stage 0 forever.

    ``next_retry_at`` is left alone rather than set to NULL: the column is NOT NULL, and the claim
    guard filters on ``status`` first, so a done row is unreachable regardless of its retry time.
    """
    ent = validate.uuid4(entity_id, "entity_id")
    n = validate.bounded_int(stage, lo=0, hi=4, field="stage")
    handle.conn.begin()
    try:
        affected = handle.execute(
            f"UPDATE {handle.schema}.enrichment_jobs "
            "SET status = 'done', cursor_json = %s, ram_peak_mb = %s, finished_at = NOW(6) "
            "WHERE id = %s AND org_id = %s",
            (cursor_json,
             validate.bounded_int(ram_peak_mb, lo=0, hi=8192, field="ram_peak_mb"),
             validate.uuid4(job_id, "job_id"), handle.org_id),
        )
        handle.execute(
            f"UPDATE {handle.schema}.osint_entities SET enrichment_stage = %s, last_enriched_at = NOW(6) "
            "WHERE id = %s AND org_id = %s",
            (n, ent, handle.org_id),
        )
        handle.conn.commit()
    except Exception:
        handle.conn.rollback()
        raise
    return affected


def mark_sniped_oom(
    handle: TenantHandle,
    job_id: str,
    *,
    ram_peak_mb: int,
    fallback_tier: int,
    retry_in_s: int = RETRY_LADDER[0],
) -> int:
    """Record the cgroup kill and re-queue it **one tier cheaper**.

    This row is never dropped. A ``sniped_oom`` is a capacity event, not a verdict on
    the lead: the data may well be there, we just were not allowed enough RAM to read
    it. Falling a tier (attested -> rendered) keeps the pipeline moving and keeps the
    host upright, and the status string is how the owner can count how often that is
    happening.
    """
    return handle.execute(
        f"UPDATE {handle.schema}.enrichment_jobs "
        # LEAST, not a bare increment: chk_job_attempts bounds attempt at max_attempts, so the fourth
        # retry of a default row would fail the CHECK instead of recording the capacity event.
        "SET status = 'sniped_oom', ram_peak_mb = %s, tier = %s, "
        "    attempt = LEAST(attempt + 1, max_attempts), "
        "    next_retry_at = DATE_ADD(NOW(6), INTERVAL %s SECOND) "
        "WHERE id = %s AND org_id = %s",
        (validate.bounded_int(ram_peak_mb, lo=0, hi=8192, field="ram_peak_mb"),
         validate.bounded_int(fallback_tier, lo=0, hi=3, field="tier"),
         validate.bounded_int(retry_in_s, lo=1, hi=86400, field="retry_in_s"),
         validate.uuid4(job_id, "job_id"), handle.org_id),
    )


def fail_job(handle: TenantHandle, job_id: str, *, reason: str, attempts: int) -> int:
    """Retries are a ladder, not a loop. Past the ladder the row stays ``failed``.

    ``reason`` goes through ``redact_text`` at the caller: a driver exception message
    can contain the query, and the query can contain a phone number.

    ``error_text`` is the column 001 defines (VARCHAR(280)); ``last_error`` was never a column here.
    The increment is LEAST-bounded for the same reason as ``mark_sniped_oom`` — ``chk_job_attempts``.
    """
    wait = RETRY_LADDER[min(attempts, len(RETRY_LADDER) - 1)]
    status = "failed" if attempts + 1 >= MAX_ATTEMPTS else "queued"
    return handle.execute(
        f"UPDATE {handle.schema}.enrichment_jobs "
        "SET status = %s, error_text = %s, attempt = LEAST(attempt + 1, max_attempts), "
        "    next_retry_at = DATE_ADD(NOW(6), INTERVAL %s SECOND) "
        "WHERE id = %s AND org_id = %s",
        (status, reason[:250], wait, validate.uuid4(job_id, "job_id"), handle.org_id),
    )


def queue_job(
    handle: TenantHandle,
    *,
    entity_id: str,
    tier: int,
    priority: int,
    idempotency_key: str,
) -> str:
    """Enqueue enrichment for one entity. Returns the job id (a uuid string, never an int).

    ``idempotency_key`` is org-prefixed by the caller (``discover:<org8>:<yyyymmdd>``) and unique per
    tenant schema (``uq_job_idempotency``, added in 004), so a re-run of a tick cannot create a second
    job for the same entity — the ON DUPLICATE below is what makes the write idempotent rather than
    merely unlikely to duplicate.

    The id is generated here because ``id CHAR(36) NOT NULL`` has no default and no AUTO_INCREMENT:
    every tenant primary key in this schema is app-generated. Leaving it out did not produce a
    mysterious id, it produced errno 1364 on every enqueue, and the return type was ``int`` for a
    column that cannot hold one.

    ``max_attempts`` is written explicitly rather than left to the column default of 3, because the
    ladder above is ``len(RETRY_LADDER)+1`` long: a row whose stored ceiling disagrees with the code's
    is the row that either retries past its CHECK bound or gives up a try early.
    """
    import uuid as _uuid

    job_id = str(_uuid.uuid4())
    key = validate.free_text(idempotency_key, max_len=190)
    handle.execute(
        f"INSERT INTO {handle.schema}.enrichment_jobs "
        "(id, org_id, entity_id, status, tier, hop, priority, idempotency_key, max_attempts, "
        " next_retry_at, attempt) "
        "VALUES (%s, %s, %s, 'queued', %s, 1, %s, %s, %s, NOW(6), 0) "
        "ON DUPLICATE KEY UPDATE priority = GREATEST(priority, VALUES(priority))",
        (job_id, handle.org_id, validate.uuid4(entity_id, "entity_id"),
         validate.bounded_int(tier, lo=0, hi=3, field="tier"),
         validate.bounded_int(priority, lo=0, hi=100, field="priority"),
         MAX_ATTEMPTS, key),
    )
    rows = handle.query(
        f"SELECT id FROM {handle.schema}.enrichment_jobs WHERE org_id = %s AND idempotency_key = %s LIMIT 1",
        (handle.org_id, key),
    )
    return str(rows[0]["id"]) if rows else job_id


# --------------------------------------------------------------------------- #
# writes that must carry provenance
# --------------------------------------------------------------------------- #


def identity_anchor(entity: Mapping[str, Any]) -> tuple[str | None, str]:
    """The first present normalised identity anchor, per the precedence 001 documents.

    001 defines the column as "sha256 of the normalised identity key (phone_e164 | email_lc | domain,
    whichever is present, in that precedence)". *Whichever is present* is read as one anchor rather than
    a hash of all of them, and the reason is a merge rather than tidiness: a hash over every anchor
    changes the moment enrichment finds an email, so the shop the collector already had stops matching
    itself and the next crawl inserts a second lead with the same phone. One anchor stays stable as the
    record fills in, which is the whole job of ``uq_entity_dedupe``.

    The anchor kind is part of the digest so a domain and a phone-shaped string cannot land together.
    ``email_lc`` is a STORED generated column, so the normalised email is ``validate.email``'s output
    rather than a value we write.
    """
    raw_phone = str(entity.get("phone_e164") or entity.get("phone") or "").strip()
    if raw_phone:
        try:
            return ("phone_e164", validate.phone_e164(raw_phone))
        except ValueError:
            pass
    raw_email = str(entity.get("email") or "").strip()
    if raw_email:
        try:
            return ("email_lc", validate.email(raw_email))
        except ValueError:
            pass
    host = domain_of(entity.get("domain") or entity.get("website") or entity.get("source_url"))
    if host:
        return ("domain", host)
    return (None, "")


def dedupe_hash(entity: Mapping[str, Any]) -> str | None:
    """``uq_entity_dedupe``'s value, or None when the row has no anchor to be keyed by.

    None rather than ``sha256("")``: a UNIQUE index treats NULLs as distinct, so an anchor-less row
    stays out of the dedupe key instead of colliding with every other anchor-less row in a match that
    looks like a success. Two name-only shops from a directory crawl are then two rows, which is the
    honest answer until a phone or a domain arrives.

    The api's ``tenant_store._dedupe`` seeds on ``name|phone|email|company`` for every row, which
    collides the other way (a renamed shop becomes a second lead) and gives every anchor-less import the
    same digest. Two writers of one UNIQUE key disagreeing is a defect in the api, not a reason to copy
    it; the DDL comment is the tie-break, and the fix belongs there.
    """
    kind, value = identity_anchor(entity)
    if kind is None:
        return None
    return hashlib.sha256(f"{kind}|{value}".encode("utf-8", "ignore")).hexdigest()


def domain_of(value: Any) -> str:
    """Bare lowercase host from a domain, a website, or the URL an observation came from."""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if "://" not in text:
        return text.split("/")[0].split(":")[0].removeprefix("www.")
    try:
        host = urlsplit(text).hostname or ""
    except ValueError:
        return ""
    return host.removeprefix("www.")


def insert_entity(handle: TenantHandle, entity: Mapping[str, Any], prov: Provenance) -> str:
    """Write ``osint_entities`` + ``osint_provenance`` together, or not at all.

    The assert is the first statement, before any SQL exists, so a caller that forgets
    provenance fails on the worker side rather than producing a row the console cannot
    explain. A transaction wraps both inserts: an entity without provenance is the same
    class of bug as a payment without a ledger line.

    The id returned is the row that now holds the lead, which is not necessarily
    ``entity["id"]``: the collector mints a uuid before it knows whether it already has this shop, and
    ``uq_entity_dedupe`` is what decides. Re-reading the id after the write is how the provenance and
    signal rows written beside it end up pointing at a row that exists rather than at a uuid that
    never landed.

    Every field a hop yielded is written, not only the score. 001 gives the entity the phone, the
    normalised phone, the email, the domain, the geo and the industry columns so the CRM grid can be
    worked from; an entity saved as a name plus a number is a lead nobody can call, which is the shape
    of "the console is empty" a green build hides.
    """
    assert_writable(prov)
    entity_id = validate.uuid4(entity.get("id", ""), "entity_id")
    digest = dedupe_hash(entity)
    _, anchored_phone = identity_anchor(entity)
    phone_raw = validate.free_text(entity.get("phone", ""), max_len=32) or None
    score = prov.gate_score if prov.gate_score is not None else prov.confidence
    handle.conn.begin()
    try:
        handle.execute(
            f"INSERT INTO {handle.schema}.osint_entities "
            "(id, org_id, source_platform, name, entity_role, consumer_score, enrichment_stage, "
            " phone, phone_e164, whatsapp_e164, email, domain, website, city, state, pin_code, "
            " lat, lng, industry, employee_count, company, dedupe_hash, notes, suppression_reason, "
            " last_enriched_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "        %s, %s, %s, %s, NOW(6)) "
            # A collision on uq_entity_dedupe is one lead seen from a second platform, so the UPDATE
            # fills what the first sighting lacked and never empties what it had: COALESCE keeps the
            # stored value where this observation is silent, GREATEST keeps the better score and the
            # further stage. notes is not touched at all -- it is where a human writes.
            "ON DUPLICATE KEY UPDATE "
            "  consumer_score = GREATEST(consumer_score, VALUES(consumer_score)), "
            "  enrichment_stage = GREATEST(enrichment_stage, VALUES(enrichment_stage)), "
            "  name = COALESCE(VALUES(name), name), "
            "  phone = COALESCE(VALUES(phone), phone), "
            "  phone_e164 = COALESCE(VALUES(phone_e164), phone_e164), "
            "  whatsapp_e164 = COALESCE(VALUES(whatsapp_e164), whatsapp_e164), "
            "  email = COALESCE(VALUES(email), email), "
            "  domain = COALESCE(VALUES(domain), domain), "
            "  website = COALESCE(VALUES(website), website), "
            "  city = COALESCE(VALUES(city), city), "
            "  state = COALESCE(VALUES(state), state), "
            "  pin_code = COALESCE(VALUES(pin_code), pin_code), "
            "  lat = COALESCE(VALUES(lat), lat), "
            "  lng = COALESCE(VALUES(lng), lng), "
            "  industry = COALESCE(VALUES(industry), industry), "
            "  employee_count = COALESCE(VALUES(employee_count), employee_count), "
            "  company = COALESCE(VALUES(company), company), "
            "  dedupe_hash = COALESCE(dedupe_hash, VALUES(dedupe_hash)), "
            "  last_enriched_at = NOW(6), "
            "  last_seen_at = CURRENT_TIMESTAMP(3)",
            (
                entity_id,
                handle.org_id,
                validate.platform(entity.get("platform", "web")),
                validate.free_text(entity.get("display_name") or entity.get("name", ""),
                                   max_len=200) or None,
                prov.entity_role,
                validate.bounded_int(score, lo=0, hi=100, field="consumer_score"),
                validate.bounded_int(entity.get("enrichment_stage", 0), lo=0, hi=4, field="stage"),
                phone_raw,
                anchored_phone if phone_raw else None,
                validate.phone_e164(entity["whatsapp"]) if entity.get("whatsapp") else None,
                validate.email(entity["email"]) if entity.get("email") else None,
                domain_of(entity.get("domain") or entity.get("website")) or None,
                validate.free_text(entity.get("website", ""), max_len=500) or None,
                validate.free_text(entity.get("city", ""), max_len=120) or None,
                validate.free_text(entity.get("state", ""), max_len=120) or None,
                validate.pin_code(entity["pin_code"]) if entity.get("pin_code") else None,
                _coord(entity.get("lat"), lo=-90.0, hi=90.0),
                _coord(entity.get("lng"), lo=-180.0, hi=180.0),
                validate.free_text(entity.get("industry", ""), max_len=120) or None,
                validate.bounded_int(entity["employee_count"], lo=0, hi=4294967295,
                                     field="employee_count") if entity.get("employee_count") else None,
                validate.free_text(entity.get("company", ""), max_len=200) or None,
                digest,
                # role_reason is mandatory (assert_writable) and provenance has no column for a reason,
                # so the classification is explained on the row the classification decided.
                validate.free_text(entity.get("notes") or prov.role_reason, max_len=2000) or None,
                validate.free_text(prov.role_reason, max_len=64)
                if prov.entity_role == "suppressed" else None,
            ),
        )
        if digest is not None:
            found = handle.query(
                f"SELECT id FROM {handle.schema}.osint_entities "
                "WHERE org_id = %s AND dedupe_hash = %s LIMIT 1",
                (handle.org_id, digest),
            )
            if found:
                entity_id = str(found[0]["id"])
        # The handle is an identifier, not a column on the person. 001 gives osint_entities no
        # ``handle`` field and CONTRACT §6 puts the join keys in osint_identifiers
        # (``uq id_type+platform+id_value``), which is also the only place a second platform handle for
        # the same human can be recorded. Writing it here rather than as an entity column is what keeps
        # "same person, three platforms" one entity instead of three.
        if entity.get("handle"):
            upsert_identifier(
                handle,
                entity_id=entity_id,
                id_type="handle",
                value=str(entity["handle"]),
                platform=str(entity.get("platform", "web")),
            )
        for ident in entity.get("identifiers") or ():
            upsert_identifier(
                handle,
                entity_id=entity_id,
                id_type=str(ident.get("type", "")),
                value=str(ident.get("value", "")),
                platform=str(ident.get("platform") or entity.get("platform") or "web"),
            )
        handle.execute(
            _provenance_insert(handle.schema),
            tuple(prov.to_row(entity_id, org_id=handle.org_id, field_name="identity").values()),
        )
        handle.conn.commit()
    except Exception:
        handle.conn.rollback()
        raise
    return entity_id


def _provenance_insert(schema: str) -> str:
    """The twelve columns 001 gives ``osint_provenance``, in ``Provenance.to_row``'s key order.

    The statement is built from the row dict, so ``to_row`` and this list are one contract read from two
    places; ``to_row``'s docstring carries the mapping of the fields that are NOT columns and where each
    one is recorded instead. Generated columns (``email_lc``) appear nowhere in this module: MariaDB
    refuses a write to them, which is the right outcome and worth stating because the error says only
    that the column is not updatable.
    """
    row_keys = (
        "id", "org_id", "entity_id", "signal_id", "field_name", "value_hash", "source_tier",
        "source_url", "source_label", "retrieved_at", "collector", "confidence",
    )
    return (
        f"INSERT INTO {schema}.osint_provenance ({', '.join(row_keys)}) "
        f"VALUES ({', '.join(['%s'] * len(row_keys))})"
    )


def add_provenance(
    handle: TenantHandle,
    *,
    entity_id: str,
    prov: Provenance,
    field_name: str = "identity",
    signal_id: str | None = None,
) -> int:
    """Write one evidence row on its own, without touching the entity.

    Verification needs exactly this: a second source corroborating a lead adds evidence, it does not
    re-collect the person. Sending that through ``insert_entity`` would rewrite the entity from a dict of
    mostly NULLs and, worse, mint an ``osint_identifiers`` row from whatever the caller had handy. One
    provenance row is the write that matches what actually happened, and 001's per-claim design is what
    makes it possible -- ``field_name`` exists so a corroborated phone and an inferred employee count can
    hold different tiers on one row-set.
    """
    assert_writable(prov)
    return handle.execute(
        _provenance_insert(handle.schema),
        tuple(prov.to_row(
            validate.uuid4(entity_id, "entity_id"),
            org_id=handle.org_id,
            field_name=field_name,
            signal_id=validate.uuid4(signal_id, "signal_id") if signal_id else None,
        ).values()),
    )


def insert_signal(handle: TenantHandle, signal: Mapping[str, Any], prov: Provenance) -> bool:
    """Write a signal if it is new. Returns False when the dedupe unique key swallowed it.

    ``uq platform+entity+source_url`` is the schema's own guard; the ``INSERT IGNORE``
    makes a double-arriving scrape a no-op instead of an exception that would fail the
    whole batch. The Redis dedupe in ``Keyspace.note_signal`` runs *before* this, so the
    database is the second net, not the first.

    The URL and the timestamp are not optional, whatever a collector handed us: 001 declares
    ``source_url`` NOT NULL with ``chk_signal_url`` and ``occurred_at`` NOT NULL with
    ``chk_signal_occurred (occurred_at <= collected_at)``. A signal with nowhere to go look is a rumour,
    and a source that prints a future date is refused by the second CHECK -- so the URL raises here and
    ``LEAST(NOW(6), %s)`` satisfies the ordering against the server's own clock instead of trusting the
    page.

    No digest column: 001 gives ``osint_signals`` no ``payload_sha256``, and ``osint_provenance`` has no
    ``signal_sha256`` either. The thing that stops a re-poll writing the same post twice is
    ``uq_signal_origin`` plus the Redis note in ``Keyspace``, which is why the dedupe below reads the
    affected-row count rather than a hash column.
    """
    assert_writable(prov)
    url = validate.http_url(signal["source_url"])[:500] if signal.get("source_url") else ""
    if not url:
        raise ValueError("signal has no source_url; 001 refuses a signal nobody can go and verify")
    signal_id = validate.uuid4(signal.get("id", ""), "signal_id")
    affected = handle.execute(
        f"INSERT IGNORE INTO {handle.schema}.osint_signals "
        "(id, org_id, entity_id, platform, signal_kind, source_url, headline, body, occurred_at, "
        " collected_at, rule_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, LEAST(NOW(6), %s), NOW(6), %s)",
        (
            signal_id,
            handle.org_id,
            validate.uuid4(signal.get("entity_id", ""), "entity_id"),
            validate.platform(signal.get("platform", "web")),
            validate.free_text(signal.get("kind") or signal.get("signal_kind") or "mention",
                               max_len=48),
            url,
            validate.free_text(signal.get("headline", ""), max_len=280) or None,
            validate.free_text(signal.get("body", ""), max_len=65535) or None,
            as_utc(signal.get("occurred_at") or prov.observed_at),
            _rule_fk(signal.get("rule_id")),
        ),
    )
    if not affected:
        return False
    # The caller must hand us the id insert_entity RETURNED, not the uuid it minted: if the lead merged
    # into a row that already existed, the fresh uuid names nothing, and provenance pinned to it fails
    # fk_provenance_entity on a record the console can see.
    handle.execute(
        _provenance_insert(handle.schema),
        tuple(prov.to_row(validate.uuid4(signal["entity_id"], "entity_id"),
                          org_id=handle.org_id, signal_id=signal_id).values()),
    )
    return True


def _rule_fk(value: Any) -> str | None:
    """``osint_signals.rule_id`` is a FOREIGN KEY into ``signal_rules``, so it takes a uuid or nothing.

    A synthetic tag (``poll:12``, ``manual``) carries real information about why a rule fired, but this
    column cannot hold it: MariaDB refuses the FK and the whole signal is lost with it. Returning None
    keeps the signal and its provenance row, which is the thing the owner audits; the tag itself belongs
    to the caller's counters and notes.
    """
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return validate.uuid4(text, "rule_id")
    except validate.UnsafeInput:
        return None


def upsert_identifier(handle: TenantHandle, *, entity_id: str, id_type: str, value: str, platform: str) -> int:
    """Identifiers are the join keys of the whole system; canonicalise or refuse.

    An unvalidated ``id_value`` is both a PII hazard and the reason two rows for the
    same person exist. Validation happens here, at the boundary, so no upstream tier can
    write a phone number in three formats.

    The accepted ``id_type`` set is 001's ``chk_identifier_type``, read from the DDL rather than from
    what the tiers happen to emit. The two lists had drifted apart in both directions: ``cin`` and
    ``id`` passed here and died on the CHECK at insert time, and ``domain``/``registry_id``/``im_id``/
    ``other`` — which the schema provides for — were refused before anyone could record them.
    """
    if id_type == "phone":
        canonical = validate.phone_e164(value)
    elif id_type == "email":
        canonical = validate.email(value)
    elif id_type == "gstin":
        from collectors.enrich import validate_gstin

        canonical = validate_gstin(value)
    else:
        canonical = validate.argv_value(value, field="id_value")[:120]
    return handle.execute(
        f"INSERT INTO {handle.schema}.osint_identifiers "
        "(id, org_id, entity_id, id_type, platform, id_value) VALUES (%s, %s, %s, %s, %s, %s) "
        # uq_identifier says one (type, platform, value) belongs to exactly one entity, so the latest
        # sighting wins the row; nightly dedupe reconciles the entity pair. last_seen_at has no
        # ON UPDATE clause in 001, so a re-sight that does not touch it here is a re-sight nobody sees.
        "ON DUPLICATE KEY UPDATE entity_id = VALUES(entity_id), last_seen_at = CURRENT_TIMESTAMP(3)",
        (
            _new_identifier_id(id_type, platform, canonical),
            handle.org_id,
            validate.uuid4(entity_id, "entity_id"),
            validate.one_of(
                id_type,
                ("phone", "email", "handle", "domain", "url", "gstin", "registry_id", "pin", "im_id", "other"),
                "id_type",
            ),
            validate.platform(platform),
            canonical,
        ),
    )


def _new_identifier_id(id_type: str, platform: str, value: str) -> str:
    """Deterministic uuid5 for a row whose natural key is (type, platform, value).

    The seed is the natural key and nothing else. Putting ``entity_id`` in it — as this did — makes the
    id depend on which row claimed the value first, so the same phone number in two entities got two
    primary keys, and the docstring's promise (a merge needs no child-row rewrite) was false in exactly
    the case the merge exists to handle.
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"kalki:ident:{id_type}:{platform}:{value}"))


def _coord(value: Any, *, lo: float, hi: float) -> float | None:
    """A clamped coordinate, or ``None``.

    A garbage coordinate from a scraper is worse than none: it puts a client's lead on
    the wrong side of a map, and the map is the screen a human trusts most. Out-of-range
    becomes NULL so the UI can say "no location" instead of drawing a pin in nowhere.
    """
    if value in (None, ""):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not lo <= num <= hi:
        return None
    return round(num, 6)


# --------------------------------------------------------------------------- #
# control plane reads
# --------------------------------------------------------------------------- #


def active_orgs(control: Conn) -> list[dict[str, Any]]:
    """Orgs the worker may touch. Bound parameters only; no filtering in Python.

    The kill switch is ``status``, not a private flag: ``chk_org_status`` allows
    ('pending','active','suspended','archived'), and suspending one client in the console is already
    what stops its collection. A separate ``worker_enabled`` column would be a second answer to
    "should this org run", and the two would disagree the first time someone suspended an org and
    wondered why its crawl continued.

    ``slug`` and ``uuid`` are aliases, not invented columns: ``tenancy._org8_of`` reads ``slug`` and
    falls back to deriving org8 from ``uuid``, and that shape is the scheduler's contract.
    """
    return control.query(
        f"SELECT id AS uuid, org8 AS slug FROM {CONTROL_SCHEMA}.orgs "
        "WHERE status = 'active' ORDER BY updated_at ASC",
        (),
    )


def org_uuid(control: Conn, org8: str) -> str:
    """The uuid behind a tenant handle — the value tenant rows store in ``org_id``.

    The queue envelope carries org8 (it is what a Redis key and a log line are readable in), but every
    tenant table keys on the uuid, so a job needs this one lookup to write a row the console can find.
    Missing here means the org is not provisioned, which is a refusal rather than a guess: binding an
    org8 into a CHAR(36) column would silently create rows no read can locate.
    """
    rows = control.query(
        f"SELECT id FROM {CONTROL_SCHEMA}.orgs WHERE org8 = %s AND status = 'active' LIMIT 1",
        (validate.org8(org8),),
    )
    if not rows:
        raise LookupError(f"no active org for {validate.org8(org8)}")
    return validate.uuid4(rows[0]["id"], "org_id")


#: organization_settings columns the worker has a use for. Named explicitly rather than
#: ``SELECT *``: the dict below is a contract with the jobs, and a column that appears in the table
#: without appearing here stays invisible instead of silently changing what a tick does.
ORG_SETTING_COLUMNS: tuple[str, ...] = (
    "timezone", "automation_enabled", "send_window_start_local", "send_window_end_local",
    "cold_email_daily_cap", "whatsapp_daily_cap", "whatsapp_hourly_cap",
)


def org_settings(control: Conn, org_id: str) -> dict[str, Any]:
    """The org's own row from ``kalki_control.organization_settings``, as a dict.

    There is no ``settings_json`` column and this function does not want one. 001-control.sql models
    the caps as columns, and ``api/app/services/control_store.py`` writes exactly those columns from
    the console; a parallel JSON blob in the same table would be a second source of truth for the same
    knob, and the two would disagree in whichever direction the last writer went.

    The tuning knobs the jobs used to look up here (``poll_limit``, ``gate_batch_limit``,
    ``render_timeout_s``, ``respect_robots``) were never columns and are still not: they are worker-side
    defaults until per-platform policy is read from ``signal_playbooks`` (002), which is where
    CONTRACT §6 puts capture policy. Every call site already supplies a conservative fallback, so
    removing the phantom read changes nothing except that the query now succeeds.
    """
    rows = control.query(
        f"SELECT {', '.join(ORG_SETTING_COLUMNS)} FROM {CONTROL_SCHEMA}.organization_settings "
        "WHERE org_id = %s LIMIT 1",
        (validate.uuid4(org_id, "org_id"),),
    )
    return dict(rows[0]) if rows else {}


def encrypted_credentials(control: Conn, org_id: str, provider: str) -> list[dict[str, Any]]:
    """Ciphertext only, ever. This function must never be given a decrypt step.

    Decryption lives with the api's capability layer, and the worker receives a resolved, in-memory
    secret handed to it per job. A credential that can only be read as bytes cannot be logged as text.

    ``iv``/``ct``/``tag`` are the three columns 001-control.sql defines, and they are raw bytes:
    ``chk_credentials_*`` measures them with ``CHAR_LENGTH(iv) = 12``, so a base64 spelling of the same
    key is refused at the row. There is no ``cipher_blob`` column — that name came from the worker's
    own imagination, and the query failed with errno 1054 on every resolve attempt.

    OPEN DEFECT, not fixed here: the AAD. CONTRACT §8.4 says ``org_id|provider|version``, the api seals
    with ``org8|kind|credential_id|label|vN`` (``credentials.py::_cred_aad``) and this worker's resolver
    used ``org8|provider|version``. Three formulas means nothing the worker resolves can unseal what
    the api sealed, and only one of the three can win. That is an owner decision about the credential
    contract, not a column rename, so it is reported rather than guessed at here.
    """
    return control.query(
        f"SELECT id, provider, kind, version, label, iv, ct, tag FROM {CONTROL_SCHEMA}.org_credentials "
        "WHERE org_id = %s AND provider = %s AND revoked_at IS NULL ORDER BY version DESC LIMIT 3",
        (validate.uuid4(org_id, "org_id"), validate.free_text(provider, max_len=40)),
    )


def record_daily_counter(handle: TenantHandle, *, kind: str, platform: str, amount: int) -> int:
    """Mirror of the Redis counters, durable.

    Redis is the throttle because it is fast; this table is the record because Redis runs
    volatile-lru and evicts under exactly the memory pressure that makes the owner ask what the
    worker had already done.

    It is ``collect_counters``, not ``daily_counters``. 001's ``daily_counters`` is the SEND ledger —
    keyed (org_id, counter_date, channel) with sent/failed/cap and
    ``chk_counter_channel CHECK (channel IN ('email','whatsapp'))`` — so a 'collected' row on 'reddit'
    is refused by that CHECK by design. Two different ledgers were pointed at one name; the counters
    this function writes count reading, and they get their own table (004).
    """
    return handle.execute(
        f"INSERT INTO {handle.schema}.collect_counters "
        "(org_id, counter_date, platform, kind, amount, first_at, last_at) "
        "VALUES (%s, %s, %s, %s, %s, NOW(6), NOW(6)) "
        "ON DUPLICATE KEY UPDATE amount = amount + VALUES(amount), last_at = NOW(6)",
        (handle.org_id, clock.ist_day(),
         validate.platform(platform),
         validate.one_of(kind, ("collected", "gated", "enriched", "archived"), "kind"),
         validate.bounded_int(amount, lo=1, hi=100000, field="amount")),
    )
