# Backend & OSINT Engineering Rules (`api/`, `collectors/`, `worker/`, `db/`)

Apply these rules to all backend, collector, worker, and schema changes.

---

## 1. Adaptive Hybrid Scraper Stack

Replace fragile DOM-scraping loops and noisy HTTP-200 username checkers with protocol-first, adaptive fetchers:

1. **HTTP / TLS / HTTP3 Adaptive Tier (`TIER0`–`TIER1`)**:
   - Use **`Scrapling`** (`FetcherSession` for lightweight TLS/HTTP3 protocol requests; `StealthySession` when adaptive anti-bot stealth is required).
   - Keep `curl_cffi`, `trafilatura`, `httpx`, `Telethon` (MTProto), and `yt-dlp` for structured/protocol extraction before spawning any browser.
2. **Zero-WebDriver CDP & Stealth Browser Tier (`TIER2`)**:
   - Prefer zero-WebDriver CDP drivers: **`pydoll` / `Zendriver`**.
   - Stealth browser fallbacks: **`Camoucat`** (Dec 2026 successor to `Camoufox`) and **`Patchright`**.
   - Abort heavy media/font routes on read-only scrapes to conserve bandwidth and RAM.

---

## 2. Go/Rust Single-Binary Sweepers

When broad handle/username sweeping is needed under tight RAM ceilings, use memory-safe compiled single-binary sweepers instead of heavy Python thread pools:

- **`Enola`** (Go single binary)
- **`vesper`** (Rust single binary)

Run strictly via `collectors/memory.py` argv tuples against `TOOL_ALLOWLIST` with zero shell invocation.

---

## 3. Evidence-First OSINT Tool Registry (Keep vs Drop)

Every candidate identifier must be verified against **live page content, profile metadata, or avatar/image evidence** before writing a CRM record — never trust bare HTTP 200 status codes.

### Approved Evidence-First Tools (Keep)
- `Ominis-OSINT`
- `Naminter`
- `Socialscan`
- `Maigret` (`--self-check`)
- `Holehe`
- `Toutatis`
- `Zehef`
- `ProtonScope`
- `theHarvester`
- `osint-agent-skills`
- `SpiderFoot`
- `Clearfront`
- `AfterShip/email-verifier` (syntax, MX, disposable, role, SMTP with Port 25 fallback)

### Explicitly Dropped Tools (NEVER Install, Allowlist, or Invoke)
These tools are abandoned, noisy, or produce excessive HTTP-200 false positives:

- **`nexfil`**
- **`DetectDee`**
- **`GhostTrack`**
- **`Userrecon`**
- **`SocialPath`**
- **`thorndyke`**
- **`tookie-osint`**

Any test or registry check asserting tool hygiene must fail if any of these 7 names appears in an active allowlist or runner.

---

## 4. Smart Identity Confidence Formula

Enforce evidence-gated identity resolution before merging identifiers into an existing `osint_entities` row:

- **`score >= 75`**: **MERGE** — attach identifier/provenance to the canonical entity.
- **`0 <= score < 75`**: **HOLD / UNRESOLVED** — keep separate or queue for further verification; do not auto-merge.
- **`score == -100`** (hard contradiction, e.g. conflicting verified identity, rival/bot signature, suppressed record): **HARD REJECT** — never merge and do not promote to CRM.

Always record `source_tool`, `source_tier`, `confidence`, and `evidence_url` in provenance.

---

## 5. Email & 3-Tier Zero-Ban WhatsApp Verification Ladder

### Email Verification (`AfterShip/email-verifier` Pattern)
1. Syntax & domain normalization.
2. Disposable & role-account checks.
3. DNS MX lookup.
4. Optional SMTP RCPT probe with **graceful Port 25 fallback** (if outbound Port 25 is blocked/filtered or times out, fall back to MX + disposable/role status rather than marking valid emails dead or hanging the worker).

### 3-Tier Zero-Ban WhatsApp Verification Ladder
1. **Tier 1 — E.164 Carrier/Format Check**: Validate Indian mobile format `+91[6-9]\d{9}` (or strict E.164 for non-IN numbers). Reject landlines/invalid prefixes immediately.
2. **Tier 2 — Native `wa.me` Signal Check**: Zero-ban reachability check using native `wa.me` handling without automating unofficial WhatsApp Web sessions.
3. **Tier 3 — Delivery / Webhook Feedback Loop**: Promote or demote `wa_ready` based on authoritative Zernio WhatsApp webhook outcomes (`delivered`, `read`, `replied`, or permanent non-WhatsApp rejection / opt-out).

---

## 6. Contactable-Only Map Gate

Implement and enforce through `api/app/services/contactable_map_gate.py`, `api/app/services/tenant_store.py` (`MAP_SIGNALS`), `api/app/routers/map.py`, and `api/app/routers/stream.py`:

- **`DUAL_GOLD`**: verified email **AND** WhatsApp-ready phone (`contact_badge = "[DUAL GOLD]"`).
- **`SINGLE_READY`**: verified email **OR** WhatsApp-ready phone (`contact_badge = "[WA OK]"` or `"[EMAIL OK]"`).
- **`HANDLE_ONLY`**: neither (`contact_badge = None`) — **never returned** by map snapshot or `/api/v1/stream/map`.
- **`strict_both: bool = False`**:
  - `True`: emit **only** `DUAL_GOLD`.
  - `False`: emit `DUAL_GOLD` and `SINGLE_READY` (never `HANDLE_ONLY`).
- Apply the **SQL guard** in `MAP_SIGNALS` as well as in-memory gating on live SSE frames so uncontactable rows cannot leak via either path.

---

## 7. Reliability Controls: Circuit Breaker, DLQ & `MemoryMax=1100M`

- **Per-Account Circuit Breaker**: Track consecutive failures/rate limits/checkpoints per scraper account or session (`CLOSED -> OPEN -> HALF_OPEN`). Open circuit pauses the account immediately to prevent bans and cascade retries.
- **Dead-Letter Retry Queue (DLQ)**: Failed enrichment jobs after bounded exponential backoff route to a structured DLQ with reason code, attempt count, and payload snapshot (never silently dropped, never infinite-looped).
- **Cgroup Isolation (`collectors/memory.py`)**:
  - `systemd-run --scope -p MemoryMax=1100M` for Tier2 bursts (`SCOPE_CPU_QUOTA = "100%"`, `TIER2_MEM_FLOOR_MB = 1100`).
  - `kalki-worker` stays capped at `mem_limit: 260m`.
  - Redis mutex `kalki:lock:browser_slot` (`EX 260`) enforces `concurrency=1`.
  - Fail closed when `systemd-run` is missing; handle OOM exit codes (`137`, `-9`) via `sniped_oom` demotion.
- **3-Tier Competitor Priority Scheduler**: Prioritize `hyper_hot`, `warm`, and `cold` targets using Redis Streams / PubSub and staggered IST windows (`07:30–23:30`).
- **Database Conventions**: MariaDB 11 `InnoDB ROW_FORMAT=COMPRESSED KEY_BLOCK_SIZE=8`, naive UTC `DATETIME(3)` binds in `aiomysql`, tenant-scoped queries only.
