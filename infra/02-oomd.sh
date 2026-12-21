#!/usr/bin/env bash
#
# KALKI OS — infra/02-oomd.sh
# One-time host prep: remove earlyoom, arm systemd-oomd (swap + PSI policy
# tuned for a box that lives at full swap), protect sshd, and monitor the
# docker tree — WITHOUT ever restarting anything. Host-only, root, idempotent,
# never reboots, never touches a container's lifecycle.
#
#   sudo ./02-oomd.sh --dry-run
#   sudo ./02-oomd.sh --confirm
#
# HARD GATE: systemd-oomd only works on the cgroup v2 unified hierarchy.
# Ubuntu 22.04 defaults to cgroup v1. If v1 is detected this script REFUSES
# everything (including the earlyoom removal) — an inert oomd plus a purged
# earlyoom would leave the box with no host-level OOM guard at all. Enabling
# v2 is a grub + reboot decision that belongs to the owner (see 02-oomd.md).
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

write_file() {
  local path="$1" tmp
  tmp="$(mktemp)"; cat > "$tmp"
  if [ -f "$path" ] && cmp -s "$tmp" "$path"; then
    say "  = $path already matches; no change"; rm -f "$tmp"; return 0
  fi
  say "  ~ will write $path:"
  diff -u "$path" "$tmp" 2>/dev/null | sed 's/^/      /' || true
  if [ "$MODE" = apply ]; then
    install -d "$(dirname "$path")"; install -m 0644 "$tmp" "$path"; say "    written."
  else
    say "    (dry-run: NOT written)"
  fi
  rm -f "$tmp"
}

# ------------------------------------------------------------- guard rails
[ "$(id -u)" -eq 0 ] || { say "ERROR: run as root on the host: sudo $0 --confirm"; exit 1; }
if [ -f /.dockerenv ] || [ -n "${container:-}" ] \
   || grep -qaE 'docker|containerd|libpod|kubepods|lxc' /proc/1/cgroup 2>/dev/null; then
  say "ERROR: host-only script (container /proc is spoofed on this provider)." ; exit 1
fi

step "cgroup hierarchy gate"
CGFMT=$(stat -fc %T /sys/fs/cgroup)
show echo "stat -fc %T /sys/fs/cgroup = $CGFMT"
if [ "$CGFMT" != "cgroup2fs" ]; then
  say ""
  say "REFUSING: cgroup v1 detected. systemd-oomd cannot see unit memory/swap"
  say "pressure on v1 — it would run inert while we still live under earlyoom."
  say "Flipping to v2 = edit /etc/default/grub (systemd.unified_cgroup_hierarchy=1),"
  say "update-grub, REBOOT, and restart the docker daemon. A reboot is outside"
  say "this script's mandate. OWNER CALL. Until then: leave earlyoom in place"
  say "and skip step 02."
  exit 3
fi

# ------------------------------------------------------ oomd binary present?
step "systemd-oomd availability"
OOMD_BIN=""
for c in /usr/lib/systemd/systemd-oomd /usr/bin/systemd-oomd; do
  [ -x "$c" ] && OOMD_BIN="$c" && break
done
if [ -z "$OOMD_BIN" ]; then
  say "  ! systemd-oomd binary not found."
  say "    Ubuntu 22.04: it ships with the systemd package on >=22.10 splits into"
  say "    'apt-get install -y systemd-oomd'. Install it, then re-run this script."
  exit 1
fi
say "  = $OOMD_BIN"

# ------------------------------------------------- earlyoom -> oomd (no race)
# Two daemons watching the same pressure signals race each other and the one
# that fires first is unpredictable — that is exactly what we cannot afford
# next to lead-engine. earlyoom goes, oomd comes, in one run.
step "earlyoom"
if systemctl list-unit-files 'earlyoom*' --no-legend 2>/dev/null | grep -q . \
   || dpkg -s earlyoom >/dev/null 2>&1; then
  show systemctl is-active earlyoom || true
  show systemctl is-enabled earlyoom || true
  if [ -f /etc/default/earlyoom ]; then
    run cp -a /etc/default/earlyoom "/etc/default/earlyoom.kalki-bak.$(date +%s)" \
      && say "  (backup kept for the revert path in 02-oomd.md)"
  fi
  run apt-get purge -y earlyoom
