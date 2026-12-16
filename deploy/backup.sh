#!/usr/bin/env bash
# P0.5 加密异地备份：每日由 wx-backup.timer 触发（也可手动运行）。
#
#   deploy/backup.sh [--dry-run]
#
# 做什么
#   1. 用 SQLite 在线备份 API 给 wechat_group_archive.db / state.db 做一致性快照
#      （绝不 cp 正在写入的 WAL 库）：优先 `sqlite3 "$db" ".backup '$tmp_db'"`，
#      没有 sqlite3 命令行时退回 Python sqlite3.Connection.backup()；快照再做 PRAGMA quick_check。
#   2. 把 ~/.hermes 下的 SOUL.md memories presets skills cron config.yaml .env vertex_sa.json
#      dashboard_password wechat_gateway_state.json wechat_group_profiles 与 /opt/wechat-hermes/config.json
#      拷进临时暂存目录（缺失的跳过，不报错）。
#   3. 加密投递（绝不落明文归档）：
#        - /etc/wechat-hermes/backup.env 配了 RESTIC_REPOSITORY + RESTIC_PASSWORD（或 RESTIC_PASSWORD_FILE）
#          且装了 restic：restic backup → restic forget --keep-daily 30 --prune → 抽样 restic check --read-data-subset=5%
#        - 否则配了 BACKUP_PASSPHRASE（或 BACKUP_PASSPHRASE_FILE）：tar.gz 后 openssl enc -aes-256-cbc -pbkdf2 加密
#          写到 $BACKUP_DIR（默认 /var/backups/wechat-hermes，可指向挂载的异地盘），并做解密+tar 列表自检
#          解密：openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -pass file:口令文件 -in X.tar.gz.enc | tar xzf -
#        - 两者都没配：失败（ok=false），不会写明文备份。
#   4. 无论成功失败，原子写 /opt/wechat-hermes/backup_status.json
#      {ok, ts, mode, archive_bytes, error, verified, last_ok_ts, time}，供 watchdog / /doctor / Dashboard 读取。
#
# 明确不备份微信登录态（~/.xwechat、xwechat_files）：那是账号的登录凭据与聊天落盘，
# 体积大、含他人隐私，备份泄露等于账号被接管；换机/掉线本来就要重新扫码，没有备份价值。
#
# 密钥纪律：口令只通过环境变量 / 文件传给 restic、openssl，不出现在命令行参数、日志或状态 JSON 里。
#
# 可用环境变量（/etc/wechat-hermes/backup.env，建议 chmod 600 且属主为运行用户）：
#   RESTIC_REPOSITORY RESTIC_PASSWORD|RESTIC_PASSWORD_FILE  RESTIC_VERIFY=1  RESTIC_KEEP_DAILY=30
#   BACKUP_PASSPHRASE|BACKUP_PASSPHRASE_FILE  BACKUP_DIR  BACKUP_KEEP_DAYS=14
#   HERMES_HOME  BACKUP_BASE(默认 /opt/wechat-hermes)  BACKUP_TMPDIR(默认 /var/tmp)  BACKUP_STATUS_FILE
#   BACKUP_LOCK_FILE(默认 $BACKUP_BASE/.wx-backup.lock，不放 /tmp，避免他人预置符号链接)
#   --dry-run 绝不写状态文件（即使显式设置了 BACKUP_STATUS_FILE），避免假成功污染 last_ok_ts。
#   状态 JSON 的 error 只含结构化短错误码（如 restic_backup_failed_rc=1），原始 stderr 只进日志不进 JSON。
set -u -o pipefail
umask 077

BACKUP_ENV="${BACKUP_ENV:-/etc/wechat-hermes/backup.env}"
if [ -r "$BACKUP_ENV" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$BACKUP_ENV"
    set +a
fi

BASE="${BACKUP_BASE:-/opt/wechat-hermes}"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
STATUS_FILE="${BACKUP_STATUS_FILE:-$BASE/backup_status.json}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/wechat-hermes}"
BACKUP_KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
RESTIC_KEEP_DAILY="${RESTIC_KEEP_DAILY:-30}"
RESTIC_VERIFY="${RESTIC_VERIFY:-1}"
BACKUP_TMPDIR="${BACKUP_TMPDIR:-/var/tmp}"
PBKDF2_ITER=600000

DRY_RUN=0
case "${1:-}" in
    "") ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help) sed -n '2,/^set -u/{/^set -u/!p}' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "usage: $0 [--dry-run]" >&2; exit 2 ;;
