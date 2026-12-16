#!/usr/bin/env bash
# 安装开机自启 + 崩溃自动重启 + 看门狗 + 日志切分。需要 sudo。不会重启已登录的微信。
set -euo pipefail
BASE="${BASE:-/opt/wechat-hermes}"
U="${RUN_USER:-ubuntu}"
HOME_DIR="${RUN_HOME:-/home/$U}"
HERMES_VENV="${HERMES_VENV:-/opt/hermes-agent/.venv}"
XDG_DIR="${XDG_RUNTIME_DIR_WX:-/tmp/xdg_${U}}"
ENVS="Environment=TZ=Asia/Shanghai HERMES_HOME=${HOME_DIR}/.hermes DISPLAY=:1 XDG_RUNTIME_DIR=${XDG_DIR} DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/wx_dbus_sess QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 PYTHONUNBUFFERED=1"

# 备份 / 画像提炼定时器的开关：auto（默认）= 只有对应配置文件存在才启用；1 = 强制启用；0 = 关闭并停用
#   ENABLE_BACKUP   依据 /etc/wechat-hermes/backup.env（见 backup.env.example）
#   ENABLE_DISTILL  依据 /etc/wechat-hermes/distill.env（DISTILL_LLM_BASE_URL / DISTILL_LLM_MODEL / DISTILL_LLM_API_KEY）
ENABLE_BACKUP="${ENABLE_BACKUP:-auto}"
ENABLE_DISTILL="${ENABLE_DISTILL:-auto}"
CONF_DIR=/etc/wechat-hermes
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SRC_DIR/.." && pwd)"

# want <开关值> <配置文件>：返回 0 表示应启用
want() {
    case "$1" in
        1|yes|true|on) return 0 ;;
        0|no|false|off) return 1 ;;
        *) [ -f "$2" ] ;;
    esac
}

# 把仓库里的脚本装到 $BASE（源文件不存在就跳过，不报错）
install_file() { # <源> <目标> <权限>
    [ -f "$1" ] || { echo "skip (not in repo checkout): $1"; return 0; }
    sudo install -d -o "$U" -g "$U" "$(dirname "$2")"
    sudo install -m "$3" -o "$U" -g "$U" "$1" "$2"
}
install_file "$SRC_DIR/backup.sh" "$BASE/backup.sh" 755
install_file "$REPO_DIR/scripts/distill_group_profile.py" "$BASE/scripts/distill_group_profile.py" 644
install_file "$REPO_DIR/group_intelligence.py" "$BASE/group_intelligence.py" 644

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
# 内存紧张时让 OOM killer 先杀网关/桥接（会被 systemd 拉起），而不是不受 systemd 托管、要扫码才能恢复的 wechat
OOMScoreAdjust=300
MemoryMax=1200M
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
OOMScoreAdjust=300
MemoryMax=1200M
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
# 看门狗发现微信掉了会拉起 Xvfb/dbus/wechat：oneshot 退出时 systemd 默认（control-group）会把整个 cgroup 里
# 的子进程一并杀掉，这些刚拉起的进程会随之被杀。KillMode=process 只在停止时处理主进程，保住它们。
KillMode=process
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

# 看门狗重启桥接时要用 sudo，只放行这一条命令（最小权限）。
# 备份/画像提炼服务都以 $U 身份运行、不需要 sudo，所以这里不会也不应该再加任何条目。
echo "$U ALL=(root) NOPASSWD: /usr/bin/systemctl restart wx-bridge.service" | sudo tee /etc/sudoers.d/wx-watchdog >/dev/null
sudo chmod 440 /etc/sudoers.d/wx-watchdog
sudo visudo -cf /etc/sudoers.d/wx-watchdog

# needrestart（unattended-upgrades 凌晨升级库后会自动重启「受影响」服务）：wx-* 一律不重启，
# 否则网关/桥接会在半夜被误重启。0 = 不重启（升级后需要时由人手动重启）。
sudo install -d -m 755 /etc/needrestart/conf.d
sudo tee /etc/needrestart/conf.d/wx.conf >/dev/null <<'EOF'
# managed by wechat-hermes deploy/install_services.sh
$nrconf{override_rc}{qr(^wx-)} = 0;
EOF