else
  say "  = not installed; nothing to remove"
fi

# ------------------------------------- per-unit swap accounting (PID1 config)
# oomd only sees swap per unit when PID1 accounts for it. systemd 249 (Jammy)
# ships SwapAccounting off. Appending after the file wins over the commented
# defaults; daemon-reexec re-reads it WITHOUT restarting any service.
step "/etc/systemd/system.conf — SwapAccounting"
MARK="# kalki-os infra/02 managed"
if grep -qF "$MARK" /etc/systemd/system.conf; then
  say "  = managed block already present; no change"
else
  say "  ~ will append:"
  say "      $MARK"
  say "      SwapAccounting=yes"
  if [ "$MODE" = apply ]; then
    printf '\n%s\nSwapAccounting=yes\n' "$MARK" >> /etc/systemd/system.conf
  fi
fi
run systemctl daemon-reexec   # safe: PID1 re-execs; no unit restarts

# ----------------------------------------------------------- oomd.conf
# NOTE: oomd.conf *drop-ins* (/etc/systemd/oomd.conf.d/) are only honored on
# systemd >= 254; Jammy's 249 reads the single file, so we edit it — backup
# kept once, never overwritten.
step "/etc/systemd/oomd.conf"
if [ -f /etc/systemd/oomd.conf ] && [ ! -e /etc/systemd/oomd.conf.kalki-orig ]; then
  run cp -a /etc/systemd/oomd.conf /etc/systemd/oomd.conf.kalki-orig
fi
write_file /etc/systemd/oomd.conf <<'EOF'
# Managed by kalki-os infra/02-oomd.sh — original kept as oomd.conf.kalki-orig.
[OOM]
# SwapUsedLimit is the GLOBAL precondition: units with ManagedOOMSwap/Pressure
# are only acted on once system-wide swap passes this line.
#
# This box historically keeps its 256 MB disk swap pinned at 100%. On the
# stock default (90%) oomd would therefore be permanently armed the moment
# step 01 has not run yet, and would start killing on mild pressure. With
# zram (run 01 FIRST, always) SwapTotal ~= 2304 MB, so 95% ~= 2189 MB means
# "everywhere is genuinely out of room" — kills become a last resort, which
# is the posture a revenue box needs. Do not lower this below 90% here.
SwapUsedLimit=95%

# Per-unit PSI threshold applied where ManagedOOMPressure=kill is set and no
# unit-specific limit exists. 45% some/avg over the window is "users are
# measurably stalling", not "we swapped a little" — on a box whose baseline
# PSI is already ~29%, anything lower would fire during normal crunches.
DefaultMemoryPressureLimit=45%
DefaultMemoryPressureDurationSec=30s

# Grace = minimum interval between kills in the SAME unit tree. This box
# thrashes steadily, so the 10 s default invites kill cascades: one kill
# frees memory, aggregate pressure lags, and oomd strikes again before the
# first kill is even evaluated. 60 s lets each kill settle (docker scopes die
# within seconds; the fleet's cron tick is 2 min).
DefaultGracePeriodSeconds=60s
EOF
# If the running oomd predates DefaultGracePeriodSeconds/Duration support it
# logs "Unknown key" and continues; check journal below, do not guess.

step "enable systemd-oomd"
run systemctl unmask systemd-oomd
run systemctl enable --now systemd-oomd

