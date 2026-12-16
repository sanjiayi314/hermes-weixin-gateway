import concurrent.futures
import contextvars
import dataclasses
import logging
import sys
import threading
import types
import unittest
from types import SimpleNamespace
from typing import Any, Optional
from unittest import mock

import hermes_compat

# 所有补丁目标及其引导模块；默认全部置 None（= 导入失败），避免测试进程误导入真实的 /opt/hermes-agent
_TARGETS = (
    "agent",
    "agent.vertex_adapter",
    "agent.auxiliary_client",
    "agent.auxiliary_client_registry",
    "agent.chat_completion_helpers",
    "agent.daemon_pool",
    "plugins",
    "plugins.model_providers",
    "plugins.model_providers.google",
    "plugins.model_providers.google.client",
    "hermes_cli",
    "hermes_cli.runtime_provider",
)


def _mod(name: str, **attrs: Any) -> types.ModuleType:
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


def _modules(**overrides: types.ModuleType) -> dict[str, Any]:
    mods: dict[str, Any] = {name: None for name in _TARGETS}
    if any(k.startswith("agent.") for k in overrides):
        mods["agent"] = _mod("agent")
    if any(k.startswith("plugins.") for k in overrides):
        mods["plugins"] = _mod("plugins")
        mods["plugins.model_providers"] = _mod("plugins.model_providers")
        mods["plugins.model_providers.google"] = _mod("plugins.model_providers.google")
    mods.update(overrides)
    return mods


# ---- fake upstream: vertex adapter ----

def _make_vertex_adapter(supported: bool = False) -> types.ModuleType:
    def build_vertex_base_url(project_id: str, region: str = "us-central1") -> str:
        if supported or region == "global":
            return f"https://aiplatform.googleapis.com/v1/projects/{project_id}/locations/{region}/endpoints/openapi"
        return f"https://{region}-aiplatform.googleapis.com/v1/projects/{project_id}/locations/{region}/endpoints/openapi"

    return _mod("agent.vertex_adapter", build_vertex_base_url=build_vertex_base_url)


# ---- fake upstream: auxiliary client + registry ----

def _make_aux_modules() -> tuple[types.ModuleType, types.ModuleType]:
    def _build_vertex_client(provider: str, model: str) -> Any:
        return SimpleNamespace(base_url="https://default.example/v1/", provider=provider), f"final/{model}"

    def _route_client(req: Any, client: Any, final_model: str) -> Any:
        return client, final_model

    aux = _mod("agent.auxiliary_client", _build_vertex_client=_build_vertex_client, _route_client=_route_client)

    def _resolve_vertex_arm(req: Any) -> Any:
        client, final_model = aux._build_vertex_client(req.provider, req.model)
        return _route_client(req, client, final_model)

    reg = _mod(
        "agent.auxiliary_client_registry",
        _resolve_vertex_arm=_resolve_vertex_arm,
        REGISTRY_AUTHTYPE_ARMS={"vertex": _resolve_vertex_arm, "other": len},
    )
    return aux, reg


# ---- fake upstream: streaming helpers ----

def _make_stream_helpers() -> types.ModuleType:
    def _iter_provider_stream_chunks(stream: Any, *, response: Any = None) -> Any:
        for chunk in stream:
            yield chunk

    return _mod("agent.chat_completion_helpers", _iter_provider_stream_chunks=_iter_provider_stream_chunks)


@dataclasses.dataclass(frozen=True)
class _FrozenDelta:
    content: Any
    extra_content: Any = None
    reasoning_content: Optional[str] = None
    role: str = "assistant"


class _PydanticLikeDelta:
    """模拟 pydantic v2 extra='allow'：额外字段只能通过 model_extra 访问，setattr 未声明字段报错。"""

    _fields = ("content",)

    def __init__(self, content: Any, **extra: Any) -> None:
        object.__setattr__(self, "content", content)
        object.__setattr__(self, "model_extra", dict(extra))

    def __setattr__(self, name: str, value: Any) -> None:
        if name not in self._fields:
            raise ValueError(f'"{name}" object has no field')
        object.__setattr__(self, name, value)

    def __getattr__(self, name: str) -> Any:
        extra = object.__getattribute__(self, "model_extra")
        if name in extra:
            return extra[name]
        raise AttributeError(name)


def _chunk(delta: Any) -> Any:
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, index=0)], id="c1")


# ---- fake upstream: Gemini native client ----

class _HTTP400(Exception):
    status_code = 400


