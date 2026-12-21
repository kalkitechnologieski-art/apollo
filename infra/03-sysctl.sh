#!/usr/bin/env bash
#
# KALKI OS — infra/03-sysctl.sh
# One-time host prep: vm/net/fs tuning for a 6 GB / 2-core box that is already
# swapping. Writes ONE managed file and loads it. Idempotent, root, host-only,
# never reboots, never touches containers.
#
#   sudo ./03-sysctl.sh --dry-run
#   sudo ./03-sysctl.sh --confirm
#
# Prereq: run 01-zram.sh FIRST. vm.swappiness > 60 only makes sense when
# cheap swap (zram) actually exists; with a saturated 256 MB disk file it
# would just shove reclaim onto the contended block layer.
#
set -euo pipefail

MODE=""
case "${1:-}" in
  --confirm) MODE=apply ;;
  --dry-run) MODE=dry ;;
  *)
    echo "usage: sudo $0 --confirm | --dry-run" >&2
    echo "refusing to run without an explicit mode argument." >&2
    exit 2 ;;
esac

say()  { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
run()  { say "  + $*"; if [ "$MODE" = apply ]; then "$@"; fi; }
show() { say "  \$ $*"; "$@"; }

[ "$(id -u)" -eq 0 ] || { say "ERROR: run as root on the host: sudo $0 --confirm"; exit 1; }
if [ -f /.dockerenv ] || [ -n "${container:-}" ] \
   || grep -qaE 'docker|containerd|libpod|kubepods|lxc' /proc/1/cgroup 2>/dev/null; then
  say "ERROR: host-only script (numbers on this provider are spoofed in-container)."; exit 1
fi

F=/etc/sysctl.d/90-kalki-os.conf

MT_KB=$(awk '/^MemTotal:/{print $2}' /proc/meminfo)
MT_MB=$(( MT_KB / 1024 ))
if [ "$MT_MB" -lt 4096 ] || [ "$MT_MB" -gt 8192 ]; then
  say "ERROR: MemTotal=${MT_MB} MB outside the 6 GB class these values were derived for."
  exit 1
fi
if ! swapon --show=NAME --noheadings 2>/dev/null | grep -q zram; then
  say "WARNING: no zram swap device active — run 01-zram.sh first or swappiness=120"
  say "         will push reclaim onto the saturated disk file. Refusing in apply mode."
  [ "$MODE" = apply ] && exit 1
fi

# ---------------------------------------------------------------- numbers
# Each value: number -> arithmetic -> consequence of leaving the default.
# Full derivation in 03-sysctl.md. Summary baked into the file itself:
#
# vm.min_free_kbytes        98304   = 96 MB  ~= 1.6% of 6144 (kernel auto ~56 MB).
#   Atomic-reserve floor. Too low: network/kmalloc atomic paths dip into
#   reclaim on 2 pinned cores -> stall everything; too high (>=256 MB):
#   permanently wasted RAM MariaDB needs.
# vm.watermark_scale_factor 300     = 3% of zone managed (kernel 5.15 default 10
#   = 0.1%). 3% * ~5.8 GB ~= 176 MB kswapd wake headroom, so background
#   reclaim starts a bus-load before allocations hit the min floor. Without
#   it (0.1% ~= 6 MB), kswapd wakes ~8 allocations from disaster on a box
#   already at PSI cpu some avg10 29% -> direct reclaim in request paths.
# vm.swappiness             120     (default 60): with zram in front, evicting
#   anonymous pages to zram is CPU-cheap; keeping warm PAGE CACHE matters more
#   because dropping it means disk READS on the provider volume. 120 tilts
#   reclaim toward anon->zram without fully ignoring cache.
# vm.vfs_cache_pressure     150     (default 100): 23 containers on overlayfs
#   inflate dentry/inode caches; 1.5x reclaim bias keeps that from crowding
#   page cache. 1000+ would burn CPU re-walking dentries — do not.
# net.core.somaxconn        4096    pin (>=5.4 kernels default 4096, older/
#   trimmed images 128): accept queue for nginx/Caddy/uvicorn bursts.
# net.ipv4.tcp_max_syn_backlog 4096 SYN-REQ queue matched to somaxconn
#   (auto default is 128-256): scraping bursts must not drop SYNs.
# fs.file-max               200000  23 containers * (threads*fd + mounts),
#   MariaDB, DuckDB, node: ~60k steady estimate, 3x headroom. Cost only when
#   consumed (~160 B/file => ~32 MB worst case).
# fs.inotify.max_user_watches 131072 default 8192 explodes on container hosts;
#   each watch ~540 B => 131072 caps at ~68 MB IF fully consumed, and a full
#   8192 pool is what makes collectors die with ENOSPC on inotify_add_watch.
write_file_tmp="$(mktemp)"
cat > "$write_file_tmp" <<'EOF'
# Managed by kalki-os infra/03-sysctl.sh — edit the script, not this file.
# Sized for the 6 GB / 2-core KALKI host (see infra/03-sysctl.md for arithmetic).

# --- memory reclaim posture (host-global; every container inherits these)
vm.min_free_kbytes = 98304
vm.watermark_scale_factor = 300
vm.swappiness = 120
vm.vfs_cache_pressure = 150

# --- connection bursts (network-namespace scoped! see .md: containers get
#     their own values — the compose agent sets those per service)
net.core.somaxconn = 4096
net.ipv4.tcp_max_syn_backlog = 4096

# --- file/inotify ceilings (host-global)
fs.file-max = 200000
fs.inotify.max_user_watches = 131072
EOF

step "Plan for $F"
if [ -f "$F" ] && cmp -s "$write_file_tmp" "$F"; then
  say "  = file already matches byte-for-byte."
  SAME=1
else
  SAME=0
  say "  ~ diff (current -> new):"
  diff -u "$F" "$write_file_tmp" 2>/dev/null | sed 's/^/      /' || true
fi

step "Current runtime values (before)"
for k in vm.min_free_kbytes vm.watermark_scale_factor vm.swappiness \
         vm.vfs_cache_pressure net.core.somaxconn net.ipv4.tcp_max_syn_backlog \
         fs.file-max fs.inotify.max_user_watches; do
  say "  $k = $(sysctl -n "$k" 2>/dev/null || echo '<unset>')"
done

step "Apply"
if [ "$MODE" = apply ]; then
  if [ "$SAME" -eq 0 ]; then
    install -d "$(dirname "$F")"
    install -m 0644 "$write_file_tmp" "$F"
    say "  + wrote $F"
  fi
  # --system loads every sysctl.d file; ours is the only one we manage, and
  # re-loading existing files is a no-op when values already match.
  sysctl --system >/dev/null
  say "  + sysctl --system"
else
  say "  (dry-run: file NOT written, values NOT loaded)"
fi
rm -f "$write_file_tmp"

step "After"
for k in vm.min_free_kbytes vm.watermark_scale_factor vm.swappiness \
         vm.vfs_cache_pressure net.core.somaxconn net.ipv4.tcp_max_syn_backlog \
         fs.file-max fs.inotify.max_user_watches; do
  say "  $k = $(sysctl -n "$k" 2>/dev/null || echo '<unset>')"
done
show cat /proc/pressure/cpu
show free -m

step "Stop condition"
say "  Observe 30 min: if /proc/pressure/cpu 'some avg10' is >10 points WORSE"
say "  than the baseline in the README capture -> rm $F, restore defaults via"
say "  'sysctl --system' after deleting the file, or per-key 'sysctl -w' (03-sysctl.md)."

say ""
say "Done. Paired doc: infra/03-sysctl.md."
