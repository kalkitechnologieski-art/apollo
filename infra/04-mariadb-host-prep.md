# 04 — MariaDB host prep: InnoDB FULLTEXT minimum token size

**Doc only — no script.** The config lives in the tenant/compose layer (`db/` and `compose/` own my.cnf and DDL); this page exists because the *host operator* has to schedule the restart, the index rebuilds, and the disk headroom around them.

## The setting and why 2

```ini
innodb_ft_min_token_size = 2     # read-only variable — defaults to 3
```

InnoDB FULLTEXT silently drops every token shorter than this at **index time** and silently ignores shorter terms at **query time**. On Indian entity data, 3 is wrong:

- Two-letter initials/abbrevs inside business names are the *brand*, not filler: `JK Cement`, `SB Finance`, `PK Traders`, `GP Enterprises`, state codes `MH`, `GJ`, `UP`. A search for the handle word (`JK`, `MH`) returns **zero rows** — the token was never indexed — and the operator concludes "no leads match" when the leads exist and are simply invisible to `MATCH ... AGAINST`.
- Phone-like and mixed handles fragment on punctuation into short pieces: `+91 98765 43210` → `91` + the digit runs; `1800-20-xyz` → `20`; Instagram/WhatsApp handles (`@jk.traders`) tokenise into `jk`, `traders`. With min 3 the country-code and initials fragments vanish, so dedup lookups against `osint_identifiers.id_value` that fall back to FULLTEXT silently miss.
- Why not 1: every middle initial (`R Sharma`), stray digit, and single-character separator inside scraped notes becomes an indexed token — index bloat on a 260 MB-capped buffer pool and relevance swamped by noise. `2` is the floor where the real brand tokens live and the noise does not.

## Ordering — three steps, all mandatory, and the trap in the middle

1. **Set the variable + restart.** `innodb_ft_min_token_size` is read-only at runtime; a `SET GLOBAL` either fails or is ignored depending on client — put it in the compose-owned config (e.g. the db service command/`my.cnf` mount) and restart **the db container** (that is the db/compose agent's move, not this script's; coordinate the restart window like any container change — this box's revenue engine must not be collateral).
2. **Rebuild every existing FULLTEXT index.** ⚠ The trap: changing the variable and restarting **does not re-tokenize existing indexes**. Rows indexed while min was 3 stay missing their 2-char words forever; the operator tests a search, gets nothing, and blames the new setting. Rebuild explicitly, per tenant schema, per FULLTEXT index.
3. **Prove it** (next section) before touching the next tenant.

Find the actual index names first (the `db/` agent names them; the canonical one is on `osint_entities(name, notes)`):

```sql
SHOW INDEX FROM kalki_t_<org8>.osint_entities WHERE Index_type = 'FULLTEXT';
```

Exact rebuild shape — drop + add **in one statement** so the index name and definition can't drift apart mid-window:

```sql
ALTER TABLE kalki_t_<org8>.osint_entities
    DROP INDEX ft_name_notes,
    ADD FULLTEXT INDEX ft_name_notes (name, notes),
    ALGORITHM=INPLACE, LOCK=NONE;   -- concurrent DML allowed; split into two
                                    -- statements only if the server refuses
                                    -- INPLACE for the combined form
```

Per tenant schema, repeat for every FULLTEXT index. Do the **staging tenant first** (CONTRACT §8.6: no synthetic data in production schemas — the canary tenant `kalki_t_canary01` from `06-canary.md` is the rehearsal ground), then production tenants in a low-traffic window, one schema per pass so a failure is contained.

## Proving the rebuild worked

Direct probe (the query parser also applies the new min size, so a hit can only come from real index content):

```sql
-- staging, after seeding a fixture row named 'ZZ TEST JK & Co Traders':
SELECT id, name
FROM kalki_t_canary01.osint_entities
WHERE MATCH(name, notes) AGAINST('JK' IN BOOLEAN MODE)
LIMIT 5;                              -- MUST return the fixture row

-- production, against a known-existing two-letter token:
SELECT COUNT(*) FROM kalki_t_<org8>.osint_entities
WHERE name LIKE '%JK %'
  AND NOT MATCH(name, notes) AGAINST('JK' IN BOOLEAN MODE);
-- expect 0 rows that LIKE sees but MATCH misses; any survivors are un-rebuilt
```

Belt-and-braces, look inside the inverted index itself:

```sql
SET GLOBAL innodb_ft_aux_table = 'kalki_t_<org8>/osint_entities';
SELECT COUNT(*) FROM INFORMATION_SCHEMA.INNODB_FT_INDEX_TABLE WHERE WORD = 'jk';
-- >0 after rebuild, was 0 by construction with min=3
SET GLOBAL innodb_ft_aux_table = '';
```

Also check the stopword table didn't eat a token you care about:

```sql
SELECT * FROM INFORMATION_SCHEMA.INNODB_FT_DEFAULT_STOPWORD;  -- e.g. 'na'/'in' can bite
```

## Host-side constraints on this box (the "host prep" part)

- **Disk:** 59 GB at 83% (~10 GB free). FTS rebuild writes fresh index files under the container's datadir and needs headroom roughly proportional to the text volume (~small here: names/notes columns, thousands-to-tens-of-thousands of rows per tenant — but measure: `SHOW TABLE STATUS` before, `df -h` during). If free drops under **6 GB**, stop: the rebuild is per-statement atomic, so letting a statement fail/kill it leaves the old index state intact.
- **I/O + CPU:** the rebuild is a sequential-scan + tokenize + merge — exactly the workload the provider volume is worst at. Run during the quietest window, outside the 03:00 backup, with `cat /proc/pressure/cpu` visible; abort if avg10 climbs past ~60%.
- **Memory:** the db container is capped at 260 MB (CONTRACT §7); FTS rebuild is I/O- not RAM-bound, but keep `docker stats --no-stream` watched once — a breach means the compose agent sized something wrong, not this step.
- **Rollback of the variable itself** is config-edit + restart; there is no rollback of *indexed content* except rebuild-again-with-3. Once min=2 indexes exist, queries behave identically for ≥3-char words, so forward is always the safe direction.

## Verification summary for the operator log

1. `SELECT @@innodb_ft_min_token_size;` → `2` (all tenants' connections).
2. staging `MATCH('JK')` probe returns the fixture.
3. production `LIKE`-vs-`MATCH` differential returns 0 per tenant.
4. `INNODB_FT_INDEX_TABLE` word census shows 2-char words present.