esac

MODE="none"
ARCHIVE_BYTES=0
VERIFIED=0
ERR_MSG=""
STAGE=""

# 把消息里可能出现的口令与 URL 内嵌凭据抹掉
scrub() {
    local s="$1" secret
    for secret in "${RESTIC_PASSWORD:-}" "${BACKUP_PASSPHRASE:-}"; do
        [ -n "$secret" ] && s="${s//"$secret"/***}"
    done
    printf '%s' "$s" | sed -E 's#(://)[^/@[:space:]]+@#\1***@#g' | tr '\n' ' ' | cut -c1-300
}

write_status() {
    local ok="$1"
    python3 - "$STATUS_FILE" "$ok" "$(date +%s)" "$MODE" "$ARCHIVE_BYTES" "$ERR_MSG" "$VERIFIED" <<'PY' \
        || echo "backup: WARN cannot write status file" >&2
import json, os, sys, time
path, ok, ts, mode, size, err, verified = sys.argv[1:8]
prev = {}
try:
    with open(path, encoding="utf-8") as f:
        prev = json.load(f)
except Exception:
    pass
ts = int(ts)
ok_b = ok == "1"
doc = {
    "ok": ok_b,
    "ts": ts,
    "time": time.strftime("%F %T", time.localtime(ts)),
    "mode": mode,
    "archive_bytes": int(size or 0),
    "error": err[:300],
    "verified": verified == "1",
    "last_ok_ts": ts if ok_b else prev.get("last_ok_ts"),
}
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(doc, f, ensure_ascii=False)
    f.write("\n")
os.replace(tmp, path)
PY
}

on_exit() {
    local rc=$?
    trap - EXIT
    if [ "$rc" -ne 0 ] && [ -z "$ERR_MSG" ]; then
        ERR_MSG="unexpected exit code $rc"
    fi
    if [ -n "$STAGE" ] && [ -d "$STAGE" ]; then
        rm -rf -- "$STAGE"
    fi
    # dry-run 绝不写正式状态文件：它没有真正投递，写 ok=true 会伪造 last_ok_ts，掩盖真实备份缺失。
    if [ "$DRY_RUN" -eq 0 ]; then
        if [ "$rc" -eq 0 ] && [ -z "$ERR_MSG" ]; then
            write_status 1
        else
            write_status 0
        fi
    fi
    exit "$rc"
}

fail() {
    ERR_MSG="$(scrub "$1")"
    echo "backup: ERROR: $ERR_MSG" >&2
    exit 1
}

# 同一时间只允许一个备份在跑（拿不到锁不算失败，也不改状态文件）
# 锁文件放在属主私有目录（默认 $BASE），不放 /tmp：/tmp 下可被他人预置符号链接/占位。
if command -v flock >/dev/null 2>&1; then
    LOCK_FILE="${BACKUP_LOCK_FILE:-$BASE/.wx-backup.lock}"
    mkdir -p -- "$(dirname -- "$LOCK_FILE")" 2>/dev/null || true
    if [ -L "$LOCK_FILE" ]; then
        echo "backup: ERROR: lock file is a symlink, refusing: $LOCK_FILE" >&2
        exit 1
    fi
    if ! { exec 9>>"$LOCK_FILE"; } 2>/dev/null; then
        echo "backup: ERROR: cannot open lock file: $LOCK_FILE" >&2
        exit 1
    fi
    if ! flock -n 9; then
        echo "backup: another run in progress, skip"
        exit 0
    fi
fi
trap on_exit EXIT

# ---------- 暂存目录 ----------
mkdir -p "$BACKUP_TMPDIR" 2>/dev/null || true
STAGE="$(mktemp -d "$BACKUP_TMPDIR/wx-backup.XXXXXX")" || fail "cannot create staging dir under $BACKUP_TMPDIR"
chmod 700 "$STAGE"
PAYLOAD="$STAGE/payload"
mkdir -p "$PAYLOAD/hermes" "$PAYLOAD/opt-wechat-hermes"

