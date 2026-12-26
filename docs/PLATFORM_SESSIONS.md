# Platform sessions (Tier2 handover)

> **Read this before handing over an account.** Every consumer platform's terms
> prohibit automated access outside its official API, and a logged-in burst is by
> construction a breach of those terms. The account belongs to a client org: a ban
> takes away their ability to answer their own customers. Sessions are used
> read-only, one burst at a time, from one IP, under conservative caps - and the
> owner can turn the whole thing off at any time.

This document is for the owner. The code is `collectors/sessions.py` (policy), the
optional hook in `collectors/tier2.py`, and `collectors/tests/test_sessions.py`.

## 1. Handing over a session

Log in **once**, by hand, on the VPS:

1. Open the Steel browser UI at `http://127.0.0.1:3000/ui` **through an SSH tunnel**
   (`ssh -L 3000:127.0.0.1:3000 ...`). The UI listens on loopback only; never expose
   port 3000 publicly - it is a live browser with your client's cookies in it.
2. Create a session/profile for the platform, navigate to the site and log in
   yourself, including 2FA. Do not automate the login.
3. Export the browser state as **storageState JSON** (preferred) or **cookie JSON**
   from the same profile.
4. Submit it **once** through the credential form/API for that org, with
   `kind = "platform_session"` and
   `label = <platform>` for the first/default account or
   `label = <platform>:<account-label>` for every additional login (for example
   `instagram` and `instagram:ig-b`; see below). The API seals it with
   `CredentialVault.seal_credential` (AES-256-GCM, AAD
   `org8|kind|credential_id|label|version`) before any row is written.
5. Close the browser session. The cookie is now a sealed envelope, not a file.

### Multiple accounts on one platform

An org may hand over several logins of the same platform (two Instagram
accounts, a personal and a business LinkedIn, ...). Each is a separate handover,
a separate credential row and a separate `PlatformSession`, identified by a
short **account label**:

- `ig-a`, `ig-b`, `client-main` - lowercase, `[a-z0-9_-]`, at most 24 chars.
  Labels are normalised (`IG A` -> `ig-a`), so use one canonical form per login.
- Omitted or `default` is the legacy account. Its state keeps the pre-label key
  (`org8:platform`), so an existing handover keeps its budget, proxy binding,
  lock and pause after the upgrade.
- Every non-default label gets its own key: `org8:platform:label`.

The label is part of the vault AAD (through the credential `label`), so a sealed
envelope for `instagram:ig-a` cannot be opened as `instagram:ig-b` even with a
copy-pasted row. **Never reuse a label for a different login**: the label *is*
the account identity for proxy binding, budgets and pauses. Retire an account by
pausing it, and hand the replacement in under a new label.

### Accepted shape

`normalize_handover()` accepts a storageState object, a `{"cookies": [...]}` object,
or a bare cookie list. It keeps only browser fields - `name`, `value`, `domain`,
`path`, `expires`, `httpOnly`, `secure`, `sameSite` - plus optional
`origins[].localStorage`, and re-serialises compactly. Everything else is dropped.

```json
{"cookies": [{"name": "...", "value": "...", "domain": ".example.com",
              "path": "/", "expires": 0, "httpOnly": true, "secure": true,
              "sameSite": "Lax"}],
 "origins": [{"origin": "https://www.example.com",
              "localStorage": [{"name": "...", "value": "..."}]}]}
```

### Size limit

`CredentialVault` refuses a secret longer than **4096 characters**. A full
storageState often does not fit; `normalize_handover()` refuses with
`refused handover: over the 4096-char vault limit; export cookies only`. If the
platform genuinely needs localStorage, the vault limit must be raised deliberately
- not by truncating a cookie.

### What is never stored or shown

- Only the sealed envelope is stored. No plaintext cookie in the database, Redis,
  logs or job rows.
- The UI preview is at most two characters plus a mask (`CredentialVault.preview`).
- Refusals name a **field and a rule**, never a value (`HandoverRejected`).
- Challenge reasons are fixed marker names (`status:429`, `marker:captcha`,
  `login_redirect`) - never page text, never a cookie.
- Do not paste session JSON into chat, tickets, or commits. If you already did,
  treat the session as burned, log in again and hand over the new one.

## 2. How the session is used

The worker registers one `PlatformSession` per `(org8, platform, label)` in a
`PlatformSessions` registry and drops it into `ctx.state["platform_sessions"]`.
Tier2 only runs the preflight when that key exists - an org without a handover
keeps the old behaviour, no extra request.

Two labeled logins share the platform's *policy* and nothing else: each has its
own proxy binding, sliding-window budget, warm-up counter, single-flight lock
and pause state. One account being challenged or capped never stops the other.
A request for a label that is not registered is refused (`no_session`) rather
than silently falling back to the default account; the unlabeled legacy lookup
still runs unguarded, as before.

