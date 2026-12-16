#!/usr/bin/env bash
# One-click safe VPS update for wechat-hermes (gateway + bridge).
#
#   VPS_HOST=ubuntu@1.2.3.4 SSH_EXTRA_OPTS='-o "ProxyCommand=ssh -W %h:%p jump"' deploy/update_vps.sh
#
# Flow: upload allowlisted files to a private (mktemp, umask 077) staging dir -> run both test suites there
# (nothing in $VPS_BASE is touched if tests fail) -> backup tarball into $VPS_BASE/.backups (0700, newest 5
# kept) -> install -> restart gateway, then bridge ->
# wait for both services active + a NEW "connected to " line in logs/wxbridge.log -> auto-rollback
# from the backup on any failure.
#
# Invariants: never touches $VPS_BASE/config.json, never kills the WeChat process
# (pgrep -x wechat is informational only).
set -euo pipefail

VPS_HOST="${VPS_HOST:?set VPS_HOST=ubuntu@<your-vps-ip>}"
VPS_BASE="${VPS_BASE:-/opt/wechat-hermes}"
HERMES_VENV="${HERMES_VENV:-/opt/hermes-agent/.venv}"
SSH_EXTRA_OPTS="${SSH_EXTRA_OPTS:-}"
LOCAL_DIR="$(cd "$(dirname "$0")/.." && pwd)"

# SSH_EXTRA_OPTS is parsed with shell quoting rules so values with spaces (ProxyCommand) survive.
SSH_OPTS=()
if [ -n "$SSH_EXTRA_OPTS" ]; then
    eval "SSH_OPTS=($SSH_EXTRA_OPTS)"
fi
SSH_OPTS+=(-o BatchMode=yes -o ConnectTimeout=15)

rsh() { ssh "${SSH_OPTS[@]}" "$VPS_HOST" "$@"; }
# Run a stdin script remotely with safely quoted positional args.
rsh_script() { rsh "bash -s --$(printf ' %q' "$@")"; }
log() { printf '[update_vps] %s\n' "$*"; }
die() { printf '[update_vps] ERROR: %s\n' "$*" >&2; exit 1; }

# ---- 1. local files + remote preflight -------------------------------------------------------
REQUIRED=(
    hermes_onebot_gateway.py hermes_backend.py hermes_compat.py group_archive.py group_intelligence.py wechat_onebot_bridge.py
    wechat_linux_driver.py wechat_safe_guard.py test_bridge.py test_linux_driver.py test_wechat_safe_guard.py
    test_hermes_gateway.py test_hermes_compat.py test_harness_e2e.py test_group_archive.py test_group_intelligence.py
    dashboard_server.py dashboard_ui/index.html dashboard_ui/styles.css dashboard_ui/app.js test_dashboard.py
    scripts/import_astrbot_history.py scripts/distill_group_profile.py deploy/watchdog.sh deploy/backup.sh
)

# Uploaded to staging so the test suites can read them, but NEVER installed over production
# (test_group_intelligence statically checks deploy/install_services.sh).
STAGE_TEST_ONLY=(
    deploy/install_services.sh
)

FILES=()
for f in "${REQUIRED[@]}"; do
    [ -f "$LOCAL_DIR/$f" ] || die "missing local file: $f"
    FILES+=("$f")
done
UPLOAD=("${FILES[@]}")
for f in "${STAGE_TEST_ONLY[@]}"; do
    [ -f "$LOCAL_DIR/$f" ] || die "missing local file: $f"
    UPLOAD+=("$f")
done
log "local dir: $LOCAL_DIR (${#FILES[@]} files to install, ${#STAGE_TEST_ONLY[@]} staging-only)"

TS="$(date +%Y%m%d_%H%M%S)"
# Backups live under the app dir (0700), not world-listable /tmp: they contain config.json with tokens.
BACKUP="$VPS_BASE/.backups/wx_hermes_backup_$TS.tar.gz"

log "preflight on $VPS_HOST"
rsh_script "$VPS_BASE" "$HERMES_VENV" <<'EOF'
set -eu
umask 077
base="$1"; hvenv="$2"
[ -d "$base" ] || { echo "remote base dir $base not found" >&2; exit 1; }
[ -x "$base/.venv/bin/python" ] || { echo "bridge venv $base/.venv missing" >&2; exit 1; }
[ -x "$hvenv/bin/python" ] || { echo "hermes venv $hvenv missing" >&2; exit 1; }
pid=$(pgrep -x wechat | head -n1 || true)
echo "wechat pid: ${pid:-NOT RUNNING (informational only, not touched)}"
EOF

# ---- 2. upload to staging and test there ------------------------------------------------------
# Unpredictable, owner-only staging dir (no symlink/pre-creation games in shared /tmp).
STAGE="$(rsh 'umask 077; mktemp -d /tmp/wx_hermes_stage.XXXXXX' | tail -n 1)" || die "cannot create remote staging dir"
STAGE="${STAGE%$'\r'}"
case "$STAGE" in
    /tmp/wx_hermes_stage.??????) ;;
    *) die "unexpected remote staging dir: $STAGE" ;;
esac

log "uploading to $STAGE"
tar -C "$LOCAL_DIR" -czf - "${UPLOAD[@]}" | rsh "umask 077; tar -C '$STAGE' -xzf -"

