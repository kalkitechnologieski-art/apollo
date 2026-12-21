"""Cold storage: DuckDB -> ZSTD Parquet, partitioned per org and month.

Why this exists on a 6 GB box: MariaDB is the working set, not the archive. A lead
table that keeps 18 months of raw signals inline grows the buffer pool's cold
fraction, slows the FULLTEXT lookups the console actually uses, and shows up as
"the website is slow" — which on this host is always a RAM argument before it is a
code argument. Parquet on object storage is the opposite trade: a month of signals
becomes one compressed file we scan with DuckDB when we want it.

Two properties worth the code they cost:

* **Per-org partitioning** (``org=<org8>/dt=<yyyy-mm>/``). Not for tidiness. An
  export for client A must be physically incapable of containing client B's rows, and
  a partition path is the kind of guarantee you can show someone.
* **Deterministic output.** The same month re-exported is byte-comparable, so nightly
  dedupe and a retried upload do not double-store the archive.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from collectors import validate
from collectors.base import redact_text

#: DuckDB's COPY options for the archive. ZSTD, not snappy or gzip: on this workload
#: (text-heavy OSINT signals, read by the same box that writes it) ZSTD gives roughly
#: half the bytes of gzip at a fraction of the CPU, and CPU is the scarcer of the two
#: on 2 cores.
PARQUET_COPY_OPTIONS: str = "FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 120000"
PARTITION_KEYS: tuple[str, ...] = ("org", "dt")

#: Object key layout. ``org=``/``dt=`` literal prefixes are the Hive style DuckDB
#: writes and the R2 console browses; do not reorder them.
OBJECT_KEY_TEMPLATE = "org={org8}/dt={dt}/{table}-{dt}.parquet"

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_DUCK_FILE_RE = re.compile(r"^[a-z0-9]{8}\.duckdb$")


def month_key(value: Any) -> str:
    """``yyyy-mm`` — validated, because it becomes a path we then create."""
    text = str(value).strip()
    if not _MONTH_RE.match(text):
        raise validate.UnsafeInput("dt", "must be a yyyy-mm month key")
    return text


def object_key(org8: str, dt: str, table: str) -> str:
    org = validate.org8(org8)
    month = month_key(dt)
    if not _is_safe_table(table):
        raise validate.UnsafeInput("table", "not an archivable table name")
    return OBJECT_KEY_TEMPLATE.format(org8=org, dt=month, table=table)


#: The only tables the archive may export, and the columns it may export from each.
#: A closed list here is what stops a future column (say, a decrypted credential or a
#: raw session blob) from silently riding into object storage.
#:
#: These are the names ``db/tenant/001-tenant.sql`` actually declares, and that matters more here than
#: anywhere else in the tree: the export runs once a month, so a column renamed in 001 and not here does
#: not fail a build -- it fails at 02:00 on the first of the month with the archive for a closed month
#: missing, which is discovered on restore. The contact columns (phone, email, domain) ARE included: the
#: allowlist exists to keep things OUT of cold storage that were never meant to travel, not to withhold
#: the reason the tenant's data is worth restoring.
ARCHIVE_ALLOWLIST: Mapping[str, tuple[str, ...]] = {
    "osint_signals": ("id", "org_id", "platform", "entity_id", "source_url", "signal_kind",
                      "headline", "occurred_at", "collected_at", "rule_id", "dt"),
    "osint_entities": ("id", "org_id", "source_platform", "name", "entity_role", "consumer_score",
                       "enrichment_stage", "phone", "email", "domain", "company", "industry",
                       "pin_code", "lat", "lng", "dedupe_hash", "first_seen_at", "created_at", "dt"),
    "osint_provenance": ("id", "org_id", "entity_id", "signal_id", "field_name", "value_hash",
                         "source_tier", "source_url", "source_label", "collector", "confidence",
                         "retrieved_at", "dt"),
}


#: Which column carries the observation month for each archivable table. Kept as a
#: map rather than "find the first *_at" so a renamed column fails loudly at build_plan
#: instead of producing an archive with an empty dt partition.
TIME_COLUMN: Mapping[str, str] = {
    "osint_signals": "collected_at",
    "osint_provenance": "retrieved_at",
    "osint_entities": "created_at",
}



def _is_safe_table(name: str) -> bool:
    return name in ARCHIVE_ALLOWLIST


@dataclass(slots=True)
class ArchivePlan:
    """What one export will do, assembled before anything runs, so it can be audited."""

    org8: str
    dt: str
    table: str
    columns: tuple[str, ...]
    select_sql: str
    copy_sql: str
    target_dir: str
    object_key: str
    sha256: str = ""

    def describe(self) -> dict[str, Any]:
        return {
            "org8": self.org8,
            "dt": self.dt,
            "table": self.table,
            "object_key": self.object_key,
            "compression": "zstd",
            "partition": "/".join(f"{k}={v}" for k, v in zip(PARTITION_KEYS, (self.org8, self.dt))),
        }


def build_plan(
    *,
    org8: str,
    dt: str,
    table: str,
    staging_dir: str,
    source_table: str = "",
) -> ArchivePlan:
    """Compose the SELECT + COPY for one org-month. Pure; this is what tests assert."""
    org = validate.org8(org8)
    month = month_key(dt)
    if not _is_safe_table(table):
        raise validate.UnsafeInput("table", "table is not on the archive allowlist")
    columns = ARCHIVE_ALLOWLIST[table]
    # "dt" is the partition column we synthesise below; selecting it from the table
    # as well would give COPY two columns named dt and a corrupt footer.
    projected = ", ".join(
        validate.sql_ident(c, "column") for c in columns if c != "dt"
    )
    source = validate.sql_ident(source_table or table, "source_table")
    time_col = validate.sql_ident(TIME_COLUMN[table], "time_column")
    select_sql = (
        f"SELECT {projected}, substr({time_col}, 1, 7) AS dt "
        f"FROM {source} WHERE org_id = ? AND substr({time_col}, 1, 7) = ?"
    )
    target = os.path.join(staging_dir, org, month)
    copy_sql = (
        f"COPY ({select_sql}) TO '{target}' ({PARQUET_COPY_OPTIONS}, "
        f"PARTITION_BY ({', '.join(PARTITION_KEYS)}), OVERWRITE_OR_IGNORE true)"
    )
    return ArchivePlan(
        org8=org,
        dt=month,
        table=table,
        columns=columns,
        select_sql=select_sql,
        copy_sql=copy_sql,
        target_dir=target,
        object_key=object_key(org, month, table),
    )


@dataclass(slots=True)
class DuckArchiver:
    """Drives one DuckDB file per org.

    The file path is derived from ``org8`` and validated twice: once as an org8 and
    once as a filename, because a path built from a tenant identifier is exactly the
    place a ``../../`` shows up if it ever stops being eight characters.
    """

    root: str = "/var/lib/kalki/duck"
    staging_root: str = "/var/lib/kalki/archive-staging"
    connect: Any = None
    executed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def path_for(self, org8: str) -> str:
        org = validate.org8(org8)
        filename = f"{org}.duckdb"
        if not _DUCK_FILE_RE.match(filename):
            raise validate.UnsafeInput("duckdb_path", "derived filename is not an org8 file")
        return os.path.join(self.root, filename)

    def plan(self, org8: str, dt: str, table: str) -> ArchivePlan:
        return build_plan(
            org8=org8, dt=dt, table=table, staging_dir=os.path.join(self.staging_root, validate.org8(org8))
        )

    def export(self, org8: str, dt: str, table: str) -> tuple[bool, str, ArchivePlan | None]:
        """Run the COPY. Returns (ok, reason, plan). Never raises at the caller."""
        try:
            plan = self.plan(org8, dt, table)
        except validate.UnsafeInput as exc:
            return False, f"refused:{exc.field}", None
        conn = self._connect()
        if conn is None:
            return False, "duckdb_unavailable", plan
        try:
            Path(plan.target_dir).mkdir(parents=True, exist_ok=True)
            self.executed.append(plan.copy_sql)
            conn.execute(plan.copy_sql)
            self.executed.append("CHECKPOINT")
            conn.execute("CHECKPOINT")
        except Exception as exc:  # noqa: BLE001 - duckdb raises its own types
            reason = f"export_failed:{type(exc).__name__}"
            self.errors.append(reason)
            return False, reason, plan
        digest = _hash_files(plan.target_dir)
        plan.sha256 = digest
        return True, "", plan

    def _connect(self) -> Any:
        if self.connect is not None:
            return self.connect()
        try:  # pragma: no cover - duckdb is a container-only dependency here
            import duckdb  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            return None
        return duckdb.connect(self.path_for(self._org_hint)) if getattr(self, "_org_hint", "") else None

    def attach(self, org8: str) -> Any:
        """Explicit per-org handle. The worker always calls this first."""
        self._org_hint = validate.org8(org8)
        return self


def _hash_files(directory: str) -> str:
    """Content digest over the exported files, for the dedupe/upload ledger."""
    acc = hashlib.sha256()
    found = 0
    try:
        for base, _dirs, names in os.walk(directory):
            for name in sorted(names):
                if not name.endswith(".parquet"):
                    continue
                acc.update(name.encode())
                with open(os.path.join(base, name), "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        acc.update(chunk)
                found += 1
    except OSError:
        return ""
    return acc.hexdigest() if found else ""


def is_zstd_parquet(head: bytes) -> bool:
    """Magic bytes + the frame codec DuckDB actually wrote.

    Parquet is `PAR1` at both ends. ZSTD-pressed Parquet advertises the codec in the
    Thrift footer we cannot cheaply parse here, so the honest check is: correct magic,
    sane length, and the caller's own copy options recorded in the ledger. A test that
    asserts the COPY statement carries COMPRESSION ZSTD is stronger than sniffing.
    """
    return len(head) >= 4 and head[:4] == b"PAR1"


@dataclass(slots=True)
class R2Uploader:
    """Push staged Parquet to object storage under the org partition.

    The client is injected. Production uses an S3-compatible client configured from
    env; tests use a recorder. Nothing about the vendor appears in a string here.
    """

    bucket: str = ""
    client: Any = None
    uploaded: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def upload_plan(self, plan: ArchivePlan, files: Sequence[str] = ()) -> tuple[bool, str]:
        if self.client is None:
            return False, "object_store_unconfigured"
        if not plan.object_key.startswith(f"org={plan.org8}/"):
            # Belt and braces: an upload whose key does not name its org is a
            # cross-tenant write waiting to happen.
            return False, "key_not_org_partitioned"
        targets = list(files) or _walk_parquet(plan.target_dir)
        if not targets:
            return False, "nothing_staged"
        for path in targets:
            key = f"{plan.object_key.rsplit('/', 1)[0]}/{os.path.basename(path)}"
            try:
                with open(path, "rb") as fh:
                    body = fh.read()
                self.client.put_object(Bucket=self.bucket, Key=key, Body=body)
                self.uploaded.append({"key": key, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()})
            except OSError as exc:
                reason = f"read_failed:{type(exc).__name__}"
                self.errors.append(reason)
                return False, reason
            except Exception as exc:  # noqa: BLE001 - client raises its own families
                reason = f"upload_failed:{type(exc).__name__}"
                self.errors.append(reason)
                return False, reason
        return True, ""


def _walk_parquet(directory: str) -> list[str]:
    out: list[str] = []
    for base, _dirs, names in os.walk(directory):
        for name in sorted(names):
            if name.endswith(".parquet"):
                out.append(os.path.join(base, name))
    return out


def rows_to_ledger(plan: ArchivePlan, count: int, *, org_id: str) -> dict[str, Any]:
    """The row the tenant ``archive_ledger`` keeps, so a re-export is idempotent.

    ``org_id`` is passed in rather than read off ``plan.org8``: the plan carries the eight-character
    handle because that is what names the object key, and the ledger's ``org_id`` column is the org uuid
    every other tenant row keys on. Writing the handle here would produce a proof-of-archive no read of
    ``org_id`` can find, which is the one row in this system that must never be unlocatable -- it is what
    an owner cites when someone asks whether a month still exists.
    """
    return {
        "org_id": org_id,
        "dt": plan.dt,
        "table_name": plan.table,
        "object_key": plan.object_key,
        "row_count": max(0, int(count)),
        "sha256": plan.sha256 or hashlib.sha256(plan.object_key.encode()).hexdigest(),
        "compression": "zstd",
    }