def _make_google_client(*, yield_before_error: bool = False, always_fail: bool = False,
                        error_text: str = "Thought signature is not valid") -> tuple[types.ModuleType, list]:
    calls: list[dict] = []

    class GeminiClient:
        def _interactions_stream(self, model, url, request, timeout, max_hops):
            calls.append(request)
            bad = any(
                isinstance(s, dict) and s.get("type") == "thought"
                and s.get("signature") not in (None, "", "skip_thought_signature_validator")
                for s in request.get("input", [])
            )
            if yield_before_error:
                yield {"event": "partial"}
            if bad or always_fail:
                raise _HTTP400(f"HTTP 400: {error_text}")
            yield {"event": "done", "model": model}

    return _mod("plugins.model_providers.google.client", GeminiClient=GeminiClient), calls


_REQUEST = {
    "input": [
        {"type": "user", "content": "hi"},
        {"type": "thought", "signature": "AY89-real"},
        {"type": "thought", "signature": ""},
        "raw-step",
    ],
    "model": "gemini-x",
}


class HermesCompatTest(unittest.TestCase):
    def setUp(self) -> None:
        hermes_compat._reset_for_tests()
        logger = logging.getLogger("hermes_compat")
        self._old_level = logger.level
        logger.setLevel(logging.CRITICAL)   # 测试里大量预期内的 skipped/mismatch 告警

    def tearDown(self) -> None:
        hermes_compat._reset_for_tests()
        logging.getLogger("hermes_compat").setLevel(self._old_level)

    def test_status_before_apply_and_all_skipped_when_hermes_absent(self) -> None:
        self.assertEqual(hermes_compat.compat_status(), {"_state": "not_applied"})
        with mock.patch.dict(sys.modules, _modules()):
            res = hermes_compat.apply_all()
        self.assertEqual(set(res), set(hermes_compat.PATCH_NAMES))
        for name, st in res.items():
            self.assertTrue(st.startswith("skipped:"), (name, st))
        self.assertEqual(res["gemini_thought_signature_retry"], "skipped: google plugin unavailable")
        snap = hermes_compat.compat_status()
        self.assertEqual(snap, res)
        snap["x"] = "y"   # 返回的是副本
        self.assertNotIn("x", hermes_compat.compat_status())

    def test_vertex_multi_region_host_patch_and_idempotency(self) -> None:
        va = _make_vertex_adapter()
        orig = va.build_vertex_base_url
        with mock.patch.dict(sys.modules, _modules(**{"agent.vertex_adapter": va})):
            st = hermes_compat.apply_all()["vertex_multi_region_host"]
            self.assertEqual(st, "applied")
            patched = va.build_vertex_base_url
            self.assertIs(patched.__wrapped__, orig)
            for region in ("eu", "us", "global"):
                self.assertEqual(
                    patched("p1", region),
                    f"https://aiplatform.googleapis.com/v1beta1/projects/p1/locations/{region}/endpoints/openapi",
                )
            self.assertTrue(patched("p1", "europe-west4").startswith("https://europe-west4-aiplatform"))
            self.assertTrue(patched("p1").startswith("https://us-central1-aiplatform"))   # 保留原默认 region
            # 第二次调用不二次包装
            self.assertEqual(hermes_compat.apply_all()["vertex_multi_region_host"], "applied")
            self.assertIs(va.build_vertex_base_url, patched)

    def test_vertex_multi_region_already_supported_and_mismatch(self) -> None:
        va = _make_vertex_adapter(supported=True)
        orig = va.build_vertex_base_url
        with mock.patch.dict(sys.modules, _modules(**{"agent.vertex_adapter": va})):
            self.assertEqual(hermes_compat.apply_all()["vertex_multi_region_host"], "already_supported")
            self.assertIs(va.build_vertex_base_url, orig)

        bad = _mod("agent.vertex_adapter", build_vertex_base_url=lambda project_id: "x")
        with mock.patch.dict(sys.modules, _modules(**{"agent.vertex_adapter": bad})):
            st = hermes_compat.apply_all()["vertex_multi_region_host"]
        self.assertTrue(st.startswith("mismatch:"), st)

    def test_vertex_fallback_base_url_updates_module_and_registry_dict(self) -> None:
        aux, reg = _make_aux_modules()
        with mock.patch.dict(sys.modules, _modules(**{
            "agent.auxiliary_client": aux, "agent.auxiliary_client_registry": reg,
        })):
            self.assertEqual(hermes_compat.apply_all()["vertex_fallback_base_url"], "applied")
            arm = reg.REGISTRY_AUTHTYPE_ARMS["vertex"]
            self.assertIs(arm, reg._resolve_vertex_arm)
            self.assertIs(reg.REGISTRY_AUTHTYPE_ARMS["other"], len)

            req = SimpleNamespace(provider="vertex", model="gemini", explicit_base_url=" https://eu.example/v1/ ")
            client, model = arm(req)
            self.assertEqual(client.base_url, "https://eu.example/v1")
            self.assertEqual(model, "final/gemini")
            client2, _ = arm(SimpleNamespace(provider="vertex", model="gemini"))
            self.assertEqual(client2.base_url, "https://default.example/v1/")
            # 两参数旧调用方式仍可用
            c3, _ = aux._build_vertex_client("vertex", "m")
            self.assertEqual(c3.base_url, "https://default.example/v1/")

            build_once = aux._build_vertex_client
            self.assertEqual(hermes_compat.apply_all()["vertex_fallback_base_url"], "applied")
            self.assertIs(aux._build_vertex_client, build_once)
            self.assertIs(reg.REGISTRY_AUTHTYPE_ARMS["vertex"], arm)

        # client 为 None 时返回 (None, None)
        aux2, reg2 = _make_aux_modules()
        aux2._build_vertex_client = lambda provider, model: (None, None)
        with mock.patch.dict(sys.modules, _modules(**{
            "agent.auxiliary_client": aux2, "agent.auxiliary_client_registry": reg2,
        })):
            hermes_compat.apply_all()
            self.assertEqual(
                reg2.REGISTRY_AUTHTYPE_ARMS["vertex"](SimpleNamespace(provider="v", model="m", explicit_base_url="https://x")),
                (None, None),
            )

        # 注册表缺少 vertex 项 -> mismatch
        aux3, reg3 = _make_aux_modules()
        reg3.REGISTRY_AUTHTYPE_ARMS = {}
        with mock.patch.dict(sys.modules, _modules(**{
            "agent.auxiliary_client": aux3, "agent.auxiliary_client_registry": reg3,
        })):
            st = hermes_compat.apply_all()["vertex_fallback_base_url"]
        self.assertTrue(st.startswith("mismatch:"), st)

    def test_thought_stream_split_mutable_pydantic_like_and_frozen(self) -> None:
        helpers = _make_stream_helpers()
        with mock.patch.dict(sys.modules, _modules(**{"agent.chat_completion_helpers": helpers})):
            self.assertEqual(hermes_compat.apply_all()["vertex_thought_stream_split"], "applied")
            patched = helpers._iter_provider_stream_chunks
            self.assertEqual(hermes_compat.apply_all()["vertex_thought_stream_split"], "applied")
            self.assertIs(helpers._iter_provider_stream_chunks, patched)

            thought = {"google": {"thought": True}}
            mutable = SimpleNamespace(content="Thinking A. ", extra_content=thought, reasoning_content="pre ")
            pyd = _PydanticLikeDelta([{"type": "text", "text": "B"}, SimpleNamespace(text="C")], extra_content=thought)
            frozen = _FrozenDelta(content="secret plan", extra_content=thought)
            answer = SimpleNamespace(content="最终回复", extra_content=None)
            not_bool = SimpleNamespace(content="keep", extra_content={"google": {"thought": "true"}})
            empty = SimpleNamespace(choices=[])

            out = list(patched(iter([_chunk(mutable), _chunk(pyd), _chunk(frozen), _chunk(answer),
                                     _chunk(not_bool), empty]), response=None))
            self.assertEqual(len(out), 6)

            d0 = out[0].choices[0].delta
            self.assertEqual((d0.content, d0.reasoning_content), ("", "pre Thinking A. "))

            d1 = out[1].choices[0].delta
            self.assertEqual(d1.content, "")
            self.assertEqual(d1.reasoning_content, "BC")
            self.assertEqual(d1.model_extra["reasoning_content"], "BC")

            d2 = out[2].choices[0].delta
            self.assertEqual(d2.content, "")
            self.assertEqual(d2.reasoning_content, "secret plan")
            self.assertEqual(d2.role, "assistant")            # 其余属性透传
            self.assertEqual(out[2].id, "c1")
            self.assertEqual(out[2].choices[0].index, 0)
            self.assertEqual(frozen.content, "secret plan")    # 原对象未被改动

            self.assertEqual(out[3].choices[0].delta.content, "最终回复")
            self.assertEqual(out[4].choices[0].delta.content, "keep")
            self.assertIs(out[5], empty)

    def test_gemini_signature_retry_once_and_idempotent(self) -> None:
        mod, calls = _make_google_client()
        orig = mod.GeminiClient._interactions_stream
        with mock.patch.dict(sys.modules, _modules(**{"plugins.model_providers.google.client": mod})):
            self.assertEqual(hermes_compat.apply_all()["gemini_thought_signature_retry"], "applied")
            patched = mod.GeminiClient.__dict__["_interactions_stream"]
            self.assertEqual(hermes_compat.apply_all()["gemini_thought_signature_retry"], "applied")
            self.assertIs(mod.GeminiClient.__dict__["_interactions_stream"], patched)
            self.assertIs(patched.__wrapped__, orig)

            out = list(mod.GeminiClient()._interactions_stream("gemini-x", "https://u", _REQUEST, 30, 3))
        self.assertEqual(out, [{"event": "done", "model": "gemini-x"}])
        self.assertEqual(len(calls), 2)
        retried = calls[1]["input"]
        self.assertEqual(retried[1]["signature"], "skip_thought_signature_validator")
        self.assertEqual(retried[2]["signature"], "")      # 空签名不改
        self.assertEqual(retried[3], "raw-step")
        self.assertEqual(_REQUEST["input"][1]["signature"], "AY89-real")   # 不修改调用方的 request

    def test_gemini_retry_limits(self) -> None:
        # 重试后依然失败：只重试一次并抛出
        mod, calls = _make_google_client(always_fail=True)
        with mock.patch.dict(sys.modules, _modules(**{"plugins.model_providers.google.client": mod})):
            hermes_compat.apply_all()
            with self.assertRaises(_HTTP400):
                list(mod.GeminiClient()._interactions_stream("m", "u", _REQUEST, 30, 3))
        self.assertEqual(len(calls), 2)

        # 已经输出过内容后再失败：绝不重试（否则会重复输出）
        mod, calls = _make_google_client(yield_before_error=True)
        with mock.patch.dict(sys.modules, _modules(**{"plugins.model_providers.google.client": mod})):
            hermes_compat.apply_all()
            got = []
            with self.assertRaises(_HTTP400):
                for item in mod.GeminiClient()._interactions_stream("m", "u", _REQUEST, 30, 3):
                    got.append(item)
        self.assertEqual(got, [{"event": "partial"}])
        self.assertEqual(len(calls), 1)

        # 与 thought signature 无关的 400 不重试
        mod, calls = _make_google_client(error_text="Invalid argument")
        with mock.patch.dict(sys.modules, _modules(**{"plugins.model_providers.google.client": mod})):
            hermes_compat.apply_all()
            with self.assertRaises(_HTTP400):
                list(mod.GeminiClient()._interactions_stream("m", "u", _REQUEST, 30, 3))
        self.assertEqual(len(calls), 1)

    def test_gemini_signature_mismatch_and_plugin_bootstrap(self) -> None:
        class GeminiClient:
            def _interactions_stream(self, model, url, request):
                yield None

        bad = _mod("plugins.model_providers.google.client", GeminiClient=GeminiClient)
        with mock.patch.dict(sys.modules, _modules(**{"plugins.model_providers.google.client": bad})):
            st = hermes_compat.apply_all()["gemini_thought_signature_retry"]
        self.assertTrue(st.startswith("mismatch:"), st)
        self.assertFalse(hasattr(GeminiClient._interactions_stream, "__hermes_compat_patch__"))

        # 首次导入失败，引导 hermes_cli.runtime_provider 注册插件后重试成功
        good, _calls = _make_google_client()
        mods = _modules()
        mods.pop("hermes_cli.runtime_provider")
        mods.pop("plugins.model_providers.google.client")

        class _BootFinder:
            booted = False

            def find_spec(self, name, path=None, target=None):
                import importlib.machinery
                if name == "hermes_cli.runtime_provider":
                    return importlib.machinery.ModuleSpec(name, self)
                if name == "plugins.model_providers.google.client" and self.booted:
                    return importlib.machinery.ModuleSpec(name, self)
                return None

            def create_module(self, spec):
                if spec.name == "hermes_cli.runtime_provider":
                    _BootFinder.booted = True
                    return _mod(spec.name)
                return good

            def exec_module(self, module):
                return None

        mods["hermes_cli"] = _mod("hermes_cli")
        mods["hermes_cli"].__path__ = []
        mods["plugins"] = _mod("plugins")
        mods["plugins"].__path__ = []
        mods["plugins.model_providers"] = _mod("plugins.model_providers")
        mods["plugins.model_providers"].__path__ = []
        mods["plugins.model_providers.google"] = _mod("plugins.model_providers.google")
        mods["plugins.model_providers.google"].__path__ = []
        finder = _BootFinder()
        with mock.patch.dict(sys.modules, mods), mock.patch.object(sys, "meta_path", [finder, *sys.meta_path]):
            for name in ("hermes_cli.runtime_provider", "plugins.model_providers.google.client"):
                sys.modules.pop(name, None)
            st = hermes_compat.apply_all()["gemini_thought_signature_retry"]
        self.assertTrue(_BootFinder.booted)
        self.assertEqual(st, "applied")

    def test_unexpected_exception_is_recorded_as_error(self) -> None:
        class _Boom(types.ModuleType):
            def __getattr__(self, name):
                raise RuntimeError("boom")

        with mock.patch.dict(sys.modules, _modules(**{"agent.chat_completion_helpers": _Boom("x")})):
            st = hermes_compat.apply_all()["vertex_thought_stream_split"]
        self.assertTrue(st.startswith("error: RuntimeError"), st)

    def test_daemon_pool_contextvars_propagates_across_threads_and_is_idempotent(self) -> None:
        class DaemonThreadPoolExecutor(concurrent.futures.ThreadPoolExecutor):
            pass

        dp = _mod("agent.daemon_pool", DaemonThreadPoolExecutor=DaemonThreadPoolExecutor)
        orig_submit = DaemonThreadPoolExecutor.submit

        cv_admin: contextvars.ContextVar[bool] = contextvars.ContextVar("test_cv_admin", default=False)
        cv_src: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar("test_cv_src", default={})

        with mock.patch.dict(sys.modules, _modules(**{"agent.daemon_pool": dp})):
            st = hermes_compat.patch_daemon_pool_contextvars()
            self.assertEqual(st, "applied")
            patched = DaemonThreadPoolExecutor.submit
            self.assertIs(patched.__wrapped__, orig_submit)
            # 幂等：再次调用 patch_daemon_pool_contextvars 与 apply_all 不二次包装
            self.assertEqual(hermes_compat.patch_daemon_pool_contextvars(), "applied")
            self.assertEqual(hermes_compat.apply_all()["daemon_pool_contextvars"], "applied")
            self.assertIs(DaemonThreadPoolExecutor.submit, patched)

            def _read_ctx(label: str, *, fn: str = "") -> tuple[str, bool, dict[str, str], str, int]:
                return (label, cv_admin.get(), dict(cv_src.get()), fn, threading.get_ident())

            with DaemonThreadPoolExecutor(max_workers=4) as pool:
                main_tid = threading.get_ident()
                t1 = cv_admin.set(True)
                s1 = cv_src.set({"chat_type": "group", "chat_id": "1001"})
                try:
                    # 含名为 fn 的关键字参数，确认不与 submit(self, fn, /) 冲突
                    f_admin = pool.submit(_read_ctx, "admin", fn="kw-ok")
                finally:
                    cv_admin.reset(t1)
                    cv_src.reset(s1)

                t2 = cv_admin.set(False)
                s2 = cv_src.set({"chat_type": "group", "chat_id": "2002"})
                try:
                    f_member = pool.submit(_read_ctx, "member", fn="kw-2")
                finally:
                    cv_admin.reset(t2)
                    cv_src.reset(s2)

                r_admin = f_admin.result(timeout=5)
                r_member = f_member.result(timeout=5)

            self.assertEqual(r_admin[:4], ("admin", True, {"chat_type": "group", "chat_id": "1001"}, "kw-ok"))
            self.assertEqual(r_member[:4], ("member", False, {"chat_type": "group", "chat_id": "2002"}, "kw-2"))
            self.assertNotEqual(r_admin[4], main_tid)
            self.assertNotEqual(r_member[4], main_tid)

    def test_daemon_pool_contextvars_skip_and_mismatch(self) -> None:
        with mock.patch.dict(sys.modules, _modules()):
            st = hermes_compat.patch_daemon_pool_contextvars()
            self.assertTrue(st.startswith("skipped:"), st)

        class _NoSubmit:
            pass

        with mock.patch.dict(sys.modules, _modules(**{"agent.daemon_pool": _mod("agent.daemon_pool", DaemonThreadPoolExecutor=_NoSubmit)})):
            st = hermes_compat.patch_daemon_pool_contextvars()
            self.assertTrue(st.startswith("mismatch:"), st)

        class _BadSubmit:
            def submit(self) -> None:
                return None

        with mock.patch.dict(sys.modules, _modules(**{"agent.daemon_pool": _mod("agent.daemon_pool", DaemonThreadPoolExecutor=_BadSubmit)})):
            st = hermes_compat.patch_daemon_pool_contextvars()
            self.assertTrue(st.startswith("mismatch:"), st)


if __name__ == "__main__":
    unittest.main()
