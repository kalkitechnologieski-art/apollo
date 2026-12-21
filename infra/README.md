# infra — one-time host preparation (KALKI OS)

Manual, human-reviewed host prep for the 6 GB / 2-core production VPS. Every `.sh` here: **host-only, refuses to run without `--confirm`, prints its full diff before changing anything, idempotent, never reboots, and never touches the `lead-engine` / `astradesk` containers** (those two belong to the live business; no automation in this repo stops, restarts, re-properties, or recreates them — the scripts only *print* owner-action commands for them).

> Line endings: these `.sh` files must be LF. If you edit on Windows, keep `core.autocrlf=input` or add a `*.sh text eol=lf` gitattributes entry before running anything here.

## The floor rule (CONTRACT §7 — restated because every step leans on it)

**No new service is added unless ≥ 1,100 MB is measured free after it, or the owner explicitly commands otherwise.** "Free" means `free -m` → *available*, measured on the host, after the change settles ~5 minutes. zram, oomd, sysctl and the firewall are pre-conditioning for the KALKI stack; none of them is itself a "service" that excuses skipping the measurement.

## Run order

Numbered files are the contract's layout order; **execution order is deliberately `01 → 03 → 02 → 05`**, because:

- 03's `vm.swappiness=120` only makes sense once zram exists (03 refuses without it),
- 02's `SwapUsedLimit=95%` is sized against the swap total *after* 01, and arming oomd before watermarks are sane invites false triggers,
- 05 goes last so the 120 s guard window never overlaps another experiment.

`04` (MariaDB FTS) runs when the db container first exists; `06` (canary) starts after the first staging tenant exists.

## Baseline capture — do this BEFORE step 1 and again after every step

```bash
free -m
docker stats --no-stream
df -h
cat /proc/pressure/cpu            # record 'some avg10' — this is the box's vital sign
swapon --show
systemctl is-active earlyoom      # and: stat -fc %T /sys/fs/cgroup  (v1 or v2!)
vmstat 1 5
```
Keep the outputs in `/root/kalki-baseline-<date>/`. Every stop condition below is phrased as a delta against this capture.

## Per-step contract

| Step | What it does | Measure before → after | **Stop condition (one each)** |
|---|---|---|---|
| **01 zram** | zram-generator, zstd, ~2 GB device capped at 768 MB pool | `free -m`, `zramctl`, `swapon --show`, `df -h` (shouldn't move) | available **< 1,100 MB** after 5 min → exact revert in `01-zram.md` |
| **03 sysctl** | one managed file, 8 tunables with printed arithmetic | `cat /proc/pressure/cpu`, `netstat -s \| grep -i overflow`, `free -m` | PSI `some avg10` **> baseline + 10 pts** after 30 min → remove file, restore per-key defaults (`03-sysctl.md`) |
| **02 oomd** | earlyoom out, systemd-oomd in, sshd/docker unit drops | `systemctl is-active systemd-oomd`, `oomctl`, `journalctl -u systemd-oomd`, `dmesg -T \| grep -i kill` | **any** oomd kill in 24 h that wasn't a staged test → revert to earlyoom (`02-oomd.md`). *Also gated:* on cgroup v1 the script exits 3 — **owner decision** (keep earlyoom vs v2 switch + reboot) |
| **05 firewall** | deny-in default; `limit 22`, `allow 443`; nothing else; 120 s auto-revert guard | `ufw status numbered`, `ss -tlnp`, then external `nc -vz` sweep on 80/8080/3306/6379 | second-session ssh fails → let the guard fire (that's the designed recovery, not a failure) |
| **04 mariadb FTS** | doc only: `innodb_ft_min_token_size=2` + index rebuilds | `df -h` during rebuild, `MATCH 'JK'` probe, `INNODB_FT_INDEX_TABLE` census | free disk **< 6 GB** mid-rebuild or run > 15 min → kill the `ALTER` (statement-atomic, safe) |
| **06 canary** | doc only: weekly staging-tracer assertions A1–A6 | `systemctl list-timers kalki-canary.timer`, audit rows, `/var/log/kalki/canary-*.json` | any RED (or A6 self-test not firing) → **freeze new-stack rollout** until root-caused |

## Things this directory will not do, ever

- No reboots (needed only for cgroup v2 / grub — explicitly the owner's move).
- No `docker restart`/`stop`/`set-property` against lead-engine/astradesk.
- No opening service ports "for now" — the stack binds loopback; Caddy :443 is the single public listener.
- No silent pruning of pre-existing firewall rules; strays abort the run for a human pass.

## Open calls parked for the owner (see each .md)

1. **cgroup v2 switch** — until then step 02 cannot run and earlyoom stays (with the zram + sysctl steps still worth doing).
2. **lead-engine compose protection** (`oom_score_adj`, slice, `cgroup_parent`) — needs a container recreate.
3. **Whether legacy inbound (e.g. the old edge on 80/8080) survives the firewall step** — via `--allow-extra` or an intentional cut-over.
4. zram pool cap (768 MB) vs ratio reality — revisit after one week of `zramctl` data.
