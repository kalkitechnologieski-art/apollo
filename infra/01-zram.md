# 01 — zram (compressed swap in RAM)

Script: `01-zram.sh` · host-only · root · `--confirm` required · idempotent · never reboots · touches no container.

## What it changes

| Path | Change |
|---|---|
| apt | installs `zram-generator` if absent |
| `/etc/systemd/zram-generator.conf` | new: `[zram0] zram-size = ram / 3`, `compression-algorithm = zstd`, `swap-priority = 100`, `fs-type = swap` |
| `/etc/systemd/system/systemd-zram-setup@zram0.service.d/10-kalki-memlimit.conf` (or the `zram-generator.service.d` equivalent) | post-start write of `${POOL_MB}M` to `/sys/block/zram0/mem_limit` |
| kernel module | `modprobe zram` |
| swap table | `/dev/zram0` onlined at priority 100; the old 256 MB disk swap stays, lower priority, as fallback |

Nothing else. No container is restarted; no file outside the two paths above is written.

## Why ZRAM and not a swap file, on *this* box

1. **The disk is not a normal disk.** Provider block layer, shared, and the box already shows PSI `cpu some avg10 = 29.3%` — page-outs to that volume cost multi-millisecond I/O completions plus interrupt work on 2 pinned cores. zstd on a 4 KB page costs tens of microseconds of the *same* core and completes without ever queueing. On this machine a compressed RAM round-trip is roughly two orders of magnitude cheaper than the disk round-trip.
2. **Disk is 59 GB at 83% (~10 GB free).** A swap file sized usefully for this fleet (2 GB) is 20% of the remaining space, permanently, and swap-file allocation on a nearly-full volume can fragment or fail mid-crisis. zram consumes *no* disk.
3. **The existing 256 MB swap is 100% used — it is already doing nothing.** More of the same (a bigger disk file) just deepens the same saturated queue. The kernel needs a tier between RAM and that disk, and zram is that tier.
4. zram is on-demand: an idle box pays ~0 MB; a stressed box pays up to the cap. A swap file pays its full size on disk either way.

## Sizing arithmetic (6 GB, numbers re-derived at runtime from host `/proc/meminfo`)

- `zram-size = ram / 3` → **~2048 MB logical swap** on 6144 MB (MemTotal is ~5.7–6 GB after kernel reservations; the generator computes from the real value).
- `mem_limit = ram / 8` → **768 MB hard cap** on the compressed pool ≈ 12.5% of RAM.
- **Ratio assumption:** anonymous server memory compresses **2.5–3:1** under zstd. 2048 MB swapped ⇒ ~680–820 MB physical ⇒ fits the cap with headroom.
- **If the assumption is wrong** (incompressible payloads, ~1.5:1): the pool would want ~1.3 GB. The cap stops it at 768 MB; further swap writes to zram then **fail**, and the kernel kills/returns errors to the offending process rather than letting zram silently eat MariaDB's working set. That is the intended failure mode: bounded and loud, per-process, instead of a whole-box OOM. The 256 MB disk swap (priority below zram) is the overflow valve before that point is reached at all.
- Watch the real ratio after a week: `zramctl` (DATA vs COMPR) or `/sys/block/zram0/mm_stat`. If observed ratio < 2:1, lower `zram-size` to `ram / 4` — do not raise the cap.

## Verify

```bash
zramctl                              # /dev/zram0 present, DISKSIZE ~2G, COMP column = zstd
cat /sys/block/zram0/comp_algorithm  # [zstd] in brackets
swapon --show                        # zram0 priority 100, ABOVE the 256 MB file
free -m                              # SwapTotal grew by ~2 GB; MemAvailable still >= 1100 MB
cat /sys/block/zram0/mm_stat         # columns: orig data mem used ... (mem = pool bytes, capped at 768M)
dmesg -T | grep -i 'adding swap'     # zram0 and the old file both registered
```

## Undo (exact)

```bash
sudo swapoff /dev/zram0                 # only while usage < MemAvailable, else defer to reboot
sudo rm -f /etc/systemd/zram-generator.conf
sudo rm -rf /etc/systemd/system/systemd-zram-setup@zram0.service.d
sudo rm -rf /etc/systemd/system/zram-generator.service.d
sudo systemctl daemon-reload
sudo systemctl reset-failed systemd-zram-setup@zram0.service 2>/dev/null || true
sudo apt-get purge -y zram-generator    # optional; config removal alone is enough
swapon --show; free -m                  # back to: only the 256 MB file
```

`swapoff` fails safely (`swapon: /dev/zram0: swapoff failed: Cannot allocate memory`) if RAM can't absorb the contents — in that case the revert belongs to the next owner-planned reboot window; the script itself never reboots.

## Stop condition

If after apply `free -m` shows **available < 1,100 MB** → run the undo above immediately. The project floor rule (CONTRACT §7) is ≥1,100 MB free after any addition; zram's capped pool must not be the thing that eats it.

## Notes

- Re-running the script is safe: it diffs the config and only restarts the device when the swap usage can be absorbed (otherwise it stages the config and says so).
- `earlyoom` is still installed at this step; its removal is step 02 and is **gated on cgroup v2** — read `02-oomd.md` before doing anything with the OOM daemons.
