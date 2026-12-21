# 05 — firewall: default-deny inbound, 22 + 443 only

Script: `05-firewall.sh` · host-only · root · `--confirm` required · `--dry-run` first, always. Idempotent: re-runs diff against `ufw status numbered` and skip rules that already exist; the loopback precheck and the conflict check keep a drifted box from being silently re-shaped.

## Why `ufw` and not raw `nft`

Chosen deliberately, stated once: this is a **remote, single-owner, 2-core box where lockout is the only unforgivable error**. ufw gives (a) a human-readable `status numbered` audit, (b) a one-word `limit` for the ssh rate-limit, (c) `disable` as a whole-state escape hatch, and (d) a managed file layout (`/etc/ufw/*.rules`, `user.rules`) that a tired human can restore from the snapshot. A hand-written nftables ruleset is strictly more powerful and we need none of that power here: no NAT surgery (docker owns its chains and will fight any hand-rolled `prerouting`), no L7 filtering, no sets. On a box like this, raw nft only increases the distance between "typo" and "reinstall via provider console". ufw's own backend (iptables vs nft) is its business, not ours — the script never edits the backend directly, and the snapshot captures **both** (`iptables-save`, `ip6tables-save`, `nft list ruleset`) so the revert works whichever backend is active.

## What it changes

1. **Snapshot first** (mandatory, written before any mutation): `/root/kalki-fw-snap-<ts>/` gets `ufw status verbose|numbered`, `ufw show added`, `iptables-save`, `ip6tables-save`, `nft list ruleset`, `ss -tulpn`, `docker ps` port table, and an executable `revert.sh` that restores exactly that state (or `ufw --force disable` if ufw was previously inactive).
2. **120-second auto-revert guard**: `setsid nohup sleep 120 && $SNAP/revert.sh`, pid in `/run/kalki-fw-guard.pid`. This construct exists for **one reason**: the owner is not physically at the box. If ssh doesn't verifiably still work within 120 s, the machine puts itself back on its own. Once a second session proves login works, the guard is cancelled: `sudo kill $(cat /run/kalki-fw-guard.pid) && sudo rm -f /run/kalki-fw-guard.pid`. Do nothing → automatic revert. (The script refuses to run while a previous guard is still counting down — no stacked guards.)
3. **Rules**: `default deny incoming`, `default allow outgoing`, `limit 22/tcp`, `allow 443/tcp`, plus only the ports explicitly passed via `--allow-extra=`. Then `ufw --force enable` if it was inactive.
4. Loopback is **not** given an explicit allow rule: Ubuntu's stock `/etc/ufw/before.rules` already accepts `lo`, and the script **hard-aborts if that line is missing** — otherwise default-deny would sever every container→`127.0.0.1:db` hop while all containers still report "healthy".

## What is deliberately NOT opened

The new stack's service ports get **no rules at all** — per CONTRACT §7 they bind `127.0.0.1` and Caddy `:443` is the only public listener. Explicitly: no MariaDB 3306, no Redis 6379, no uvicorn/api 8000(-ish), no EspoCRM 80-internal, no Sablier/noVNC/freeLLMAPI/SearXNG ports, no metrics endpoints. If an integration later needs one, that is a new owner decision — not a TODO in this script.

## The docker caveat (why a firewall here is half the story)

Docker installs its own `FORWARD`/nat chains **before** ufw's user chains. Consequences, both directions:

- A container's **published** port (`-p 0.0.0.0:8080->...`) is reachable from outside **even with ufw default-deny** — DNAT+FORWARD bypasses ufw's input rules. ufw is not a fence for published ports; the only real fix is "don't publish them" (bind `127.0.0.1:` prefixes in compose — that's the compose agent's job).
- With docker's default userland proxy, some published-port traffic lands on a **host listener** (`docker-proxy`) and IS then subject to default-deny INPUT. So enabling this firewall can change the reachability of *existing* containers' published ports in a way the census output will show.

That is why the script prints the `ss -tlnp` + `docker ps` census and refuses to silently delete stray `ALLOW IN` rules — and why **closing the old siddhi edge's inbound (80/8080/443-era) ports while lead-engine is still revenue-critical is an owner call**, made via `--allow-extra=...` or a scheduled coexistence change. The script defaults to *not* deciding for you.

## Verify

```bash
ufw status verbose            # Default: deny (incoming), allow (outgoing), deny (routed)
ufw status numbered           # exactly: limit 22/tcp, allow 443/tcp (+ declared extras)
ss -tlnp                      # 22 and 443 listening locally; unchanged by ufw
# from ANOTHER machine:
nc -vz <host> 22              # open
nc -vz <host> 443             # open once Caddy is up (before that: closed is fine)
nc -vz <host> 8080; 3306; 6379  # must NOT connect
iptables -S DOCKER 2>/dev/null  # reminder of what bypasses ufw (see caveat)
logger -t check "guard cancelled" # after you killed it
```

## Undo

- **Within 120 s of applying:** do nothing — the guard reverts everything (this is the designed path after a lockout).
- **After keeping:** manual = `sudo ufw --force disable` (returns to pre-script *inactive* state if that was the prior state), or replay the snapshot exactly:
  ```bash
  sudo /root/kalki-fw-snap-<ts>/revert.sh
  ```
- Re-running the script never duplicates rules; it greps `ufw status numbered` for `LIMIT IN 22/tcp` / `ALLOW IN 443/tcp` and skips what exists.

## Stop condition

The **second-session ssh fails** after apply → hands off the keyboard, let the guard fire, and read `/var/log/kalki-fw-guard.log`. (If the guard was killed by mistake before verification: provider console → run `revert.sh` there.)
