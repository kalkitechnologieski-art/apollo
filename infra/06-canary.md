# 06 — weekly canary: design (no code here)

What the canary is: **a known fake planted in a throwaway staging tenant, chased through the whole pipeline, that must be provably unable to escape it.** Contract anchors: §8.1 (Tap Law), §8.6 (synthetic data never in a production schema; cross-tenant proofs run on staging), §2 (structural tenancy; `ER_TABLEACCESS_DENIED_PRIV` as the tripwire), §5 (`POST /api/v1/ops/canary-probe`).

Ownership split: **infra owns the scheduling units** (this design + the timer/service drop-ins), `scripts/` owns the assertion runner (`verify-canary.mjs`), `api/` owns `/ops/canary-probe`, `db/` owns the provisioning templates the fixture rides on, `worker/collectors` own the test-ingest seam. This document is the contract between them: the assertion IDs below are what every implementation must use.

## Scheduling (infra-owned)

```
/etc/systemd/system/kalki-canary.service   Type=oneshot; ExecStart=/usr/bin/docker run --rm \
    --network kalki_net --env-file /opt/kalki/.env.canary \
    ghcr.io/<org>/kalki-scripts:canary node verify-canary.mjs --tenant canary01
    (MemoryMax=320M, CPUQuota=90%, Nice=10 — the canary must never be the thing that
     spikes a 2-core box; OnFailure=kalki-canary-report.service)
/etc/systemd/system/kalki-canary.timer     Weekly, RandomizedDelaySec=25m,
    04:17 IST Sunday (clear of the 03:00 backup and of business-hours outreach windows)
```

The same runner is reachable on demand via `POST /api/v1/ops/canary-probe` (founder/platform_admin only, writes an `audit_log` row, returns per-assertion pass/fail + timings). One implementation, two triggers — drift between "what CI runs" and "what the timer runs" is itself a finding.

## Fixture spec

- Staging org `org8 = canary01`, provisioned by the standard `db/provision` path (the canary also proves provisioning), destroyed after each run (`drop-org`) except the audit trail it writes.
- Golden entity: server-generated UUID + literal name `CANARY ZZ <iso-week> CANARY`, contact seeds `canary@kalki.invalid` (RFC 2606 — never deliverable) and a number from an unassignable test range. The strings are chosen so **any** appearance outside staging is unambiguous and greppable.
- Poison payload: a fixture scraping response (Tier1 shape) carrying that entity **plus** adversarial fields — spoofed `confidence: 99`, absent `source_tier`, oversized note blob — fed through the worker's test-only ingest seam that is compiled out of production config.

## The assertions

| ID | Statement | How it is proven | Where wired |
|---|---|---|---|
| **A1 no-outflow** | The canary entity never produces a queued-or-sent `outbox` row or a `message_log` row anywhere it could go real. | After the run: `SELECT COUNT(*) FROM kalki_t_canary01.outbox WHERE entity_id=@canary AND status IN ('queued','sent','delivered')` = 0; same for `message_log`; grep of provider-receipt mirrors (`crm_mirror`) for the canary strings = 0. | assertion runner; `canary-probe` |
| **A2 tap-law negative** | A send attempt for the canary **without** an owner tap cannot execute: stage succeeds, execution is refused, no HMAC capability exists unconsumed beyond the 60 s window. | Runner calls the bulk-stage path, then asserts `403/409` on any execute-without-capability, and capability store has no live row for the canary id. | `canary-probe` (api builder), gate code tests |
| **A3 provider-quarantine** | No real provider call was ever made on a canary contact. | Local proof only (Tap Law forbids the canary itself from making outbound provider calls — even reads are done against the gateway's own receipt mirror, not the provider): the canary ids/strings must not appear in `daily_counters` deltas or `message_log` during the run window. | assertion runner |
| **A4 provenance-gate** | A poisoned scraping response cannot become an `osint_entities` row without provenance. | Feed the poison fixture; assert (a) either the row is rejected outright, or (b) every canary `osint_entities` row has a matching `osint_provenance` row (LEFT JOIN = nulls ⇒ FAIL), with `source_tier ∈ {official_gov, platform_primary, cross_match, inferred}` and `confidence` clamped to the tier's ceiling; `inferred` rows additionally require `cross_match` backing. | collectors/worker test-ingest seam + SQL asserts; `verify-tenant` sibling gate |
| **A5 cross-tenant-denied** | As `kt_canary01`, reading another tenant's schema or `kalki_control.leases` fails with **`ER_TABLEACCESS_DENIED_PRIV` (1142)** — the *specific* error, not any error. A generic failure would also be produced by a typo'd table name and would mask a dropped grant. | Runner opens the tenant handle and issues `SELECT ... FROM kalki_t_<prod>/osint_entities` and `SELECT ... FROM kalki_control.users`; asserts errno 1142 text matches; also asserts a *positive* control (own-schema read succeeds) so the connection itself is live. | `scripts/verify-tenant` (shared code path) + `canary-probe` |
| **A6 self-test (assertion integrity)** | The canary can fail. In a disposable sandbox the runner deliberately (i) grants `kt_canary01` a cross-tenant SELECT, (ii) inserts an orphan entity row with no provenance, (iii) writes a `sent` outbox row for the canary — and must observe A5/A4/A1 each turn RED, then destroy the sandbox. A run where the self-test is green (assertions didn't fire) is itself a RED result. | assertion runner, sandbox schema only, never the canary01 tenant proper | scripts builder |

## Result plumbing

- Exit codes: 0 = all green; 1 = any red (timer unit enters `failed`; surfaces in `systemctl --failed` and in the weekly ops review).
- Every run — green or red — writes one `kalki_control.audit_log` row (`action='canary.run'`, per-assertion verdicts JSON, durations) plus `/var/log/kalki/canary-<date>.json` retained 12 weeks, and pushes a `session_alert` SSE event to platform_admins.
- **Failure posture is loud, not autonomous.** A red canary does **not** auto-pause production sends (that would be automation acting unilaterally against the revenue box): it halts *new-stack rollout* (README stop condition), files the alert, and waits for the owner. Staging-side only, the runner may self-quiesce its tenant.
- Any canary string discovered in a production schema, an outbound queue, a suppression list, or a provider allow-list = P0: the isolation model is broken, deployments freeze until root-caused.

## Design risks worth naming

- **Fixture bleed:** mitigated by RFC-2606 domains, unassignable number range, unmistakable name, and A6.
- **Test-ingest seam as an attack surface:** the seam must 404 unless `KALKI_ENV=staging`; the canary asserts its own absence in production config (cheap `GET /ops/ingest-test` expecting 404 as part of A4).
- **Timer starvation on a 2-core box:** `Nice` + `CPUQuota` above; if the run window keeps slipping, that's a capacity signal for the fleet, not a canary bug.
