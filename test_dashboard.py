"""dashboard_server.DashboardServer 的确定性异步测试。

每个用例在回环地址的临时端口（port=0）上起真实 aiohttp 服务，用 aiohttp.ClientSession 访问；
Hermes 配置、状态文件、归档库、日志与二维码全部落在临时目录，零外网、零真实 LLM、绝不触碰 ~/.hermes。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

try:
    import aiohttp
except ImportError:  # pragma: no cover - 精简环境
    aiohttp = None  # type: ignore[assignment]

import dashboard_server
from dashboard_server import DashboardServer, redact_secrets
from hermes_backend import TurnRequest, TurnResult
from hermes_onebot_gateway import HermesConfigManager, HermesOneBotGateway

HERE = Path(__file__).resolve().parent
PASSWORD = "correct-horse-battery-staple"
FB_SECRET = "sk-" + "SECRETSECRETSECRET123456"
WS_TOKEN = "tok-should-never-leak-123"
GID = 3661605345
OLD_GID = 4242
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 40
XSS = "<img src=x onerror=alert(1)>"


def setUpModule() -> None:
    # 登录失败等预期内的告警不刷屏；需要断言日志的用例用 assertLogs 临时打开
    logging.getLogger("dashboard_server").setLevel(logging.CRITICAL)


def tearDownModule() -> None:
    logging.getLogger("dashboard_server").setLevel(logging.NOTSET)


class _FakeTurnBackend:
    """记录请求的假 Hermes 后端；``block`` 置位时 run_turn 会一直阻塞到 ``release`` 或被 interrupt。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.requests: list[TurnRequest] = []
        self.interrupted: list[str] = []
        self.last_runtime: dict[str, str] = {"provider": name, "model": name, "route": f"fake:{name}"}
        self.block = False
        self.started = threading.Event()
        self.release = threading.Event()
        self._lock = threading.Lock()
        self._running: set[str] = set()

    def run_turn(self, req: TurnRequest) -> TurnResult:
        self.requests.append(req)
        with self._lock:
            self._running.add(req.session_id)
        try:
            if self.block:
                self.started.set()
                self.release.wait(5)
            reply = f"{self.name}:ok"
            hist = list(req.conversation_history) + [{"role": "user", "content": "q"},
                                                     {"role": "assistant", "content": reply}]
            return TurnResult(reply_text=reply, updated_history=hist, provider=self.name, model=self.name)
        finally:
            with self._lock:
                self._running.discard(req.session_id)

    def interrupt_session(self, session_id: str) -> bool:
        with self._lock:
            hit = session_id in self._running
        if hit:
            self.interrupted.append(session_id)
            self.release.set()
        return hit

    def active_sessions(self) -> list[str]:
        with self._lock:
            return sorted(self._running)


def make_req(*, session_id: str = "wechat:private:42") -> TurnRequest:
    return TurnRequest(
        session_id=session_id, chat_type="dm", chat_id="42", chat_name="owner", user_id="42",
        user_name="owner", is_admin=True, is_active_reply=False, user_message="你好",
        conversation_history=[], enabled_toolsets=[], disabled_toolsets=[],
        ephemeral_system_prompt="你是哈基米。", skip_background_review=True,
    )


class FakeCronModule:
    """模拟 Hermes ``cron.jobs`` 的最小接口。"""

    def __init__(self) -> None:
        self.jobs: dict[str, dict[str, Any]] = {
            "job_a": {"id": "job_a", "name": "早报", "prompt": "总结新闻 api_key=" + "sk-" + "abcdefabcdef123456",
                      "schedule": {"kind": "cron", "expr": "0 8 * * *", "display": "每天 08:00"},
                      "enabled": True, "state": "scheduled", "next_run_at": "2030-01-01T08:00:00",
                      "last_status": "ok", "deliver": "origin"},
            "job_b": {"id": "job_b", "name": "周报", "prompt": "写周报", "schedule": {"display": "每周一"},
                      "enabled": False, "state": "paused"},
        }

    def list_jobs(self, include_disabled: bool = False) -> list[dict[str, Any]]:
        return [dict(j) for j in self.jobs.values() if include_disabled or j.get("enabled")]

    def get_job(self, job_id: str) -> Optional[dict[str, Any]]:
        j = self.jobs.get(job_id)
        return dict(j) if j else None

    def pause_job(self, job_id: str, reason: Optional[str] = None) -> dict[str, Any]:
        self.jobs[job_id].update(enabled=False, state="paused")
        return self.jobs[job_id]

    def resume_job(self, job_id: str) -> dict[str, Any]:
        self.jobs[job_id].update(enabled=True, state="scheduled")
        return self.jobs[job_id]

    def remove_job(self, job_id: str) -> bool:
        return self.jobs.pop(job_id, None) is not None


@unittest.skipIf(aiohttp is None, "aiohttp not installed")
class _DashCase(unittest.IsolatedAsyncioTestCase):
    dash_config: dict[str, Any] = {}

    async def asyncSetUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)   # 最先注册 => 最后执行（Windows 上要等归档库关闭后才能删目录）
        self.tmp = Path(td.name)
        self.home = self.tmp / ".hermes"
        self.home.mkdir()
        self.base = self.tmp / "base"
        (self.base / "logs").mkdir(parents=True)
        self.qr_tmp = self.tmp / "qrtmp"
        self.qr_tmp.mkdir()
        self.state_file = self.tmp / "state.json"
        self.now = time.time()
        self.mono = 1000.0

        self.cfg_mgr = HermesConfigManager(hermes_home=self.home)
        self.cfg_mgr.save({
            "model": {"provider": "vertex", "default": "google/gemini-4-hydrogen"},
            "agent": {"reasoning_effort": "high"},
            "vertex": {"region": "global"},
            "fallback_providers": [
                {"provider": "custom", "model": "m-1", "base_url": "https://proxy.example.com/v1",
                 "api_key": FB_SECRET, "region": "eu"},
                {"provider": "vertex", "model": "google/gemini-2.5-flash"},
            ],
        })
        self.primary = _FakeTurnBackend("hermes")
        self.bridge_cfg = {
            "bot_self_id": 100001, "bot_names": ["哈基米"], "admin_users": ["owner"],
            "allowed_groups": ["demo-group"], "allowed_private_users": ["owner"],
            "onebot_access_token": WS_TOKEN,
            "heartbeat_file": str(self.base / "bridge_heartbeat.json"),
            "health_file": str(self.base / "health.json"),
            "active_reply": {"enable": True, "cooldown_s": 90.0, "min_messages": 3, "probability": 0.22},
            "limiter": {"quiet_start": "01:00", "daily_quota": 400, "webhook_token": "hidden-token"},
            "behavior": {"read_cps": 25.0, "allowed_domains": ["github.com"]},
        }
        self.gw = self.make_gateway()
        self.gw._group_names[GID] = "demo-group"
        self.cron = FakeCronModule()
        self.server = await self.start_server(dict(self.dash_config) or {"password": PASSWORD})
        self.http = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
        self.csrf = ""

    async def asyncTearDown(self) -> None:
        await self.http.close()
        await self.server.stop()

    def make_gateway(self, cfg: Optional[dict[str, Any]] = None) -> HermesOneBotGateway:
        gw = HermesOneBotGateway(
            cfg or self.bridge_cfg, config_mgr=self.cfg_mgr, backend=self.primary, state_file=self.state_file,
            archive_file=self.tmp / "archive.db", base_dir=self.base, clock=lambda: self.now,
        )
        self.addCleanup(gw.close)
        return gw

    async def start_server(self, cfg: dict[str, Any], **kw: Any) -> DashboardServer:
        cfg = {"port": 0, **cfg}
        kw.setdefault("env", {})
        kw.setdefault("cron_module", self.cron)
        kw.setdefault("qr_tmp_dir", self.qr_tmp)
        kw.setdefault("clock", lambda: self.mono)
        srv = DashboardServer(self.gw, cfg, **kw)
        self.assertTrue(await srv.start())
        self.addAsyncCleanup(srv.stop)
        return srv

    def url(self, path: str, server: Optional[DashboardServer] = None) -> str:
        return f"http://127.0.0.1:{(server or self.server).port}{path}"

    async def call(self, method: str, path: str, *, body: Any = None, csrf: Optional[bool] = None,
                   headers: Optional[dict[str, str]] = None, params: Optional[dict[str, Any]] = None,
                   data: Any = None, server: Optional[DashboardServer] = None) -> tuple[int, Any, Any]:
        h = dict(headers or {})
        if csrf is None:
            csrf = method not in ("GET", "HEAD")
        if csrf and self.csrf:
            h["X-CSRF-Token"] = self.csrf
        kwargs: dict[str, Any] = {"headers": h}
        if params is not None:
            kwargs["params"] = params
        if data is not None:
            kwargs["data"] = data
            h.setdefault("Content-Type", "application/json")
        elif body is not None:
            kwargs["json"] = body
        async with self.http.request(method, self.url(path, server), **kwargs) as resp:
            raw = await resp.read()
            try:
                payload: Any = json.loads(raw.decode("utf-8"))
            except ValueError:
                payload = raw
            return resp.status, payload, resp.headers

    async def login(self, password: str = PASSWORD, server: Optional[DashboardServer] = None) -> str:
        status, data, _h = await self.call("POST", "/api/login", body={"password": password}, csrf=False,
                                           server=server)
        self.assertEqual(status, 200, data)
        self.csrf = data["csrf_token"]
        return self.csrf


