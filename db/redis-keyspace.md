# KALKI OS · Redis keyspace (`db/redis-keyspace.md`)

Binding for both `api/` and `worker/`. These are two separately-built
services sharing one 96 MB box, so a key is an interface, not an
implementation detail — change a shape here and open a PR there.

## The rule

**Redis is cache and lock only. Anything a client is owed durably lives in
MariaDB.** A `FLUSHALL` on `kalki-redis` costs throughput and never data:

- Recoverable: cap counters recompute from `daily_counters`, dedupe falls
  back to the tenant table's `uq platform+entity+source_url`, an SSE
  reconnect replays from `outbox`, an orphaned slot lock expires on its
  own.
- Not data, and not recoverable: an unread pubsub fire. That is why the
  SSE stream resumes by `Last-Event-ID` from `outbox` and never by
  replaying a channel buffer — pubsub here carries "wake up", the rows
  carry the truth.
- Fails safe: a lost tap capability means the send is refused and staged
  again. It must never mean "assume approved".

Nothing here is a source of record. If a value would be bad to lose, it
does not belong in this keyspace.

## Naming

Every key is `k:<org8>:<...>` — `<org8>` is `orgs.org8`, the 8-char slug
in `kalki_control`. Two deliberate exceptions, both marked below:
`k:ip:*` and `k:acct:*` (a login attempt has no resolved org yet) and the
`k:live:*` channels (a subscriber has not necessarily picked an org).

A key with no `org8` and no `k:` prefix is a defect: it is either unowned
or shared across tenants, and both are the same bug wearing different
clothes. `KEYS k:*` must be able to enumerate everything an org's owner
could ever be shown, because that is how it gets audited.

Redis is single-threaded and capped at 96m: **no `KEYS`, no `SCAN` on the
request path, no unbounded list.** `maxmemory-policy allkeys-lru` —
legitimate here only because of the rule above.

---

## 1. Browser slot lock — `k:<org8>:slot:<session_id>`

| | |
|---|---|
| Shape | `k:<org8>:slot:<browser_session_uuid>` |
| Type | String |
| TTL | `EX 260` |
| Value | `<worker_id>\|<lease_issued_at_unix_ms>` |
| Writes | worker (acquire/renew), api (release on `POST /sessions/{id}/pause`) |
| Reads | worker (before attaching a browser), api (state for `/sessions/verify`) |
| Lost means | nothing durable — the next poll takes the slot; at worst two tabs drive one session for ≤260 s and one of their writes is discarded |

