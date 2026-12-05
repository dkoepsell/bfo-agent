#!/usr/bin/env bash
# bfo-agent emergency restart: automatic watchdog + manual trigger.
# USER-SPACE (no sudo); the app is the systemd --user unit `bfo-agent`.
#
#   bash deploy/watchdog.sh          # one watchdog check (the timer runs this)
#   bash deploy/watchdog.sh --now    # emergency: restart right away
#   bash deploy/watchdog.sh --status # show health, failure count, recent actions
#
# Automatic mode restarts only after FAILS_TO_RESTART consecutive failed
# /health checks (timer every 2 min => ~6 min of no answer), and never within
# BOOT_GRACE_S of the service starting: /health waits for the ontology library
# to load, so a fresh boot is legitimately slow. Feed jobs auto-resume on boot
# (app/job_runner.py), so a restart costs at most the claim in flight.
# Install the timer with deploy/systemd/install_watchdog.sh.
set -uo pipefail

APP=/home/drkoepsell/bfo-agent
UNIT=bfo-agent
HEALTH=http://127.0.0.1:5000/health
TIMEOUT_S=${WATCHDOG_TIMEOUT_S:-30}
FAILS_TO_RESTART=${WATCHDOG_FAILS:-3}
BOOT_GRACE_S=${WATCHDOG_BOOT_GRACE_S:-300}
STATE="$HOME/.cache/bfo-agent-watchdog"
FAILS="$STATE/fails"
LOG="$APP/watchdog.log"
mkdir -p "$STATE"

log() { echo "$(date -u +%FT%TZ) $*" | tee -a "$LOG"; }

notify() {
  # Same channel as feed notifications (job_runner): BFO_NOTIFY_URL in .env.
  local url
  url=$(grep -E '^BFO_NOTIFY_URL=' "$APP/.env" 2>/dev/null | tail -1 | cut -d= -f2-)
  [ -n "$url" ] && curl -fsS -m 10 -H "Title: bfo-agent watchdog" -d "$1" "$url" >/dev/null 2>&1 || true
}

snapshot() {
  # What the process looked like when we gave up on it, for the post-mortem.
  local pid
  pid=$(systemctl --user show "$UNIT" -p MainPID --value)
  [ "${pid:-0}" -gt 0 ] && log "  pid=$pid $(ps -o etime=,%cpu=,rss= -p "$pid" | xargs) (etime cpu% rss_kb)" \
    && log "  connections on :5000: $(ss -tn 2>/dev/null | grep -c ':5000 ')"
}

restart() {
  log "RESTART ($1)"
  snapshot
  if bash "$APP/deploy/hetzner_restart.sh" >>"$LOG" 2>&1; then
    log "restart OK"; notify "bfo-agent restarted: $1. Back up."
  else
    log "restart FAILED"; notify "bfo-agent restart FAILED ($1). Needs a human: ssh in and check journalctl --user -u $UNIT."
  fi
  echo 0 >"$FAILS"
}

uptime_s() {
  local since
  since=$(systemctl --user show "$UNIT" -p ActiveEnterTimestampMonotonic --value)
  [ "${since:-0}" -gt 0 ] || { echo 0; return; }
  echo $(( ( $(awk '{print int($1*1000000)}' /proc/uptime) - since ) / 1000000 ))
}

case "${1:-}" in
  --now)
    restart "manual emergency restart"
    exit 0 ;;
  --status)
    code=$(curl -sS -m "$TIMEOUT_S" -o /dev/null -w '%{http_code}' "$HEALTH" 2>/dev/null)
    echo "unit: $(systemctl --user is-active "$UNIT"), up $(uptime_s)s; /health: ${code:-none}"
    echo "consecutive failures: $(cat "$FAILS" 2>/dev/null || echo 0) of $FAILS_TO_RESTART"
    echo "timer: $(systemctl --user is-active bfo-agent-watchdog.timer 2>/dev/null)"
    tail -5 "$LOG" 2>/dev/null
    exit 0 ;;
esac

if ! systemctl --user is-active --quiet "$UNIT"; then
  # Unit is down/failed (its own Restart=on-failure gave up): bring it back.
  restart "unit was $(systemctl --user is-active "$UNIT")"
  exit 0
fi

if curl -fsS -m "$TIMEOUT_S" -o /dev/null "$HEALTH" 2>/dev/null; then
  echo 0 >"$FAILS"
  exit 0
fi

up=$(uptime_s)
if [ "$up" -lt "$BOOT_GRACE_S" ]; then
  log "no /health answer, but unit only up ${up}s (grace ${BOOT_GRACE_S}s); waiting"
  exit 0
fi

n=$(( $(cat "$FAILS" 2>/dev/null || echo 0) + 1 ))
echo "$n" >"$FAILS"
log "no /health answer within ${TIMEOUT_S}s ($n/$FAILS_TO_RESTART)"
[ "$n" -ge "$FAILS_TO_RESTART" ] && restart "no /health answer for $n checks in a row"
exit 0