class AuthSecurityTest(_DashCase):
    async def test_unauthenticated_requests(self) -> None:
        status, data, headers = await self.call("GET", "/api/overview")
        self.assertEqual(status, 401)
        self.assertEqual(data["ok"], False)
        self.assertIn("error", data)
        self.assertEqual(headers["Cache-Control"], "no-store")
        status, data, _ = await self.call("GET", "/api/auth/status")
        self.assertEqual(status, 200)
        self.assertEqual(data["authenticated"], False)
        self.assertNotIn("csrf_token", data)
        self.assertEqual((data["host"], data["port"], data["bot_names"]), ("127.0.0.1", self.server.port, ["哈基米"]))
        for method, path in (("GET", "/api/sessions"), ("GET", "/api/docs/soul"), ("PUT", "/api/docs/soul"),
                             ("GET", "/api/logs"), ("POST", "/api/cron/tick"), ("GET", "/api/qr.png"),
                             ("GET", "/api/does-not-exist")):
            status, data, _ = await self.call(method, path, body={})
            self.assertEqual(status, 401, path)

    async def test_wrong_password_then_rate_limited(self) -> None:
        for i in range(5):
            status, data, _ = await self.call("POST", "/api/login", body={"password": f"wrong{i}"})
            self.assertEqual(status, 401, i)
            self.assertEqual(data, {"ok": False, "error": "密码错误"})
        status, data, headers = await self.call("POST", "/api/login", body={"password": "wrong6"})
        self.assertEqual(status, 429)
        self.assertEqual(headers["Retry-After"], "60")
        self.assertFalse(data["ok"])
        # 窗口期内即便密码正确也拒绝
        status, _d, _h = await self.call("POST", "/api/login", body={"password": PASSWORD})
        self.assertEqual(status, 429)
        for bad in ({"password": ""}, {"password": 123}, {}, {"password": "x" * 2000}):
            self.assertEqual((await self.call("POST", "/api/login", body=bad))[0], 429)
        self.mono += 61.0   # 滑动窗口过期
        await self.login()
        self.assertNotIn("127.0.0.1", self.server._login_failures)

    async def test_bad_login_bodies_count_as_failures(self) -> None:
        for bad in ({"password": ""}, {"password": 123}, {}):
            self.assertEqual((await self.call("POST", "/api/login", body=bad))[0], 401)
        status, data, _ = await self.call("POST", "/api/login", data=b"[not json")
        self.assertEqual(status, 400)
        self.assertEqual(len(self.server._login_failures["127.0.0.1"]), 3)

    async def test_valid_login_sets_hardened_cookie(self) -> None:
        async with self.http.post(self.url("/api/login"), json={"password": PASSWORD}) as resp:
            self.assertEqual(resp.status, 200)
            data = await resp.json()
            cookie = resp.headers["Set-Cookie"]
        self.assertTrue(data["ok"])
        self.assertGreaterEqual(len(data["csrf_token"]), 24)
        self.assertTrue(cookie.startswith("wx_dash_session="))
        self.assertIn("HttpOnly", cookie)
        self.assertRegex(cookie, r"(?i)SameSite=Lax")
        self.assertIn("Path=/", cookie)
        self.assertNotIn("Secure", cookie)   # 纯回环 HTTP 不加 Secure
        sid = cookie.split(";", 1)[0].split("=", 1)[1]
        self.assertGreaterEqual(len(sid), 40)
        self.csrf = data["csrf_token"]
        status, st, _ = await self.call("GET", "/api/auth/status")
        self.assertEqual((status, st["authenticated"], st["csrf_token"]), (200, True, self.csrf))
        status, _ov, _ = await self.call("GET", "/api/overview")
        self.assertEqual(status, 200)

        async with self.http.post(self.url("/api/login"), json={"password": PASSWORD},
                                  headers={"X-Forwarded-Proto": "https"}) as resp:
            self.assertIn("Secure", resp.headers["Set-Cookie"])

    async def test_csrf_required_for_state_changes(self) -> None:
        await self.login()
        body = {"enable": False}
        status, data, _ = await self.call("POST", "/api/settings/active-reply", body=body, csrf=False)
        self.assertEqual(status, 403)
        self.assertFalse(data["ok"])
        status, _d, _ = await self.call("POST", "/api/settings/active-reply", body=body, csrf=False,
                                        headers={"X-CSRF-Token": self.csrf[:-1] + "x"})
        self.assertEqual(status, 403)
        self.assertTrue(self.gw.active_reply_enabled)
        for method, path in (("PUT", "/api/docs/soul"), ("DELETE", "/api/cron/job_a"), ("POST", "/api/logout"),
                             ("PATCH", "/api/settings/active-reply")):
            self.assertEqual((await self.call(method, path, body={}, csrf=False))[0], 403, path)
        self.assertIn("job_a", self.cron.jobs)
        status, data, _ = await self.call("POST", "/api/settings/active-reply", body=body)
        self.assertEqual(status, 200, data)
        self.assertFalse(self.gw.active_reply_enabled)

    async def test_fetch_metadata_blocks_cross_site_before_auth(self) -> None:
        xs = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}
        status, data, headers = await self.call("GET", "/api/overview", headers=xs)
        self.assertEqual(status, 403)   # 没有 Cookie 也是 403 而不是 401：在鉴权之前拦截
        self.assertEqual(data["error"], "cross-site request blocked")
        self.assertIn("Sec-Fetch-Site", headers["Vary"])
        await self.login()
        self.assertEqual((await self.call("GET", "/api/overview", headers=xs))[0], 403)
        self.assertEqual((await self.call("GET", "/api/overview", headers={"Sec-Fetch-Site": "same-origin"}))[0], 200)
        # 跨站登录尝试在校验密码之前就被拒绝，不计入失败次数
        status, _d, _ = await self.call("POST", "/api/login", body={"password": "bad"}, headers=xs, csrf=False)
        self.assertEqual(status, 403)
        self.assertNotIn("127.0.0.1", self.server._login_failures)
        nav = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        self.assertEqual((await self.call("GET", "/", headers=nav))[0], 200)
        self.assertEqual((await self.call("GET", "/api/overview", headers=nav))[0], 403)
        self.assertEqual((await self.call("GET", "/", headers={**nav, "Sec-Fetch-Dest": "embed"}))[0], 403)
        self.assertEqual((await self.call("GET", "/", headers={**nav, "Sec-Fetch-Dest": "object"}))[0], 403)
        self.assertEqual((await self.call("POST", "/api/logout", headers=nav, body={}))[0], 403)
        for site in ("same-site", "none"):
            self.assertEqual((await self.call("GET", "/api/overview", headers={"Sec-Fetch-Site": site,
                                                                               "Sec-Fetch-Mode": "cors"}))[0], 200)

    async def test_logout_clears_session(self) -> None:
        await self.login()
        sid = next(iter(self.server._sessions))
        status, data, headers = await self.call("POST", "/api/logout", body={})
        self.assertEqual((status, data), (200, {"ok": True}))
        self.assertEqual(headers["Clear-Site-Data"], '"cookies", "storage", "cache"')
        self.assertEqual(self.server._sessions, {})
        self.assertEqual((await self.call("GET", "/api/overview"))[0], 401)
        # 旧 Cookie 被重放也无效（服务端会话已删除）
        async with self.http.get(self.url("/api/overview"), headers={"Cookie": f"wx_dash_session={sid}"}) as r:
            self.assertEqual(r.status, 401)

    async def test_session_expiry_and_lru_eviction(self) -> None:
        await self.login()
        self.mono += self.server.session_ttl_s + 1
        self.assertEqual((await self.call("GET", "/api/overview"))[0], 401)
        for _ in range(dashboard_server.MAX_SESSIONS + 5):
            self.server._new_session()
        self.assertEqual(len(self.server._sessions), dashboard_server.MAX_SESSIONS)

    async def test_index_html_csp_nonce_and_security_headers(self) -> None:
        nonces = []
        for _ in range(2):
            async with self.http.get(self.url("/")) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.content_type, "text/html")
                html = await resp.text()
                h = resp.headers
            csp = h["Content-Security-Policy"]
            m = re.search(r"script-src 'nonce-([A-Za-z0-9_-]+)' 'strict-dynamic' 'report-sample'", csp)
            self.assertIsNotNone(m, csp)
            nonce = m.group(1)
            script_nonces = re.findall(r'<script nonce="([^"]+)"', html)
            self.assertEqual(len(script_nonces), 2)
            self.assertEqual(set(script_nonces), {nonce})
            self.assertNotIn("__CSP_NONCE__", html)
            for part in ("default-src 'self'", "style-src 'self'", "img-src 'self' data:", "connect-src 'self'",
                         "object-src 'none'", "base-uri 'none'", "frame-ancestors 'none'", "form-action 'self'"):
                self.assertIn(part, csp)
            self.assertEqual(h["X-Frame-Options"], "DENY")
            self.assertEqual(h["X-Content-Type-Options"], "nosniff")
            self.assertEqual(h["Cross-Origin-Resource-Policy"], "same-origin")
            self.assertEqual(h["Cross-Origin-Opener-Policy"], "same-origin-allow-popups")
            self.assertEqual(h["Referrer-Policy"], "strict-origin-when-cross-origin")
            self.assertEqual(h["Permissions-Policy"], "camera=(), geolocation=(), microphone=()")
            self.assertIn("Sec-Fetch-Site", h["Vary"])
            self.assertIn("Sec-Fetch-Dest", h["Vary"])
            nonces.append(nonce)
        self.assertNotEqual(nonces[0], nonces[1])
        # meta color-scheme 后紧跟非 module、非 defer 的内联主题脚本
        self.assertRegex(html, r'<meta name="color-scheme" content="light dark">\s*<script nonce="[^"]+">\s*try\{')

        for name, ctype in (("styles.css", "text/css"), ("app.js", "text/javascript")):
            async with self.http.get(self.url(f"/static/{name}")) as resp:
                self.assertEqual((resp.status, resp.content_type), (200, ctype))
                self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(resp.headers["Cache-Control"], "no-cache")
        for bad in ("/static/index.html", "/static/..%2F..%2Fdashboard_server.py", "/static/secret.txt"):
            async with self.http.get(self.url(bad)) as resp:
                self.assertEqual(resp.status, 404, bad)

    async def test_api_json_responses_carry_security_headers(self) -> None:
        await self.login()
        status, _d, h = await self.call("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(h["Cache-Control"], "no-store")
        self.assertEqual(h["X-Frame-Options"], "DENY")
        self.assertIn("default-src 'none'", h["Content-Security-Policy"])
        status, data, _ = await self.call("GET", "/api/nope")
        self.assertEqual((status, data), (404, {"ok": False, "error": "not found"}))
        status, data, _ = await self.call("DELETE", "/api/settings", body={})
        self.assertEqual(status, 405)
        self.assertFalse(data["ok"])

    async def test_non_loopback_without_strong_password_falls_back(self) -> None:
        with self.assertLogs("dashboard_server", level="WARNING") as cm:
            srv = await self.start_server({"host": "0.0.0.0", "password": ""})
        self.assertEqual(srv.requested_host, "0.0.0.0")
        self.assertEqual(srv.host, "127.0.0.1")
        self.assertTrue(any("refusing to listen on non-loopback" in m for m in cm.output))
        async with self.http.get(self.url("/api/auth/status", srv)) as r:
            self.assertEqual((await r.json())["host"], "127.0.0.1")

        def guard(cfg: dict[str, Any], env: Optional[dict[str, str]] = None) -> str:
            s = DashboardServer(self.gw, cfg, env=env or {}, hermes_home=self.tmp / "unused")
            return s.apply_bind_guard()

        self.assertEqual(guard({"host": "0.0.0.0", "password": "short-pw"}), "127.0.0.1")
        self.assertEqual(guard({"host": "0.0.0.0"}, {"WX_DASHBOARD_PASSWORD": "tooshort"}), "127.0.0.1")
        self.assertEqual(guard({"host": "0.0.0.0", "password": "a-strong-passphrase"}), "0.0.0.0")
        self.assertEqual(guard({"host": "192.168.1.5"}, {"WX_DASHBOARD_PASSWORD": "env-strong-password"}), "192.168.1.5")
        sha = "sha256:" + hashlib.sha256(b"x").hexdigest()
        self.assertEqual(guard({"host": "0.0.0.0", "password": sha}), "0.0.0.0")
        for loop in ("127.0.0.1", "::1", "localhost"):
            self.assertEqual(guard({"host": loop}), loop)

    async def test_auto_generated_password_file(self) -> None:
        home = self.tmp / "fresh_home"
        with self.assertLogs("dashboard_server", level="INFO") as cm:
            srv = await self.start_server({"password": ""}, hermes_home=home)
        pw_file = home / "dashboard_password"
        self.assertTrue(pw_file.is_file())
        password = pw_file.read_text(encoding="utf-8").strip()
        self.assertGreaterEqual(len(password), 24)
        self.assertTrue(srv.password_source.startswith("generated "))
        logs = "\n".join(cm.output)
        self.assertIn(f"Dashboard password initialized and saved to {pw_file}", logs)
        self.assertNotIn(password, logs)
        if os.name == "posix":
            self.assertEqual(pw_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in home.iterdir()], ["dashboard_password"])
        self.assertNotIn("dashboard_password", [p.name for p in self.home.iterdir()])

        async with self.http.post(self.url("/api/login", srv), json={"password": password}) as r:
            self.assertEqual(r.status, 200)
        with self.assertLogs("dashboard_server", level="INFO") as cm2:
            srv2 = await self.start_server({}, hermes_home=home)
        self.assertTrue(srv2.password_source.startswith("file "))
        self.assertNotIn(password, "\n".join(cm2.output))
        self.assertEqual(pw_file.read_text(encoding="utf-8").strip(), password)

    async def test_password_precedence_and_sha256(self) -> None:
        sha = "sha256:" + hashlib.sha256(b"from-hash-123").hexdigest().upper()
        with self.assertLogs("dashboard_server", level="INFO") as cm:
            srv = await self.start_server({"password": sha}, env={"WX_DASHBOARD_PASSWORD": "env-password"})
        self.assertEqual(srv.password_source, "config (sha256)")
        self.assertNotIn("from-hash-123", "\n".join(cm.output))
        self.assertTrue(srv.check_password("from-hash-123"))
        self.assertFalse(srv.check_password(sha))
        self.assertFalse(srv.check_password("env-password"))
        env_srv = DashboardServer(self.gw, {}, env={"WX_DASHBOARD_PASSWORD": "env-password"}, hermes_home=self.tmp / "h2")
        self.assertEqual(env_srv.resolve_password(), "env WX_DASHBOARD_PASSWORD")
        self.assertTrue(env_srv.check_password("env-password"))
        self.assertFalse(env_srv.check_password("env-passwor"))
        self.assertFalse((self.tmp / "h2").exists())   # 有显式密码时绝不写密码文件
        self.assertTrue(self.server.check_password(PASSWORD))
        self.assertFalse(self.server.check_password(PASSWORD + " "))


