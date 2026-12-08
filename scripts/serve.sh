#!/usr/bin/env bash
# MFG-ONE supervisor wrapper:
# - Starts `python3 app.py` from repository root
# - Auto-creates logs/ and appends output to logs/server.log
# - Restarts automatically 5 seconds after unexpected exit
# - Forwards SIGTERM/SIGINT to child process and exits cleanly without restarting
set -u

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"

LOG_DIR="${MFG_LOG_DIR:-$APP_DIR/logs}"
LOG_FILE="$LOG_DIR/server.log"
PYTHON_BIN="${PYTHON_BIN:-python3}"
RESTART_DELAY="${MFG_RESTART_DELAY:-5}"

mkdir -p "$LOG_DIR"

CHILD_PID=""
SLEEP_PID=""
STOPPING=0

log_msg() {
    printf '[%s] [serve.sh] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" >> "$LOG_FILE"
}

handle_term() {
    STOPPING=1
    log_msg "Received stop signal, forwarding TERM to child and exiting..."
    if [ -n "$SLEEP_PID" ] && kill -0 "$SLEEP_PID" 2>/dev/null; then
        kill -TERM "$SLEEP_PID" 2>/dev/null || true
    fi
    if [ -n "$CHILD_PID" ] && kill -0 "$CHILD_PID" 2>/dev/null; then
        kill -TERM "$CHILD_PID" 2>/dev/null || true
        wait "$CHILD_PID" 2>/dev/null || true
    fi
    log_msg "Stopped cleanly without restart."
    exit 0
}

trap handle_term TERM INT

while [ "$STOPPING" -eq 0 ]; do
    log_msg "Starting MFG-ONE ($PYTHON_BIN app.py)..."
    "$PYTHON_BIN" "$APP_DIR/app.py" >> "$LOG_FILE" 2>&1 &
    CHILD_PID=$!
    wait "$CHILD_PID"
    EXIT_CODE=$?
    CHILD_PID=""

    if [ "$STOPPING" -ne 0 ]; then
        break
    fi

    log_msg "MFG-ONE exited with code $EXIT_CODE; restarting in ${RESTART_DELAY}s..."
    sleep "$RESTART_DELAY" &
    SLEEP_PID=$!
    wait "$SLEEP_PID" 2>/dev/null || true
    SLEEP_PID=""
done

exit 0