# ---------- SQLite 在线一致性快照 ----------
snapshot_db() {
    local db="$1" name tmp_db
    name="$(basename "$db")"
    tmp_db="$PAYLOAD/hermes/$name"
    [ -f "$db" ] || { echo "backup: skip (missing) $name"; return 0; }
    if command -v sqlite3 >/dev/null 2>&1; then
        sqlite3 -cmd ".timeout 15000" "$db" ".backup '$tmp_db'" >/dev/null 2>&1 \
            || { ERR_MSG="sqlite3 .backup failed for $name"; return 1; }
    else
        python3 - "$db" "$tmp_db" <<'PY' >/dev/null 2>&1 \
            || { ERR_MSG="python sqlite3 backup failed for $name"; return 1; }
import sqlite3, sys
src = sqlite3.connect(sys.argv[1], timeout=15)
dst = sqlite3.connect(sys.argv[2])
try:
    src.backup(dst)
finally:
    dst.close()
    src.close()
PY
    fi
    local chk
    chk="$(python3 - "$tmp_db" <<'PY' 2>/dev/null
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
try:
    print(c.execute("PRAGMA quick_check").fetchone()[0])
finally:
    c.close()
PY
)"
    [ "$chk" = "ok" ] || { ERR_MSG="snapshot quick_check failed for $name"; return 1; }
    echo "backup: snapshot ok $name"
}

for db in "$HERMES_HOME/wechat_group_archive.db" "$HERMES_HOME/state.db"; do
    snapshot_db "$db" || fail "$ERR_MSG"
done

# ---------- 其余文件（存在才纳管）----------
for item in SOUL.md memories presets skills cron config.yaml .env vertex_sa.json \
            dashboard_password wechat_gateway_state.json wechat_group_profiles; do
    src="$HERMES_HOME/$item"
    if [ -e "$src" ]; then
        cp -a -- "$src" "$PAYLOAD/hermes/$item" || fail "copy failed: $item"
    fi
done
if [ -f "$BASE/config.json" ]; then
    cp -a -- "$BASE/config.json" "$PAYLOAD/opt-wechat-hermes/config.json" || fail "copy failed: config.json"
fi

# 防御：无论如何都不能把微信登录态带进备份。find 自身出错（权限/IO）必须终止备份，不能当作「没发现」放行。
if ! login_hits="$(find "$PAYLOAD" \( -name '.xwechat' -o -name 'xwechat_files' \) -print -quit 2>/dev/null)"; then
    fail "login_state_check_failed"
fi
if [ -n "$login_hits" ]; then
    fail "refusing to back up WeChat login state"
fi

PAYLOAD_BYTES="$(du -sb "$PAYLOAD" 2>/dev/null | cut -f1)"
PAYLOAD_BYTES="${PAYLOAD_BYTES:-0}"

# ---------- 加密投递 ----------
use_restic=0
if [ -n "${RESTIC_REPOSITORY:-}" ] && { [ -n "${RESTIC_PASSWORD:-}" ] || [ -n "${RESTIC_PASSWORD_FILE:-}" ]; } \
        && command -v restic >/dev/null 2>&1; then
    use_restic=1
fi

pass_args=()
if [ -n "${BACKUP_PASSPHRASE_FILE:-}" ]; then
    pass_args=(-pass "file:$BACKUP_PASSPHRASE_FILE")
elif [ -n "${BACKUP_PASSPHRASE:-}" ]; then
    export BACKUP_PASSPHRASE
    pass_args=(-pass env:BACKUP_PASSPHRASE)
fi

if [ "$DRY_RUN" -eq 1 ]; then
    MODE="dry-run"
    ARCHIVE_BYTES="$PAYLOAD_BYTES"
    if [ "$use_restic" -eq 1 ]; then
        via="restic"
    elif [ "${#pass_args[@]}" -gt 0 ]; then
        via="openssl"
    else
        via="NONE (a real run would fail: no encryption configured)"
    fi
    echo "backup: dry-run, would deliver via: $via"
    (cd "$PAYLOAD" && find . -mindepth 2 -maxdepth 3 -printf '  + %P\n' 2>/dev/null | sort | head -n 60)
    echo "backup: payload ${PAYLOAD_BYTES} bytes (not delivered)"
    exit 0