class OverviewSessionsTest(_DashCase):
    async def test_overview_snapshot_is_complete_and_sanitized(self) -> None:
        await self.login()
        self.gw._observed_avatar_hashes["LY"] = "abcdef0123456789"
        self.gw._private_names[123] = "owner"
        status, ov, _ = await self.call("GET", "/api/overview")
        self.assertEqual(status, 200, ov)
        for key in ("gateway", "archive", "model", "watchdog", "bridge_heartbeat", "cron", "compat",
                    "active_reply", "observed_avatar_hashes"):
            self.assertIn(key, ov)
        self.assertNotIn("harness", ov)
        g = ov["gateway"]
        self.assertEqual((g["ws_connected"], g["ws_auth_enabled"]), (False, True))
        self.assertEqual(g["connected_groups"], [{"group_id": GID, "group_name": "demo-group", "cached_messages": 0}])
        self.assertEqual(g["connected_privates"], [{"user_id": 123, "name": "owner"}])
        self.assertIn("uptime_s", g)
        self.assertEqual(ov["archive"]["enabled"], True)
        self.assertEqual(ov["archive"]["stats"]["retention_days"], 90)
        m = ov["model"]
        self.assertEqual((m["provider"], m["model"], m["region"], m["reasoning_effort"]),
                         ("vertex", "google/gemini-4-hydrogen", "global", "high"))
        self.assertEqual(m["fallback_providers"][0], {"provider": "custom", "model": "m-1", "region": "eu",
                                                      "base_url_host": "proxy.example.com"})
        for fb in m["fallback_providers"]:
            self.assertNotIn("api_key", fb)
        self.assertEqual(ov["active_reply"], {"enable": True, "cooldown_s": 90.0, "min_messages": 3, "probability": 0.22})
        self.assertEqual(ov["observed_avatar_hashes"], {"LY": "abcdef01"})
        self.assertIn("last_tick_at", ov["cron"])
        self.assertEqual(ov["watchdog"], {"health": None, "qr_available": False, "need_scan": False})
        self.assertEqual(ov["bridge_heartbeat"], {"heartbeat": None, "age_s": None})
        raw = json.dumps(ov, ensure_ascii=False)
        for secret in (FB_SECRET, WS_TOKEN, PASSWORD):
            self.assertNotIn(secret, raw)

        (self.base / "health.json").write_text(json.dumps({"state": "logged_out", "detail": "请扫码"}), encoding="utf-8")
        (self.base / "wx_login_qr.png").write_bytes(PNG)
        (self.base / "bridge_heartbeat.json").write_text(json.dumps({"ts": time.time() - 30, "windows": 2}),
                                                         encoding="utf-8")
        _s, ov, _ = await self.call("GET", "/api/overview")
        self.assertTrue(ov["watchdog"]["need_scan"])
        self.assertTrue(ov["watchdog"]["qr_available"])
        self.assertEqual(ov["watchdog"]["health"]["detail"], "请扫码")
        self.assertGreaterEqual(ov["bridge_heartbeat"]["age_s"], 29)
        self.assertLess(ov["bridge_heartbeat"]["age_s"], 120)

    async def test_harness_endpoint_removed(self) -> None:
        await self.login()
        _s, ov, _ = await self.call("GET", "/api/overview")
        self.assertNotIn("harness", ov)
        status, _data, _ = await self.call("POST", "/api/harness", body={"role": "admin", "name": "dsh"})
        self.assertEqual(status, 404)
        # 旧版状态文件里残留的 "harness" 键：加载时静默忽略，下次保存即消失
        self.state_file.write_text(json.dumps({"version": 1, "histories": {}, "harness": {"admin": "dsh"},
                                               "group_names": {str(GID): "demo-group"}}), encoding="utf-8")
        gw = self.make_gateway()
        self.assertEqual(gw._group_names.get(GID), "demo-group")
        self.assertNotIn("harness", gw._snapshot_state())
        gw._save_state()
        self.assertNotIn("harness", json.loads(self.state_file.read_text(encoding="utf-8")))

    async def test_sessions_list_stop_and_reset(self) -> None:
        await self.login()
        group_sid, priv_sid = f"wechat:group:{GID}", "wechat:private:123"
        self.gw._private_names[123] = "owner"
        self.gw._histories[group_sid] = [{"role": "user", "content": "x" * 300}]
        self.gw._histories[priv_sid] = [{"role": "user", "content": [{"type": "text", "text": "看图"}, {"type": "image_url"}]}]
        self.primary.block = True
        t = threading.Thread(target=self.primary.run_turn, args=(make_req(session_id=priv_sid),))
        t.start()
        try:
            self.assertTrue(self.primary.started.wait(5))
            status, data, _ = await self.call("GET", "/api/sessions")
            self.assertEqual(status, 200)
            items = {it["session_id"]: it for it in data["items"]}
            self.assertEqual(items[group_sid]["chat_type"], "group")
            self.assertEqual(items[group_sid]["label"], "demo-group")
            self.assertEqual(len(items[group_sid]["last_preview"]), 120)
            self.assertFalse(items[group_sid]["running"])
            self.assertEqual(items[priv_sid]["label"], "owner")
            self.assertEqual(items[priv_sid]["last_preview"], "看图")
            self.assertTrue(items[priv_sid]["running"])
            status, data, _ = await self.call("POST", "/api/sessions/stop", body={"session_id": group_sid})
            self.assertEqual((status, data), (200, {"ok": True, "stopped": False}))
            status, data, _ = await self.call("POST", "/api/sessions/stop", body={"session_id": priv_sid})
            self.assertEqual((status, data), (200, {"ok": True, "stopped": True}))
        finally:
            self.primary.release.set()
            t.join(5)
        self.assertEqual(self.primary.interrupted, [priv_sid])

        status, data, _ = await self.call("POST", "/api/sessions/reset", body={"session_id": group_sid})
        self.assertEqual((status, data), (200, {"ok": True, "cleared": True}))
        self.assertNotIn(group_sid, self.gw._histories)
        saved = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertNotIn(group_sid, saved["histories"])
        self.assertIn(priv_sid, saved["histories"])
        self.assertEqual((await self.call("POST", "/api/sessions/reset", body={"session_id": group_sid}))[1]["cleared"],
                         False)
        for bad in ("", "x", "wechat:group:abc", "wechat:other:1", 123, None, "wechat:group:1; rm -rf /"):
            status, data, _ = await self.call("POST", "/api/sessions/stop", body={"session_id": bad})
            self.assertEqual(status, 400, bad)
        self.assertEqual((await self.call("POST", "/api/sessions/reset", body=["not", "a", "dict"]))[0], 400)