# ---- 每日加密备份 / 每周群画像提炼：单元总是安装，是否启用见文件头开关 ----
sudo install -d -m 755 "$CONF_DIR"
sudo tee "$CONF_DIR/backup.env.example" >/dev/null <<'EOF'
# 复制为 /etc/wechat-hermes/backup.env，chmod 600，属主改为运行用户；这里不要提交真实密钥。
# 方案 A（推荐，异地）：restic
#RESTIC_REPOSITORY=sftp:user@host:/backups/wechat-hermes
#RESTIC_PASSWORD_FILE=/etc/wechat-hermes/restic.pass
#RESTIC_VERIFY=1
# 方案 B：openssl aes-256-cbc 加密归档到本地/挂载目录
#BACKUP_PASSPHRASE_FILE=/etc/wechat-hermes/backup.pass
#BACKUP_DIR=/var/backups/wechat-hermes
EOF
sudo tee "$CONF_DIR/distill.env.example" >/dev/null <<'EOF'
# 复制为 /etc/wechat-hermes/distill.env，chmod 600，属主改为运行用户。
# 只做无工具的单次 chat/completions 调用，请选便宜的小模型。
#DISTILL_LLM_BASE_URL=https://api.example.com/v1
#DISTILL_LLM_MODEL=your-small-model
#DISTILL_LLM_API_KEY=
EOF

sudo tee /etc/systemd/system/wx-backup.service >/dev/null <<EOF
[Unit]
Description=WeChat Hermes encrypted backup
ConditionPathExists=$CONF_DIR/backup.env

[Service]
Type=oneshot
User=$U
Environment=TZ=Asia/Shanghai HOME=${HOME_DIR} HERMES_HOME=${HOME_DIR}/.hermes
TimeoutStartSec=1800
Nice=10
IOSchedulingClass=idle
ExecStart=/bin/bash $BASE/backup.sh
EOF

sudo tee /etc/systemd/system/wx-backup.timer >/dev/null <<EOF
[Unit]
Description=Run WeChat Hermes backup daily at 04:30

[Timer]
# 显式带时区：不依赖服务器本机时区，避免 UTC 机器上跑到北京时间中午
OnCalendar=*-*-* 04:30:00 Asia/Shanghai
Persistent=true

[Install]
WantedBy=timers.target
EOF

sudo tee /etc/systemd/system/wx-distill.service >/dev/null <<EOF
[Unit]
Description=WeChat group profile distillation (offline, tool-less LLM call)
ConditionPathExists=$CONF_DIR/distill.env

[Service]
Type=oneshot
User=$U
Environment=TZ=Asia/Shanghai HOME=${HOME_DIR} HERMES_HOME=${HOME_DIR}/.hermes
EnvironmentFile=$CONF_DIR/distill.env
TimeoutStartSec=1800
Nice=15
ExecStart=$BASE/.venv/bin/python $BASE/scripts/distill_group_profile.py --hermes-home ${HOME_DIR}/.hermes
EOF

sudo tee /etc/systemd/system/wx-distill.timer >/dev/null <<EOF
[Unit]
Description=Distill WeChat group profiles every Sunday at 04:00

[Timer]
OnCalendar=Sun *-*-* 04:00:00 Asia/Shanghai
Persistent=true

[Install]
WantedBy=timers.target
EOF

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

# 可选定时器：auto 只在配置文件存在时启用；显式 0 才会停用已启用的；未启用时单元仍已安装，可随时手动启用
if want "$ENABLE_BACKUP" "$CONF_DIR/backup.env"; then
    sudo install -d -m 700 -o "$U" -g "$U" /var/backups/wechat-hermes
    sudo systemctl enable --now wx-backup.timer
elif [ "$ENABLE_BACKUP" = 0 ]; then
    sudo systemctl disable --now wx-backup.timer || true
else
    echo "wx-backup.timer 未启用：创建 $CONF_DIR/backup.env（参考 backup.env.example）后重跑本脚本，或 ENABLE_BACKUP=1"
fi
if want "$ENABLE_DISTILL" "$CONF_DIR/distill.env"; then
    sudo systemctl enable --now wx-distill.timer
elif [ "$ENABLE_DISTILL" = 0 ]; then
    sudo systemctl disable --now wx-distill.timer || true
else
    echo "wx-distill.timer 未启用：创建 $CONF_DIR/distill.env（参考 distill.env.example）后重跑本脚本，或 ENABLE_DISTILL=1"
fi
sleep 6
systemctl is-active wx-hermes-gateway wx-bridge wx-watchdog.timer
pgrep -x wechat | head -n1
tail -n 2 $BASE/logs/wxbridge.log | cut -c1-160
