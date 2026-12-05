#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="${BASE_DIR:-/opt/wechat-hermes}"
HERMES_PY="${HERMES_PY:-/opt/hermes-agent/.venv/bin/python}"
BRIDGE_PY="${BRIDGE_PY:-$BASE_DIR/.venv/bin/python}"
LOG_DIR="$BASE_DIR/logs"
mkdir -p "$LOG_DIR"

export TZ="${TZ:-Asia/Shanghai}"
export HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
export DISPLAY="${DISPLAY:-:1}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/xdg_${USER:-ubuntu}}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=/tmp/wx_dbus_sess}"
export QT_LINUX_ACCESSIBILITY_ALWAYS_ON="1"
export PYTHONUNBUFFERED="1"

if ! pgrep -x wechat >/dev/null 2>&1; then
    echo "[WARN] wechat is not running; start $BASE_DIR/start_wx_vps.sh first." >&2
fi

pkill -f "[w]echat_onebot_bridge.py" 2>/dev/null || true
pkill -f "[h]ermes_onebot_gateway.py" 2>/dev/null || true
sleep 1

echo "[1/3] Starting Hermes OneBot v11 Gateway (127.0.0.1:6199)..."
cd "$BASE_DIR"
nohup "$HERMES_PY" "$BASE_DIR/hermes_onebot_gateway.py" "$BASE_DIR/config.json" > "$LOG_DIR/hermes_gateway.log" 2>&1 < /dev/null &
echo $! > /tmp/hermes_gateway.pid

echo "[2/3] Waiting for OneBot Reverse WS port 6199..."
READY=0
for i in $(seq 1 30); do
    if "$BRIDGE_PY" -c "import socket; s=socket.create_connection(('127.0.0.1', 6199), 1); s.close()" 2>/dev/null; then
        READY=1
        echo "Port 6199 ready (${i}s)"
        break
    fi
    sleep 1
done
if [ "$READY" -ne 1 ]; then
    echo "[ERROR] Port 6199 not ready within 30s; check $LOG_DIR/hermes_gateway.log" >&2
    tail -n 40 "$LOG_DIR/hermes_gateway.log" >&2 || true
    exit 1
fi

echo "[3/3] Starting WeChat Linux OneBot Bridge..."
nohup "$BRIDGE_PY" "$BASE_DIR/wechat_onebot_bridge.py" "$BASE_DIR/config.json" > "$LOG_DIR/wxbridge.log" 2>&1 < /dev/null &
echo $! > /tmp/wxbridge.pid

sleep 3
echo "=== PROCESSES ==="
ps -ef | grep -E "PID|hermes_onebot_gateway|wechat_onebot_bridge|wechat" | grep -v grep || true