class ArchiveApiTest(_DashCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await asyncio.to_thread(self._seed)   # SQLite 写入放到线程里，避免 asyncio 调试模式的慢回调告警
        await self.login()

    def _seed(self) -> None:
        rec = self.gw._archive_record
        self.gw._group_names[OLD_GID] = "old group"
        self.now -= 10 * 86400
        self.old_id = rec(OLD_GID, sender_name="Bob", sender_id=2, is_admin=False, is_bot=False, text="旧群里也聊天气")
        del self.gw._group_names[OLD_GID]
        self.now += 9 * 86400
        self.ids = [rec(GID, sender_name=f"u{i}", sender_id=10 + i, is_admin=False, is_bot=False, text=f"闲聊 {i}")
                    for i in range(12)]
        self.now += 3600
        self.hit_id = rec(GID, sender_name="LY", sender_id=1, is_admin=False, is_bot=False, text="今天的天气真不错")
        self.xss_id = rec(GID, sender_name=XSS, sender_id=3, is_admin=False, is_bot=False, text=f"看这个 {XSS}")
        self.bot_id = rec(GID, sender_name="哈基米", sender_id=100001, is_admin=False, is_bot=True, text="天气好喵")
        self.after_ids = [rec(GID, sender_name="u", sender_id=9, is_admin=False, is_bot=False, text=f"后续 {i}")
                          for i in range(10)]
        self.now = time.time()

    async def search(self, **params: Any) -> tuple[int, Any]:
        status, data, _ = await self.call("GET", "/api/archive/search", params=params)
        return status, data

    async def test_groups_merge_archived_and_connected(self) -> None:
        self.gw._group_names[555] = "new empty group"
        status, data, _ = await self.call("GET", "/api/archive/groups")
        self.assertEqual(status, 200)
        groups = {g["group_id"]: g for g in data["items"]}
        self.assertEqual(groups[GID]["group_name"], "demo-group")
        self.assertEqual(groups[GID]["message_count"], 25)
        self.assertTrue(groups[GID]["connected"])
        self.assertEqual(groups[OLD_GID]["group_name"], "old group")
        self.assertFalse(groups[OLD_GID]["connected"])
        self.assertEqual(groups[555], {"group_id": 555, "group_name": "new empty group", "message_count": 0,
                                       "first_ts": None, "last_ts": None, "connected": True})

    async def test_search_cjk_xss_filters_and_pagination(self) -> None:
        status, data = await self.search(query="天气")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["total"], 3)
        self.assertEqual([i["id"] for i in data["items"]], [self.bot_id, self.hit_id, self.old_id])
        self.assertTrue(data["items"][0]["is_bot"])
        self.assertEqual(data["items"][2]["group_name"], "old group")
        self.assertEqual((data["offset"], data["limit"], data["truncated"]), (0, 30, False))

        status, data = await self.search(query="天气", group_id=GID)
        self.assertEqual([i["id"] for i in data["items"]], [self.bot_id, self.hit_id])
        status, data = await self.search(query="天气", days=2)
        self.assertEqual(data["total"], 2)
        status, data = await self.search(query=XSS)
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["items"][0]["text"], f"看这个 {XSS}")   # JSON 原样返回，前端只用 textContent 渲染
        self.assertEqual(data["items"][0]["sender_name"], XSS)
        status, data = await self.search(sender="LY")
        self.assertEqual([i["id"] for i in data["items"]], [self.hit_id])

        status, data = await self.search(group_id=GID, limit=5, offset=0)
        self.assertEqual((data["total"], len(data["items"]), data["truncated"]), (25, 5, True))
        status, page2 = await self.search(group_id=GID, limit=5, offset=5)
        self.assertFalse({i["id"] for i in data["items"]} & {i["id"] for i in page2["items"]})
        status, data = await self.search(limit=1000)
        self.assertEqual(data["limit"], 100)
        status, data = await self.search(limit=0)
        self.assertEqual(data["limit"], 1)
        day = time.strftime("%Y-%m-%d", time.localtime(self.now - 10 * 86400))
        status, data = await self.search(since=day, until=day)
        self.assertEqual([i["id"] for i in data["items"]], [self.old_id])

        for bad in ({"group_id": "abc"}, {"days": "-1"}, {"days": "nan"}, {"since": "yesterday"},
                    {"limit": "ten"}, {"query": "x" * 201}, {"sender": "y" * 65}):
            status, data = await self.search(**bad)
            self.assertEqual(status, 400, bad)
            self.assertFalse(data["ok"])

    async def test_context_is_group_isolated(self) -> None:
        status, data, _ = await self.call("GET", "/api/archive/context", params={"group_id": GID, "message_id": self.hit_id})
        self.assertEqual(status, 200, data)
        ids = [m["id"] for m in data["items"]]
        self.assertEqual(len(ids), 17)
        self.assertEqual(ids[8], self.hit_id)
        self.assertNotIn(self.old_id, ids)
        self.assertEqual((data["group_id"], data["message_id"]), (GID, self.hit_id))
        status, data, _ = await self.call("GET", "/api/archive/context",
                                          params={"group_id": GID, "message_id": self.hit_id, "before": 50, "after": 1})
        self.assertEqual(len(data["items"]), 12 + 1 + 1)   # before 上限 20，但命中前同群只有 12 条
        # 跨群探测：把旧群消息 id 配上当前群 -> 空
        status, data, _ = await self.call("GET", "/api/archive/context", params={"group_id": GID, "message_id": self.old_id})
        self.assertEqual((status, data["items"]), (200, []))
        for bad in ({"group_id": GID}, {"message_id": self.hit_id}, {"group_id": "x", "message_id": 1},
                    {"group_id": GID, "message_id": 0}):
            self.assertEqual((await self.call("GET", "/api/archive/context", params=bad))[0], 400, bad)

    async def test_archive_disabled(self) -> None:
        self.gw.archive.close()
        self.gw.archive = None
        self.gw._archive_status = "disabled"
        status, data = await self.search(query="x")
        self.assertEqual(status, 503)
        status, data, _ = await self.call("GET", "/api/archive/groups")
        self.assertEqual((status, [g["group_id"] for g in data["items"]]), (200, [GID]))