`PlatformSession.preflight()` checks, in order:

1. **Pause** - a challenged session stays paused; nothing probes it.
2. **Single flight** - one burst per account at a time, ever (refused, not queued).
3. **Egress** - the account's first proxy binding is permanent; a second
   resolver answer is ignored, and an observed mismatch is a refusal.
4. **Budget** - sliding hour/day windows, minimum gap, warm-up ramp.
5. **Canary** - one cheap public GET must succeed and not look like a login wall,
   checkpoint, captcha, `auth_wall`, 429 or 999.

On a challenge the session is paused and the backoff doubles from the platform's
cooldown up to six hours. A clean canary resets the streak. A throttled burst
(429/401/403) notes a challenge on the lease and releases it immediately.

## 3. Per-platform policy

Caps count **runs** (one canary + one burst), not pages. Warm-up applies to the
first 3 runs of a fresh session: a fraction of the steady caps and a one-page
burst.

| platform | runs/hour | runs/day | min gap | jitter | max burst | cooldown after challenge |
|---|---|---|---|---|---|---|
| instagram | 30 | 180 | 90 s | 60 s | 6 | 60 min |
| linkedin | 20 | 120 | 120 s | 90 s | 4 | 60 min |
| x | 40 | 240 | 60 s | 45 s | 8 | 30 min |
| reddit | 60 | 300 | 45 s | 30 s | 10 | 30 min |
| telegram | 60 | 300 | 30 s | 20 s | 12 | 15 min |
| youtube | 20 | 100 | 120 s | 60 s | 3 | 60 min |
| facebook | 25 | 150 | 90 s | 60 s | 5 | 60 min |
| github | 30 | 150 | 60 s | 30 s | 5 | 30 min |
| discord | 30 | 150 | 60 s | 30 s | 5 | 30 min |
| anything else | 12 | 60 | 180 s | 120 s | 2 | 120 min |

These are ceilings, not targets. A healthy burst is far below them.

## 4. Anti-ban rules

1. **One account = one session = one egress.** Never run the same account from two
   IPs, two machines or two browser profiles. The first proxy binding is permanent.
2. **One label = one login, forever.** Two logins of one platform get two labels
   and two proxies; never reuse a label after a re-login or for a second person.
3. **Never two bursts at once.** The second is refused, not queued.
4. **Warm up.** A fresh session gets a fraction of the cap and one page per burst.
5. **Obey the canary.** A challenge means stop. Never retry through a captcha or
   checkpoint, and never solve one automatically.
6. **Read-only.** The burst may fetch and read a page. It may not post, like,
   follow, comment, DM or join.
7. **Human hours.** Run in the account owner's daytime, on weekdays, with gaps.
8. **No proxy rotation.** Sticky per account, always. No VPN toggling.
9. **No parallel accounts** in one browser profile, and no sharing one session
   between orgs.
10. **If challenged:** stop for the day. Ask the owner to log in again through the
    UI and hand over a fresh session. A repeated challenge is a locked account, not
    a retry problem.

## 5. Ops reference

- Vault: `kind = "platform_session"`, `label = <platform>` (default account) or
  `<platform>:<account-label>` (additional logins, e.g. `instagram:ig-b`); sealed
  by `CredentialVault` with the row identity in the AAD.
- Store keys, with `account = <org8>:<platform>[:<label>]` (normalised to
  `[A-Za-z0-9_.@-]`, so an instagram account reads
  `sess:aa11bb22_instagram:req` and its second login
  `sess:aa11bb22_instagram_ig-b:req`):
  `sess:<account>:req` (run timestamps), `:runs`, `:pause`, `:pause_reason`,
  `:challenge` (streak), `:flight` (single-flight lock, TTL 300 s). Unlabeled and
  `default` sessions use the legacy two-part key.
- Registry lookups: `PlatformSessions.get(org8, platform)` is the default
  account; `get(org8, platform, "ig-b")` is the labeled one; `labels(...)` lists
  them. An unregistered *named* label is refused with `no_session`.
- Preflight reasons (machine tokens in job rows): `single_flight`, `min_gap`,
  `hour_cap`, `day_cap`, `paused:<reason>`, `status:429`, `marker:captcha`,
  `login_redirect`, `canary_unreachable:<Type>`, `canary_unwired`,
  `canary_url_unset`, `proxy_unavailable`, `proxy_egress_changed`.
- Tier2 reports a refused preflight as `DENIED` with reason
  `session_<token>` and degrades to Tier1.
- Tests, no network: `cd /opt/kalki && python3 -m pytest collectors/tests/test_sessions.py -q`