log "running test suites in staging dir"
if ! rsh_script "$VPS_BASE" "$HERMES_VENV" "$STAGE" <<'EOF'
set -eu
umask 077
base="$1"; hvenv="$2"; stage="$3"
cd "$stage"
# Files checked out on Windows may carry CRLF; bash scripts must be LF.
sed -i 's/\r$//' deploy/watchdog.sh deploy/backup.sh deploy/install_services.sh
# Symlink live config.json read-only into staging so test_bridge's config schema test runs against production config.
[ -f "$base/config.json" ] && ln -sf "$base/config.json" "$stage/config.json"
echo "== bridge suite ($base/.venv)"
"$base/.venv/bin/python" -m unittest test_bridge test_linux_driver test_wechat_safe_guard -q
echo "== hermes suite ($hvenv)"
"$hvenv/bin/python" -m unittest test_hermes_gateway test_hermes_compat test_harness_e2e test_group_archive test_group_intelligence test_dashboard -q
EOF
then
    rsh "rm -rf '$STAGE'" || true
    die "tests failed on VPS; nothing was installed"
fi

# ---- 3. backup, install, restart, verify (rollback on failure) --------------------------------
log "installing (backup: $BACKUP)"
rsh_script "$VPS_BASE" "$STAGE" "$BACKUP" "${FILES[@]}" <<'EOF' || die "update failed (rolled back if install had started); see diagnostics above"
set -u
umask 077
base="$1"; stage="$2"; backup="$3"; shift 3
files=("$@")
log="$base/logs/wxbridge.log"
backup_dir="$(dirname "$backup")"

# Keep only the newest 5 backups (names are timestamped, so lexical order == age order).
prune_backups() {
    ls -1 "$backup_dir"/wx_hermes_backup_*.tar.gz 2>/dev/null | sort | head -n -5 | while IFS= read -r old; do
        rm -f -- "$old"
    done
}

dest_of() {
    case "$1" in
        deploy/watchdog.sh) echo "watchdog.sh" ;;
        deploy/backup.sh) echo "backup.sh" ;;
        *) echo "$1" ;;
    esac
}

restart_services() {
    sudo -n systemctl restart wx-hermes-gateway.service
    sleep 2
    sudo -n systemctl restart wx-bridge.service
}

diagnostics() {
    echo "---- diagnostics ----"
    systemctl --no-pager --lines=0 status wx-hermes-gateway.service wx-bridge.service 2>&1 | head -n 20 || true
    tail -n 20 "$log" 2>/dev/null | cut -c1-200 || true
    tail -n 20 "$base/logs/hermes_gateway.log" 2>/dev/null | cut -c1-200 || true
}

rollback() {
    echo "!! $1 -> rolling back from $backup"
    listed=$(tar -tzf "$backup" 2>/dev/null || true)
    for f in "${files[@]}"; do
        d=$(dest_of "$f")
        [ "$d" = "config.json" ] && continue
        if printf '%s\n' "$listed" | grep -qxF "./$d"; then
            tar -xzf "$backup" -C "$base" "./$d" || echo "restore failed: $d"
        else
            rm -f "$base/$d"   # file did not exist before this update
        fi
    done
    restart_services || echo "restart after rollback failed"
    diagnostics
    rm -rf "$stage"
    exit 1
}

# backup (config.json included in the tarball for reference, but never restored or overwritten)
mkdir -p "$backup_dir" && chmod 700 "$backup_dir" \
    || { echo "cannot create backup dir $backup_dir; aborting before any change" >&2; rm -rf "$stage"; exit 1; }
tar -C "$base" --exclude=./logs --exclude=./.venv --exclude=./.backups --exclude='__pycache__' -czf "$backup" . \
    || { echo "backup failed; aborting before any change" >&2; rm -f -- "$backup"; rm -rf "$stage"; exit 1; }
prune_backups

for f in "${files[@]}"; do
    d=$(dest_of "$f")
    [ "$d" = "config.json" ] && continue
    mkdir -p "$(dirname "$base/$d")" || rollback "mkdir for $d failed"
    cp -f "$stage/$f" "$base/$d.new" && mv -f "$base/$d.new" "$base/$d" || rollback "install of $d failed"
    # umask 077 would leave 0600 files; keep the usual modes explicitly.
    case "$d" in *.sh) chmod 755 "$base/$d" ;; *) chmod 644 "$base/$d" ;; esac
done

before=0
[ -f "$log" ] && before=$(wc -l < "$log")

restart_services || rollback "systemctl restart failed (is passwordless sudo allowed for both units?)"

ok=""
for _ in $(seq 1 30); do
    sleep 1
    systemctl is-active --quiet wx-hermes-gateway.service || continue
    systemctl is-active --quiet wx-bridge.service || continue
    [ -f "$log" ] || continue
    now=$(wc -l < "$log")
    start=$before
    [ "$now" -lt "$before" ] && start=0   # log was rotated/truncated (copytruncate)
    if tail -n +"$((start + 1))" "$log" | grep -q "connected to "; then
        ok=1
        break
    fi
done
[ -n "$ok" ] || rollback "services not healthy or no new 'connected to ' line within 30s"

rm -rf "$stage"
prune_backups
echo "== update OK"
echo "services: gateway=$(systemctl is-active wx-hermes-gateway.service) bridge=$(systemctl is-active wx-bridge.service)"
echo "wechat pid: $(pgrep -x wechat | head -n1 || echo none)"
for j in health.json bridge_heartbeat.json; do
    if [ -f "$base/$j" ]; then echo "$j: $(head -c 400 "$base/$j")"; else echo "$j: not found"; fi
done
echo "backup kept at $backup"
EOF
log "done"
