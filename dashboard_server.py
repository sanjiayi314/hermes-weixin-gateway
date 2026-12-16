#!/usr/bin/env python3
"""
嵌入式 Web 管理面板（Dashboard）
================================

与 ``HermesOneBotGateway`` 运行在同一个 asyncio 事件循环里的 ``aiohttp.web`` 服务，默认只监听
``127.0.0.1:6185`` 且必须密码登录。前端是 ``dashboard_ui/`` 下零构建、零 CDN 的静态文件。

安全要点：
- 密码：config ``dashboard.password``（明文或 ``sha256:<hex>``）> 环境变量 ``WX_DASHBOARD_PASSWORD``
  > 自动生成并原子写入 ``<hermes_home>/dashboard_password``（0600）；日志里绝不出现明文；
- 非回环地址必须配置 >= 12 位的显式密码（或 sha256 哈希），否则强制回落到 127.0.0.1；
- 登录失败按客户端 IP 滑动窗口限流（60s 内 5 次 -> 429）；
- 服务端内存会话 + HttpOnly / SameSite=Lax Cookie + 每会话 CSRF Token（所有写操作必须带 ``X-CSRF-Token``）；
- Fetch Metadata 在鉴权之前拦截跨站请求；HTML 每次响应生成新的 CSP nonce，全站加固安全响应头；
- 文档编辑只允许 SOUL.md / MEMORY.md / USER.md 三个固定文件，日志查看只允许两个固定来源并脱敏。
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import fnmatch
import functools
import hashlib
import hmac
import importlib
import json
import logging
import math
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Union
from urllib.parse import urlparse

try:
    from aiohttp import web
except ImportError:  # 精简环境没装 aiohttp：网关照常运行，只是没有面板
    web = None  # type: ignore[assignment]

log = logging.getLogger("dashboard_server")

try:
    from group_intelligence import sanitize_profile_text as _sanitize_profile_text
except Exception:  # pragma: no cover - 精简环境缺少 group_intelligence：退化为最小转义，绝不原样回显
    def _sanitize_profile_text(text: str) -> str:  # type: ignore[misc]
        return str(text or "").replace("<", "＜").replace(">", "＞")

UI_DIR = Path(__file__).resolve().parent / "dashboard_ui"
COOKIE_NAME = "wx_dash_session"
CSRF_HEADER = "X-CSRF-Token"
NONCE_PLACEHOLDER = "__CSP_NONCE__"
PASSWORD_ENV = "WX_DASHBOARD_PASSWORD"
PASSWORD_FILENAME = "dashboard_password"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 6185
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
STRONG_PASSWORD_MIN_LEN = 12
MAX_SESSIONS = 64
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_S = 60.0
LOGIN_TRACKED_IPS = 4096
MAX_DOC_BYTES = 262144
MAX_LOG_LINES = 500
MAX_LOG_BYTES = 128 * 1024
MAX_QR_BYTES = 5 * 1024 * 1024
CLIENT_MAX_BODY = 2 * 1024 * 1024   # 文档上限 256KB，JSON 转义后可能膨胀，留足余量

STATIC_FILES: dict[str, str] = {
    "styles.css": "text/css",
    "app.js": "text/javascript",
}

# 严格白名单：key -> 相对 hermes_home 的固定路径，其他任何 key 一律 404
DOC_FILES: dict[str, tuple[str, ...]] = {
    "soul": ("SOUL.md",),
    "memory": ("memories", "MEMORY.md"),
    "user": ("memories", "USER.md"),
}

DEFAULT_LOG_FILES: dict[str, str] = {
    "gateway": "logs/hermes_gateway.log",
    "bridge": "logs/wxbridge.log",
}

NEED_SCAN_STATES = ("logged_out", "wechat_restarted_need_scan")
QR_NAME_PATTERN = "wx*qr*.png"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

HTML_CSP = (
    "default-src 'self'; script-src 'nonce-{nonce}' 'strict-dynamic' 'report-sample'; style-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
    "frame-ancestors 'none'; form-action 'self'"
)
NON_HTML_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"

COMMON_SECURITY_HEADERS: dict[str, str] = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin-allow-popups",
    "Permissions-Policy": "camera=(), geolocation=(), microphone=()",
}
FETCH_METADATA_VARY = ("Sec-Fetch-Dest", "Sec-Fetch-Mode", "Sec-Fetch-Site")

_SECRET_KEY_RE = re.compile(r"(?i)(password|passwd|secret|token|api[_-]?key|credential|private)")

# 日志脱敏：顺序有意义（先整段 Bearer / 已知密钥格式，再 key=value）
_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [REDACTED]"),
    (re.compile(r"AIza[A-Za-z0-9_-]{20,}"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bya29\.[A-Za-z0-9._-]{20,}"), "[REDACTED_OAUTH_TOKEN]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"), "[REDACTED_PRIVATE_KEY]"),
    (
        re.compile(
            r"(?i)([A-Za-z0-9_-]*(?:password|passwd|token|secret|api[_-]?key)[A-Za-z0-9_-]*)"
            r"(\s*[\"']?\s*[:=]\s*[\"']?)([^\s\"',;&}]+)"
        ),
        r"\1\2[REDACTED]",
    ),
)


def redact_secrets(line: str) -> str:
    out = str(line or "")
    for pattern, repl in _REDACTIONS:
        out = pattern.sub(repl, out)
    return out


class ApiError(Exception):
    """处理函数里抛出即可：中间件统一转成 ``{"ok": false, "error": ...}``。"""

    def __init__(self, status: int, message: str, headers: Optional[Mapping[str, str]] = None) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)
        self.headers = dict(headers or {})


def _json_dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False)


def is_loopback_host(host: str) -> bool:
    return str(host or "").strip().lower().strip("[]") in LOOPBACK_HOSTS


def _atomic_write_bytes(path: Path, data: bytes, *, mode: Optional[int] = None) -> None:
    """tmp + fsync + os.replace；``mode`` 为 None 时沿用已存在文件的权限位（POSIX）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    keep_mode: Optional[int] = mode
    if keep_mode is None and os.name == "posix":
        with contextlib.suppress(OSError):
            keep_mode = path.stat().st_mode & 0o777
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(data)
            fp.flush()
            with contextlib.suppress(OSError):
                os.fsync(fp.fileno())
        if os.name == "posix" and keep_mode is not None:
            os.chmod(tmp, keep_mode)
        os.replace(tmp, path)
        tmp = ""
    finally:
        if tmp:
            with contextlib.suppress(OSError):
                os.remove(tmp)