class ModelPresetTest(_DashCase):
    async def test_model_switch_and_validation(self) -> None:
        await self.login()
        status, data, _ = await self.call("POST", "/api/model", body={"model": "hydrogen", "reasoning_effort": "medium"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["model"]["reasoning_effort"], "medium")
        self.assertEqual(self.cfg_mgr.get_reasoning_effort(), "medium")
        status, data, _ = await self.call("POST", "/api/model", body={"model": "google/gemini-2.5-pro"})
        self.assertEqual((status, data["model"]["model"]), (200, "google/gemini-2.5-pro"))
        before = self.cfg_mgr.load()
        for bad in ({}, {"model": "a b"}, {"model": "x\ny"}, {"model": 5}, {"reasoning_effort": "ultra"},
                    {"model": "neon", "reasoning_effort": "bogus"}, {"reasoning_effort": ["high"]}):
            status, data, _ = await self.call("POST", "/api/model", body=bad)
            self.assertEqual(status, 400, bad)
        self.assertEqual(self.cfg_mgr.load(), before)   # 失败的请求不改任何配置

    async def test_preset_apply(self) -> None:
        await self.login()
        (self.home / "presets").mkdir()
        (self.home / "presets" / "fast.yaml").write_text(
            "model:\n  provider: vertex\n  default: google/gemini-2.5-flash\nagent:\n  reasoning_effort: low\n",
            encoding="utf-8")
        status, data, _ = await self.call("POST", "/api/preset", body={"name": "fast"})
        self.assertEqual(status, 200, data)
        self.assertEqual((data["preset"]["model"], data["model"]["reasoning_effort"]), ("google/gemini-2.5-flash", "low"))
        _s, ov, _ = await self.call("GET", "/api/overview")
        self.assertEqual(ov["model"]["presets"], ["fast"])
        self.assertEqual((await self.call("POST", "/api/preset", body={"name": "nope"}))[0], 404)
        for bad in ({"name": "../fast"}, {"name": ""}, {}, {"name": 3}):
            self.assertEqual((await self.call("POST", "/api/preset", body=bad))[0], 400, bad)


class DocsApiTest(_DashCase):
    async def test_doc_get_put_backup_and_atomicity(self) -> None:
        await self.login()
        status, data, _ = await self.call("GET", "/api/docs/soul")
        self.assertEqual(status, 200)
        self.assertEqual(data, {"ok": True, "key": "soul", "filename": "SOUL.md", "exists": False, "content": "",
                                "mtime": None, "size_bytes": 0})
        status, data, _ = await self.call("PUT", "/api/docs/soul", body={"content": "你是哈基米。\n", "base_mtime": None})
        self.assertEqual(status, 200, data)
        self.assertFalse(data["backup"])
        soul = self.home / "SOUL.md"
        self.assertEqual(soul.read_text(encoding="utf-8"), "你是哈基米。\n")
        self.assertFalse((self.home / "SOUL.md.bak").exists())

        _s, cur, _ = await self.call("GET", "/api/docs/soul")
        self.assertEqual((cur["exists"], cur["content"], cur["size_bytes"]), (True, "你是哈基米。\n", len("你是哈基米。\n".encode())))
        status, data, _ = await self.call("PUT", "/api/docs/soul", body={"content": "v2 傲娇", "base_mtime": cur["mtime"]})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["backup"])
        self.assertEqual((self.home / "SOUL.md.bak").read_text(encoding="utf-8"), "你是哈基米。\n")
        self.assertEqual(soul.read_text(encoding="utf-8"), "v2 傲娇")
        # 乐观并发：拿着旧 mtime 保存 -> 409，文件不变
        os.utime(soul, (cur["mtime"] + 50, cur["mtime"] + 50))
        status, data, _ = await self.call("PUT", "/api/docs/soul", body={"content": "v3", "base_mtime": cur["mtime"]})
        self.assertEqual(status, 409)
        self.assertEqual(soul.read_text(encoding="utf-8"), "v2 傲娇")
        status, data, _ = await self.call("PUT", "/api/docs/soul", body={"content": "v3"})   # 不带 base_mtime：直接覆盖
        self.assertEqual(status, 200)
        self.assertEqual((self.home / "SOUL.md.bak").read_text(encoding="utf-8"), "v2 傲娇")
        self.assertEqual(sorted(p.name for p in self.home.iterdir() if p.name.startswith(".")), [])

        status, data, _ = await self.call("PUT", "/api/docs/memory", body={"content": "- 喜欢猫"})
        self.assertEqual(status, 200)
        self.assertEqual((self.home / "memories" / "MEMORY.md").read_text(encoding="utf-8"), "- 喜欢猫")
        _s, data, _ = await self.call("GET", "/api/docs/user")
        self.assertEqual(data["filename"], "USER.md")

    async def test_doc_allowlist_and_size_limit(self) -> None:
        (self.home / ".env").write_text("SECRET=1", encoding="utf-8")
        await self.login()
        for key in ("env", ".env", "..%2F.env", "..%2F..%2Fetc%2Fpasswd", "SOUL.md", "config", "Soul"):
            for method in ("GET", "PUT"):
                status, data, _ = await self.call(method, f"/api/docs/{key}", body={"content": "x"})
                self.assertEqual(status, 404, (method, key))
                self.assertFalse(data["ok"])
        self.assertEqual((self.home / ".env").read_text(encoding="utf-8"), "SECRET=1")
        status, data, _ = await self.call("PUT", "/api/docs/soul", body={"content": "猫" * 87382})   # 262146 字节
        self.assertEqual(status, 413)
        self.assertFalse((self.home / "SOUL.md").exists())
        status, _d, _ = await self.call("PUT", "/api/docs/soul", body={"content": "a" * 262144})
        self.assertEqual(status, 200)
        for bad in ({"content": 5}, {}, {"content": "x", "base_mtime": "yesterday"}):
            self.assertEqual((await self.call("PUT", "/api/docs/soul", body=bad))[0], 400, bad)
        status, data, _ = await self.call("PUT", "/api/docs/soul", data=io.BytesIO(b"x" * (3 * 1024 * 1024)))
        self.assertEqual(status, 413)


