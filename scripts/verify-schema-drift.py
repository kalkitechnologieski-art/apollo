#!/usr/bin/env python3
"""KALKI OS · scripts/verify-schema-drift.py

Static gate: every table and column named in application SQL must exist in the DDL.

Two builders wrote this tree against the same CONTRACT.md and reached different schemas --
control_store.py says users.password_envelope, the DDL says users.pw_envelope. Neither a green
`docker compose build` nor a passing import catches that; the first sign-in does, in production,
with a 500. This file is the check that should have existed before the tree got this big.

Scope, and what it deliberately does NOT claim:
  * it parses CREATE TABLE bodies from db/control/*.sql and db/tenant/*.sql (tenant DDL is
    schema-qualified as `{{SCHEMA}}`.`table`, so the qualifier is stripped),
  * it reads SQL from python string constants in api/, worker/, collectors/ -- statements split
    across adjacent literals are joined first, because most of them are written that way,
  * it reports unknown tables, unknown columns in INSERT/REPLACE column-lists, unknown SET targets,
    and bare identifiers in a single-table SELECT list that match no column of that table.
  * it does NOT prove a query is correct -- a column that exists but carries the wrong meaning,
    a WHERE without org_id, a DATETIME fed an epoch integer, all pass. The org_id predicate rule is
    scripts/verify-tenant.mjs and the runtime proofs; this is the cheap half that runs in seconds.

Exit 0 = no drift. Non-zero = findings, one per line, as  file:TABLE  detail.
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# DDL keywords that appear in the position a column name would but are never columns. Kept small on
# purpose: `action`, `status`, `key`-adjacent words are real column names in this schema
# (audit_log.action, taps.status), and a blocklist that drops them makes the gate quietly blind.
NON_COLUMNS = {
    "primary", "unique", "key", "foreign", "constraint", "index", "fulltext", "spatial",
    "partition", "with", "engine", "auto_increment", "default",
}
# A line is a column definition only if the word after the name is a type. This is what tells
# `action VARCHAR(64)` from `ON DELETE NO ACTION` and from `REFERENCES foo (bar)`.
SQL_TYPES = {
    "tinyint", "smallint", "mediumint", "int", "integer", "bigint", "decimal", "numeric", "float",
    "double", "real", "bit", "bool", "boolean", "serial", "date", "time", "datetime", "timestamp",
    "year", "char", "varchar", "binary", "varbinary", "tinyblob", "blob", "mediumblob", "longblob",
    "tinytext", "text", "mediumtext", "longtext", "json", "enum", "set", "geometry", "point",
    "uuid", "long",
}

CREATE_TABLE = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:(?:`?\{\{SCHEMA\}\}`?|`?[A-Za-z0-9_]+`?)\s*\.\s*)?`?([A-Za-z0-9_]+)`?\s*\(",
    re.IGNORECASE,
)
ALTER_TABLE = re.compile(
    r"ALTER\s+TABLE\s+(?:(?:`?\{\{SCHEMA\}\}`?|`?[A-Za-z0-9_]+`?)\s*\.\s*)?`?([A-Za-z0-9_]+)`?"
    r"\s*(?!;)",
    re.IGNORECASE,
)


def _clause_end(text: str, start: int) -> int:
    """Index of the statement-terminating ``;`` after ``start``, ignoring quoted ones.

    Not ``[^;]*``: 004's column comments are prose and several of them contain a semicolon
    (``COMMENT 'the five-hop ladder; 1 when queued'``), which cut the clause span short and made the
    gate report live columns as absent. A gate that invents findings is worse than one that misses them,
    because the fix for an invented one is a rename that breaks a working query.
    """
    i, quote = start, ""
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in ("'", '"', "`"):
            quote = ch
        elif text.startswith("--", i) or text.startswith("#", i):
            nl = text.find("\n", i)
            if nl < 0:
                return len(text)
            i = nl
            continue
        elif ch == ";":
            return i
        i += 1
    return len(text)


# Clauses are read out of the whole statement rather than matched straight after `ALTER TABLE x`,
# because a multi-column ALTER separates them with commas: `ADD COLUMN tier ..., ADD COLUMN hop ...`
# would otherwise register one column per statement and hide the rest. The type guard is the same one
# the CREATE body uses, and it is what keeps `ADD UNIQUE KEY`, `ADD CONSTRAINT chk_x CHECK` and
# `ADD KEY idx (a, b)` from being read as columns named UNIQUE, chk_x or idx.
ALTER_CLAUSE = re.compile(
    r"\bADD\s+(?:COLUMN\s+|INDEX\s+|KEY\s+)?`?([A-Za-z_][A-Za-z0-9_]*)`?\s+([A-Za-z]+)",
    re.IGNORECASE,
)


def _alter_columns(table: str, body: str, tables: dict[str, list[str]]) -> None:
    cols = tables.setdefault(table, [])
    for cm in ALTER_CLAUSE.finditer(body):
        col, head = cm.group(1).lower(), cm.group(2).lower()
        if col in NON_COLUMNS or head not in SQL_TYPES:
            continue
        if col not in cols:
            cols.append(col)


def _match_body(text: str, open_at: int) -> int:
    """Index just past the ')' that closes the paren opened at open_at-1."""
    depth, i = 1, open_at
    in_str: str | None = None
    while i < len(text):
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == in_str:
                in_str = None
        elif ch in ("'", '"', "`"):
            in_str = ch
        elif text.startswith("--", i) or text.startswith("#", i):
            i = text.find("\n", i)
            if i < 0:
                return len(text)
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return len(text)


def parse_ddl(paths) -> dict[str, list[str]]:
    tables: dict[str, list[str]] = {}
    for path in paths:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        for m in CREATE_TABLE.finditer(text):
            name = m.group(1).lower()
            end = _match_body(text, m.end())
            body = text[m.end():end]
            cols = tables.setdefault(name, [])
            for raw in body.split("\n"):
                line = raw.strip()
                if not line or line.startswith(("--", "/*", "*")):
                    continue
                cm = re.match(r"`?([A-Za-z_][A-Za-z0-9_]*)`?\s+([A-Za-z]+)", line)
                if not cm:
                    continue
                col, head = cm.group(1).lower(), cm.group(2).lower()
                if col in NON_COLUMNS or head not in SQL_TYPES:
                    continue
                if col not in cols:
                    cols.append(col)  # generated columns are readable, not writable; that is a runtime concern
        for m in ALTER_TABLE.finditer(text):
            _alter_columns(m.group(1).lower(), text[m.end():_clause_end(text, m.end())], tables)
    return tables


def statements(py: Path) -> list[tuple[int, str]]:
    """Yield (line_number, sql) for every string constant that looks like SQL.

    ast is used rather than a regex scan because the stores build most constants by implicit
    concatenation across lines -- `"SELECT ... " "FROM users " "WHERE id = %s"` -- and the parser has
    already folded those adjacent literals into one node. A regex over the raw text sees the first
    fragment and misses every column after the join.
    """
    src = py.read_text(encoding="utf-8", errors="replace")
    out: list[tuple[int, str]] = []
    try:
        tree = ast.parse(src)
    except SyntaxError as exc:
        print(f"  {py.relative_to(ROOT).as_posix()}: unparseable python ({exc.msg}) -- scanned by text only")
        for m in re.finditer(r'"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\'', src):
            lit = m.group(1) or m.group(2) or ""
            out.append((src[:m.start()].count("\n") + 1, lit))
        return [(ln, s) for ln, s in out if _is_sql(s)]
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _is_sql(node.value):
            out.append((getattr(node, "lineno", 1), re.sub(r"\s+", " ", node.value).strip()))
        elif isinstance(node, ast.JoinedStr):
            sql = _join_fstring(node)
            if _is_sql(sql):
                out.append((getattr(node, "lineno", 1), re.sub(r"\s+", " ", sql).strip()))
    return out


def _join_fstring(node: ast.JoinedStr) -> str:
    """One SQL text from an f-string, each interpolation rendered as ``{NAME}``.

    This is the actual reason the gate was blind, rather than a refinement: under ``ast.walk``
    an f-string arrives as separate Constant fragments, so
    `f"SELECT settings_json FROM {CONTROL_SCHEMA}.organization_settings ..."` gave the parser a
    first fragment ending mid-sentence with no table in it, and a lone ".organization_settings
    WHERE ..." fragment with no SELECT. Neither matched, and the finding it should have raised
    -- a column that no DDL defines -- is the exact defect class this file exists to catch.
    The placeholder keeps the qualification visible without guessing what the name expands to:
    the schema is an identifier, and this gate reconciles identifiers against DDL, never values.
    """
    parts: list[str] = []
    for value in node.values:
        if isinstance(value, ast.Constant):
            parts.append(str(value.value))
        elif isinstance(value, ast.FormattedValue):
            parts.append("{" + _expr_name(value.value) + "}")
    return "".join(parts)


def _expr_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _expr_name(node.value)
    return "expr"


def _is_sql(text: str) -> bool:
    return bool(re.match(r"\s*(?:SELECT|INSERT|REPLACE|UPDATE|DELETE|WITH|CREATE|ALTER|DROP|GRANT|REVOKE|SHOW|SET)\b", text, re.I))


QUALIFIED_FROM = (
    # `{{SCHEMA}}` is the provisioner template, `{CONTROL_SCHEMA}` is an f-string in
    # worker/db.py. Both were invisible to the original pattern, which is how
    # `SELECT settings_json FROM {CONTROL_SCHEMA}.organization_settings` sailed past a gate
    # whose entire job is to notice that no such column exists: the regex failed to find the
    # table, so it reported nothing rather than reporting the one thing worth reporting.
    r"(?:(?:`?\{\{SCHEMA\}\}`?|\{[A-Za-z_][A-Za-z0-9_]*\}|`?[A-Za-z0-9_]+`?)\s*\.\s*)?"
    r"`?([A-Za-z_][A-Za-z0-9_]*)`?"
)
RE_TABLES = {
    # `IGNORE` sits *before* `INTO`, so it cannot live inside the same alternation as `INTO`:
    # with `INSERT IGNORE INTO t (...)`, matching IGNORE first leaves `INTO` in the table slot,
    # and matching nothing leaves `IGNORE` there. Either way the statement does not match, and
    # every INSERT IGNORE in the tree -- which is the dedupe write, osint_signals -- was invisible.
    "insert": re.compile(
        r"INSERT\s+(?:IGNORE\s+)?(?:INTO\s+|DELAYED\s+)?" + QUALIFIED_FROM + r"\s*\(([^)]*)\)", re.I),
    "replace": re.compile(r"REPLACE\s+INTO\s+" + QUALIFIED_FROM + r"\s*\(([^)]*)\)", re.I),
    "update": re.compile(r"UPDATE\s+" + QUALIFIED_FROM + r"\s+SET\s+(.*?)(?:\s+WHERE|\s+ORDER|\s+LIMIT|$)", re.I | re.S),
    "select": re.compile(r"SELECT\s+(.*?)\s+FROM\s+" + QUALIFIED_FROM + r"(?:\s+(?:AS\s+)?([A-Za-z0-9_]+))?\b", re.I | re.S),
}
FUNC_CALL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\s*\(")
WORD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# `{INVITE_COLUMNS}` is a control_store constant holding a column list, not a column. The braces
# must survive in the *table* position (that is how `{CONTROL_SCHEMA}.organization_settings` got
# seen at all) but must not be read as an identifier in a column position, or the gate reports
# `plans.plans_columns` -- a name that exists nowhere -- and teaches a reader to distrust it.
PLACEHOLDER = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")
# `SELECT id AS uuid, org8 AS slug FROM orgs` renames on the way OUT. The alias is a wire key, not a
# column, and reading it as one produces findings for `orgs.slug` and `orgs.uuid` -- names that exist
# nowhere -- on the exact queries that were written to be correct. Stripping `AS <name>` also disposes
# of `CAST(x AS CHAR)`, where the leftover token `CHAR` would otherwise look like a column of the table.
ALIASED = re.compile(r"\s+AS\s+`?[A-Za-z_][A-Za-z0-9_]*`?", re.IGNORECASE)

RESIDUE = re.compile(
    r"\b(?:FROM|WHERE|JOIN|ON|AS|AND|OR|NOT|IN|IS|NULL|SET|VALUES|INTO|SELECT|DISTINCT|COUNT|SUM|"
    r"MAX|MIN|AVG|COALESCE|IFNULL|CASE|WHEN|THEN|ELSE|END|ORDER|GROUP|BY|LIMIT|OFFSET|FOR|UPDATE|"
    r"LOCK|SHARE|MODE|INNER|LEFT|RIGHT|OUTER|USING|LIKE|BETWEEN|EXISTS|HAVING|UNION|ALL|IGNORE|"
    r"DELAYED|REPLACE|DESC|ASC|NOW|UTC_TIMESTAMP|CURRENT_TIMESTAMP|DATE_ADD|DATE_SUB|INTERVAL|"
    r"DAY|HOUR|MINUTE|SECOND|TIMESTAMP|IF|SHA2|CONCAT|LOWER|UPPER|TRIM|JSON_EXTRACT|JSON_VALID)\b",
    re.I,
)


#: Vendored and generated trees are not our SQL surface. Absent this, `api/.venv` alone contributed
#: four findings on 20 Dec 2026 by reading prose inside `packaging/pylock.py` as a SELECT -- and a gate
#: whose noise is attributable to nobody gets `--exclude`d wholesale, which is how it stops being a
#: gate. Excluded by construction, not by a flag a tired operator drops.
NEVER_SCAN: tuple[str, ...] = (
    ".venv/", "venv/", "site-packages/", "node_modules/", "__pycache__/",
    ".pytest_cache/", "build/", "dist/", ".next/",
)


def _local_created_tables(stmts) -> dict[str, list[str]]:
    """Tables the tree creates for itself (local SQLite stores, e.g. ai_funnel's
    rate-limit `usage`/`cache` and `judge_log`): their CREATE lives in the
    scanned python tree, so refs reconcile against those CREATEs, not the
    MariaDB DDL set. Cross-file on purpose: tests legitimately read tables
    only the producing module creates."""
    local: dict[str, list[str]] = {}
    for _ln, sql in stmts:
        for m in CREATE_TABLE.finditer(sql):
            cols = local.setdefault(m.group(1).lower(), [])
            body = sql[m.end():_match_body(sql, m.end())]
            for cm in re.finditer(r"`?([A-Za-z_][A-Za-z0-9_]*)`?\s+([A-Za-z]+)", body):
                col, head = cm.group(1).lower(), cm.group(2).lower()
                if col in NON_COLUMNS or head not in SQL_TYPES:
                    continue
                if col not in cols:
                    cols.append(col)
    return local


def check(tables: dict[str, list[str]], roots, only, exclude) -> list[str]:
    findings: list[str] = []
    seen: set[str] = set()

    def report(where: str, detail: str) -> None:
        key = f"{where}|{detail}"
        if key not in seen:
            seen.add(key)
            findings.append(f"{where}: {detail}")

    global_local: dict[str, list[str]] = {}
    for _root in roots:
        if not _root.is_dir():
            continue
        for _py in sorted(_root.rglob("*.py")):
            if any(x in _py.relative_to(ROOT).as_posix() for x in NEVER_SCAN):
                continue
            for _t, _cols in _local_created_tables(statements(_py)).items():
                _slot = global_local.setdefault(_t, [])
                for _c in _cols:
                    if _c not in _slot:
                        _slot.append(_c)

    for root in roots:
        if not root.is_dir():
            continue
        for py in sorted(root.rglob("*.py")):
            rel = py.relative_to(ROOT).as_posix()
            if only and not any(o in rel for o in only):
                continue
            if any(x in rel for x in NEVER_SCAN):
                continue
            if exclude and any(x in rel for x in exclude):
                continue
            stmts = statements(py)
            local_tables = {**global_local, **_local_created_tables(stmts)}
            for lineno, sql in stmts:
                at = f"{rel}:{lineno}"
                for kind in ("insert", "replace"):
                    for m in RE_TABLES[kind].finditer(sql):
                        t = m.group(1).lower()
                        cols = tables.get(t) or local_tables.get(t)
                        if cols is None:
                            report(at, f"{kind} into table absent from DDL: {t}")
                            continue
                        for c in (x.strip().strip('`').lower() for x in
                                 PLACEHOLDER.sub(" ", m.group(2)).split(",")):
                            if c and WORD.match(c) and c not in cols:
                                report(at, f"{t}.{c} not in DDL ({kind.upper()})")
                for m in RE_TABLES["update"].finditer(sql):
                    t = m.group(1).lower()
                    cols = tables.get(t) or local_tables.get(t)
                    if cols is None:
                        report(at, f"update of table absent from DDL: {t}")
                        continue
                    for assign in PLACEHOLDER.sub(" ", m.group(2)).split(","):
                        am = re.match(r"\s*`?([A-Za-z_][A-Za-z0-9_]*)`?\s*=", assign)
                        if am and am.group(1).lower() not in cols:
                            report(at, f"{t}.{am.group(1).lower()} not in DDL (SET)")
                for m in RE_TABLES["select"].finditer(sql):
                    # the select pattern captures the column list first (it sits before FROM), so the
                    # group order differs from insert/update -- do not "harmonise" these three lines
                    collist, t, alias = m.group(1), m.group(2).lower(), m.group(3)
                    # drop interpolated column lists first: what remains are the columns the source
                    # names literally, which are still worth reconciling (`{INVITE_COLUMNS},
                    # token_hash` proves token_hash exists without pretending to know the rest).
                    # Aliases are stripped with them: `SELECT id AS uuid` names one real column and one
                    # output key, and the output key is not a column of anything.
                    collist = re.sub(r"\s+", " ", ALIASED.sub(" ", PLACEHOLDER.sub(" ", collist))).strip()
                    collist = collist.replace("%s", " ")  # DBAPI param placeholders are not columns
                    if not collist:
                        continue
                    cols = tables.get(t) or local_tables.get(t)
                    if cols is None:
                        report(at, f"select from table absent from DDL: {t}")
                        continue
                    if "," not in collist:
                        # One expression before FROM is `SELECT 1`, `SELECT COUNT(*)`, a liveness
                        # probe -- nothing to reconcile. A bare identifier is not that: it is a
                        # column name, and `SELECT settings_json FROM {CONTROL_SCHEMA}.organization
                        # _settings` is precisely the single-column read that names a column nobody
                        # ever created. The old blanket skip made every one-column read invisible.
                        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", collist.strip()):
                            continue
                    # A qualified select list (`SELECT e.id, m.espo_lead_id FROM osint_entities e
                    # LEFT JOIN crm_mirror m`) spans relations whose aliases this parser does not
                    # bind. Attributing each token to the first table produced `osint_entities.m`,
                    # which is not a column of anything and reads as a broken gate. Skipping an
                    # aliased query costs coverage; guessing costs the gate its authority, so the
                    # coverage is what goes -- which is why the worker's SELECT lists still have to
                    # be run against a real schema before anything here is called proven.
                    if re.search(r"[A-Za-z_][A-Za-z0-9_]*\s*\.\s*[A-Za-z_*]", collist):
                        continue
                    for part in collist.split(","):
                        expr = RESIDUE.sub(" ", part)
                        expr = FUNC_CALL.sub(" ", expr)
                        expr = re.sub(r"'[^']*'", " ", expr)
                        expr = expr.split(".")[0] if "." in expr and not expr.strip().endswith("*") else expr
                        for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", expr):
                            low = tok.lower()
                            if low in NON_COLUMNS or low == (alias or "").lower():
                                continue
                            if low not in cols and WORD.match(tok):
                                report(at, f"{t}.{low} selected but not in DDL")
    return findings


def main() -> int:
    ap = argparse.ArgumentParser(description="application SQL vs DDL column gate")
    ap.add_argument("--root", default=str(ROOT), help="kalki-os checkout root")
    ap.add_argument("--only", default="", help="comma-separated path fragments to restrict the scan")
    ap.add_argument("--exclude", default="", help="comma-separated path fragments to skip")
    args = ap.parse_args()

    root = Path(args.root).resolve()
    ddl_dirs = [root / "db" / "control", root / "db" / "tenant"]
    paths = sorted(p for d in ddl_dirs for p in d.glob("*.sql"))
    # The geodata sidecar is a real schema with real columns, and its DDL lives in the loader
    # because the sqlite file is *built* rather than migrated. This loader's SELECTs and
    # api/app/services/geocoder.py's both name
    # `pins` and `district_centroids`, so a gate that only reads db/**/*.sql reports two live
    # tables as absent. Suppressing them by name would hide exactly the case this gate exists
    # for: a column renamed in the loader and not in the reader. So the loader is parsed as a
    # DDL source, and a dropped column becomes a finding again.
    sidecar = [root / "collectors" / "geocode.py"]
    paths += [p for p in sidecar if p.is_file()]
    if not paths:
        print(f"no DDL found under {ddl_dirs}", file=sys.stderr)
        return 2
    tables = parse_ddl(paths)
    print(f"DDL: {len(tables)} tables from {len(paths)} files")

    roots = [root / "api", root / "worker", root / "collectors"]
    only = [x for x in args.only.split(",") if x]
    exclude = [x for x in args.exclude.split(",") if x]
    findings = check(tables, roots, only, exclude)
    for f in sorted(findings):
        print(f"  {f}")
    print(f"{'OK' if not findings else 'DRIFT'}: {len(findings)} finding(s)")
    return 0 if not findings else 1


if __name__ == "__main__":
    raise SystemExit(main())
