#!/usr/bin/env bash
#
# KALKI OS — infra/01-zram.sh
# One-time host prep: compressed in-RAM swap (zram) via systemd zram-generator,
# zstd compression. Run ON THE HOST, as root. Idempotent. Never reboots.
# Never touches any docker container.
#
#   sudo ./01-zram.sh --dry-run    # print the exact plan, change nothing
#   sudo ./01-zram.sh --confirm    # apply
#
# Why zram and NOT a bigger swap file — see 01-zram.md. Short version: disk is
# 59 GB at 83%, the block layer is a contended provider volume, we have 2
# visible cores, and the existing 256 MB swap file is pinned at 100% (so it is
# already doing nothing useful). Compressing pages in RAM costs microseconds;
# swapping to that disk costs milliseconds of I/O on the box's worst resource.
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

# Mutation helper: print the command, run it only in apply mode.
run() { say "  + $*"; if [ "$MODE" = apply ]; then "$@"; fi; }

# Read-only helper: print the command, always run it (for display).
show() { say "  \$ $*"; "$@"; }

write_file() { # $1 = path; content on stdin
  local path="$1" tmp
  tmp="$(mktemp)"
  cat > "$tmp"
  if [ -f "$path" ] && cmp -s "$tmp" "$path"; then
    say "  = $path already matches byte-for-byte; no change"
    rm -f "$tmp"; return 0
  fi
  say "  ~ will write $path (unified diff, current -> new):"
  diff -u "$path" "$tmp" 2>/dev/null | sed 's/^/      /' || true
  if [ "$MODE" = apply ]; then
    install -d "$(dirname "$path")"
    install -m 0644 "$tmp" "$path"
    say "    written."
  else
    say "    (dry-run: NOT written)"
  fi
  rm -f "$tmp"
}

# ------------------------------------------------------------- guard rails
[ "$(id -u)" -eq 0 ] || { say "ERROR: run as root on the host: sudo $0 --confirm"; exit 1; }

if [ -f /.dockerenv ] || [ -n "${container:-}" ] \
   || grep -qaE 'docker|containerd|libpod|kubepods|lxc' /proc/1/cgroup 2>/dev/null; then
  say "ERROR: this script must run on the HOST, not inside a container."
  say "       /proc/meminfo and /proc/cpuinfo are spoofed per container on this"
  say "       provider, so any sizing done in here would be computed from lies."
  exit 1
fi
command -v systemctl >/dev/null 2>&1 || { say "ERROR: not a systemd host"; exit 1; }

CONF=/etc/systemd/zram-generator.conf

# ------------------------------------------------------- baseline snapshot
step "Baseline (read-only)"
show swapon --show
show free -m
show awk '/^MemTotal:|^MemAvailable:|^SwapTotal:|^SwapFree:/{print $1, $2, $3}' /proc/meminfo

MT_KB=$(awk '/^MemTotal:/{print $2}' /proc/meminfo)
MT_MB=$(( MT_KB / 1024 ))
if [ "$MT_MB" -lt 4096 ] || [ "$MT_MB" -gt 8192 ]; then
  say "ERROR: MemTotal=${MT_MB} MB is outside the 6 GB class this script is sized"
  say "       for (4096..8192 MB). Re-derive the numbers in 01-zram.md before running."
  exit 1
fi

# --------------------------------------------------------------- sizing
# zram-size = ram / 3  ->  ~2048 MB logical swap on a 6 GB box.
#   Rationale (see 01-zram.md): the pool actually occupies physical RAM only
#   for the COMPRESSED bytes. We assume ~2.5-3:1 compression for anonymous
#   server memory, so 2048 MB of swapped data lands as ~700-820 MB real.
# mem_limit = ram / 8  ->  768 MB hard cap on that pool (~12.5% of RAM).
#   If the ratio assumption is WRONG (incompressible data, 1.5:1), the pool
#   would want >1.3 GB; the cap stops it at 768 MB instead of silently
#   cannibalising MariaDB's working set. Beyond the cap, further swap writes
#   fail for the offending process — noisy and bounded, which is what we
#   want on a box that cannot afford a surprise. The 256 MB disk swap stays
#   enabled at LOWER priority as the escape valve.
ZRAM_MB=$(( MT_MB / 3 ))
POOL_MB=$(( MT_MB / 8 ))
step "Sizing (MemTotal=${MT_MB} MB)"
say "  logical zram device : ${ZRAM_MB} MB  (ram / 3)"
say "  compressed pool cap : ${POOL_MB} MB  (ram / 8, kernel mem_limit)"
say "  algorithm           : zstd (best ratio; CPU cost per page is tens of us,"
say "                        swap events are rare — cheaper than disk round-trips)"

# ---------------------------------------------------------- package check
step "zram-generator package"
if command -v zram-generator >/dev/null 2>&1 || [ -x /usr/lib/systemd/zram-generator ]; then
  say "  = already installed ($(command -v zram-generator || echo /usr/lib/systemd/zram-generator))"