Acquire is `SET key val NX EX 260`; release is a Lua compare-and-delete,
never a bare `DEL` (deleting a lease you no longer hold hands someone
else's browser to your worker). 260 s, not 300: the renew heartbeat is
every 60 s and a dead worker's slot should free itself before a human
notices the session look stuck, while a live worker renews four times
before the window closes. Tier2 browser scopes are the reason this exists
— one `MemoryMax=1100M` scope cannot serve two drivers.

## 2. Per-platform daily cap — `k:<org8>:cap:<channel>:<yyyymmdd>_ist`

| | |
|---|---|
| Shape | `k:<org8>:cap:whatsapp:<yyyy-mm-dd>` / `...:cap:email:<yyyy-mm-dd>` |
| Type | String counter |
| TTL | `EX 90000` (25 h) |
| Value | integer, incremented by `INCR` |
| Writes | worker, immediately before a send is committed |
| Reads | api (gate on `POST /taps`, badge on the composer), worker (belt-and-braces re-check at dispatch) |
| Lost means | cap re-read from `kalki_t_<org8>.daily_counters` on the next `GET`; between the flush and the re-read a few sends can slip — which is why the durable row is the one the audit cites |

25 h, not 24: the bucket is keyed by **IST** date (org timezone, default
`Asia/Kolkata`) and the extra hour is what stops a key from vanishing at
23:59 and refilling the counter for the last minute of the day. Do not key
this by UTC date — the owner's cap is "10 per day" in their day, and a
UTC bucket hands them sends at 22:00–23:59 IST that they will read as a
violation. `INCR` then compare; a key that doesn't exist yet is 0, and 0
is under every cap.

## 3. Signal dedupe — `k:<org8>:sig:<sha256>`

| | |
|---|---|
| Shape | `k:<org8>:sig:<sha256(lower(platform)\|entity_key\|source_url)>` |
| Type | String |
| TTL | `EX 604800` (7 d) |
| Value | `<osint_entities.id>` of the consumer that already carries it |
| Writes | worker collectors, `SET ... NX` — a failed `SETNX` *is* the "already seen" answer |
| Reads | worker (skip), api (mark a poll result `duplicate` instead of `new`) |
| Lost means | a burst of duplicate signal rows; `osint_signals` `uq platform+entity+source_url` rejects them on insert, so the visible damage is a pile of `ER_DUP_ENTRY` handled as `duplicate`, and a slower poll |

The hash is normalised before sha256 (lowercase platform, trimmed URL, no
tracking params) or the same post seen through two links becomes two
signals and the org's feed fills with noise. 7 d because a collector that
restarts daily should not re-ingest the last week; longer and a genuinely
re-posted signal never returns.

## 4. Enrich throttle / backoff — `k:<org8>:enrich:{throttle,backoff}`

| | |
|---|---|
| Shapes | `k:<org8>:enrich:throttle:<provider>` (String, TTL `EX 3600`) · `k:<org8>:enrich:backoff:<entity_id>` (String, TTL = backoff) |
| Values | throttle: hits in the current hour · backoff: `attempts_until:<unix_ts>\|next_try:<unix_ts>` |
| Writes | worker's enrich lane (both), on every upstream call and every 429/timeout |
| Reads | worker (`ARQ` job defers itself if `next_try > NOW()`), api (`/enrich/{id}` refuses with `retry_after` rather than queueing into a wall) |
| Lost means | the throttle resets and the first minute is loud — upstream answers 429, backoff keys rebuild within one cycle. No data loss; that is what the `enrichment_jobs` row is for |

Backoff is exponential 60 s → 900 s capped, and it is keyed by entity, not
by job, so a re-queued `POST /enrich/bulk` cannot re-aim at a provider
that is still refusing it. This is also the keyspace's only place where a
TTL is a *policy* rather than a cleanup: deleting the backoff key manually
is telling the system to hammer that provider again.

## 5. SSE resume position — `k:<org8>:sse:<client_id>`

| | |
|---|---|
| Shape | `k:<org8>:sse:<stream_client_id>` |
| Type | String |
| TTL | `EX 3600`, refreshed on each event |
| Value | last delivered `outbox.id` |
| Writes | api, per flushed event |
| Reads | api, on reconnect, to answer `Last-Event-ID` (and to fall back to the row's value when the client lies) |
| Lost means | one reconnect replays from `outbox` instead of resuming exactly — duplicates the client de-dupes by event id. Never a missed event, because `outbox` is the record |

Only the position is cached; the events themselves are rows in
`kalki_t_<org8>.outbox`. The `Retry: 3000` and 15 s heartbeat comment in
`GET /api/v1/stream` mean a client can be silently gone for minutes and
come back to a correct stream.

## 6. Live pubsub channels — `k:live:<org8>:<event>`

| | |
|---|---|
| Channels | `k:live:<org8>:new_consumer` · `k:live:<org8>:job_update` · `k:live:<org8>:session_alert` · `k:live:<org8>:tap_request` |
| Durability | none — pubsub fire-and-forget, no retention, no TTL |
| Publishes | worker (all four) |
| Subscribes | api's SSE hub, one subscriber per connected console, fan-out by org |
| Lost means | an open tab does not see the row appear until its next poll or reconnect resume. Nothing is owed to a client that wasn't listening |

Payload is `{ "org8", "kind", "ref_id", "outbox_id" }` — ids, never the
record. `tap_request` is the one worth being boring about: it wakes the
owner's tab to a pending tap, and if it is lost the tap is still sitting
in `taps` waiting, visible on `/taps`, and expiring on its own. A
notification that cannot be missed would also be a notification that
presses a button for you.

## 7. Two supporting keys the api and worker will both touch

- **`k:ip:<ip>` / `k:acct:<user_id>` (String counter, `EX 60`/`EX 900`)** —
  L1 overlay for the §3 auth limits. Deliberately outside the `org8`
  namespace: an attacker trying to sign in has no resolved org. Durable
  truth is `kalki_control.auth_rate_limits`; losing these unlocks every
  progressive lockout, which is why the row is authoritative and this
  counter only makes it cheap.
- **`k:<org8>:tap:<sha256(capability)>` (String, `EX 60`)** — the staged
  Tap-Law capability. Value is the binding string
  `id|method|path|action|sha256(body)`. Consumed by `GETDEL` — the only
  atomic single-use read in Redis, and the reason this one key has no
  MariaDB copy: its whole life is 60 seconds. Loss = the owner taps again.
  Reuse must be impossible, so no other code path may read this namespace.

---

## Keys the api and the worker must agree on

Two separately-built services, one namespace. Any divergence here is a
silent correctness bug, not an integration failure — nothing will error.

| Key / channel | Shape owned by | Written by | Read by | TTL | Breaks if shapes diverge |
|---|---|---|---|---|---|
| Slot lock | this file | worker (acquire/renew), api (release) | worker, api | `EX 260` | Two drivers in one browser session |
| Daily cap | this file | worker | api (gate), worker (dispatch) | `EX 90000` | Cap counted per-UTC-day, or double-counted per service |
| Signal dedupe | this file | worker | worker, api | `EX 604800` | Duplicate flood, or a real signal swallowed |
| Enrich throttle/backoff | this file | worker | worker, api | `EX 3600` / dynamic | api queues into a provider that is refusing |
| SSE position | this file | api | api | `EX 3600` | Reconnect replays, or skips |
| Live channels | this file | worker | api | none | Console goes quiet with no error anywhere |
| Auth overlay | this file | api | api | `EX 60` / `EX 900` | Lockout resets on a counter the row already overrides |
| Tap capability | this file | api (stage) | api (tap route, `GETDEL`) | `EX 60` | A send that fires twice, or never |
