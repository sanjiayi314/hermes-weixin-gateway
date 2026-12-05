#!/usr/bin/env bash
# 每 2 分钟由 wx-watchdog.timer 运行：检查微信是否在线，结果写到 health.json 给外部提醒用。
# - 微信进程没了：重启虚拟桌面和微信，截二维码，重启桥接（需要人扫码）
# - 微信在但只剩登录小窗：判定为掉线，截二维码
# - 桥接 active 但存活心跳停更：判定 pyatspi/D-Bus 假死，只重启桥接（绝不动已登录的微信）
# - 网关/桥接进程退出由 systemd 自动重启，这里只记录状态
# - 状态跳变且配置了 ALERT_WEBHOOK_URL（/etc/wechat-hermes/alert.env）时推送 JSON 告警
# 铁律：本脚本绝不杀微信进程，只用 pgrep -x wechat 做存在性检查。
BASE=/opt/wechat-hermes
HEALTH=$BASE/health.json
HEARTBEAT=$BASE/bridge_heartbeat.json
HB_STALE_S=300        # 心跳超过这么久没更新 => 轮询线程卡死
HB_GRACE_S=180        # 桥接启动后这么久仍没有本次启动以来的心跳 => 卡死
NO_WIN_STREAK_ALERT=2 # 连续这么多次看到 logged_in=false 才告警，过滤瞬时读空
export DISPLAY=:1 XDG_RUNTIME_DIR=/tmp/xdg_ubuntu DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/wx_dbus_sess TZ=Asia/Shanghai

now=$(date +%s)

# 上一份 health.json：取 prev_state 与无窗口连续计数；文件损坏/不存在时安全回退为空
read -r prev_state prev_streak < <(python3 - "$HEALTH" <<'PY' 2>/dev/null
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        d = json.load(f)
    state = "".join(str(d.get("state") or "").split()) or "-"
    streak = int(d.get("no_window_streak") or 0)
except Exception:
    state, streak = "-", 0
print(state, streak)
PY
)
[ "$prev_state" = "-" ] && prev_state=""
case "$prev_streak" in ''|*[!0-9]*) prev_streak=0 ;; esac
no_window_streak=0

state=ok
detail=""
add_detail() { detail="${detail:+$detail；}$1"; }

if ! pgrep -x wechat >/dev/null; then
    state=wechat_restarted_need_scan
    bash "$BASE/start_wx_vps.sh" >/tmp/wx_watchdog_start.log 2>&1 || true
    sudo systemctl restart wx-bridge.service || true
    add_detail "微信进程退出，已重启，请扫码：/tmp/wx_qr_crop.png"
