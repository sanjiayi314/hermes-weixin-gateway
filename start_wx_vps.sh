#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="${BASE_DIR:-/opt/wechat-hermes}"
export TZ="${TZ:-Asia/Shanghai}"
export DISPLAY="${DISPLAY:-:1}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/xdg_${USER:-ubuntu}}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=/tmp/wx_dbus_sess}"
export QT_LINUX_ACCESSIBILITY_ALWAYS_ON="1"
export LIBGL_ALWAYS_SOFTWARE="1"

pkill -9 Xvfb 2>/dev/null || true
pkill -9 wechat 2>/dev/null || true
pkill -9 openbox 2>/dev/null || true
pkill -9 x11vnc 2>/dev/null || true
pkill -9 at-spi-bus-launcher 2>/dev/null || true
pkill -9 at-spi2-registryd 2>/dev/null || true
pkill -9 -f "wx_dbus_sess|sess_tcp\.conf|a11y_tcp\.conf|a11y_bridge\.py" 2>/dev/null || true
rm -f /tmp/.X1-lock /tmp/wx_dbus_sess
mkdir -p "$XDG_RUNTIME_DIR"
chmod 700 "$XDG_RUNTIME_DIR"

dbus-daemon --session --address="$DBUS_SESSION_BUS_ADDRESS" --fork --nopidfile

nohup Xvfb :1 -screen 0 1280x900x24 </dev/null >/tmp/xvfb.log 2>&1 &
sleep 1
nohup openbox </dev/null >/tmp/ob.log 2>&1 &
sleep 1
nohup /usr/libexec/at-spi-bus-launcher --launch-immediately </dev/null >/tmp/a11y_launcher.log 2>&1 &
sleep 2
nohup x11vnc -display :1 -localhost -forever -nopw -quiet </dev/null >/tmp/vnc.log 2>&1 &
nohup wechat </dev/null >/tmp/wechat.log 2>&1 &

for i in $(seq 1 25); do
    sleep 1
    if xdotool search --onlyvisible --name "Weixin" >/dev/null 2>&1; then
        sleep 2
        break
    fi
done

DISPLAY="$DISPLAY" scrot -o /tmp/wx_screen.png
"$BASE_DIR/.venv/bin/python" - <<'PY'
from PIL import Image
im = Image.open("/tmp/wx_screen.png")
im.crop((440, 200, 840, 700)).save("/tmp/wx_qr_crop.png")
print("WX_SCREEN_READY")
PY
