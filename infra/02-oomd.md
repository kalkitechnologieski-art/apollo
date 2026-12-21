# 02 — OOM guard: remove earlyoom, arm systemd-oomd

Script: `02-oomd.sh` · host-only · root · `--confirm` required · idempotent · never reboots · **refuses everything on cgroup v1**.

## The cgroup v1 gate — read this first

`systemd-oomd` needs the unified hierarchy (cgroup v2) to read per-unit memory/swap/PSI. **Ubuntu 22.04 defaults to cgroup v1**, so on the stock box oomd runs but sees nothing. If the script exits 3 with the v1 message, the choices are:

1. **Keep earlyoom, skip step 02** (safe default today), or
2. **Owner call:** add `systemd.unified_cgroup_hierarchy=1` to `GRUB_CMDLINE_LINUX`, `update-grub`, **reboot** (owner performs — these scripts never reboot), restart the docker daemon, then re-run 02.

Purging earlyoom while oomd is inert = the box loses its only working OOM guard. That is why the gate exists.

## What it changes

| Path / unit | Change |
|---|---|
| apt | purges `earlyoom` (config snapshot to `/etc/default/earlyoom.kalki-bak.*` first) |
| `/etc/systemd/system.conf` | appended managed block: `SwapAccounting=yes` + `systemctl daemon-reexec` (PID1 reload; no unit restarts) |
| `/etc/systemd/oomd.conf` | managed rewrite (original → `oomd.conf.kalki-orig`); drop-ins under `oomd.conf.d/` are **ignored by systemd 249**, hence main-file edit |
| `systemd-oomd.service` | unmasked, enabled, started |
| `ssh.service` / `sshd.service` (+ `ssh.socket`) drop-in `10-kalki-oom.conf` | `ManagedOOMPreference=avoid`, `OOMScoreAdjust=-900`; effective for new sshd procs at next sshd restart — script never restarts sshd (lockout risk) |
| `docker.service` drop-in `20-kalki-oomd.conf` | `ManagedOOMSwap=kill`, `ManagedOOMPressure=kill` → oomd watches the container tree |
| containers | **none.** lead-engine/astradesk are only *read* (`docker ps`, `systemctl show`); the script prints owner commands, runs none |

## Why these numbers

- **Running both earlyoom and oomd is worse than either alone**: two daemons consume the same PSI/swap signals and race to `kill()` the same victim; which daemon wins (and which process dies) is unpredictable, and the kill log is split across two journald units. Remove earlyoom, keep one brain.
- **`SwapUsedLimit=95%`** — this is the global precondition for acting on swap. The box keeps its 256 MB disk swap at ~100% *all the time*: with the stock 90% default and pre-zram swap totals, oomd would be permanently armed and would kill on mild pressure. Run 01 first: `SwapTotal ≈ 256 + 2048 = 2304 MB`; 95% ≈ 2189 MB means "zram capped and disk swap full too" — i.e. genuinely nowhere left. A lower number here turns a pressure blip into a murder.
- **`DefaultGracePeriodSeconds=60`** — minimum spacing between kills in the same unit tree. On a box that lives at pressure, the 10 s default produces cascades (kill → aggregate PSI lags → strike again before the first kill settles). One docker scope dies in well under a second; 60 s is enough to observe whether it helped before oomd goes hunting again.
- **`DefaultMemoryPressureLimit=45%`** for unit PSI — baseline `cpu some avg10` is already ~29%; 45% sustained for 30 s means "users are measurably stalling", not "we swapped".

## The three OOM mechanisms — one setting does NOT cover them

| Mechanism | Fires when | Knob that works | What `ManagedOOMPreference` does |
|---|---|---|---|
| **docker's own OOM kill** (kernel memcg controller) | a container hits its `mem_limit`; kernel kills a process *inside that container* | `mem_limit`, `oom_kill_disable: true` in compose | **nothing** — it never consults oomd |
| **kernel global OOM** | host truly out of RAM+swap; `oom_badness()` ranks all processes | `oom_score_adj` (compose key) / `OOMScoreAdjust` | nothing |
| **systemd-oomd** | swap > `SwapUsedLimit` *and* unit PSI over limit, i.e. *before* the kernel hits the wall | unit `ManagedOOMSwap/Pressure`, `ManagedOOMPreference` | steers victim selection (avoid/omit) |

