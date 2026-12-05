#!/usr/bin/env bash
# Restart bfo-agent on the Hetzner box (USER-SPACE, no sudo).
# Prod runs as the systemd --user unit `bfo-agent` (Restart=on-failure, memory
# limits in its drop-ins). Do NOT start the old system-level
# /etc/systemd/system/bfo-agent.service: it is disabled on purpose and would
# fight the user unit for :5000.
#
# Feed jobs survive a restart (job_runner auto-resumes on boot), but a restart
# mid-commit interrupts that claim, so check for running feeds first.
set -uo pipefail

UNIT=bfo-agent
HEALTH=http://127.0.0.1:5000/health

echo "== restart $UNIT (systemd --user) =="
systemctl --user restart "$UNIT" || {
  echo "FAIL: systemctl --user restart $UNIT"
  systemctl --user status "$UNIT" --no-pager -l | head -20
  exit 1
}

echo "-- waiting for health on :5000"
for i in $(seq 1 30); do
  if curl -fsS "$HEALTH" >/dev/null 2>&1; then
    curl -fsS "$HEALTH"; echo
    echo "OK: $UNIT is serving on :5000 (after ${i}s)"
    exit 0
  fi
  sleep 1
done

echo "FAIL: no health response after 30s. Unit status and recent log:"
systemctl --user status "$UNIT" --no-pager -l | head -12
journalctl --user -u "$UNIT" -n 30 --no-pager
exit 1