else
    maxw=0
    for w in $(xdotool search --name "Weixin" 2>/dev/null); do
        g=$(xdotool getwindowgeometry "$w" 2>/dev/null | sed -n 's/.*Geometry: \([0-9]*\)x.*/\1/p')
        [ -n "$g" ] && [ "$g" -gt "$maxw" ] && maxw=$g
    done
    if [ "$maxw" -lt 700 ]; then
        state=logged_out
        scrot -o /tmp/wx_screen.png 2>/dev/null || true
        add_detail "微信像是掉线了（最大窗口宽 ${maxw}px），请扫码：/tmp/wx_screen.png"
    fi

    # ---- 桥接存活心跳：防 pyatspi/D-Bus 永久卡死 ----
    if systemctl is-active --quiet wx-bridge; then
        active_us=$(systemctl show -p ActiveEnterTimestampMonotonic --value wx-bridge.service 2>/dev/null)
        up_s=$(cut -d. -f1 /proc/uptime 2>/dev/null)
        case "$active_us" in ''|*[!0-9]*) active_us=0 ;; esac
        case "$up_s" in ''|*[!0-9]*) up_s=0 ;; esac
        if [ "$active_us" -gt 0 ] && [ "$up_s" -gt 0 ]; then
            svc_age=$(( up_s - active_us / 1000000 ))
            [ "$svc_age" -lt 0 ] && svc_age=0
            svc_start=$(( now - svc_age ))
        else
            # 拿不到启动时间：不做「启动后无心跳」判定，任何心跳都算本次启动的，只看是否过期
            svc_age=0
            svc_start=0
        fi

        hb_ts="" hb_win="" hb_login=""
        if [ -f "$HEARTBEAT" ]; then
            read -r hb_ts hb_win hb_login < <(python3 - "$HEARTBEAT" <<'PY' 2>/dev/null
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        d = json.load(f)
    print(int(d["ts"]), int(d.get("windows", 0)), 1 if d.get("logged_in") else 0)
except Exception:
    print("- - -")
PY
)
            case "$hb_ts" in ''|*[!0-9]*) hb_ts=$(stat -c %Y "$HEARTBEAT" 2>/dev/null || echo "") ;; esac
            case "$hb_ts" in ''|*[!0-9]*) hb_ts="" ;; esac
        fi

        hung=""
        if [ -z "$hb_ts" ] || [ "$hb_ts" -lt "$svc_start" ]; then
            # 本次启动以来还没写过心跳（含旧进程残留的过期文件），给启动留宽限期
            if [ "$svc_age" -ge "$HB_GRACE_S" ]; then
                hung="桥接已运行 ${svc_age}s 仍无本次启动的心跳"
            fi
        else
            hb_age=$(( now - hb_ts ))
            if [ "$hb_age" -gt "$HB_STALE_S" ]; then
                hung="桥接心跳已 ${hb_age}s 未更新"
            fi
        fi

        if [ -n "$hung" ]; then
            sudo systemctl restart wx-bridge.service || true
            [ "$state" = ok ] && state=bridge_hung_restarted
            add_detail "${hung}，判定 pyatspi/D-Bus 假死，已重启 wx-bridge"
        elif [ "$maxw" -ge 700 ] && [ -n "$hb_ts" ] && [ "$hb_login" = 0 ]; then
            # 心跳新鲜但轮询扫不到任何会话窗口：可能登录态异常/锁屏，只告警，不重启微信
            no_window_streak=$(( prev_streak + 1 ))
            if [ "$no_window_streak" -ge "$NO_WIN_STREAK_ALERT" ]; then
                [ "$state" = ok ] && state=bridge_no_chat_windows
                add_detail "桥接连续 ${no_window_streak} 次扫描到 0 个聊天窗口（logged_in=false），请检查微信登录态/锁屏"
            fi
        fi
    fi
fi

for svc in wx-hermes-gateway wx-bridge; do
    if ! systemctl is-active --quiet "$svc"; then
        [ "$state" = ok ] && state=service_down
        add_detail "$svc 没在运行"
    fi
done

ts_human=$(date '+%F %T')

# 用 json.dumps 安全写出（detail 含引号/反斜杠也不会写坏 JSON），再原子替换
if python3 - "$HEALTH.tmp" "$state" "$prev_state" "$detail" "$ts_human" "$no_window_streak" <<'PY'
import json, sys
path, state, prev_state, detail, ts, streak = sys.argv[1:7]
with open(path, "w", encoding="utf-8") as f:
    json.dump({"state": state, "prev_state": prev_state, "detail": detail, "time": ts,
               "no_window_streak": int(streak)}, f, ensure_ascii=False)
    f.write("\n")
PY
then
    mv -f "$HEALTH.tmp" "$HEALTH"
else
    rm -f "$HEALTH.tmp"
fi

# 状态跳变告警（首次运行且一切正常时不推送）；推送失败不影响脚本退出
if [ "$state" != "$prev_state" ] && [ -n "${ALERT_WEBHOOK_URL:-}" ] && { [ -n "$prev_state" ] || [ "$state" != ok ]; }; then
    payload=$(python3 -c 'import json,sys; print(json.dumps({"state": sys.argv[1], "prev_state": sys.argv[2], "detail": sys.argv[3], "time": sys.argv[4]}, ensure_ascii=False))' \
        "$state" "$prev_state" "$detail" "$ts_human" 2>/dev/null)
    if [ -n "$payload" ]; then
        printf '%s' "$payload" | curl -fsS -m 10 -X POST -H "Content-Type: application/json" \
            --data-binary @- "$ALERT_WEBHOOK_URL" >/dev/null 2>&1 \
            || echo "watchdog: alert webhook push failed (state=$state)" >&2
    fi
fi
exit 0
