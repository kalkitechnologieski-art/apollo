# 03 — sysctl tuning for a 6 GB box that is already swapping

Script: `03-sysctl.sh` · host-only · root · `--confirm` required · idempotent · writes **one** file: `/etc/sysctl.d/90-kalki-os.conf`.

Prereq: **run 01 first** — the script checks for an active zram device and refuses otherwise, because `vm.swappiness=120` with only the saturated 256 MB disk file would deliberately steer reclaim onto the worst-performing resource.

## What it changes

`/etc/sysctl.d/90-kalki-os.conf`, then `sysctl --system`. `vm.*` and `fs.*` are host-global namespaces — all 23 containers inherit them immediately. `net.core.somaxconn` and `net.ipv4.tcp_max_syn_backlog` are **network-namespace-scoped**: the values below govern the host's own listeners (sshd, any host-mode container, docker-proxy). Container netns get kernel defaults per namespace; if the new stack's services need these pinned, the **compose agent** sets them per-service via `sysctls:` (and only safe namespaced keys are allowed there). Nothing is rebooted; the file persists and re-applies on boot.

## The eight numbers — arithmetic and the failure they prevent

| Key | Value | Arithmetic | What goes wrong at default on *this* box |
|---|---|---|---|
| `vm.min_free_kbytes` | **98304** (96 MB) | 96/6144 ≈ **1.6%** of RAM; kernel's auto floor for ~6 GB is ≈56 MB, so 1.7× the auto value, still under the 2% "wasted RAM" ceiling | Atomic allocations (network RX, `GFP_ATOMIC`) eat the reserve below `min`; with only ~56 MB reserve and 23 containers churning, atomics fail or force reclaim in-atomic → packet drops and multi-hundred-ms stalls on 2 cores |
| `vm.watermark_scale_factor` | **300** (3%) | 3% × ~5.8 GB managed ≈ **176 MB** gap between `min` and `low` = the distance at which kswapd wakes. Kernel 5.15 default is 10 → 0.1% ≈ 6 MB | With a 6 MB wake gap, kswapd starts when the box is already microseconds from direct reclaim; on 2 pinned cores there is no spare core to reclaim with → every allocating process does reclaim inline → the PSI 29% you see today |
| `vm.swappiness` | **120** | Reclaim bias toward anonymous pages when swap exists; only sane with zram in front (120/200 scale on 5.15 kernels where 200 is max) | Default 60 over-evicts page cache; dropped cache = **disk reads** from the contended provider volume later. Anon→zram costs tens of µs CPU; that is the cheaper exit |
| `vm.vfs_cache_pressure` | **150** | 1.5× reclaim weight for dentries/inodes vs page cache; 23 overlayfs roots keep tens of thousands of dentries alive | Default 100 lets the inode/dentry slab grow to multiple % of RAM and crowd out page cache — invisible to `free -m`'s buff/cache optimism, very visible to MariaDB's 260 MB cap |
| `net.core.somaxconn` | **4096** | Caps every `listen(fd, backlog)`; kernel ≥5.4 defaults to 4096, trimmed/older images 128 — we **pin** it so the value can't drift per-boot | Backlog silently truncated at the accept queue: bursts from Caddy→api or scraper callbacks drop SYNs/`ESTABLISHED` with `ListenOverflows` (watch `netstat -s | grep -i overflow`) |
| `net.ipv4.tcp_max_syn_backlog` | **4096** | Sized to match `somaxconn` so the half-open queue is not the narrow throat (auto default 128–256) | Scraping bursts open hundreds of sockets in SYN-SENT/RECV; overflow = dropped SYNs = client retries = more CPU. Queue growth also feeds `tcp_syncookies` fallback, which loses window scaling |
| `fs.file-max` | **200000** | 23 containers × (threads × fd + mounts) + MariaDB + DuckDB + node: ~60k steady-state estimate × ~3× headroom. Kernel cost only when consumed (~160 B/file ⇒ ~32 MB at the ceiling) | Default (auto ~65k on some images) exhausts during an enrichment fan-out; symptom is `ENFILE` ("Too many open files") **host-wide**, including in sshd and docker |
| `fs.inotify.max_user_watches` | **131072** | Default is **8192** — one crowded watch pool per uid. Each watch ≈ 540 B ⇒ ceiling ≈ 68 MB **if fully consumed** | Watch exhaustion surfaces as `ENOSPC` from `inotify_add_watch`: file watchers and collectors die noisily or, worse, silently stop seeing changes — a data-integrity bug that looks like "the scraper found nothing" |

## Verify

```bash
sysctl vm.min_free_kbytes vm.watermark_scale_factor vm.swappiness \
       vm.vfs_cache_pressure net.core.somaxconn net.ipv4.tcp_max_syn_backlog \
       fs.file-max fs.inotify.max_user_watches        # all eight = target
cat /proc/pressure/cpu          # after 30 min: some avg10 <= baseline + 10
cat /proc/sys/vm/min_free_kbytes
grep . /proc/sys/fs/file-nr     # nr << 200000
netstat -s | grep -iE 'overflow|listen'   # queues should stay ~0 growth
free -m                         # MemAvailable >= 1100 MB floor still holds
```

## Undo

```bash
sudo rm -f /etc/sysctl.d/90-kalki-os.conf
# Revert the live values explicitly (sysctl --system won't unset them):
sudo sysctl -w vm.min_free_kbytes=$(cat /proc/sys/vm/min_free_kbytes.orig 2>/dev/null || echo 57344)
sudo sysctl -w vm.watermark_scale_factor=10 vm.swappiness=60 vm.vfs_cache_pressure=100
sudo sysctl -w net.core.somaxconn=4096 net.ipv4.tcp_max_syn_backlog=256
sudo sysctl -w fs.file-max=65535 fs.inotify.max_user_watches=8192
```

The script's "Before" printout is your exact previous state — copy those eight lines before applying. Defaults only fully return on an owner-planned reboot.

## Judgment calls / risks

- The pair **(zram, swappiness=120)** is one decision: applying swappiness without zram is worse than not touching it. The script enforces the order.
- `watermark_scale_factor=300` makes kswapd run more often — a small permanent CPU tax on a 2-core box, bought against tail-latency stalls. If the 30-min PSI check regresses, the first value to back off is 300→150, **not** min_free (shrinking the atomic floor on a swapping box is how you get packet-loss incidents).
- `fs.inotify` ceiling costs RAM only if actually consumed; 131072 is deliberately below the 524288 "desktop" advice because 283 MB of worst-case slab on a 6 GB box is not acceptable insurance.

## Stop condition

`/proc/pressure/cpu` `some avg10` after 30 minutes **> baseline + 10 points** → Undo above.
