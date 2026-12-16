#!/usr/bin/env bash
# 每 2 分钟由 wx-watchdog.timer 运行：检查微信是否在线，结果写到 health.json 给外部提醒用。
# - 微信进程没了：重启虚拟桌面和微信，截二维码，重启桥接（需要人扫码）
# - 微信在但只剩登录小窗：判定为掉线，截二维码
# - 桥接 active 但存活心跳停更：判定 pyatspi/D-Bus 假死，只重启桥接（绝不动已登录的微信）
# - 网关/桥接进程退出由 systemd 自动重启，这里只记录状态
# - 状态跳变且配置了 ALERT_WEBHOOK_URL（/etc/wechat-hermes/alert.env）时推送 JSON 告警
# - 微信进程组总 RSS 超过 WECHAT_RSS_WARN_MB（默认 2560）：只告警，不杀不重启微信
# - at-spi2-registryd 消失或 CPU/内存异常：只告警（pyatspi 依赖它）
# - backup_status.json 显示最近备份失败或超过 36 小时未成功：告警并带上提示
# - 配置 DAILY_HEARTBEAT_HOUR=09（alert.env）时，每天该小时内发一条「看门狗存活」验证 webhook 通畅
# - webhook URL（含 token）只写进 0600 的临时 curl 配置文件，绝不出现在命令行参数（ps 可见）里
# 铁律：本脚本绝不杀微信进程，只用 pgrep -x wechat 做存在性检查。
BASE="${BASE:-/opt/wechat-hermes}"
HEALTH=$BASE/health.json
HEARTBEAT=$BASE/bridge_heartbeat.json
BACKUP_STATUS=$BASE/backup_status.json
HEARTBEAT_MARK=$BASE/.watchdog_heartbeat_date
HB_STALE_S=300        # 心跳超过这么久没更新 => 轮询线程卡死
HB_GRACE_S=180        # 桥接启动后这么久仍没有本次启动以来的心跳 => 卡死
NO_WIN_STREAK_ALERT=2 # 连续这么多次看到 logged_in=false 才告警，过滤瞬时读空
WECHAT_RSS_WARN_MB=${WECHAT_RSS_WARN_MB:-2560}   # 微信进程组总 RSS 告警线（MB）
ATSPI_CPU_WARN=${ATSPI_CPU_WARN:-50}             # at-spi2-registryd CPU% 告警线（ps 的生命周期平均值）
ATSPI_RSS_WARN_MB=${ATSPI_RSS_WARN_MB:-300}      # at-spi2-registryd RSS 告警线（MB）
BACKUP_STALE_H=${BACKUP_STALE_H:-36}             # 超过这么多小时没有成功备份 => 告警
DAILY_HEARTBEAT_HOUR=${DAILY_HEARTBEAT_HOUR:-}   # 如 09：每天该小时发一条存活通知；留空关闭
XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/xdg_${USER:-ubuntu}}"
export DISPLAY=:1 XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/wx_dbus_sess TZ=Asia/Shanghai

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
wechat_up=0
wx_rss_mb=0
add_detail() { detail="${detail:+$detail；}$1"; }
is_uint() { case "$1" in ''|*[!0-9]*) return 1 ;; *) return 0 ;; esac; }
is_uint "$WECHAT_RSS_WARN_MB" || WECHAT_RSS_WARN_MB=2560
is_uint "$ATSPI_RSS_WARN_MB" || ATSPI_RSS_WARN_MB=300
is_uint "$BACKUP_STALE_H" || BACKUP_STALE_H=36

if ! pgrep -x wechat >/dev/null; then
    state=wechat_restarted_need_scan
    bash "$BASE/start_wx_vps.sh" >/tmp/wx_watchdog_start.log 2>&1 || true
    sudo systemctl restart wx-bridge.service || true
    add_detail "微信进程退出，已重启，请扫码：/tmp/wx_qr_crop.png"
