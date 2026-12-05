#!/usr/bin/env bash
# 安装开机自启 + 崩溃自动重启 + 看门狗 + 日志切分。需要 sudo。不会重启已登录的微信。
set -euo pipefail
BASE="${BASE:-/opt/wechat-hermes}"
U="${RUN_USER:-ubuntu}"
HOME_DIR="${RUN_HOME:-/home/$U}"
HERMES_VENV="${HERMES_VENV:-/opt/hermes-agent/.venv}"
XDG_DIR="${XDG_RUNTIME_DIR_WX:-/tmp/xdg_${U}}"
ENVS="Environment=TZ=Asia/Shanghai HERMES_HOME=${HOME_DIR}/.hermes DISPLAY=:1 XDG_RUNTIME_DIR=${XDG_DIR} DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/wx_dbus_sess QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 PYTHONUNBUFFERED=1"

sudo tee /etc/systemd/system/wx-hermes-gateway.service >/dev/null <<EOF
[Unit]
Description=Hermes OneBot gateway for WeChat bot
After=network-online.target

[Service]
User=$U
WorkingDirectory=$BASE
$ENVS
ExecStart=$HERMES_VENV/bin/python $BASE/hermes_onebot_gateway.py $BASE/config.json
Restart=always
RestartSec=5
StandardOutput=append:$BASE/logs/hermes_gateway.log
StandardError=append:$BASE/logs/hermes_gateway.log

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/wx-bridge.service >/dev/null <<EOF
[Unit]
Description=WeChat desktop OneBot bridge
After=wx-hermes-gateway.service

[Service]
User=$U
WorkingDirectory=$BASE
$ENVS
ExecStart=$BASE/.venv/bin/python $BASE/wechat_onebot_bridge.py $BASE/config.json
Restart=always
RestartSec=5
StandardOutput=append:$BASE/logs/wxbridge.log
StandardError=append:$BASE/logs/wxbridge.log

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/wx-watchdog.service >/dev/null <<EOF
[Unit]
Description=WeChat bot health watchdog

[Service]
Type=oneshot
User=$U
EnvironmentFile=-/etc/wechat-hermes/alert.env
ExecStart=/bin/bash $BASE/watchdog.sh
EOF

sudo tee /etc/systemd/system/wx-watchdog.timer >/dev/null <<EOF
[Unit]
Description=Run WeChat bot watchdog every 2 minutes

[Timer]
OnBootSec=3min
OnUnitActiveSec=2min

[Install]
WantedBy=timers.target
EOF

# 看门狗重启桥接时要用 sudo，只放行这一条命令
echo "$U ALL=(root) NOPASSWD: /usr/bin/systemctl restart wx-bridge.service" | sudo tee /etc/sudoers.d/wx-watchdog >/dev/null
sudo chmod 440 /etc/sudoers.d/wx-watchdog
sudo visudo -cf /etc/sudoers.d/wx-watchdog

sudo tee /etc/logrotate.d/wechat-hermes >/dev/null <<EOF
$BASE/logs/*.log $HOME_DIR/.hermes/logs/*.log {
    su $U $U
    daily
    maxsize 20M
    rotate 7
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
}
EOF
sudo logrotate -d /etc/logrotate.d/wechat-hermes 2>&1 | grep -i -e error -e "rotating pattern" | head -n 5

# 换成 systemd 托管：先停掉手动启动的网关和桥接（微信不动）
pkill -f "[h]ermes_onebot_gateway.py" || true
pkill -f "[w]echat_onebot_bridge.py" || true
sleep 1
sudo systemctl daemon-reload
sudo systemctl enable --now wx-hermes-gateway.service
sleep 3
sudo systemctl enable --now wx-bridge.service wx-watchdog.timer
sleep 6
systemctl is-active wx-hermes-gateway wx-bridge wx-watchdog.timer
pgrep -x wechat | head -n1
tail -n 2 $BASE/logs/wxbridge.log | cut -c1-160