else
  say "  ! not installed. Will run: apt-get install -y zram-generator"
  say "    (Ubuntu 22.04: package lives in universe; enable it first if needed)"
  run apt-get install -y zram-generator
fi

# ------------------------------------------------------------ config file
step "Config: $CONF"
write_file "$CONF" <<EOF
# Managed by kalki-os infra/01-zram.sh — change the script, not this file.
# Host prep for a 6 GB / 2-core box whose disk swap is permanently saturated.
[zram0]
zram-size = ram / 3
compression-algorithm = zstd
# Higher than the 256 MB disk swap file (priority -1/-2), so the kernel fills
# zram FIRST and only touches disk when zram's capped pool refuses more.
swap-priority = 100
fs-type = swap
EOF

# ------------------------------------------------- pool-cap systemd dropin
# zram-generator has no knob for the kernel mem_limit, so pin it with a
# post-start override on the generated device unit. Survives reboots; never
# needs a manual echo again.
UNIT=""
if [ -e /usr/lib/systemd/system/systemd-zram-setup@.service ] \
   || [ -e /lib/systemd/system/systemd-zram-setup@.service ] \
   || [ -e /etc/systemd/system/systemd-zram-setup@.service ]; then
  UNIT=systemd-zram-setup@zram0.service
elif [ -e /usr/lib/systemd/system/zram-generator.service ] \
   || [ -e /lib/systemd/system/zram-generator.service ]; then
  UNIT=zram-generator.service
fi
[ -n "$UNIT" ] || { say "ERROR: no zram unit found after install — check 'systemctl list-unit-files \"*zram*\"'"; exit 1; }

if [ "$UNIT" = "systemd-zram-setup@zram0.service" ]; then
  DROPIN=/etc/systemd/system/systemd-zram-setup@zram0.service.d/10-kalki-memlimit.conf
else
  DROPIN=/etc/systemd/system/zram-generator.service.d/10-kalki-memlimit.conf
fi
step "Pool cap drop-in: $DROPIN"
write_file "$DROPIN" <<EOF
# Managed by kalki-os infra/01-zram.sh
# Hard-cap the compressed pool at ${POOL_MB} MB so a bad compression-ratio
# assumption degrades LOUDLY (swap write failures for one process) instead of
# silently eating RAM the 23-container fleet needs. Failure here is visible:
# the unit goes to 'failed' state; check 'systemctl status ${UNIT}'.
[Service]
ExecStartPost=/bin/sh -c 'echo ${POOL_MB}M > /sys/block/zram0/mem_limit'
EOF

# --------------------------------------------------------------- apply
step "Activate device"
run modprobe zram

# Re-run safety: restarting the unit implies swapoff of /dev/zram0, which
# moves every swapped page BACK into RAM. If RAM cannot absorb it, that is a
# self-inflicted OOM. Refuse the restart in that case (config stays staged
# for the next owner-planned reboot — this script never reboots).
SKIP_RESTART=0
if [ "$MODE" = apply ] && [ -b /dev/zram0 ]; then
  z_used_kb=$(swapon --show=NAME,USED --bytes --noheadings 2>/dev/null | awk '$1=="zram0"{print $2+0}')
  avail_kb=$(awk '/^MemAvailable:/{print $2}' /proc/meminfo)
  if [ "${z_used_kb:-0}" -gt 0 ] && [ "$avail_kb" -lt "$z_used_kb" ]; then
    say "  ! /dev/zram0 holds $(( z_used_kb / 1024 )) MB but only $(( avail_kb / 1024 )) MB is"
    say "    available — restarting it now could OOM the box. Config is staged;"
    say "    it takes full effect at the next owner-planned reboot."
    SKIP_RESTART=1
  fi
fi

if [ "$SKIP_RESTART" -eq 0 ]; then
  run systemctl daemon-reload
  run systemctl restart "$UNIT"          # restart = enable-and-(re)create device; idempotent
else
  say "  (skipped daemon-reload/restart — see above)"
fi

# ------------------------------------------------------------ verification
step "Verification (read-only)"
show zramctl                      # expect: /dev/zram0  DISKSIZE ~${ZRAM_MB}M  COMP zstd
show cat /sys/block/zram0/comp_algorithm   # expect: [zstd] among lz4/lzo options
show swapon --show                # expect: zram0 priority 100 ABOVE the 256M file
show free -m
show cat /sys/block/zram0/mm_stat # DATA vs COMP column ratio = observed compression

step "Stop condition for this step"
say "  If 'free -m' shows available < 1100 MB after apply: revert now"
say "  (exact revert in 01-zram.md) — the project floor rule is >=1100 MB free."

say ""
say "Done. Paired doc: infra/01-zram.md (what changed / verify / revert)."