fi

if [ "$use_restic" -eq 1 ]; then
    MODE="restic"
    export RESTIC_REPOSITORY
    [ -n "${RESTIC_PASSWORD:-}" ] && export RESTIC_PASSWORD
    [ -n "${RESTIC_PASSWORD_FILE:-}" ] && export RESTIC_PASSWORD_FILE
    LOG="$STAGE/restic.log"
    # 状态 JSON 只记结构化短错误码；restic 的原始输出（可能含仓库地址/路径）只打到 stderr（journal）。
    restic_fail() {
        local rc="$1" what="$2"
        echo "backup: restic $what log tail: $(scrub "$(tail -n 3 "$LOG" 2>/dev/null)")" >&2
        fail "restic_${what}_failed_rc=$rc"
    }
    restic backup "$PAYLOAD" --json --tag wx-hermes --host "$(hostname)" >"$LOG" 2>&1 \
        || restic_fail "$?" backup
    ARCHIVE_BYTES="$(python3 - "$LOG" <<'PY' 2>/dev/null
import json, sys
added = 0
for line in open(sys.argv[1], encoding="utf-8", errors="replace"):
    try:
        d = json.loads(line)
    except ValueError:
        continue
    if isinstance(d, dict) and d.get("message_type") == "summary":
        added = int(d.get("data_added") or 0)
print(added)
PY
)"
    ARCHIVE_BYTES="${ARCHIVE_BYTES:-0}"
    # 暂存目录路径每次不同，必须按 host+tags 分组，keep-daily 才能跨天生效
    restic forget --group-by host,tags --tag wx-hermes --keep-daily "$RESTIC_KEEP_DAILY" --prune >"$LOG" 2>&1 \
        || restic_fail "$?" forget
    if [ "$RESTIC_VERIFY" = "1" ]; then
        restic check --read-data-subset=5% >"$LOG" 2>&1 \
            || restic_fail "$?" check
        VERIFIED=1
    fi
elif [ "${#pass_args[@]}" -gt 0 ]; then
    MODE="openssl"
    command -v openssl >/dev/null 2>&1 || fail "openssl not found"
    mkdir -p "$BACKUP_DIR" || fail "cannot create BACKUP_DIR"
    out="$BACKUP_DIR/wx-hermes-backup-$(date +%Y%m%d-%H%M%S).tar.gz.enc"
    tar -C "$PAYLOAD" -czf - . \
        | openssl enc -aes-256-cbc -pbkdf2 -iter "$PBKDF2_ITER" -salt "${pass_args[@]}" -out "$out.part" \
        || { rm -f -- "$out.part"; fail "openssl encrypt failed"; }
    mv -f -- "$out.part" "$out" || fail "cannot finalize archive"
    ARCHIVE_BYTES="$(stat -c %s "$out" 2>/dev/null || echo 0)"
    # 自检：能解密且 tar 能列出内容
    if openssl enc -d -aes-256-cbc -pbkdf2 -iter "$PBKDF2_ITER" "${pass_args[@]}" -in "$out" 2>/dev/null \
            | tar -tzf - >/dev/null 2>&1; then
        VERIFIED=1
    else
        fail "encrypted archive verification failed"
    fi
    case "$BACKUP_KEEP_DAYS" in ''|*[!0-9]*) BACKUP_KEEP_DAYS=14 ;; esac
    find "$BACKUP_DIR" -maxdepth 1 -type f -name 'wx-hermes-backup-*.tar.gz.enc' -mtime +"$BACKUP_KEEP_DAYS" -delete 2>/dev/null || true
else
    fail "no encryption configured (set RESTIC_REPOSITORY+RESTIC_PASSWORD with restic installed, or BACKUP_PASSPHRASE) in $BACKUP_ENV"
fi

echo "backup: done mode=$MODE bytes=$ARCHIVE_BYTES verified=$VERIFIED"
exit 0