def _text_preview(content: Any, cap: int = 120) -> str:
    if isinstance(content, list):
        parts = [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        text = " ".join(p for p in parts if p) or "[多模态消息]"
    else:
        text = str(content or "")
    text = " ".join(text.split())
    return text if len(text) <= cap else text[: cap - 1] + "…"


def _safe_scalar_map(raw: Any) -> dict[str, Any]:
    """只保留非敏感键的标量 / 标量列表，用于只读配置摘要。"""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in raw.items():
        key = str(k)
        if _SECRET_KEY_RE.search(key):
            continue
        if isinstance(v, (bool, int, float, str)) or v is None:
            out[key] = v
        elif isinstance(v, (list, tuple)) and all(isinstance(x, (bool, int, float, str)) for x in v):
            out[key] = list(v)
    return out


_TELEMETRY_SECRET_KEY_RE = re.compile(r"(?i)(password|passwd|secret|token|api[_-]?key|credential|private[_-]?key)")


def _sanitize_tree(value: Any, depth: int = 0) -> Any:
    """遥测数据的递归脱敏：丢弃敏感键、字符串过 ``redact_secrets``、限制深度 / 列表长度 / 字符串长度。"""
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return redact_secrets(value)[:500]
    if depth >= 5:
        return None
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in list(value.items())[:100]:
            key = str(k)
            if _TELEMETRY_SECRET_KEY_RE.search(key):
                continue
            out[key] = _sanitize_tree(v, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_tree(x, depth + 1) for x in list(value)[:100]]
    return None


GROUP_ID_RE = re.compile(r"[1-9][0-9]{0,19}")
GROUP_PROFILE_MAX_INPUT_CHARS = 16384
GROUP_PROFILE_DEFAULT_MAX_BYTES = 1500


class DashboardServer:
    """绑定在网关事件循环上的管理面板；``gateway`` 只按鸭子类型访问，不反向 import 网关模块。"""

    def __init__(
        self,
        gateway: Any,
        config: Optional[Mapping[str, Any]] = None,
        *,
        hermes_home: Optional[Union[str, Path]] = None,
        base_dir: Optional[Union[str, Path]] = None,
        env: Optional[Mapping[str, str]] = None,
        clock: Callable[[], float] = time.monotonic,
        cron_module: Optional[Any] = None,
        ui_dir: Optional[Union[str, Path]] = None,
        qr_tmp_dir: Union[str, Path] = "/tmp",
    ) -> None:
        self.gw = gateway
        cfg = dict(config or {}) if isinstance(config, Mapping) else {}
        self.config = cfg
        self.hermes_home = Path(hermes_home) if hermes_home else Path(gateway.config_mgr.home)
        self.base_dir = Path(base_dir) if base_dir else Path(getattr(gateway, "base_dir", None) or os.getcwd())
        self._env = os.environ if env is None else env
        self._clock = clock
        self._cron_module = cron_module
        self.ui_dir = Path(ui_dir) if ui_dir else UI_DIR
        self.qr_tmp_dir = str(qr_tmp_dir)

        self.requested_host = str(cfg.get("host") or DEFAULT_HOST).strip() or DEFAULT_HOST
        self.host = self.requested_host
        try:
            port = int(cfg.get("port", DEFAULT_PORT))
        except (TypeError, ValueError):
            port = DEFAULT_PORT
        self.port = port if 0 <= port <= 65535 else DEFAULT_PORT
        try:
            ttl_h = float(cfg.get("session_ttl_hours", 24))
        except (TypeError, ValueError):
            ttl_h = 24.0
        self.session_ttl_s = max(60.0, min(ttl_h if math.isfinite(ttl_h) else 24.0, 24.0 * 30) * 3600.0)
        raw_logs = cfg.get("log_files") if isinstance(cfg.get("log_files"), dict) else {}
        self.log_files = {
            src: str(raw_logs.get(src) or default).strip() or default for src, default in DEFAULT_LOG_FILES.items()
        }

        self.password_source = ""
        self._pw_plain: Optional[str] = None
        self._pw_sha256: Optional[str] = None
        self._sessions: "collections.OrderedDict[str, dict[str, Any]]" = collections.OrderedDict()
        self._login_failures: "collections.OrderedDict[str, collections.deque[float]]" = collections.OrderedDict()
        self._settings_lock: Optional[asyncio.Lock] = None
        self._template_cache: Optional[str] = None
        self._runner: Any = None
        self._site: Any = None
        self.app: Any = None

    # ------------------------------------------------------------------
    # 密码解析与校验
    # ------------------------------------------------------------------

    @property
    def password_file(self) -> Path:
        return self.hermes_home / PASSWORD_FILENAME

    def resolve_password(self) -> str:
        """解析密码并返回来源描述；只在首次自动生成时写文件，日志永远只出现路径。"""
        raw_cfg = str(self.config.get("password") or "").strip()
        if raw_cfg:
            m = re.fullmatch(r"(?i)sha256:([0-9a-f]{64})", raw_cfg)
            if m:
                self._pw_sha256, self._pw_plain = m.group(1).lower(), None
                self.password_source = "config (sha256)"
            else:
                self._pw_plain, self._pw_sha256 = raw_cfg, None
                self.password_source = "config"
            return self.password_source
        raw_env = str(self._env.get(PASSWORD_ENV) or "").strip()
        if raw_env:
            self._pw_plain, self._pw_sha256 = raw_env, None
            self.password_source = f"env {PASSWORD_ENV}"
            return self.password_source
        path = self.password_file
        existing = ""
        if path.is_file():
            with contextlib.suppress(OSError, UnicodeDecodeError):
                existing = path.read_text(encoding="utf-8").strip()
        if existing:
            self._pw_plain, self._pw_sha256 = existing, None
            self.password_source = f"file {path}"
            return self.password_source
        generated = secrets.token_urlsafe(18)
        _atomic_write_bytes(path, (generated + "\n").encode("utf-8"), mode=0o600)
        self._pw_plain, self._pw_sha256 = generated, None
        self.password_source = f"generated {path}"
        log.warning("Dashboard password initialized and saved to %s", path)
        return self.password_source

    def has_strong_explicit_password(self) -> bool:
        """非回环暴露的前提：config 里的 sha256 哈希，或 config / 环境变量给出 >= 12 位明文。"""
        raw_cfg = str(self.config.get("password") or "").strip()
        if raw_cfg:
            if re.fullmatch(r"(?i)sha256:[0-9a-f]{64}", raw_cfg):
                return True
            return len(raw_cfg) >= STRONG_PASSWORD_MIN_LEN
        return len(str(self._env.get(PASSWORD_ENV) or "").strip()) >= STRONG_PASSWORD_MIN_LEN

    def apply_bind_guard(self) -> str:
        """非回环地址但没有显式强密码：拒绝暴露，强制回落 127.0.0.1。返回最终绑定地址。"""
        host = self.requested_host
        if not is_loopback_host(host) and not self.has_strong_explicit_password():
            log.warning(
                "Dashboard: refusing to listen on non-loopback host %r without an explicit strong password "
                "(dashboard.password >= %d chars, sha256:<hex>, or %s); binding %s instead",
                host, STRONG_PASSWORD_MIN_LEN, PASSWORD_ENV, DEFAULT_HOST,
            )
            host = DEFAULT_HOST
        self.host = host
        return host

    def check_password(self, given: str) -> bool:
        cand = str(given or "").encode("utf-8")
        if self._pw_sha256 is not None:
            return hmac.compare_digest(hashlib.sha256(cand).hexdigest(), self._pw_sha256)
        if self._pw_plain is None:
            return False
        # 先各自 sha256 再比较：长度不同也不会从耗时上泄露密码长度
        return hmac.compare_digest(
            hashlib.sha256(cand).digest(), hashlib.sha256(self._pw_plain.encode("utf-8")).digest()
        )

    # ------------------------------------------------------------------
    # 登录限流与会话
    # ------------------------------------------------------------------

    @staticmethod
    def _client_ip(request: Any) -> str:
        # 不信任 X-Forwarded-For（可伪造）；经 SSH 隧道时所有请求都来自 127.0.0.1，等价于全局限流
        return str(request.remote or "unknown")

    def _failures(self, ip: str) -> "collections.deque[float]":
        now = self._clock()
        dq = self._login_failures.get(ip)
        if dq is None:
            dq = collections.deque()
            self._login_failures[ip] = dq
            while len(self._login_failures) > LOGIN_TRACKED_IPS:
                self._login_failures.popitem(last=False)
        while dq and now - dq[0] >= LOGIN_WINDOW_S:
            dq.popleft()
        return dq

    def _is_rate_limited(self, ip: str) -> bool:
        return len(self._failures(ip)) >= LOGIN_MAX_FAILURES

    def _record_failure(self, ip: str) -> None:
        self._failures(ip).append(self._clock())
        self._login_failures.move_to_end(ip)

    def _new_session(self) -> tuple[str, str]:
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        now = self._clock()
        self._sessions[sid] = {"csrf": csrf, "created": now, "expires": now + self.session_ttl_s}
        while len(self._sessions) > MAX_SESSIONS:
            self._sessions.popitem(last=False)   # LRU：最久未使用的会话被挤掉
        return sid, csrf

    def _get_session(self, request: Any) -> Optional[dict[str, Any]]:
        sid = request.cookies.get(COOKIE_NAME, "")
        if not sid or len(sid) > 128:
            return None
        sess = self._sessions.get(sid)
        if sess is None:
            return None
        if self._clock() >= sess["expires"]:
            self._sessions.pop(sid, None)
            return None
        self._sessions.move_to_end(sid)
        sess["sid"] = sid
        return sess

    @staticmethod
    def _is_https(request: Any) -> bool:
        if getattr(request, "secure", False):
            return True
        return str(request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower() == "https"

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def start(self) -> bool:
        if web is None:
            log.warning("Dashboard unavailable: aiohttp is not installed")
            return False
        try:
            source = self.resolve_password()
        except OSError as exc:
            log.error("Dashboard disabled: cannot persist password file %s (%r)", self.password_file, exc)
            return False
        if source.startswith("generated "):
            pass   # 已在 resolve_password 里只记录了文件路径
        elif source.startswith("file "):
            log.info("Dashboard password loaded from %s", self.password_file)
        else:
            log.info("Dashboard password source: %s", source)
        self.apply_bind_guard()
        self.app = self.build_app()
        # access_log=None：面板每 5~10 秒轮询，不往网关日志里刷访问记录；shutdown_timeout 防止停机时被残留连接拖住
        runner = web.AppRunner(self.app, access_log=None, shutdown_timeout=2.0)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        try:
            await site.start()
        except Exception:
            await runner.cleanup()
            raise
        self._runner, self._site = runner, site
        with contextlib.suppress(Exception):
            addrs = runner.addresses
            if addrs:
                self.port = int(addrs[0][1])
        shown = f"[{self.host}]" if ":" in self.host else self.host
        log.info("Dashboard listening on http://%s:%d", shown, self.port)
        return True

    async def stop(self) -> None:
        runner, self._runner, self._site = self._runner, None, None
        if runner is not None:
            await runner.cleanup()
        self._sessions.clear()

    # ------------------------------------------------------------------
    # 应用与中间件
    # ------------------------------------------------------------------

    def build_app(self) -> Any:
        assert web is not None

        def _mw(method: Callable[[Any, Any], Any]) -> Any:
            async def middleware(request: Any, handler: Any) -> Any:
                return await method(request, handler)
            return web.middleware(middleware)   # 绑定方法不能挂 __middleware_version__，包一层普通函数

        app = web.Application(
            middlewares=[
                _mw(self._mw_errors_and_headers),
                _mw(self._mw_fetch_metadata),
                _mw(self._mw_auth),
            ],
            client_max_size=CLIENT_MAX_BODY,
        )
        r = app.router
        r.add_get("/", self.h_index)
        r.add_get("/static/{name}", self.h_static)
        r.add_get("/api/auth/status", self.h_auth_status)
        r.add_post("/api/login", self.h_login)
        r.add_post("/api/logout", self.h_logout)
        r.add_get("/api/overview", self.h_overview)
        r.add_get("/api/qr.png", self.h_qr)
        r.add_get("/api/sessions", self.h_sessions)
        r.add_post("/api/sessions/stop", self.h_session_stop)
        r.add_post("/api/sessions/reset", self.h_session_reset)
        r.add_get("/api/archive/groups", self.h_archive_groups)
        r.add_get("/api/archive/search", self.h_archive_search)
        r.add_get("/api/archive/context", self.h_archive_context)
        r.add_post("/api/model", self.h_model)
        r.add_post("/api/preset", self.h_preset)
        r.add_get("/api/docs/{key}", self.h_doc_get)
        r.add_put("/api/docs/{key}", self.h_doc_put)
        r.add_get("/api/cron", self.h_cron)
        r.add_post("/api/cron/tick", self.h_cron_tick)
        r.add_post("/api/cron/{job_id}/toggle", self.h_cron_toggle)
        r.add_delete("/api/cron/{job_id}", self.h_cron_delete)
        r.add_get("/api/settings", self.h_settings)
        r.add_post("/api/settings/active-reply", self.h_active_reply)
        r.add_post("/api/settings/config", self.h_settings_config)
        r.add_get("/api/group-profiles", self.h_group_profiles_list)
        r.add_get("/api/group-profiles/{group_id}", self.h_group_profile_get)
        r.add_put("/api/group-profiles/{group_id}", self.h_group_profile_put)
        r.add_delete("/api/group-profiles/{group_id}", self.h_group_profile_delete)
        r.add_get("/api/logs", self.h_logs)
        return app

    @staticmethod
    def _is_api(request: Any) -> bool:
        return request.path == "/api" or request.path.startswith("/api/")

    @staticmethod
    def _json(data: Any, status: int = 200, headers: Optional[Mapping[str, str]] = None) -> Any:
        assert web is not None
        return web.json_response(data, status=status, headers=dict(headers or {}), dumps=_json_dumps)

    def _error(self, request: Any, status: int, message: str, headers: Optional[Mapping[str, str]] = None) -> Any:
        assert web is not None
        if self._is_api(request):
            return self._json({"ok": False, "error": message}, status=status, headers=headers)
        return web.Response(status=status, text=message, headers=dict(headers or {}))

    def _apply_security_headers(self, request: Any, resp: Any) -> None:
        h = resp.headers
        for k, v in COMMON_SECURITY_HEADERS.items():
            h[k] = v
        if "Content-Security-Policy" not in h:
            h["Content-Security-Policy"] = NON_HTML_CSP
        vary = [v.strip() for v in str(h.get("Vary") or "").split(",") if v.strip()]
        for name in FETCH_METADATA_VARY:
            if name.lower() not in (v.lower() for v in vary):
                vary.append(name)
        h["Vary"] = ", ".join(vary)
        if self._is_api(request) or request.path == "/":
            h["Cache-Control"] = "no-store"
        elif "Cache-Control" not in h:
            h["Cache-Control"] = "no-cache"

    async def _mw_errors_and_headers(self, request: Any, handler: Any) -> Any:
        assert web is not None
        try:
            resp = await handler(request)
        except ApiError as exc:
            resp = self._error(request, exc.status, exc.message, exc.headers)
        except web.HTTPException as exc:
            msg = {404: "not found", 405: "method not allowed", 413: "request body too large"}.get(
                exc.status, exc.reason or "error"
            )
            resp = self._error(request, exc.status, msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("Dashboard handler %s %s failed: %r", request.method, request.path, exc)
            resp = self._error(request, 500, "internal error")
        self._apply_security_headers(request, resp)
        return resp

    async def _mw_fetch_metadata(self, request: Any, handler: Any) -> Any:
        """Resource Isolation Policy：在任何鉴权之前拒绝跨站请求，只放行跨站的顶层页面导航。"""
        site = request.headers.get("Sec-Fetch-Site")
        if site is not None and site.strip().lower() not in ("same-origin", "same-site", "none"):
            mode = str(request.headers.get("Sec-Fetch-Mode") or "").strip().lower()
            dest = str(request.headers.get("Sec-Fetch-Dest") or "").strip().lower()
            navigation_ok = (
                request.method == "GET"
                and mode == "navigate"
                and dest not in ("object", "embed")
                and not self._is_api(request)   # /api/* 永远不接受跨站导航（Lax Cookie 会随顶层 GET 发出）
            )
            if not navigation_ok:
                raise ApiError(403, "cross-site request blocked")
        return await handler(request)

    _PUBLIC_API: frozenset[tuple[str, str]] = frozenset({
        ("GET", "/api/auth/status"),
        ("HEAD", "/api/auth/status"),
        ("POST", "/api/login"),
    })

    async def _mw_auth(self, request: Any, handler: Any) -> Any:
        if not self._is_api(request) or (request.method, request.path) in self._PUBLIC_API:
            return await handler(request)
        sess = self._get_session(request)
        if sess is None:
            raise ApiError(401, "未登录或会话已过期")
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            got = str(request.headers.get(CSRF_HEADER) or "")
            if not got or not hmac.compare_digest(got.encode("utf-8"), str(sess["csrf"]).encode("utf-8")):
                raise ApiError(403, "CSRF token missing or invalid")
        return await handler(request)

    async def _body(self, request: Any) -> dict[str, Any]:
        raw = await request.read()
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError):
            raise ApiError(400, "请求体必须是 JSON 对象") from None
        if not isinstance(data, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        return data

    # ------------------------------------------------------------------
    # 页面与静态资源
    # ------------------------------------------------------------------

    def _load_template(self) -> str:
        if self._template_cache is None:
            self._template_cache = (self.ui_dir / "index.html").read_text(encoding="utf-8")
        return self._template_cache

    async def h_index(self, request: Any) -> Any:
        assert web is not None
        nonce = secrets.token_urlsafe(16)
        try:
            template = self._load_template()
        except OSError:
            raise ApiError(500, "dashboard_ui/index.html missing") from None
        # 只替换我们自己模板里的固定占位符；模板不包含任何动态用户内容
        body = template.replace(NONCE_PLACEHOLDER, nonce)
        resp = web.Response(text=body, content_type="text/html", charset="utf-8")
        resp.headers["Content-Security-Policy"] = HTML_CSP.format(nonce=nonce)
        return resp

    async def h_static(self, request: Any) -> Any:
        assert web is not None
        name = request.match_info.get("name", "")
        ctype = STATIC_FILES.get(name)
        if ctype is None:
            raise ApiError(404, "not found")
        try:
            data = await asyncio.to_thread((self.ui_dir / name).read_bytes)
        except OSError:
            raise ApiError(404, "not found") from None
        return web.Response(body=data, content_type=ctype, charset="utf-8")

    # ------------------------------------------------------------------
    # 认证
    # ------------------------------------------------------------------

    async def h_auth_status(self, request: Any) -> Any:
        sess = self._get_session(request)
        out: dict[str, Any] = {
            "ok": True,
            "authenticated": sess is not None,
            "host": self.host,
            "port": self.port,
            "bot_names": list(getattr(self.gw, "bot_names", []) or []),
        }
        if sess is not None:
            out["csrf_token"] = sess["csrf"]
        return self._json(out)

    async def h_login(self, request: Any) -> Any:
        ip = self._client_ip(request)
        if self._is_rate_limited(ip):
            raise ApiError(429, "登录失败次数过多，请 60 秒后再试", {"Retry-After": str(int(LOGIN_WINDOW_S))})
        data = await self._body(request)
        password = data.get("password")
        if not isinstance(password, str) or not password or len(password) > 1024 or not self.check_password(password):
            self._record_failure(ip)
            log.warning("Dashboard login failed from %s", ip)
            raise ApiError(401, "密码错误")
        self._login_failures.pop(ip, None)
        sid, csrf = self._new_session()
        resp = self._json({"ok": True, "csrf_token": csrf})
        resp.set_cookie(
            COOKIE_NAME, sid,
            httponly=True, samesite="Lax", path="/",
            secure=True if self._is_https(request) else None,
            max_age=int(self.session_ttl_s),
        )
        log.info("Dashboard login from %s", ip)
        return resp

    async def h_logout(self, request: Any) -> Any:
        sess = self._get_session(request)   # 鉴权中间件已确认会话有效
        if sess is not None:
            self._sessions.pop(sess.get("sid", ""), None)
        resp = self._json({"ok": True})
        resp.del_cookie(COOKIE_NAME, path="/")
        resp.headers["Clear-Site-Data"] = '"cookies", "storage", "cache"'
        return resp

    # ------------------------------------------------------------------
    # 总览
    # ------------------------------------------------------------------

    def _gateway_snapshot(self) -> dict[str, Any]:
        gw = self.gw
        active: list[str] = []
        fn = getattr(gw.backend, "active_sessions", None)
        if callable(fn):
            with contextlib.suppress(Exception):
                active = [str(s) for s in fn()]
        groups = [
            {
                "group_id": gid,
                "group_name": gw._display_group_name(gid),
                "cached_messages": len(gw._group_history.get(gid, ())),
            }
            for gid in list(gw._group_names)
        ]
        privates = [{"user_id": uid, "name": name} for uid, name in list(gw._private_names.items())]
        try:
            uptime = max(0.0, float(gw._clock()) - float(getattr(gw, "started_at", gw._clock())))
        except (TypeError, ValueError):
            uptime = 0.0
        return {
            "ws_connected": gw._ws is not None,
            "ws_auth_enabled": bool(gw.access_token),
            "active_sessions": active,
            "short_term_sessions": len(gw._histories),
            "connected_groups": groups,
            "connected_privates": privates,
            "state_status": gw._state_status,
            "uptime_s": round(uptime, 1),
        }

    def _archive_summary(self) -> dict[str, Any]:
        gw = self.gw
        out: dict[str, Any] = {
            "enabled": gw.archive is not None,
            "status": gw._archive_status,
            "stats": None,
        }
        if gw.archive is not None:
            try:
                st = gw.archive.stats()
                out["stats"] = {
                    "total_messages": int(st.get("total_messages") or 0),
                    "group_count": int(st.get("group_count") or 0),
                    "db_size_bytes": int(st.get("db_size_bytes") or 0),
                    "fts5_mode": str(st.get("fts5_mode") or ""),
                    "retention_days": gw.archive_retention_days,
                    "max_per_group": gw.archive_max_per_group,
                }
            except Exception as exc:
                out["status"] = f"stats failed: {type(exc).__name__}"
        return out

    @staticmethod
    def _sanitize_fallback(fb: Any) -> Optional[dict[str, Any]]:
        """备用模型链只暴露 provider / model / region / base_url 主机名，绝不带任何 key / token。"""
        if not isinstance(fb, dict):
            return None
        host = ""
        raw_url = str(fb.get("base_url") or "").strip()
        if raw_url:
            with contextlib.suppress(ValueError):
                host = urlparse(raw_url if "://" in raw_url else f"https://{raw_url}").hostname or ""
        return {
            "provider": str(fb.get("provider") or ""),
            "model": str(fb.get("model") or ""),
            "region": str(fb.get("region") or ""),
            "base_url_host": host,
        }

    def _model_summary(self) -> dict[str, Any]:
        mgr = self.gw.config_mgr
        prov, mod, reg = mgr.get_model_spec()
        cfg = mgr.load()
        fbs = cfg.get("fallback_providers") if isinstance(cfg.get("fallback_providers"), list) else []
        last_rt = getattr(self.gw.backend, "last_runtime", None)
        last = {
            str(k): str(v) for k, v in (last_rt.items() if isinstance(last_rt, dict) else ())
            if isinstance(v, (str, int, float)) and not _SECRET_KEY_RE.search(str(k))
        }
        return {
            "provider": prov,
            "model": mod,
            "region": reg,
            "reasoning_effort": mgr.get_reasoning_effort() or "default",
            "available_models": mgr.list_available_models(),
            "presets": mgr.list_presets(),
            "fallback_providers": [x for x in (self._sanitize_fallback(f) for f in fbs) if x is not None],
            "last_runtime": last,
        }

    def _diag_paths(self) -> tuple[str, str]:
        hb, health = "", ""
        fn = getattr(self.gw, "_resolve_diag_files", None)
        if callable(fn):
            with contextlib.suppress(Exception):
                hb, health = fn()
        if not health:
            cand = self.base_dir / "health.json"
            health = str(cand) if cand.is_file() else ""
        if not hb:
            cand = self.base_dir / "bridge_heartbeat.json"
            hb = str(cand) if cand.is_file() else ""
        return hb, health

    @staticmethod
    def _read_json(path: str) -> Optional[dict[str, Any]]:
        if not path:
            return None
        try:
            with open(path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _qr_candidates(self, health: Optional[dict[str, Any]]) -> list[str]:
        out: list[str] = []
        if health and isinstance(health.get("qr_path"), str) and health["qr_path"].strip():
            out.append(health["qr_path"].strip())
        out += [
            os.path.join(self.qr_tmp_dir, "wx_login_qr.png"),
            os.path.join(self.qr_tmp_dir, "wx_qr_crop.png"),   # start_wx_vps.sh 截出的登录二维码
            str(self.base_dir / "wx_login_qr.png"),
        ]
        return out

    def _validate_qr_path(self, raw: str) -> Optional[Path]:
        """只接受 /tmp 或部署目录下（直接子文件）文件名匹配 wx*qr*.png 的真实 PNG；解析软链接后再判定。"""
        try:
            real = Path(os.path.realpath(raw))
        except (OSError, ValueError):
            return None
        if not fnmatch.fnmatchcase(real.name.lower(), QR_NAME_PATTERN):
            return None
        allowed = {os.path.normcase(os.path.realpath(d)) for d in (self.qr_tmp_dir, str(self.base_dir))}
        if os.path.normcase(str(real.parent)) not in allowed:
            return None
        try:
            st = real.stat()
        except OSError:
            return None
        if not real.is_file() or st.st_size <= len(PNG_MAGIC) or st.st_size > MAX_QR_BYTES:
            return None
        return real

    def _find_qr(self, health: Optional[dict[str, Any]]) -> Optional[Path]:
        for cand in self._qr_candidates(health):
            p = self._validate_qr_path(cand)
            if p is not None:
                try:
                    with open(p, "rb") as fp:
                        if fp.read(len(PNG_MAGIC)) == PNG_MAGIC:
                            return p
                except OSError:
                    continue
        return None

    def _watchdog_summary(self) -> tuple[dict[str, Any], dict[str, Any]]:
        hb_path, health_path = self._diag_paths()
        health = self._read_json(health_path)
        state = str((health or {}).get("state") or "")
        watchdog = {
            "health": health,
            "qr_available": self._find_qr(health) is not None,
            "need_scan": state in NEED_SCAN_STATES,
        }
        hb = self._read_json(hb_path)
        age: Optional[float] = None
        if hb is not None:
            try:
                age = round(max(0.0, time.time() - float(hb.get("ts") or 0)), 1)
            except (TypeError, ValueError):
                age = None
        return watchdog, {"heartbeat": hb, "age_s": age}

    def _blocking_overview_parts(self) -> dict[str, Any]:
        out: dict[str, Any] = {"archive": self._archive_summary()}
        try:
            out["model"] = self._model_summary()
        except Exception as exc:
            out["model"] = {"error": f"{type(exc).__name__}"}
        out["watchdog"], out["bridge_heartbeat"] = self._watchdog_summary()
        compat: Optional[dict[str, Any]] = None
        with contextlib.suppress(Exception):
            hc = importlib.import_module("hermes_compat")
            fn = getattr(hc, "compat_status", None) or getattr(hc, "get_status", None)
            if callable(fn):
                compat = {str(k): str(v) for k, v in dict(fn()).items()}
        out["compat"] = compat
        return out

    async def h_overview(self, request: Any) -> Any:
        gw = self.gw
        data: dict[str, Any] = {"ok": True, "gateway": self._gateway_snapshot()}
        data.update(await asyncio.to_thread(self._blocking_overview_parts))
        data["cron"] = dict(gw._cron_status)
        data["cron"]["interval_s"] = gw.cron_tick_interval_s
        data["active_reply"] = gw.active_reply_settings()
        data["observed_avatar_hashes"] = {
            str(nick): self._short_hash(h) for nick, h in list(gw._observed_avatar_hashes.items())
        }
        telemetry = await self._telemetry()
        if telemetry is not None:
            data["telemetry"] = telemetry
        return self._json(data)

    @staticmethod
    def _short_hash(h: Any) -> str:
        """旧 8 位 hex 截断为 8 位；dHash（``d:<16hex>``）完整保留 18 个字符。"""
        text = str(h)
        return text[:18] if text.lower().startswith("d:") else text[:8]

    async def _telemetry(self) -> Optional[dict[str, Any]]:
        fn = getattr(self.gw, "get_telemetry_snapshot", None)
        if not callable(fn):
            return None
        try:
            snap = await asyncio.to_thread(fn)
        except Exception as exc:
            log.warning("Dashboard telemetry failed: %r", exc)
            return {"error": type(exc).__name__}
        clean = _sanitize_tree(snap if isinstance(snap, dict) else {})
        return clean if isinstance(clean, dict) else {}

    async def h_qr(self, request: Any) -> Any:
        assert web is not None

        def _load() -> Optional[bytes]:
            _hb, health_path = self._diag_paths()
            p = self._find_qr(self._read_json(health_path))
            if p is None:
                return None
            try:
                return p.read_bytes()
            except OSError:
                return None

        data = await asyncio.to_thread(_load)
        if data is None:
            raise ApiError(404, "当前没有登录二维码")
        return web.Response(body=data, content_type="image/png")

    # ------------------------------------------------------------------
    # 短期会话
    # ------------------------------------------------------------------

    def _session_label(self, sid: str) -> tuple[str, str]:
        gw = self.gw
        kind, _, raw = sid.removeprefix("wechat:").partition(":")
        with contextlib.suppress(TypeError, ValueError):
            if kind == "group":
                return "group", gw._display_group_name(int(raw))
            if kind == "private":
                uid = int(raw)
                return "private", str(gw._private_names.get(uid) or uid)
        return kind or "unknown", sid

    @staticmethod
    def _valid_session_id(raw: Any) -> str:
        sid = str(raw or "").strip() if isinstance(raw, str) else ""
        if not re.fullmatch(r"wechat:(group|private):-?\d{1,20}", sid):
            raise ApiError(400, "session_id 无效")
        return sid

    async def h_sessions(self, request: Any) -> Any:
        gw = self.gw
        active: set[str] = set()
        fn = getattr(gw.backend, "active_sessions", None)
        if callable(fn):
            with contextlib.suppress(Exception):
                active = {str(s) for s in fn()}
        items = []
        for sid in list(dict.fromkeys([*gw._histories, *sorted(active)])):
            msgs = gw._histories.get(sid, [])
            chat_type, label = self._session_label(sid)
            last = msgs[-1] if msgs and isinstance(msgs[-1], dict) else {}
            items.append({
                "session_id": sid,
                "chat_type": chat_type,
                "label": label,
                "message_count": len(msgs),
                "running": sid in active,
                "last_preview": _text_preview(last.get("content")) if last else "",
            })
        return self._json({"ok": True, "items": items})

    async def h_session_stop(self, request: Any) -> Any:
        sid = self._valid_session_id((await self._body(request)).get("session_id"))
        fn = getattr(self.gw.backend, "interrupt_session", None)
        stopped = False
        if callable(fn):
            try:
                stopped = bool(fn(sid))
            except Exception as exc:
                log.warning("Dashboard stop %s failed: %r", sid, exc)
        if stopped:
            log.info("Dashboard: interrupted session %s", sid)
        return self._json({"ok": True, "stopped": stopped})

    async def h_session_reset(self, request: Any) -> Any:
        sid = self._valid_session_id((await self._body(request)).get("session_id"))
        cleared = self.gw._histories.pop(sid, None) is not None
        self.gw._save_state()
        log.info("Dashboard: reset short-term history of %s (cleared=%s)", sid, cleared)
        return self._json({"ok": True, "cleared": cleared})

    # ------------------------------------------------------------------
    # 群聊归档
    # ------------------------------------------------------------------

    @staticmethod
    def _q_int(request: Any, name: str, default: Optional[int], lo: int, hi: int, *,
               required: bool = False, clamp: bool = True) -> Optional[int]:
        raw = str(request.query.get(name) or "").strip()
        if not raw:
            if required:
                raise ApiError(400, f"缺少参数 {name}")
            return default
        try:
            val = int(raw)
        except ValueError:
            raise ApiError(400, f"{name} 必须是整数") from None
        if clamp:
            return max(lo, min(val, hi))
        if not lo <= val <= hi:
            raise ApiError(400, f"{name} 超出范围")
        return val

    def _require_archive(self) -> Any:
        archive = self.gw.archive
        if archive is None:
            raise ApiError(503, f"群归档库不可用（{self.gw._archive_status}）")
        return archive

    def _public_message(self, m: dict[str, Any]) -> dict[str, Any]:
        text = str(m.get("text") or "")
        gid = int(m.get("group_id") or 0)
        return {
            "id": int(m.get("id") or 0),
            "group_id": gid,
            "group_name": self.gw._display_group_name(gid, str(m.get("group_name") or "")),
            "sender_name": str(m.get("sender_name") or ""),
            "is_admin": bool(m.get("is_admin")),
            "is_bot": bool(m.get("is_bot")),
            "has_image": bool(m.get("has_image")),
            "text": text if len(text) <= 4000 else text[:4000] + "…",
            "ts": float(m.get("ts") or 0.0),
        }

    async def h_archive_groups(self, request: Any) -> Any:
        gw = self.gw
        archived: list[dict[str, Any]] = []
        if gw.archive is not None:
            try:
                archived = await asyncio.to_thread(gw.archive.list_groups)
            except Exception as exc:
                log.warning("Dashboard list_groups failed: %r", exc)
        connected = set(gw._group_names)
        items: list[dict[str, Any]] = []
        seen: set[int] = set()
        for g in archived:
            gid = int(g["group_id"])
            seen.add(gid)
            items.append({
                "group_id": gid,
                "group_name": gw._display_group_name(gid, str(g.get("group_name") or "")),
                "message_count": int(g.get("message_count") or 0),
                "first_ts": g.get("first_ts"),
                "last_ts": g.get("last_ts"),
                "connected": gid in connected,
            })
        for gid in list(gw._group_names):
            if gid not in seen:
                items.append({"group_id": gid, "group_name": gw._display_group_name(gid), "message_count": 0,
                              "first_ts": None, "last_ts": None, "connected": True})
        return self._json({"ok": True, "items": items})

    async def h_archive_search(self, request: Any) -> Any:
        archive = self._require_archive()
        q = request.query
        gid = self._q_int(request, "group_id", None, -(2 ** 62), 2 ** 62, clamp=False)
        query = str(q.get("query") or "").strip()
        sender = str(q.get("sender") or "").strip()
        if len(query) > 200 or len(sender) > 64:
            raise ApiError(400, "关键词最长 200 字，发言人最长 64 字")
        try:
            since_ts = self.gw._parse_local_time(q.get("since") or "", end=False)
            until_ts = self.gw._parse_local_time(q.get("until") or "", end=True)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        raw_days = str(q.get("days") or "").strip()
        if raw_days:
            try:
                days = float(raw_days)
            except ValueError:
                raise ApiError(400, "days 必须是数字") from None
            if not math.isfinite(days) or days < 0:
                raise ApiError(400, "days 必须是非负数字")
            if days > 0:
                d_since = time.time() - days * 86400.0
                since_ts = d_since if since_ts is None else max(since_ts, d_since)
        limit = self._q_int(request, "limit", 30, 1, 100)
        offset = self._q_int(request, "offset", 0, 0, 1_000_000)
        try:
            res = await asyncio.to_thread(
                functools.partial(archive.search, group_id=gid, query=query, sender=sender,
                                  since_ts=since_ts, until_ts=until_ts, limit=limit, offset=offset)
            )
        except Exception as exc:
            log.warning("Dashboard archive search failed: %r", exc)
            raise ApiError(500, f"检索失败：{type(exc).__name__}") from None
        return self._json({
            "ok": True,
            "total": int(res["total"]),
            "items": [self._public_message(m) for m in res["items"]],
            "truncated": bool(res["truncated"]),
            "offset": offset,
            "limit": limit,
        })

    async def h_archive_context(self, request: Any) -> Any:
        archive = self._require_archive()
        gid = self._q_int(request, "group_id", None, -(2 ** 62), 2 ** 62, required=True, clamp=False)
        mid = self._q_int(request, "message_id", None, 1, 2 ** 62, required=True, clamp=False)
        before = self._q_int(request, "before", 8, 0, 20)
        after = self._q_int(request, "after", 8, 0, 20)
        rows = await asyncio.to_thread(
            functools.partial(archive.context, gid, mid, before=before, after=after)
        )
        return self._json({"ok": True, "group_id": gid, "message_id": mid,
                           "items": [self._public_message(m) for m in rows]})

    # ------------------------------------------------------------------
    # 模型 / 预设
    # ------------------------------------------------------------------

    async def h_model(self, request: Any) -> Any:
        data = await self._body(request)
        model, effort = data.get("model"), data.get("reasoning_effort")
        if model in (None, "") and effort in (None, ""):
            raise ApiError(400, "请至少提供 model 或 reasoning_effort")
        if model not in (None, ""):
            if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_.:/@+-]{1,200}", model.strip()):
                raise ApiError(400, "模型名无效（不能含空白或特殊字符）")
        if effort not in (None, "") and (not isinstance(effort, str) or len(effort) > 20):
            raise ApiError(400, "reasoning_effort 无效")
        mgr = self.gw.config_mgr

        def _apply() -> dict[str, Any]:
            if effort not in (None, ""):
                mgr.set_reasoning_effort(str(effort))   # 先校验并写思考强度：失败时模型不会被改
            if model not in (None, ""):
                mgr.set_default_model(str(model).strip())
            return self._model_summary()

        try:
            summary = await asyncio.to_thread(_apply)
        except ValueError as exc:
            raise ApiError(400, f"无效参数：{exc}") from None
        log.info("Dashboard: model -> %s / %s [%s]", summary["provider"], summary["model"], summary["reasoning_effort"])
        return self._json({"ok": True, "model": summary})

    async def h_preset(self, request: Any) -> Any:
        name = (await self._body(request)).get("name")
        if not isinstance(name, str) or not name.strip():
            raise ApiError(400, "缺少预设名称")
        mgr = self.gw.config_mgr
        try:
            info = await asyncio.to_thread(mgr.apply_preset, name.strip())
        except FileNotFoundError:
            raise ApiError(404, f"未找到预设 {name.strip()!r}") from None
        except ValueError as exc:
            raise ApiError(400, f"无效预设：{exc}") from None
        log.info("Dashboard: applied preset %s", info.get("name"))
        return self._json({"ok": True, "preset": info, "model": await asyncio.to_thread(self._model_summary)})

    # ------------------------------------------------------------------
    # 人设 / 记忆文档（固定 3 个文件）
    # ------------------------------------------------------------------

    def _doc_path(self, request: Any) -> tuple[str, Path]:
        key = str(request.match_info.get("key") or "")
        parts = DOC_FILES.get(key)
        if parts is None:
            raise ApiError(404, "unknown document")
        return key, self.hermes_home.joinpath(*parts)

    @staticmethod
    def _doc_info(key: str, path: Path) -> dict[str, Any]:
        info: dict[str, Any] = {"ok": True, "key": key, "filename": path.name, "exists": False,
                                "content": "", "mtime": None, "size_bytes": 0}
        try:
            st = path.stat()
            data = path.read_bytes()
        except FileNotFoundError:
            return info
        info.update(exists=True, content=data.decode("utf-8", errors="replace"),
                    mtime=st.st_mtime, size_bytes=len(data))
        return info

    async def h_doc_get(self, request: Any) -> Any:
        key, path = self._doc_path(request)
        try:
            info = await asyncio.to_thread(self._doc_info, key, path)
        except OSError as exc:
            raise ApiError(500, f"读取失败：{type(exc).__name__}") from None
        return self._json(info)

    async def h_doc_put(self, request: Any) -> Any:
        key, path = self._doc_path(request)
        data = await self._body(request)
        content = data.get("content")
        if not isinstance(content, str):
            raise ApiError(400, "content 必须是字符串")
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_DOC_BYTES:
            raise ApiError(413, f"文档超过 {MAX_DOC_BYTES} 字节上限")
        check_mtime = "base_mtime" in data
        base_mtime = data.get("base_mtime")
        if check_mtime and base_mtime is not None and (
            isinstance(base_mtime, bool) or not isinstance(base_mtime, (int, float))
        ):
            raise ApiError(400, "base_mtime 无效")

        def _write() -> dict[str, Any]:
            try:
                cur_mtime: Optional[float] = path.stat().st_mtime
            except FileNotFoundError:
                cur_mtime = None
            if check_mtime:
                # 乐观并发：Hermes 的 memory 工具可能在管理员编辑期间改写 MEMORY.md / USER.md
                if (cur_mtime is None) != (base_mtime is None) or (
                    cur_mtime is not None and abs(cur_mtime - float(base_mtime)) > 1e-3
                ):
                    raise ApiError(409, "文件在你编辑期间已被修改，请重新加载后再保存")
            backup = False
            if cur_mtime is not None:
                _atomic_write_bytes(path.with_name(path.name + ".bak"), path.read_bytes())
                backup = True
            _atomic_write_bytes(path, encoded)
            st = path.stat()
            return {"ok": True, "key": key, "filename": path.name, "backup": backup,
                    "mtime": st.st_mtime, "size_bytes": st.st_size}

        try:
            out = await asyncio.to_thread(_write)
        except ApiError:
            raise
        except OSError as exc:
            raise ApiError(500, f"写入失败：{type(exc).__name__}") from None
        log.info("Dashboard: saved %s (%d bytes, backup=%s)", path.name, out["size_bytes"], out["backup"])
        return self._json(out)

    # ------------------------------------------------------------------
    # Hermes Cron
    # ------------------------------------------------------------------

    def _load_cron_module(self) -> Optional[Any]:
        if self._cron_module is False:   # 显式关闭（测试 / 不想让面板触碰 Hermes cron）
            return None
        if self._cron_module is not None:
            return self._cron_module
        try:
            mod = importlib.import_module("cron.jobs")
        except Exception:
            return None
        return mod if callable(getattr(mod, "list_jobs", None)) or callable(getattr(mod, "load_jobs", None)) else None

    @staticmethod
    def _job_paused(job: dict[str, Any]) -> bool:
        return str(job.get("state") or "").lower() == "paused" or job.get("enabled") is False

    @classmethod
    def _public_job(cls, job: dict[str, Any]) -> dict[str, Any]:
        sched = job.get("schedule")
        display = str(job.get("schedule_display") or "")
        if not display and isinstance(sched, dict):
            display = str(sched.get("display") or sched.get("expr") or sched.get("value") or "")
        elif not display and sched is not None:
            display = str(sched)
        deliver = job.get("deliver")
        return {
            "id": str(job.get("id") or ""),
            "name": str(job.get("name") or ""),
            "schedule": display,
            "state": str(job.get("state") or ("paused" if job.get("enabled") is False else "scheduled")),
            "paused": cls._job_paused(job),
            "next_run_at": job.get("next_run_at"),
            "last_run_at": job.get("last_run_at"),
            "last_status": str(job.get("last_status") or ""),
            "last_error": redact_secrets(str(job.get("last_error") or ""))[:300],
            "deliver": deliver if isinstance(deliver, (str, list)) else str(deliver or ""),
            "prompt_preview": _text_preview(redact_secrets(str(job.get("prompt") or "")), 200),
        }

    def _read_jobs(self) -> tuple[bool, list[dict[str, Any]], str]:
        """返回 ``(cron 模块可用, jobs, 来源)``；绝不因为本机没装 Hermes 而抛异常。"""
        mod = self._load_cron_module()
        if mod is not None:
            try:
                fn = getattr(mod, "list_jobs", None)
                if callable(fn):
                    try:
                        jobs = fn(include_disabled=True)
                    except TypeError:
                        jobs = fn()
                else:
                    jobs = mod.load_jobs()
                return True, [j for j in (jobs or []) if isinstance(j, dict)], "module"
            except Exception as exc:
                log.warning("Dashboard: Hermes cron list_jobs failed: %r", exc)
        path = self.hermes_home / "cron" / "jobs.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return mod is not None, [], "none"
        jobs = raw.get("jobs") if isinstance(raw, dict) else raw
        return mod is not None, [j for j in (jobs or []) if isinstance(j, dict)], "file"

    async def h_cron(self, request: Any) -> Any:
        available, jobs, source = await asyncio.to_thread(self._read_jobs)
        status = dict(self.gw._cron_status)
        status["interval_s"] = self.gw.cron_tick_interval_s
        return self._json({"ok": True, "status": status, "available": available, "source": source,
                           "jobs": [self._public_job(j) for j in jobs]})

    async def h_cron_tick(self, request: Any) -> Any:
        lock = getattr(self.gw, "_cron_tick_lock", None)
        if lock is not None and lock.locked():
            raise ApiError(409, "已有定时任务巡检正在进行，请稍后再试")
        ran = await asyncio.to_thread(self.gw._run_cron_tick_once)
        log.info("Dashboard: manual cron tick ran %s job(s)", ran)
        return self._json({"ok": True, "ran": int(ran or 0), "status": dict(self.gw._cron_status)})

    def _job_id(self, request: Any) -> str:
        jid = str(request.match_info.get("job_id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", jid):
            raise ApiError(400, "job_id 无效")
        return jid

    def _find_job(self, mod: Any, jid: str) -> Optional[dict[str, Any]]:
        fn = getattr(mod, "get_job", None)
        if callable(fn):
            job = fn(jid)
            return job if isinstance(job, dict) else None
        _avail, jobs, _src = self._read_jobs()
        return next((j for j in jobs if str(j.get("id")) == jid), None)

    async def h_cron_toggle(self, request: Any) -> Any:
        jid = self._job_id(request)
        mod = self._load_cron_module()
        if mod is None or not callable(getattr(mod, "pause_job", None)) or not callable(getattr(mod, "resume_job", None)):
            raise ApiError(501, "Hermes cron 模块不可用，无法暂停/恢复任务")

        def _toggle() -> dict[str, Any]:
            job = self._find_job(mod, jid)
            if job is None:
                raise ApiError(404, "任务不存在")
            if self._job_paused(job):
                mod.resume_job(jid)
            else:
                mod.pause_job(jid)
            fresh = self._find_job(mod, jid) or job
            return self._public_job(fresh)

        job = await asyncio.to_thread(_toggle)
        log.info("Dashboard: cron job %s -> %s", jid, job["state"])
        return self._json({"ok": True, "job": job})

    async def h_cron_delete(self, request: Any) -> Any:
        jid = self._job_id(request)
        mod = self._load_cron_module()
        if mod is None or not callable(getattr(mod, "remove_job", None)):
            raise ApiError(501, "Hermes cron 模块不可用，无法删除任务")
        removed = await asyncio.to_thread(mod.remove_job, jid)
        if removed is False:
            raise ApiError(404, "任务不存在")
        log.info("Dashboard: removed cron job %s", jid)
        return self._json({"ok": True, "removed": True})

    # ------------------------------------------------------------------
    # 运行时设置
    # ------------------------------------------------------------------

    def _config_summary(self) -> dict[str, Any]:
        bc = self.gw.bridge_config

        def _names(key: str) -> list[str]:
            raw = bc.get(key)
            return [str(x) for x in raw] if isinstance(raw, list) else []

        return {
            "allowed_groups": _names("allowed_groups"),
            "admin_users": _names("admin_users"),
            "allowed_private_users": _names("allowed_private_users"),
            "bot_names": list(self.gw.bot_names),
            "cron_tick_interval_s": self.gw.cron_tick_interval_s,
            "limiter": _safe_scalar_map(bc.get("limiter")),
            "behavior": _safe_scalar_map(bc.get("behavior")),
            "group_archive_retention_days": self.gw.archive_retention_days,
            "group_archive_max_per_group": self.gw.archive_max_per_group,
        }

    async def h_settings(self, request: Any) -> Any:
        return self._json({
            "ok": True,
            "active_reply": self.gw.active_reply_settings(),
            "config": self._config_summary(),
            "settings": self.gw.get_editable_settings(),
            "config_writable": bool(getattr(self.gw, "config_file", None)),
            "bridge_connected": self.gw._ws is not None,
            "config_revision": int(getattr(self.gw, "config_revision", 0)),
        })

    async def h_active_reply(self, request: Any) -> Any:
        data = await self._body(request)
        changes = {k: data[k] for k in ("enable", "cooldown_s", "min_messages", "probability") if k in data}
        unknown = sorted(set(data) - set(changes))
        if unknown:
            raise ApiError(400, f"未知字段：{', '.join(unknown)}")
        if not changes:
            raise ApiError(400, "没有要修改的字段")
        try:
            settings = self.gw.update_active_reply(**changes)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.gw._save_state()
        log.info("Dashboard: active_reply -> %s", settings)
        return self._json({"ok": True, "active_reply": settings})

    async def h_settings_config(self, request: Any) -> Any:
        data = await self._body(request)
        if self._settings_lock is None:
            self._settings_lock = asyncio.Lock()
        async with self._settings_lock:
            # 1) 在事件循环线程纯校验（零副作用）
            try:
                validated = self.gw.validate_runtime_settings(data)
            except ValueError as exc:
                raise ApiError(400, str(exc)) from None

            # 2) 先把文件 IO 放到工作线程原子写盘；失败时绝不修改内存或状态
            config_saved = False
            if getattr(self.gw, "config_file", None) is not None:
                try:
                    await asyncio.to_thread(self.gw._persist_config_file, validated)
                    config_saved = True
                except OSError as exc:
                    log.warning("Dashboard: persist config.json failed: %r", exc)
                    raise ApiError(500, f"写入 config.json 失败：{exc}") from None

            # 3) 落盘成功后在事件循环线程安全应用内存状态、唤醒 Cron 并保存 state
            editable, bridge_patch = self.gw.apply_validated_settings(validated, config_saved=config_saved)

        bridge_synced = False
        bridge_status = "not_needed"
        bridge_error = ""
        if bridge_patch:
            bridge_synced, bridge_status, bridge_error = await self.gw.push_bridge_config(bridge_patch)
        log.info(
            "Dashboard: settings updated keys=%s config_saved=%s bridge_status=%s",
            sorted(data.keys()), config_saved, bridge_status,
        )
        return self._json({
            "ok": True,
            "settings": editable,
            "active_reply": self.gw.active_reply_settings(),
            "config": self._config_summary(),
            "config_saved": config_saved,
            "config_writable": bool(getattr(self.gw, "config_file", None)),
            "bridge_connected": self.gw._ws is not None,
            "bridge_needed": bool(bridge_patch),
            "bridge_synced": bridge_synced,
            "bridge_status": bridge_status,
            "bridge_error": bridge_error,
            "config_revision": int(getattr(self.gw, "config_revision", 0)),
        })

    # ------------------------------------------------------------------
    # 群聊只读画像（<profiles_dir>/<gid>.md，仅注入 prompt，不进入长期记忆）
    # ------------------------------------------------------------------

    @staticmethod
    def _valid_group_id(request: Any) -> int:
        raw = str(request.match_info.get("group_id") or "")
        if not GROUP_ID_RE.fullmatch(raw):
            raise ApiError(400, "group_id 必须是正整数")
        return int(raw)

    def _profile_store(self) -> Any:
        store = getattr(self.gw, "group_profiles", None)
        if store is None:
            raise ApiError(503, "群画像存储不可用")
        return store

    @staticmethod
    def _profile_max_bytes(store: Any = None) -> int:
        try:
            return int(getattr(store, "MAX_PROFILE_BYTES", GROUP_PROFILE_DEFAULT_MAX_BYTES))
        except (TypeError, ValueError):
            return GROUP_PROFILE_DEFAULT_MAX_BYTES

    async def h_group_profiles_list(self, request: Any) -> Any:
        gw = self.gw
        store = getattr(gw, "group_profiles", None)

        def _collect() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            profiles: list[dict[str, Any]] = []
            if store is not None:
                with contextlib.suppress(Exception):
                    profiles = list(store.list_profiles())
            archived: list[dict[str, Any]] = []
            if gw.archive is not None:
                with contextlib.suppress(Exception):
                    archived = list(gw.archive.list_groups())
            return profiles, archived

        profiles, archived = await asyncio.to_thread(_collect)
        info: dict[int, dict[str, Any]] = {}
        for p in profiles:
            with contextlib.suppress(KeyError, TypeError, ValueError):
                gid = int(p["group_id"])
                info[gid] = {"bytes": int(p.get("bytes") or 0), "mtime": p.get("mtime")}
        ids: set[int] = set(info)
        for gid in list(gw._group_names):
            with contextlib.suppress(TypeError, ValueError):
                ids.add(int(gid))
        archived_names: dict[int, str] = {}
        for g in archived:
            with contextlib.suppress(KeyError, TypeError, ValueError):
                gid = int(g["group_id"])
                ids.add(gid)
                archived_names[gid] = str(g.get("group_name") or "")
        items = []
        for gid in sorted(ids):
            prof = info.get(gid)
            items.append({
                "group_id": gid,
                "group_id_str": str(gid),     # 超过 2^53-1 的群号在 JS Number 里会丢精度：前端一律用字符串
                "group_name": gw._display_group_name(gid, archived_names.get(gid, "")),
                "exists": prof is not None,
                "bytes": int(prof["bytes"]) if prof else 0,
                "mtime": prof["mtime"] if prof else None,
            })
        return self._json({
            "ok": True,
            "enabled": bool(getattr(gw, "group_profile_enabled", True)),
            "available": store is not None,
            "max_bytes": self._profile_max_bytes(store),
            "items": items,
        })

    async def h_group_profile_get(self, request: Any) -> Any:
        gid = self._valid_group_id(request)
        store = self._profile_store()

        def _read() -> tuple[str, bool]:
            raw = store.load_raw(gid)
            is_file = False
            with contextlib.suppress(Exception):
                is_file = bool(store._path(gid).is_file())
            return raw, is_file

        raw, is_file = await asyncio.to_thread(_read)
        # 手工编辑磁盘文件可能混入敏感信息 / 非法标签：回显前同样经 sanitize_profile_text 清洗
        content = _sanitize_profile_text(raw) if raw else ""
        return self._json({
            "ok": True,
            "group_id": gid,
            "group_id_str": str(gid),
            "group_name": self.gw._display_group_name(gid),
            "exists": bool(raw or is_file),
            "content": content,
            "bytes": len(content.encode("utf-8")),
            "max_bytes": self._profile_max_bytes(store),
        })

    async def h_group_profile_put(self, request: Any) -> Any:
        gid = self._valid_group_id(request)
        store = self._profile_store()
        content = (await self._body(request)).get("content")
        if not isinstance(content, str):
            raise ApiError(400, "content 必须是字符串")
        if len(content) > GROUP_PROFILE_MAX_INPUT_CHARS:
            raise ApiError(400, f"content 最长 {GROUP_PROFILE_MAX_INPUT_CHARS} 字符")

        def _save() -> tuple[dict[str, Any], str]:
            info = store.save(gid, content)
            return info, store.load_raw(gid)

        try:
            info, saved = await asyncio.to_thread(_save)
        except ValueError:
            raise ApiError(400, "group_id 无效") from None
        except OSError as exc:
            raise ApiError(500, f"写入失败：{type(exc).__name__}") from None
        log.info("Dashboard: saved group profile %s (%s bytes)", gid, info.get("bytes"))
        return self._json({
            "ok": True,
            "group_id": gid,
            "group_id_str": str(gid),
            "content": saved,
            "bytes": int(info["bytes"]),
            "truncated": bool(info["truncated"]),
            "redacted": info["redacted"],
            "max_bytes": self._profile_max_bytes(store),
        })

    async def h_group_profile_delete(self, request: Any) -> Any:
        gid = self._valid_group_id(request)
        store = self._profile_store()
        try:
            deleted = await asyncio.to_thread(store.delete, gid)
        except ValueError:
            raise ApiError(400, "group_id 无效") from None
        except OSError as exc:
            raise ApiError(500, f"删除失败：{type(exc).__name__}") from None
        log.info("Dashboard: deleted group profile %s (deleted=%s)", gid, bool(deleted))
        return self._json({"ok": True, "group_id": gid, "deleted": bool(deleted)})

    # ------------------------------------------------------------------
    # 日志
    # ------------------------------------------------------------------

    def _log_path(self, source: str) -> Path:
        p = Path(os.path.expanduser(self.log_files[source]))
        return p if p.is_absolute() else self.base_dir / p

    @staticmethod
    def _tail(path: Path, lines: int) -> tuple[bool, list[str]]:
        try:
            with open(path, "rb") as fp:
                fp.seek(0, os.SEEK_END)
                size = fp.tell()
                start = max(0, size - MAX_LOG_BYTES)
                fp.seek(start)
                data = fp.read(MAX_LOG_BYTES)
        except FileNotFoundError:
            return False, []
        text = data.decode("utf-8", errors="replace")
        rows = text.splitlines()
        if start > 0 and rows:
            rows = rows[1:]   # 第一行可能被截断
        return True, [redact_secrets(r)[:4000] for r in rows[-lines:]]

    async def h_logs(self, request: Any) -> Any:
        source = str(request.query.get("source") or "gateway")
        if source not in self.log_files:
            raise ApiError(400, "source 只能是 gateway 或 bridge")
        lines = self._q_int(request, "lines", 150, 1, MAX_LOG_LINES)
        path = self._log_path(source)
        try:
            exists, rows = await asyncio.to_thread(self._tail, path, int(lines or 150))
        except OSError as exc:
            raise ApiError(500, f"读取日志失败：{type(exc).__name__}") from None
        return self._json({"ok": True, "source": source, "exists": exists, "lines": rows})
