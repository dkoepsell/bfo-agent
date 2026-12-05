#!/usr/bin/env bash
# Install/refresh the bfo-agent watchdog timer (USER-SPACE, no sudo).
# Run on the server:  bash ~/bfo-agent/deploy/systemd/install_watchdog.sh
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
DST="$HOME/.config/systemd/user"
mkdir -p "$DST"
cp "$SRC/bfo-agent-watchdog.service" "$SRC/bfo-agent-watchdog.timer" "$DST/"
systemctl --user daemon-reload
systemctl --user enable --now bfo-agent-watchdog.timer
systemctl --user list-timers bfo-agent-watchdog.timer --no-pager