class LogsQrTest(_DashCase):
    async def test_logs_tail_with_redaction(self) -> None:
        fake_google = "AIza" + "SyFakeKey1234567890123456"
        fake_openai = "sk-" + "abcdef12345678901234"
        log_lines = [
            "2024-05-01 INFO normal line 中文",
            "Authorization: Bearer secret123",
            f"google key {fake_google} used",
            f"openai {fake_openai} used",
            "login password=hunter2 token: abc.def secret=s3cr3t",
            '{"onebot_access_token": "zzz-json-token", "api_key":"k-123"}',
        ]
        (self.base / "logs" / "hermes_gateway.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
        await self.login()
        status, data, _ = await self.call("GET", "/api/logs", params={"source": "gateway"})
        self.assertEqual(status, 200, data)
        self.assertEqual((data["source"], data["exists"], len(data["lines"])), ("gateway", True, 6))
        joined = "\n".join(data["lines"])
        for secret in ("secret123", fake_google, fake_openai, "hunter2",
                       "abc.def", "s3cr3t", "zzz-json-token", "k-123"):
            self.assertNotIn(secret, joined)
        self.assertEqual(data["lines"][0], "2024-05-01 INFO normal line 中文")
        self.assertIn("Bearer [REDACTED]", joined)
        self.assertIn("password=[REDACTED]", joined)

        status, data, _ = await self.call("GET", "/api/logs", params={"source": "gateway", "lines": 2})
        self.assertEqual(len(data["lines"]), 2)
        status, data, _ = await self.call("GET", "/api/logs", params={"source": "bridge"})
        self.assertEqual((status, data["exists"], data["lines"]), (200, False, []))
        for bad in ({"source": "config"}, {"source": "../config.json"}, {"source": "gateway", "lines": "x"}):
            status, data, _ = await self.call("GET", "/api/logs", params=bad)
            self.assertEqual(status, 400, bad)

        big = "".join(f"line {i:05d} " + "y" * 80 + "\n" for i in range(3000))
        (self.base / "logs" / "wxbridge.log").write_text(big, encoding="utf-8")
        status, data, _ = await self.call("GET", "/api/logs", params={"source": "bridge", "lines": 99999})
        self.assertEqual(len(data["lines"]), 500)
        self.assertTrue(data["lines"][-1].startswith("line 02999 "))
        self.assertTrue(all(re.fullmatch(r"line \d{5} y{80}", ln) for ln in data["lines"]))

    async def test_log_files_config_override(self) -> None:
        custom = self.tmp / "elsewhere.log"
        custom.write_text("hello\n", encoding="utf-8")
        srv = await self.start_server({"password": PASSWORD, "log_files": {"bridge": str(custom)}})
        await self.login(server=srv)
        status, data, _ = await self.call("GET", "/api/logs", params={"source": "bridge"}, server=srv)
        self.assertEqual((status, data["lines"]), (200, ["hello"]))

    async def test_redact_helper(self) -> None:
        self.assertEqual(redact_secrets("x-api-key: abcd"), "x-api-key: [REDACTED]")
        self.assertEqual(redact_secrets("nothing here"), "nothing here")
        self.assertNotIn("ya29.", redact_secrets("ya29." + "a0AfH6SMBxxxxxxxxxxxxxxxxxxxx"))

    async def test_qr_png_served_only_from_safe_paths(self) -> None:
        await self.login()
        status, data, _ = await self.call("GET", "/api/qr.png")
        self.assertEqual(status, 404)
        outside = self.tmp / "wx_secret_qr.png"   # 不在 base / qr_tmp 目录下
        outside.write_bytes(PNG)
        health = self.base / "health.json"
        for qr_path in (str(self.base / ".." / "wx_secret_qr.png"), str(outside), "/etc/passwd",
                        str(self.base / "secret.png")):
            if qr_path.endswith("secret.png"):
                (self.base / "secret.png").write_bytes(PNG)
            health.write_text(json.dumps({"state": "logged_out", "qr_path": qr_path}), encoding="utf-8")
            status, _d, _ = await self.call("GET", "/api/qr.png")
            self.assertEqual(status, 404, qr_path)
            _s, ov, _ = await self.call("GET", "/api/overview")
            self.assertFalse(ov["watchdog"]["qr_available"], qr_path)
        # 名字对但内容不是 PNG
        (self.base / "wx_login_qr.png").write_bytes(b"GIF89a not a png")
        self.assertEqual((await self.call("GET", "/api/qr.png"))[0], 404)
        # health.qr_path 指向允许目录里的合法文件
        good = self.qr_tmp / "wx_custom_qr.png"
        good.write_bytes(PNG)
        health.write_text(json.dumps({"state": "logged_out", "qr_path": str(good)}), encoding="utf-8")
        async with self.http.get(self.url("/api/qr.png")) as resp:
            self.assertEqual((resp.status, resp.content_type), (200, "image/png"))
            self.assertEqual(await resp.read(), PNG)
            self.assertEqual(resp.headers["Cache-Control"], "no-store")
        # 兜底路径：start_wx_vps.sh 的 /tmp/wx_qr_crop.png
        health.write_text(json.dumps({"state": "logged_out"}), encoding="utf-8")
        good.unlink()
        (self.qr_tmp / "wx_qr_crop.png").write_bytes(PNG)
        self.assertEqual((await self.call("GET", "/api/qr.png"))[0], 200)

    @unittest.skipUnless(os.name == "posix", "symlinks need POSIX")
    async def test_qr_symlink_escape_rejected(self) -> None:
        await self.login()
        target = self.tmp / "outside_dir"
        target.mkdir()
        (target / "real.png").write_bytes(PNG)
        os.symlink(target / "real.png", self.base / "wx_login_qr.png")
        self.assertEqual((await self.call("GET", "/api/qr.png"))[0], 404)


class CronSettingsTest(_DashCase):
    async def test_cron_list_toggle_delete(self) -> None:
        await self.login()
        status, data, _ = await self.call("GET", "/api/cron")
        self.assertEqual(status, 200, data)
        self.assertEqual((data["available"], data["source"]), (True, "module"))
        jobs = {j["id"]: j for j in data["jobs"]}
        self.assertEqual(jobs["job_a"]["schedule"], "每天 08:00")
        self.assertFalse(jobs["job_a"]["paused"])
        self.assertTrue(jobs["job_b"]["paused"])
        self.assertNotIn("sk-abcdef", jobs["job_a"]["prompt_preview"])
        self.assertIn("enabled", data["status"])

        status, data, _ = await self.call("POST", "/api/cron/job_a/toggle", body={})
        self.assertEqual((status, data["job"]["paused"]), (200, True))
        self.assertEqual(self.cron.jobs["job_a"]["state"], "paused")
        status, data, _ = await self.call("POST", "/api/cron/job_a/toggle", body={})
        self.assertEqual(data["job"]["paused"], False)
        self.assertEqual((await self.call("POST", "/api/cron/missing/toggle", body={}))[0], 404)
        self.assertEqual((await self.call("POST", "/api/cron/bad%20id!/toggle", body={}))[0], 400)

        status, data, _ = await self.call("DELETE", "/api/cron/job_b")
        self.assertEqual((status, data), (200, {"ok": True, "removed": True}))
        self.assertNotIn("job_b", self.cron.jobs)
        self.assertEqual((await self.call("DELETE", "/api/cron/job_b"))[0], 404)

    async def test_cron_without_hermes_module(self) -> None:
        (self.home / "cron").mkdir()
        (self.home / "cron" / "jobs.json").write_text(json.dumps({"jobs": [{"id": "j1", "name": "离线任务"}]}),
                                                      encoding="utf-8")
        srv = await self.start_server({"password": PASSWORD}, cron_module=False)
        await self.login(server=srv)
        status, data, _ = await self.call("GET", "/api/cron", server=srv)
        self.assertEqual((status, data["available"], data["source"]), (200, False, "file"))
        self.assertEqual([j["name"] for j in data["jobs"]], ["离线任务"])
        self.assertEqual((await self.call("POST", "/api/cron/j1/toggle", body={}, server=srv))[0], 501)
        self.assertEqual((await self.call("DELETE", "/api/cron/j1", server=srv))[0], 501)
        (self.home / "cron" / "jobs.json").write_text("{broken", encoding="utf-8")
        status, data, _ = await self.call("GET", "/api/cron", server=srv)
        self.assertEqual((status, data["jobs"], data["source"]), (200, [], "none"))

    async def test_cron_manual_tick(self) -> None:
        calls: list[dict[str, Any]] = []

        def fake_tick(**kw: Any) -> int:
            calls.append(kw)
            return 2

        self.gw._cron_tick_fn = fake_tick
        await self.login()
        status, data, _ = await self.call("POST", "/api/cron/tick", body={})
        self.assertEqual(status, 200, data)
        self.assertEqual((data["ran"], data["status"]["last_jobs"], data["status"]["total_jobs"]), (2, 2, 2))
        self.assertEqual(len(calls), 1)
        self.gw._cron_tick_lock.acquire()
        try:
            self.assertEqual((await self.call("POST", "/api/cron/tick", body={}))[0], 409)
            self.assertEqual(self.gw._run_cron_tick_once(), 0)   # 撞车时直接跳过
        finally:
            self.gw._cron_tick_lock.release()
        self.assertEqual(len(calls), 1)

    async def test_settings_view_is_sanitized(self) -> None:
        await self.login()
        status, data, _ = await self.call("GET", "/api/settings")
        self.assertEqual(status, 200)
        c = data["config"]
        self.assertEqual(c["allowed_groups"], ["demo-group"])
        self.assertEqual(c["admin_users"], ["owner"])
        self.assertEqual(c["limiter"], {"quiet_start": "01:00", "daily_quota": 400})
        self.assertEqual(c["behavior"], {"read_cps": 25.0, "allowed_domains": ["github.com"]})
        self.assertEqual((c["group_archive_retention_days"], c["group_archive_max_per_group"]), (90, 50000))
        raw = json.dumps(data, ensure_ascii=False)
        for secret in (WS_TOKEN, "hidden-token", "onebot_access_token", PASSWORD):
            self.assertNotIn(secret, raw)

    async def test_active_reply_validation_and_persistence(self) -> None:
        await self.login()
        new = {"enable": False, "cooldown_s": 30, "min_messages": 5, "probability": 0.5}
        status, data, _ = await self.call("POST", "/api/settings/active-reply", body=new)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["active_reply"], {"enable": False, "cooldown_s": 30.0, "min_messages": 5, "probability": 0.5})
        self.assertEqual((self.gw.active_reply_enabled, self.gw.active_reply_cooldown_s,
                          self.gw.active_reply_min_msgs, self.gw.active_reply_prob), (False, 30.0, 5, 0.5))
        saved = json.loads(self.state_file.read_text(encoding="utf-8"))["active_reply"]
        self.assertEqual((saved["enable"], saved["config_enable"], saved["probability"], saved["config_probability"]),
                         (False, True, 0.5, 0.22))
        for bad in ({"probability": 2}, {"probability": -0.1}, {"enable": "yes"}, {"enable": 1},
                    {"cooldown_s": 86401}, {"cooldown_s": True}, {"min_messages": 2.5}, {"min_messages": 501},
                    {"min_messages": "3"}, {"bogus": 1}, {}):
            status, data, _ = await self.call("POST", "/api/settings/active-reply", body=bad)
            self.assertEqual(status, 400, bad)
        status, _d, _ = await self.call("POST", "/api/settings/active-reply", data=b'{"probability": NaN}')
        self.assertEqual(status, 400)
        self.assertEqual(self.gw.active_reply_settings()["probability"], 0.5)   # 失败的请求不做部分修改
        status, data, _ = await self.call("POST", "/api/settings/active-reply", body={"probability": 0.4})
        self.assertEqual(data["active_reply"]["enable"], False)

        # 重启：config.json 未改 -> 恢复运行时值
        gw2 = self.make_gateway()
        self.assertEqual(gw2.active_reply_settings(), {"enable": False, "cooldown_s": 30.0, "min_messages": 5,
                                                       "probability": 0.4})
        # 运维改了 config.json 的 probability -> 该字段以新配置为准，其余字段仍恢复
        cfg = json.loads(json.dumps(self.bridge_cfg))
        cfg["active_reply"]["probability"] = 0.1
        gw3 = self.make_gateway(cfg)
        self.assertEqual(gw3.active_reply_settings(), {"enable": False, "cooldown_s": 30.0, "min_messages": 5,
                                                       "probability": 0.1})
        # /active 指令同样落盘
        gw3._handle_admin_command("/active on", session_id="wechat:private:1", is_private=True)
        self.assertTrue(json.loads(self.state_file.read_text(encoding="utf-8"))["active_reply"]["enable"])
        # 持久化值本身非法（被手工改坏）：忽略该字段
        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        state["active_reply"]["probability"] = 7
        self.state_file.write_text(json.dumps(state), encoding="utf-8")
        gw4 = self.make_gateway(cfg)
        self.assertEqual(gw4.active_reply_prob, 0.1)

    async def test_expanded_settings_config_validation_persistence_and_bridge_sync(self) -> None:
        cfg_file = self.tmp / "config.json"
        disk_init = dict(self.bridge_cfg)
        disk_init["dashboard"] = {"password": PASSWORD}
        cfg_file.write_text(json.dumps(disk_init, ensure_ascii=False, indent=2), encoding="utf-8")
        self.gw.config_file = cfg_file
        sent_actions: list[tuple[str, dict[str, Any]]] = []

        async def fake_call(action: str, params: dict[str, Any], timeout_s: float = 15.0) -> dict[str, Any]:
            sent_actions.append((action, params))
            return {"status": "ok", "data": {"applied": sorted(params.keys())}}

        self.gw._ws = object()
        self.gw.call_onebot_action = fake_call  # type: ignore[method-assign]
        await self.login()

        status, data, _ = await self.call("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertTrue(data["config_writable"])
        self.assertTrue(data["bridge_connected"])
        self.assertIn("group_context", data["settings"])
        self.assertIn("wake_prefixes", data["settings"])

        # 禁止修改敏感/连接字段，也不允许任何非法数值导致部分修改
        for bad in (
            {"onebot_access_token": "evil"},
            {"dashboard": {"password": "hack"}},
            {"ws_port": 9999},
            {"bot_names": []},
            {"admin_avatar_hashes": ["not-hex!"]},
            {"limiter": {"quiet_start": "25:99"}},
            {"limiter": {"quiet_mode": "invalid"}},
            {"behavior": {"think_range": [5.0, 2.0]}},
            {"behavior": {"min_delay_s": 10.0, "max_delay_s": 5.0}},
            {"cron_tick_interval_s": 0.5},
            {"group_context": {"max_messages": 999}},
        ):
            st, _d, _ = await self.call("POST", "/api/settings/config", body=bad)
            self.assertEqual(st, 400, bad)
        self.assertEqual(len(sent_actions), 0)

        # 合法全量更新：内存生效 + 原子写入 config.json（备份 .bak 且保留敏感键）+ 热同步到桥接
        patch = {
            "bot_names": ["哈基米", "小猫"],
            "wake_prefixes": ["!", "！"],
            "reply_on_quote_bot": False,
            "reply_with_quote": False,
            "reply_prefix": "[bot] ",
            "empty_mention_reply": "在呢",
            "active_reply": {
                "enable": False,
                "cooldown_s": 180,
                "min_messages": 6,
                "probability": 0.1,
                "question_boost": 0.05,
                "ignore_url_only": True,
                "whitelist": ["demo-group"],
            },
            "group_context": {
                "enable": True,
                "max_messages": 25,
                "always_include_recent": 10,
                "max_age_minutes": 120,
                "include_bot_replies": True,
                "include_timestamps": True,
            },
            "limiter": {"quiet_mode": "off", "daily_quota": 500},
            "behavior": {"allowed_domains": ["*"], "split_enabled": False, "t2i_enabled": False},
            "cron_tick_interval_s": 120,
        }
        st, resp, _ = await self.call("POST", "/api/settings/config", body=patch)
        self.assertEqual(st, 200, resp)
        self.assertTrue(resp["config_saved"])
        self.assertTrue(resp["bridge_synced"])
        self.assertFalse(self.gw.active_reply_enabled)
        self.assertEqual(self.gw.group_context_max_messages, 25)
        self.assertEqual(self.gw.group_context_always_include_recent, 10)
        self.assertEqual(self.gw.wake_prefixes, ["!", "！"])
        self.assertEqual(self.gw.cron_tick_interval_s, 120.0)

        # 检查磁盘 config.json 与 .bak，确认密钥完好保留且未出现在响应体中
        self.assertTrue(cfg_file.with_name("config.json.bak").is_file())
        saved_disk = json.loads(cfg_file.read_text(encoding="utf-8"))
        self.assertEqual(saved_disk["onebot_access_token"], WS_TOKEN)
        self.assertEqual(saved_disk["dashboard"]["password"], PASSWORD)
        self.assertFalse(saved_disk["active_reply"]["enable"])
        self.assertEqual(saved_disk["behavior"]["allowed_domains"], ["*"])
        self.assertNotIn(WS_TOKEN, json.dumps(resp))
        self.assertNotIn(PASSWORD, json.dumps(resp))

        # 桥接收到 reload_config 且只包含桥接相关键（绝不含密钥或纯网关字段）
        self.assertEqual(len(sent_actions), 1)
        act, params = sent_actions[0]
        self.assertEqual(act, "reload_config")
        self.assertIn("behavior", params)
        self.assertIn("limiter", params)
        self.assertNotIn("onebot_access_token", params)
        self.assertNotIn("group_context", params)

    async def test_settings_config_atomicity_empty_hashes_bridge_reject_and_concurrency(self) -> None:
        cfg_file = self.tmp / "config_atomic.json"
        disk_init = dict(self.bridge_cfg)
        disk_init["admin_avatar_hashes"] = ["a1b2c3d4"]
        self.gw.bridge_config["admin_avatar_hashes"] = ["a1b2c3d4"]
        cfg_file.write_text(json.dumps(disk_init, ensure_ascii=False, indent=2), encoding="utf-8")
        self.gw.config_file = cfg_file
        await self.login()

        # 1) 管理员非空时禁止清空 admin_avatar_hashes
        st, _d, _ = await self.call("POST", "/api/settings/config", body={"admin_avatar_hashes": []})
        self.assertEqual(st, 400)
        self.assertEqual(self.gw.get_editable_settings()["admin_avatar_hashes"], ["a1b2c3d4"])

        # 2) config.json 损坏时返回 500，且内存 / bridge_config / pending_patch 均零变更（严格原子）
        cfg_file.write_text("{corrupt-json", encoding="utf-8")
        st, _d, _ = await self.call("POST", "/api/settings/config", body={
            "wake_prefixes": ["!"],
            "poll_interval_s": 2.5,
        })
        self.assertEqual(st, 500)
        self.assertEqual(self.gw.wake_prefixes, [])
        self.assertEqual(self.gw._pending_bridge_patch, {})

        # 恢复有效 config.json
        cfg_file.write_text(json.dumps(disk_init, ensure_ascii=False, indent=2), encoding="utf-8")

        # 3) 桥接在线但拒绝（旧版桥接返回 1404）：bridge_connected=True, bridge_status="rejected"，且不残留 pending 死循环
        async def fake_reject(action: str, params: dict[str, Any], timeout_s: float = 15.0) -> dict[str, Any]:
            return {"status": "failed", "retcode": 1404, "msg": "unsupported action: reload_config"}

        self.gw._ws = object()
        self.gw.call_onebot_action = fake_reject  # type: ignore[method-assign]
        st, resp, _ = await self.call("POST", "/api/settings/config", body={"poll_interval_s": 1.2})
        self.assertEqual(st, 200, resp)
        self.assertTrue(resp["bridge_connected"])
        self.assertFalse(resp["bridge_synced"])
        self.assertEqual(resp["bridge_status"], "rejected")
        self.assertEqual(self.gw._pending_bridge_patch, {})

        # 4) 桥接离线：bridge_connected=False, bridge_status="disconnected"，pending 保留待重连补推
        self.gw._ws = None
        st, resp, _ = await self.call("POST", "/api/settings/config", body={"poll_interval_s": 1.6})
        self.assertEqual(st, 200, resp)
        self.assertFalse(resp["bridge_connected"])
        self.assertEqual(resp["bridge_status"], "disconnected")
        self.assertEqual(self.gw._pending_bridge_patch.get("poll_interval_s"), 1.6)

        # 5) 并发 POST 串行化：两份互不冲突的更新均完整落盘且互不覆盖
        r1, r2 = await asyncio.gather(
            self.call("POST", "/api/settings/config", body={"reply_prefix": "[A] "}),
            self.call("POST", "/api/settings/config", body={"empty_mention_reply": "在喵"}),
        )
        self.assertEqual(r1[0], 200)
        self.assertEqual(r2[0], 200)
        final_disk = json.loads(cfg_file.read_text(encoding="utf-8"))
        self.assertEqual(final_disk["reply_prefix"], "[A] ")
        self.assertEqual(final_disk["empty_mention_reply"], "在喵")


class GatewayIntegrationTest(_DashCase):
    async def test_start_dashboard_from_gateway_config(self) -> None:
        self.gw.bridge_config["dashboard"] = {"enable": False}
        self.assertIsNone(await self.gw._start_dashboard())
        self.gw.bridge_config["dashboard"] = {"port": 0, "password": PASSWORD}
        with self.assertLogs("dashboard_server", level="INFO") as cm:
            srv = await self.gw._start_dashboard()
        self.assertIsInstance(srv, DashboardServer)
        try:
            self.assertTrue(any(f"Dashboard listening on http://127.0.0.1:{srv.port}" in m for m in cm.output))
            self.assertEqual(srv.base_dir, self.base)
            self.assertEqual(srv.hermes_home, self.home)
            async with self.http.get(self.url("/api/auth/status", srv)) as r:
                self.assertEqual(r.status, 200)
        finally:
            await srv.stop()
        with mock.patch("hermes_onebot_gateway.DashboardServer", None), \
                self.assertLogs("hermes_onebot_gateway", level="WARNING") as cm:
            self.assertIsNone(await self.gw._start_dashboard())
        self.assertIn("dashboard_server.py missing", cm.output[0])
        with mock.patch.object(dashboard_server, "web", None):
            self.assertIsNone(await self.gw._start_dashboard())
        # 端口被占用：只记日志，返回 None，网关照常运行
        self.gw.bridge_config["dashboard"] = {"port": self.server.port, "password": PASSWORD}
        with self.assertLogs("hermes_onebot_gateway", level="WARNING") as cm:
            self.assertIsNone(await self.gw._start_dashboard())
        self.assertIn("Dashboard failed to start", cm.output[0])

    async def test_base_dir_default_and_admin_active_reply_prompt(self) -> None:
        gw = HermesOneBotGateway({"bot_names": ["哈基米"]}, config_mgr=self.cfg_mgr, backend=self.primary,
                                 state_file=self.tmp / "s2.json", archive_file="")
        self.addCleanup(gw.close)
        self.assertEqual(gw.base_dir, Path(os.path.dirname(os.path.abspath(dashboard_server.__file__))))
        active = gw._build_ephemeral_prompt(is_private=False, is_admin=True, is_active_reply=True)
        self.assertIn("只读模式", active)
        self.assertNotIn("已为本轮开放本地读写", active)
        direct = gw._build_ephemeral_prompt(is_private=False, is_admin=True, is_active_reply=False)
        self.assertIn("已为本轮开放本地读写", direct)


class StaticAuditTest(unittest.TestCase):
    UI = HERE / "dashboard_ui"

    def test_app_js_has_no_html_injection_sinks(self) -> None:
        src = (self.UI / "app.js").read_text(encoding="utf-8")
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function",
                     "setTimeout(\"", "setInterval(\""):
            self.assertNotIn(sink, src, sink)
        self.assertIn("'closedBy' in HTMLDialogElement.prototype", src)
        self.assertIn('addEventListener("storage"', src)
        self.assertIn('localStorage.removeItem("color-scheme")', src)

    def test_ui_has_no_harness_remnants(self) -> None:
        for name in ("index.html", "styles.css", "app.js"):
            self.assertNotIn("harness", (self.UI / name).read_text(encoding="utf-8").lower(), name)

    def test_ui_is_offline_and_css_only_in_stylesheet(self) -> None:
        html = (self.UI / "index.html").read_text(encoding="utf-8")
        css = (self.UI / "styles.css").read_text(encoding="utf-8")
        js = (self.UI / "app.js").read_text(encoding="utf-8")
        for name, text in (("index.html", html), ("styles.css", css), ("app.js", js)):
            self.assertIsNone(re.search(r"(?i)(?:src|href)\s*=\s*[\"']?(?:https?:)?//", text), name)
            self.assertNotIn("@import", text, name)
        self.assertNotIn("<style", html)
        self.assertNotIn("style=", html)
        self.assertNotRegex(js, r"\.style\b|setAttribute\(\s*[\"']style")
        for dialog_id in ("contextDialog", "qrDialog", "confirmDialog"):
            m = re.search(rf'<dialog id="{dialog_id}"[^>]*>', html)
            self.assertIsNotNone(m, dialog_id)
            self.assertIn('closedby="any"', m.group(0))
            self.assertIn("aria-labelledby=", m.group(0))
        self.assertEqual(html.count('class="table-wrapper" tabindex="0" role="region" aria-labelledby='), 3)
        self.assertIn('autocomplete="current-password"', html)
        self.assertIn("light-dark(#f5f7f9, #0b1118)", css)
        self.assertIn("@container (width < 600px)", css)
        self.assertIn('&:has(> head > meta[name="color-scheme"][content="dark"]) { color-scheme: dark; }', css)
        self.assertIn("dialog::backdrop {", css)


if __name__ == "__main__":
    unittest.main()