# ------------------------------------------------- sshd protection drop-in
# Jammy names the unit ssh.service (socket-activated via ssh.socket). Cover
# every name that exists. daemon-reload does NOT restart the live sessions.
step "sshd: ManagedOOMPreference=avoid"
SSH_DROPIN='[Service]
# Managed by kalki-os infra/02-oomd.sh
# oomd: last-resort victim only.
ManagedOOMPreference=avoid
# Kernel GLOBAL OOM picker: bias oom_badness away even if the kernel fires.
# (Does not apply to existing processes — Jammy will pick it up on the next
# sshd restart; this script never restarts sshd: lockout risk.)
OOMScoreAdjust=-900'
SSH_DROPIN_V6='[Socket]
# Managed by kalki-os infra/02-oomd.sh
ManagedOOMPreference=avoid'
for u in ssh.service sshd.service; do
  if systemctl cat "$u" >/dev/null 2>&1; then
    write_file "/etc/systemd/system/$u.d/10-kalki-oom.conf" <<< "$SSH_DROPIN"
  fi
done
if systemctl cat ssh.socket >/dev/null 2>&1; then
  write_file "/etc/systemd/system/ssh.socket.d/10-kalki-oom.conf" <<< "$SSH_DROPIN_V6"
fi
run systemctl daemon-reload

# ------------------------------------------- docker tree: monitor (not kill-everything)
# ManagedOOMSwap/Pressure on docker.service makes the WHOLE container tree
# visible to oomd; oomd then kills the leaf scope under the most pressure.
# That is the point — but it also means lead-engine is a candidate until it
# carries ManagedOOMPreference=avoid. The script NEVER touches lead-engine
# containers (no set-property, no recreate); it detects and prints the exact
# owner commands instead. Durable fix = compose snippet in 02-oomd.md.
step "docker.service: oomd monitoring drop-in"
write_file /etc/systemd/system/docker.service.d/20-kalki-oomd.conf <<'EOF'
# Managed by kalki-os infra/02-oomd.sh
[Service]
ManagedOOMSwap=kill
ManagedOOMPressure=kill
EOF
run systemctl daemon-reload   # no docker restart needed: oomd reads unit props

step "lead-engine / astradesk scope check (READ-ONLY — this script changes nothing here)"
PROT_OK=1
if command -v docker >/dev/null 2>&1; then
  while read -r cid cname; do
    [ -n "${cid:-}" ] || continue
    pref=$(systemctl show "docker-${cid}.scope" -p ManagedOOMPreference --value 2>/dev/null || echo "")
    say "  container=$cname scope=docker-${cid}.scope ManagedOOMPreference=${pref:-<unset>}"
    if [ "$pref" != "avoid" ]; then
      PROT_OK=0
      say "    OWNER ACTION (runtime, survives until the container is recreated):"
      say "      sudo systemctl set-property docker-${cid}.scope ManagedOOMPreference=avoid"
      say "    Durable fix: compose snippet in 02-oomd.md (needs a recreate = owner call)."
    fi
  done < <(docker ps --format '{{.ID}} {{.Names}}' 2>/dev/null \
           | grep -Ei 'lead-engine|astradesk' || true)
  [ "$PROT_OK" = 1 ] || say "  ! unprotected protected-class containers found; oomd may pick them"
  say "    under duress. Consider deferring the docker.service monitoring drop-in"
  say "    until the avoid preferences are applied."
else
  say "  docker CLI not on PATH — skipping detection."
fi

# ------------------------------------------------------------- verify out
step "Verification (read-only)"
show systemctl is-active systemd-oomd
show oomctl                    # prints Swap Used Limit / Default Grace / monitored trees
show journalctl -u systemd-oomd -n 20 --no-pager
show systemctl show ssh.service -p ManagedOOMPreference -p OOMScoreAdjust

step "Stop condition for this step"
say "  Watch 24 h: journalctl -u systemd-oomd | grep -i 'killing' must show NO"
say "  kills that were not synthetic. Any surprise kill -> revert (02-oomd.md):"
say "  re-install earlyoom, disable oomd, remove drop-ins."

say ""
say "Done. Paired doc: infra/02-oomd.md (three OOM mechanisms, compose snippet, revert)."
