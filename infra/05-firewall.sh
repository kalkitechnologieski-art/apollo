#!/usr/bin/env bash
#
# KALKI OS — infra/05-firewall.sh
# One-time host prep: default-deny inbound; keep 22 (rate-limited) + 443;
# add NOTHING for the new stack's service ports (CONTRACT §7: Caddy :443 is
# the only public listener, everything else binds 127.0.0.1). Snapshots the
# current rules first and arms a 120-second auto-revert guard so a bad rule
# cannot strand the owner out of a remote box.
#
#   sudo ./05-firewall.sh --dry-run
#   sudo ./05-firewall.sh --confirm [--allow-extra=80/tcp,8080/tcp]
#
# --allow-extra is for EXISTING production listeners the owner decides must
# stay reachable during coexistence (e.g. the old siddhi edge on :80/:8080).
# It is deliberately not defaulted: opening them is the owner's call.
#
set -euo pipefail

MODE=""
EXTRA=""
for a in "$@"; do
  case "$a" in
    --confirm) MODE=apply ;;
    --dry-run) MODE=dry ;;
    --allow-extra=*) EXTRA="${a#--allow-extra=}" ;;
    *) echo "usage: sudo $0 --confirm|--dry-run [--allow-extra=tcpport,...]" >&2; exit 2 ;;
  esac
done
[ -n "$MODE" ] || { echo "refusing to run without --confirm or --dry-run" >&2; exit 2; }

say()  { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
run()  { say "  + $*"; if [ "$MODE" = apply ]; then "$@"; fi; }
show() { say "  \$ $*"; "$@"; }

PIDFILE=/run/kalki-fw-guard.pid

# ------------------------------------------------------------- guard rails
[ "$(id -u)" -eq 0 ] || { say "ERROR: run as root on the host: sudo $0 --confirm"; exit 1; }
if [ -f /.dockerenv ] || [ -n "${container:-}" ] \
   || grep -qaE 'docker|containerd|libpod|kubepods|lxc' /proc/1/cgroup 2>/dev/null; then
  say "ERROR: host-only script. A firewall inside a netns is a different problem." ; exit 1
fi

if ! command -v ufw >/dev/null 2>&1; then
  say "  ! ufw not installed. Will run: apt-get install -y ufw"
  run apt-get install -y ufw
fi

# LOOPBACK PRE-CHECK — hard abort. Ubuntu ships `-A ufw-before-input -i lo -j
# ACCEPT` in before.rules; every container-to-container and app->127.0.0.1:DB
# hop on this box depends on it. If that line is gone, enabling deny would
# sever the fleet's internal wiring while docker looks "healthy".
step "Loopback sanity (/etc/ufw/before.rules)"
if grep -q -- '-i lo' /etc/ufw/before.rules; then
  say "  = loopback accept rule present"
else
  say "ERROR: no '-i lo' ACCEPT rule in /etc/ufw/before.rules."
  say "       Enabling default-deny with that missing breaks every localhost hop"
  say "       in the fleet. Restore stock before.rules, then re-run."
  exit 1
fi

# One live guard at a time (a second stacked guard could revert a good state).
if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  say "ERROR: an auto-revert guard (pid $(cat "$PIDFILE")) is already counting down."
  say "       Let it fire or kill it, then re-run. Refusing to stack guards."
  exit 1
fi
[ -f "$PIDFILE" ] && rm -f "$PIDFILE"   # stale from a finished/reverted run

# ---------------------------------------------------------------- snapshot
TS=$(date +%Y%m%d-%H%M%S)
SNAP="/root/kalki-fw-snap-$TS"
PREV_STATE=$(ufw status 2>/dev/null | head -n1 | tr -dc 'a-z' || echo inactive)
[ "$PREV_STATE" = "active" ] || PREV_STATE=inactive

step "Snapshot BEFORE anything changes -> $SNAP"
say "  current ufw state: $PREV_STATE"
if [ "$MODE" = apply ]; then
  mkdir -p "$SNAP"
  ufw status verbose  > "$SNAP/ufw-status.txt"  2>&1 || true
  ufw status numbered > "$SNAP/ufw-numbered.txt" 2>&1 || true
  ufw show added      > "$SNAP/ufw-added.txt"   2>&1 || true
  command -v iptables-save  >/dev/null && iptables-save  > "$SNAP/iptables.rules"  || true
  command -v ip6tables-save >/dev/null && ip6tables-save > "$SNAP/ip6tables.rules" || true
  command -v nft           >/dev/null && nft list ruleset > "$SNAP/nft.ruleset"    || true
  ss -tulpn > "$SNAP/ss-tulpn.txt" 2>&1 || true
  command -v docker >/dev/null && docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}' \
    > "$SNAP/docker-ports.txt" 2>&1 || true

  # The revert path the watchdog uses: previously-inactive -> disable;
  # previously-active -> exact pre-change tables from the snapshot.
  cat > "$SNAP/revert.sh" <<EOF
#!/bin/sh
# kalki-os 05-firewall.sh auto-revert (snapshot: $SNAP, prev state: $PREV_STATE)
if [ "$PREV_STATE" = "inactive" ]; then
  ufw --force disable