So lead-engine needs all three layers, and the compose file is the durable place for two of them.

## Durable protection for lead-engine (docker-compose snippet)

Requires container recreation → **owner-scheduled, this automation never does it**:

```yaml
services:
  lead-engine:
    # layer 1 — kernel memcg: never let docker's own killer inside this container
    mem_limit: <keep current>
    oom_kill_disable: false   # keep true-kill semantics; a hung full container is worse
    # layer 2 — kernel GLOBAL OOM ranking
    oom_score_adj: -700
    # layer 3 — systemd-oomd: park the whole tree under a slice that oomd avoids
    cgroup_parent: lead-engine.slice
```

`/etc/systemd/system/lead-engine.slice` (same dir applies for astradesk):

```ini
[Slice]
# systemd-oomd: pick any other tree first
ManagedOOMPreference=avoid
```

```bash
sudo systemctl daemon-reload   # slice materializes when containers move into it
```

Between "oomd enabled" and "owner recreates lead-engine into the slice", bridge with the transient runtime command the script prints (`systemctl set-property docker-<id>.scope ManagedOOMPreference=avoid`); it survives until the scope is recreated. Verify oomd sees it with `oomctl` (the tree list shows preferences) before relying on it.

## Verify

```bash
systemctl status systemd-oomd --no-pager   # active (running), no "Unknown key" spam
oomctl                                     # SwapUsedLimit 95%, grace 60s, monitored trees incl. docker.service
journalctl -u systemd-oomd --since "-10 min" --no-pager
systemctl show ssh.service -p ManagedOOMPreference   # avoid (effective after next sshd restart)
dpkg -s earlyoom 2>&1 | head -1                      # "package 'earlyoom' is not installed"
```

## Synthetic pressure test — described only, NEVER against this production box

Run it on a staging VM with the same image and a throwaway compose project:

1. Create a sacrificial container with a high memory churn (`stress-ng --vm 2 --vm-bytes 80%`), started so it lands in a `docker-<id>.scope` under the monitored docker tree.
2. Watch `oomctl` + `journalctl -u systemd-oomd -f`.
3. Expected: oomd logs `Found candidate … Swapping/pressure exceeded … Killing` and the *sacrificial scope* dies; the `avoid`-preferred scope survives even under worse pressure; `DefaultGracePeriodSeconds` spacing is visible in timestamps.
4. Then confirm the kernel memcg path is still separate: hit the sacrificial container's own `mem_limit` and verify docker kills *inside* the container while oomd says nothing.

## Undo

```bash
sudo systemctl disable --now systemd-oomd
sudo rm -f /etc/systemd/system/docker.service.d/20-kalki-oomd.conf
sudo rm -rf /etc/systemd/system/ssh.service.d/10-kalki-oom.conf \
            /etc/systemd/system/sshd.service.d/10-kalki-oom.conf \
            /etc/systemd/system/ssh.socket.d/10-kalki-oom.conf
sudo cp -a /etc/systemd/oomd.conf.kalki-orig /etc/systemd/oomd.conf
# strip the managed SwapAccounting block from /etc/systemd/system.conf (2 lines)
sudo systemctl daemon-reload && sudo systemctl daemon-reexec
sudo apt-get install -y earlyoom && sudo systemctl enable --now earlyoom
systemctl is-active earlyoom && oomctl   # expect: earlyoom active, oomd inactive
```

## Stop condition

Within the first 24 h, `journalctl -u systemd-oomd | grep -i kill` must show **zero** kills that were not a deliberate test. Any surprise kill → Undo, back to earlyoom, and rethink `SwapUsedLimit`/preferences before retrying.
