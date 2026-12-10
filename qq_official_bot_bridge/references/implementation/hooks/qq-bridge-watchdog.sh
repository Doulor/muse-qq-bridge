#!/usr/bin/env bash
# qq-bridge watchdog: keep the bridge daemon alive. Separate from the
# inbox hook on purpose — message delivery and process supervision fail
# in different ways and must not share a timeout budget.
# - No credentials file -> nothing to guard, stay silent.
# - Daemon running, heartbeat fresh and gateway up -> silent.
# - Daemon down, heartbeat stale, or gateway down too long -> restart
#   via run.sh (the flock supervisor) when present, else launch the
#   daemon directly; log to the bridge's logs/watchdog.log; stay silent
#   unless the restart fails or restarts exceed 3 within an hour
#   (restart loop) -> wake the agent.
#
# Identity is PID-scoped, never pattern-scoped: the old
# `pgrep/pkill -f "python.*daemon.py"` also matched the Telegram
# bridge daemon (same filename) and killed it on every QQ restart.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

BRIDGE="${QQ_BRIDGE_HOME:-$HOME/workspace/qq-bridge-v3}"
CREDS="$BRIDGE/credentials.env"
STATE_DIR="$HOME/hooks/state"
STATE_FILE="$STATE_DIR/qq-bridge-watchdog.restarts"
WATCHDOG_LOG="$BRIDGE/logs/watchdog.log"
HEARTBEAT="$BRIDGE/state/heartbeat.json"
STALE_SECONDS=300
GATEWAY_DOWN_SECONDS=300
mkdir -p "$STATE_DIR" "$BRIDGE/logs"

if [ ! -f "$CREDS" ]; then
  silent "qq-bridge credentials.env absent; watchdog idle" '{}'
fi

# PID of this bridge's daemon, from its own heartbeat file, verified
# against /proc (cmdline + cwd). Prints nothing when unverifiable.
bridge_daemon_pid() {
  local pid cmdline cwd
  pid="$(jq -r '.pid // empty' "$HEARTBEAT" 2>/dev/null || true)"
  [ -n "$pid" ] || return 1
  [ -d "/proc/$pid" ] || return 1
  cmdline="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)"
  case "$cmdline" in *daemon.py*) ;; *) return 1;; esac
  cwd="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
  [ "$cwd" = "$BRIDGE" ] || return 1
  printf '%s' "$pid"
}

daemon_alive() {
  [ -n "$(bridge_daemon_pid)" ] && return 0
  # Starting up (no heartbeat yet) but the supervisor is already up.
  pgrep -f "qq-bridge-v3/run.sh" >/dev/null 2>&1
}

# SIGTERM the bridge daemon by pid, SIGKILL if it does not leave.
kill_bridge_daemon() {
  local pid
  pid="$(bridge_daemon_pid)" || return 1
  kill "$pid" 2>/dev/null || return 1
  local i
  for i in 1 2 3 4 5; do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 1
  done
  kill -9 "$pid" 2>/dev/null || true
  return 0
}

heartbeat_fresh() {
  [ -f "$HEARTBEAT" ] || return 0  # no heartbeat yet: give it the benefit
  local now hb
  now="$(date +%s)"
  hb="$(jq -r '.ts // 0' "$HEARTBEAT" 2>/dev/null || echo 0)"
  # heartbeat ts is epoch seconds (float ok for arithmetic via awk)
  awk -v now="$now" -v hb="$hb" -v stale="$STALE_SECONDS" \
    'BEGIN { exit !(now - hb < stale) }'
}

# Seconds the gateway has been down (0 = up or unknown). The heartbeat
# itself is written by a main-loop task and stays fresh even while the
# gateway is wedged, so freshness alone cannot see a dead gateway.
gateway_down_s() {
  jq -r '.gateway_down_s // 0' "$HEARTBEAT" 2>/dev/null || echo 0
}

if daemon_alive && heartbeat_fresh && [ "$(gateway_down_s)" -le "$GATEWAY_DOWN_SECONDS" ]; then
  silent "qq-bridge daemon is running" '{}'
fi

# Daemon is down, wedged (alive but no heartbeat), or alive with the
# gateway down too long: the daemon's in-process recovery should have
# fixed the last case within ~2 minutes; if it could not, kill it so
# the relaunch is clean.
if daemon_alive; then
  if heartbeat_fresh; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] daemon alive but gateway down $(gateway_down_s)s; killing wedged process" >> "$WATCHDOG_LOG"
  else
    echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] daemon alive but heartbeat stale; killing wedged process" >> "$WATCHDOG_LOG"
  fi
  kill_bridge_daemon || true
  sleep 2
fi

now="$(date +%s)"
count_last_hour=0
if [ -f "$STATE_FILE" ]; then
  count_last_hour="$(awk -v cutoff="$((now - 3600))" '$1 >= cutoff' "$STATE_FILE" | wc -l)"
fi

if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
  silent "dry run: qq-bridge daemon not healthy (would restart; $count_last_hour restart(s) in the last hour)" '{}'
fi

# Record this restart attempt (prune entries older than one hour first).
if [ -f "$STATE_FILE" ]; then
  awk -v cutoff="$((now - 3600))" '$1 >= cutoff' "$STATE_FILE" > "$STATE_FILE.tmp" || true
  mv "$STATE_FILE.tmp" "$STATE_FILE"
fi
echo "$now" >> "$STATE_FILE"
count_last_hour=$((count_last_hour + 1))

echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] daemon not healthy; restarting (attempt $count_last_hour in the last hour)" >> "$WATCHDOG_LOG"
if [ -x "$BRIDGE/run.sh" ]; then
  setsid bash -c 'cd "$1" && exec ./run.sh >> logs/supervisor.log 2>&1' _ "$BRIDGE" < /dev/null & disown || true
else
  setsid bash -c 'cd "$1" && exec .venv/bin/python daemon.py >> logs/daemon-stdout.log 2>&1' _ "$BRIDGE" < /dev/null & disown || true
fi
sleep 20

if daemon_alive; then
  echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] restart succeeded" >> "$WATCHDOG_LOG"
  log "qq-bridge daemon restarted by watchdog" "{\"restarts_last_hour\": $count_last_hour}"
  if [ "$count_last_hour" -gt 3 ]; then
    wake "qq-bridge daemon is in a restart loop ($count_last_hour restarts in the last hour)" "{\"restarts_last_hour\": $count_last_hour}"
  fi
  silent "qq-bridge daemon restarted successfully" "{\"restarts_last_hour\": $count_last_hour}"
fi

echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] restart FAILED: daemon still not running" >> "$WATCHDOG_LOG"
log "qq-bridge daemon restart failed" "{\"restarts_last_hour\": $count_last_hour}"
wake "qq-bridge daemon is down and the watchdog restart attempt failed" "{\"restarts_last_hour\": $count_last_hour}"