else
  [ -f "$SNAP/iptables.rules" ]  && iptables-restore  < "$SNAP/iptables.rules"
  [ -f "$SNAP/ip6tables.rules" ] && ip6tables-restore < "$SNAP/ip6tables.rules"
fi
logger -t kalki-fw "auto-revert fired; restored from $SNAP"
EOF
  chmod 700 "$SNAP/revert.sh"
  say "  = snapshot + revert.sh written"
else
  say "  (dry-run: snapshot commands shown above would write $SNAP/)"
  show ufw status verbose
fi

# ------------------------------------------- what will become unreachable
step "Listener census — READ THIS before --confirm means it"
show ss -tlnH "sport not in { 443, 22 }" || true
if [ -n "$EXTRA" ]; then
  say "  owner-declared keepers: $EXTRA"
fi
say "  Notes on this box:"
say "   - docker-published ports reached via DNAT/FORWARD BYPASS ufw user rules"
say "     (docker inserts its own chains). ufw alone does NOT fence containers."
say "   - docker's userland-proxy listeners and any host process shown above"
say "     ARE subject to default-deny INPUT. If the old siddhi edge or another"
say "     revenue path answers on one of those ports today, it goes dark unless"
say "     you pass --allow-extra=<that port>. That decision is the owner's."
say "   - NO rule is added for the new stack (api/worker/mariadb/redis/espocrm"
say "     ports): CONTRACT §7 binds them to 127.0.0.1 and Caddy :443 is the"
say "     single public listener. Loopback needs no allow rule (before.rules)."

# Existing explicit ALLOW-IN rules outside the allowlist are left untouched
# but BLOCK this script: silently deleting a rule could cut something the
# owner depends on. A human prunes them; then re-run.
KEEP_RE='22/tcp|443/tcp'
for p in ${EXTRA//,/ }; do KEEP_RE="$KEEP_RE|$p"; done
step "Conflict check: existing allow rules outside the keep-set ($KEEP_RE)"
STRAY=$(ufw status numbered 2>/dev/null | grep -E 'ALLOW IN' \
        | grep -vE "$KEEP_RE" || true)
if [ -n "$STRAY" ]; then
  say "  ! existing ALLOW rules not in the allowlist:"
  say "$STRAY" | sed 's/^/      /'
  say "  Prune deliberately ('sudo ufw delete <number>', highest first), then re-run."
  [ "$MODE" = apply ] && exit 3
fi

# ------------------------------------------------------------- the change
step "Plan (applies only with --confirm)"
say "  ufw default deny incoming"
say "  ufw default allow outgoing"
say "  ufw limit 22/tcp          (rate-limited ssh; connection limiting, not just allow)"
say "  ufw allow 443/tcp         (Caddy — the only intended public entry)"
for p in ${EXTRA//,/ }; do say "  ufw allow $p            (owner-declared extra, from --allow-extra)"; done
[ "$PREV_STATE" = "active" ] || say "  ufw --force enable"

if [ "$MODE" != apply ]; then
  step "Dry-run complete"
  say "  Nothing changed. Review the census above; then: sudo $0 --confirm [--allow-extra=...]"
  exit 0
fi

# ARM THE GUARD FIRST. This watchdog exists for exactly one reason: the box is
# remote, and one typo in a 22/tcp rule otherwise means a provider-console
# restore. If nobody proves ssh still works within 120 s, the snapshot is
# restored automatically — no matter what state the apply half reached.
setsid nohup bash -c "sleep 120; $SNAP/revert.sh" >>/var/log/kalki-fw-guard.log 2>&1 &
echo $! > "$PIDFILE"
say ""
say "  >> 120-SECOND GUARD ARMED (pid $(cat "$PIDFILE")). From a SECOND terminal,"
say "     RIGHT NOW: ssh in, then keep the change with:"
say "        sudo kill \$(cat $PIDFILE) && sudo rm -f $PIDFILE"
say "     Do nothing -> revert.sh restores the snapshot automatically."
say ""

ufw default deny incoming
ufw default allow outgoing
ufw status numbered | grep -qE 'LIMIT IN.* 22/tcp' || ufw limit 22/tcp
ufw status numbered | grep -qE 'ALLOW IN.* 443/tcp' || ufw allow 443/tcp
for p in ${EXTRA//,/ }; do
  ufw status numbered | grep -qE "ALLOW IN.* $p" || ufw allow "$p"
done
[ "$PREV_STATE" = "active" ] || ufw --force enable

# ------------------------------------------------------------- verify out
step "Result (read-only)"
show ufw status verbose
show ufw status numbered
say ""
say "KEEP/CANCEL:"
say "  keeper verified second-session login? -> sudo kill \$(cat $PIDFILE) && sudo rm -f $PIDFILE"
say "  otherwise the guard already reverted you to $SNAP."
step "Stop condition"
say "  Second-session ssh FAILS -> do nothing; wait for the guard. If the guard"
say "  was killed by mistake: provider console (LISH/VNC) -> \$SNAP/revert.sh."