else
    wechat_up=1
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

    # ---- 微信进程组总 RSS：只告警，绝不杀/重启微信（给人留出 OOM 之前的处理时间）----
    wx_pid=$(pgrep -xo wechat 2>/dev/null)
    wx_pgid=""
    [ -n "$wx_pid" ] && wx_pgid=$(ps -o pgid= -p "$wx_pid" 2>/dev/null | tr -d ' ')
    is_uint "$wx_pgid" || wx_pgid=0
    wx_rss_mb=$(ps -eo pgid=,rss=,comm= 2>/dev/null | awk -v pg="$wx_pgid" '
        { c = tolower($3) }
        ((pg > 1 && $1 == pg) || c ~ /wechat|weixin/) { sum += $2 }
        END { printf "%d", sum / 1024 }')
    is_uint "$wx_rss_mb" || wx_rss_mb=0
    if [ "$wx_rss_mb" -gt "$WECHAT_RSS_WARN_MB" ]; then
        [ "$state" = ok ] && state=wechat_rss_high
        add_detail "微信进程组总内存 ${wx_rss_mb}MB 超过 ${WECHAT_RSS_WARN_MB}MB（仅告警，不会杀或重启微信，请择机处理）"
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

# ---- at-spi2-registryd：pyatspi 读微信界面全靠它。只告警，不重启（它由 D-Bus 按需拉起，桥接重启即可恢复）----
if [ "$wechat_up" = 1 ]; then
    atspi_pid=$(pgrep -fo '[a]t-spi2-registryd' 2>/dev/null)
    if [ -z "$atspi_pid" ]; then
        [ "$state" = ok ] && state=atspi_down
        add_detail "at-spi2-registryd 没在运行（桥接读不到微信界面）"
    else
        read -r atspi_cpu atspi_rss_kb < <(ps -o %cpu=,rss= -p "$atspi_pid" 2>/dev/null)
        atspi_rss_mb=$(( ${atspi_rss_kb:-0} / 1024 ))
        # ps 的 %cpu 是进程生命周期平均值：持续打满时才会越过阈值，瞬时尖峰不会误报
        if awk -v c="${atspi_cpu:-0}" -v t="$ATSPI_CPU_WARN" 'BEGIN { exit !(c + 0 > t + 0) }' \
            || [ "$atspi_rss_mb" -gt "$ATSPI_RSS_WARN_MB" ]; then
            [ "$state" = ok ] && state=atspi_high_load
            add_detail "at-spi2-registryd 占用异常（CPU ${atspi_cpu:-?}% / 内存 ${atspi_rss_mb}MB）"
        fi
    fi
fi

# ---- 备份状态：最近一次失败，或超过 BACKUP_STALE_H 小时没有成功 => 告警并附提示（文件不存在 = 未启用备份，静默）----
backup_msg=$(python3 - "$BACKUP_STATUS" "$now" "$BACKUP_STALE_H" <<'PY' 2>/dev/null
import json, sys
path, now, stale_h = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
try:
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
except FileNotFoundError:
    sys.exit(0)
except Exception:
    print("backup_status.json 无法解析")
    sys.exit(0)
if not isinstance(d, dict):
    print("backup_status.json 格式异常")
    sys.exit(0)
err = " ".join(str(d.get("error") or "").split())[:120]
ts = d.get("last_ok_ts") if d.get("ok") is not True else d.get("ts")
age_h = (now - int(ts)) / 3600.0 if isinstance(ts, (int, float)) else None
if d.get("ok") is not True:
    since = f"，距上次成功 {age_h:.0f} 小时" if age_h is not None else ""
    print(f"最近一次备份失败{since}：{err or '未知原因'}")
elif age_h is not None and age_h > stale_h:
    print(f"备份已 {age_h:.0f} 小时没有成功（阈值 {stale_h:.0f} 小时），请检查 wx-backup.timer")
PY
)
if [ -n "$backup_msg" ]; then
    [ "$state" = ok ] && state=backup_stale
    add_detail "$backup_msg"
fi

ts_human=$(date '+%F %T')

# 用 json.dumps 安全写出（detail 含引号/反斜杠也不会写坏 JSON），再原子替换
if python3 - "$HEALTH.tmp" "$state" "$prev_state" "$detail" "$ts_human" "$no_window_streak" "$wx_rss_mb" <<'PY'
import json, sys
path, state, prev_state, detail, ts, streak, rss_mb = sys.argv[1:8]
with open(path, "w", encoding="utf-8") as f:
    json.dump({"state": state, "prev_state": prev_state, "detail": detail, "time": ts,
               "no_window_streak": int(streak), "wechat_rss_mb": int(rss_mb)}, f, ensure_ascii=False)
    f.write("\n")
PY
then
    mv -f "$HEALTH.tmp" "$HEALTH"
else
    rm -f "$HEALTH.tmp"
fi

# 推送 webhook：参数 state prev_state detail time [heartbeat]；失败返回非 0，不影响脚本退出
push_webhook() {
    local payload
    payload=$(python3 -c 'import json,sys; d={"state": sys.argv[1], "prev_state": sys.argv[2], "detail": sys.argv[3], "time": sys.argv[4]}
if len(sys.argv) > 5: d["heartbeat"] = True
print(json.dumps(d, ensure_ascii=False))' "$@" 2>/dev/null)
    [ -n "$payload" ] || return 1
    # URL 里常带 token：绝不放进 curl 命令行参数（任何本机用户都能用 ps 看到），改写入 0600 临时配置文件。
    # URL 含换行会注入额外的 curl 配置项，直接拒绝。
    case "$ALERT_WEBHOOK_URL" in *$'\n'*|*$'\r'*) return 1 ;; esac
    local curl_cfg rc
    curl_cfg="$(mktemp "${TMPDIR:-/tmp}/wx_curl.XXXXXX")" || return 1
    chmod 600 "$curl_cfg" 2>/dev/null || true
    printf 'url = "%s"\n' "$(printf '%s' "$ALERT_WEBHOOK_URL" | sed 's/\\/\\\\/g; s/"/\\"/g')" >"$curl_cfg"
    printf '%s' "$payload" | curl -fsS -m 10 -X POST -H "Content-Type: application/json" \
        --data-binary @- --config "$curl_cfg" >/dev/null 2>&1
    rc=$?
    rm -f -- "$curl_cfg"
    return "$rc"
}

# 状态跳变告警（首次运行且一切正常时不推送）
if [ "$state" != "$prev_state" ] && [ -n "${ALERT_WEBHOOK_URL:-}" ] && { [ -n "$prev_state" ] || [ "$state" != ok ]; }; then
    push_webhook "$state" "$prev_state" "$detail" "$ts_human" \
        || echo "watchdog: alert webhook push failed (state=$state)" >&2
fi

# 每日心跳：DAILY_HEARTBEAT_HOUR 指定的小时内，当天第一次成功推送后写标记；推送失败则下个周期重试
if [ -n "$DAILY_HEARTBEAT_HOUR" ] && [ -n "${ALERT_WEBHOOK_URL:-}" ]; then
    case "$DAILY_HEARTBEAT_HOUR" in
        [0-9]|[0-9][0-9])
            hb_hour=$(( 10#$DAILY_HEARTBEAT_HOUR ))
            cur_hour=$(( 10#$(date +%H) ))
            today=$(date +%F)
            if [ "$hb_hour" -le 23 ] && [ "$cur_hour" -eq "$hb_hour" ] \
                && [ "$(cat "$HEARTBEAT_MARK" 2>/dev/null)" != "$today" ]; then
                if push_webhook "$state" "$prev_state" "看门狗存活（每日心跳），当前状态 ${state}${detail:+：$detail}" "$ts_human" heartbeat; then
                    printf '%s\n' "$today" > "$HEARTBEAT_MARK" 2>/dev/null || true
                else
                    echo "watchdog: daily heartbeat webhook push failed" >&2
                fi
            fi
            ;;
        *) echo "watchdog: ignore invalid DAILY_HEARTBEAT_HOUR=$DAILY_HEARTBEAT_HOUR" >&2 ;;
    esac
fi
exit 0
