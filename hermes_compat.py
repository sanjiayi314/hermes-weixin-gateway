#!/usr/bin/env python3
"""
Hermes-Agent 运行时兼容补丁层
=============================

取代以前直接改 ``/opt/hermes-agent/`` 源码的 4 处手工补丁，在网关启动时以 monkeypatch 方式注入：

1. ``vertex_multi_region_host``       Vertex 多区域（eu / us / global）统一走 aiplatform.googleapis.com；
2. ``vertex_fallback_base_url``       辅助客户端注册表的 Vertex 分支透传 ``explicit_base_url``；
3. ``vertex_thought_stream_split``    Vertex OpenAI 兼容流里 ``extra_content.google.thought`` 的思维链块
                                      从 ``delta.content`` 挪到 ``reasoning_content``，避免泄漏到微信回复；
4. ``gemini_thought_signature_retry`` 原生 Gemini Interactions 流遇 400「thought signature」时
                                      用 ``skip_thought_signature_validator`` 改写后重试一次；
5. ``daemon_pool_contextvars``        ``agent.daemon_pool.DaemonThreadPoolExecutor.submit`` 自动透传
                                      ``contextvars.copy_context()``，避免并行工具调用在工作线程丢失
                                      ``_CURRENT_TURN_ADMIN`` / ``_CURRENT_TURN_SOURCE``。

约束：
- ``apply_all()`` 幂等（包装函数带标记属性，重复调用绝不二次包装）且线程安全；
- 任何一步都不抛异常：模块缺失记 ``skipped: ...``、上游签名变化记 ``mismatch: ...``、其他异常记 ``error: ...``；
- 只替换模块属性。若其他模块在导入时已 ``from x import y`` 缓存了旧引用，这些旧引用不受影响。
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import importlib
import inspect
import logging
import threading
from typing import Any, Callable, Optional

log = logging.getLogger("hermes_compat")

_MARK = "__hermes_compat_patch__"
_SKIP_SIG = "skip_thought_signature_validator"
_MULTI_REGIONS = ("global", "eu", "us")

PATCH_NAMES: tuple[str, ...] = (
    "vertex_multi_region_host",
    "vertex_fallback_base_url",
    "vertex_thought_stream_split",
    "gemini_thought_signature_retry",
    "daemon_pool_contextvars",
)

_lock = threading.Lock()
_status: dict[str, str] = {}

OK_STATES: tuple[str, ...] = ("applied", "already_supported")


class _Skip(Exception):
    """目标模块/符号不存在（本地 Windows 开发或 Hermes 未安装）。"""


class _Mismatch(Exception):
    """目标存在但上游签名已变化，放弃打补丁。"""


# --------------------------------------------------------------------------
# 通用工具
# --------------------------------------------------------------------------

def _import(name: str) -> Any:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        raise _Skip(f"{name} unavailable ({type(exc).__name__})") from exc


def _is_patched(fn: Any) -> bool:
    return bool(getattr(fn, _MARK, False))


def _mark(fn: Callable[..., Any], name: str) -> Callable[..., Any]:
    setattr(fn, _MARK, name)
    return fn


def _signature(fn: Any) -> inspect.Signature:
    try:
        return inspect.signature(fn)
    except (TypeError, ValueError) as exc:
        raise _Mismatch(f"cannot inspect signature of {fn!r}") from exc


def _positional_params(fn: Any) -> list[inspect.Parameter]:
    return [
        p for p in _signature(fn).parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]


def _accepts_kw(fn: Any, name: str) -> bool:
    params = _signature(fn).parameters
    if name in params and params[name].kind != inspect.Parameter.POSITIONAL_ONLY:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _require_sync(fn: Any, label: str) -> None:
    if not callable(fn):
        raise _Mismatch(f"{label} is not callable")
    if inspect.iscoroutinefunction(fn) or inspect.isasyncgenfunction(fn):
        raise _Mismatch(f"{label} became async upstream")


# --------------------------------------------------------------------------
# 1. Vertex 多区域主机
# --------------------------------------------------------------------------

def _patch_vertex_multi_region_host() -> str:
    mod = _import("agent.vertex_adapter")
    orig = getattr(mod, "build_vertex_base_url", None)
    if orig is None:
        raise _Skip("agent.vertex_adapter.build_vertex_base_url missing")
    if _is_patched(orig):
        return "applied"
    _require_sync(orig, "build_vertex_base_url")
    params = _positional_params(orig)
    if len(params) < 2:
        raise _Mismatch(f"build_vertex_base_url expects >=2 positional args, got {len(params)}")

    def _probe(region: str) -> bool:
        try:
            return str(orig("probe-proj", region)).startswith("https://aiplatform.googleapis.com/")
        except Exception:
            return False

    if _probe("eu") and _probe("us"):
        return "already_supported"

    default_region = params[1].default if params[1].default is not inspect.Parameter.empty else "global"

    @functools.wraps(orig)
    def build_vertex_base_url(project_id: str, region: str = default_region) -> str:
        if region in _MULTI_REGIONS:
            return (
                "https://aiplatform.googleapis.com/v1beta1/projects/"
                f"{project_id}/locations/{region}/endpoints/openapi"
            )
        return orig(project_id, region)

    mod.build_vertex_base_url = _mark(build_vertex_base_url, "vertex_multi_region_host")
    return "applied"


# --------------------------------------------------------------------------
# 2. 辅助客户端 Vertex 分支透传 explicit_base_url
# --------------------------------------------------------------------------

def _patch_vertex_fallback_base_url() -> str:
    aux = _import("agent.auxiliary_client")
    reg = _import("agent.auxiliary_client_registry")
    orig_build = getattr(aux, "_build_vertex_client", None)
    orig_arm = getattr(reg, "_resolve_vertex_arm", None)
    arms = getattr(reg, "REGISTRY_AUTHTYPE_ARMS", None)
    if orig_build is None or orig_arm is None or arms is None:
        raise _Skip("vertex auxiliary client symbols missing")
    _require_sync(orig_build, "_build_vertex_client")
    _require_sync(orig_arm, "_resolve_vertex_arm")
    if not callable(getattr(aux, "_route_client", None)):
        raise _Mismatch("agent.auxiliary_client._route_client missing")
    if not isinstance(arms, dict) or "vertex" not in arms:
        raise _Mismatch("REGISTRY_AUTHTYPE_ARMS has no 'vertex' entry")

    if not _is_patched(orig_build):
        if _accepts_kw(orig_build, "explicit_base_url"):
            # 上游已原生支持，无需包装（_resolve_vertex_arm 仍需补上透传）
            pass
        else:
            if len(_positional_params(orig_build)) < 2:
                raise _Mismatch("_build_vertex_client expects (provider, model)")

            @functools.wraps(orig_build)
            def _build_vertex_client(provider: Any, model: Any, explicit_base_url: Optional[str] = None) -> Any:
                client, final_model = orig_build(provider, model)
                if client is not None and explicit_base_url and str(explicit_base_url).strip():
                    client.base_url = str(explicit_base_url).strip().rstrip("/")
                return client, final_model

            aux._build_vertex_client = _mark(_build_vertex_client, "vertex_fallback_base_url")

    cur_arm = arms.get("vertex")
    if _is_patched(orig_arm) and _is_patched(cur_arm):
        return "applied"
    if _is_patched(orig_arm):
        patched_arm = orig_arm
    else:
        if len(_positional_params(orig_arm)) < 1:
            raise _Mismatch("_resolve_vertex_arm expects (req)")

        @functools.wraps(orig_arm)
        def _resolve_vertex_arm(req: Any) -> Any:
            from agent.auxiliary_client import _build_vertex_client as build, _route_client as route

            explicit = getattr(req, "explicit_base_url", None)
            if explicit:
                client, final_model = build(req.provider, req.model, explicit_base_url=explicit)
            else:
                client, final_model = build(req.provider, req.model)
            return route(req, client, final_model) if client is not None else (None, None)

        patched_arm = _mark(_resolve_vertex_arm, "vertex_fallback_base_url")
    # REGISTRY_AUTHTYPE_ARMS 在导入时缓存了函数引用，模块属性与字典项必须同时替换
    reg._resolve_vertex_arm = patched_arm
    arms["vertex"] = patched_arm
    return "applied"


# --------------------------------------------------------------------------
# 3. Vertex 流式思维链块拆分
# --------------------------------------------------------------------------

class _ReadThroughProxy:
    """只读代理：覆盖少量属性，其余全部委托给原对象（用于冻结/不可变的 SDK 对象）。"""

    __slots__ = ("_target", "_overrides")

    def __init__(self, target: Any, **overrides: Any) -> None:
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_overrides", overrides)

    def __getattr__(self, name: str) -> Any:
        overrides = object.__getattribute__(self, "_overrides")
        if name in overrides:
            return overrides[name]
        return getattr(object.__getattribute__(self, "_target"), name)

    def __repr__(self) -> str:
        return f"_ReadThroughProxy({object.__getattribute__(self, '_target')!r})"


def _content_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
                continue
            text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
            if isinstance(text, str):
                parts.append(text)
        return "".join(parts)
    return ""


def _google_thought_flag(delta: Any) -> bool:
    model_extra = getattr(delta, "model_extra", None)
    extra = getattr(delta, "extra_content", None)
    if extra is None and isinstance(model_extra, dict):
        extra = model_extra.get("extra_content")
    google = extra.get("google") if isinstance(extra, dict) else None
    return isinstance(google, dict) and google.get("thought") is True


def _normalize_google_thought_chunk(chunk: Any) -> Any:
    """把带 ``extra_content.google.thought=True`` 的 ``delta.content`` 移到 ``reasoning_content``。"""
    try:
        choices = getattr(chunk, "choices", None)
        if not choices:
            return chunk
        choice = choices[0]
        delta = getattr(choice, "delta", None)
        if delta is None or not _google_thought_flag(delta):
            return chunk
        text = _content_text(getattr(delta, "content", None))
        model_extra = getattr(delta, "model_extra", None)
        existing = getattr(delta, "reasoning_content", None)
        if existing is None and isinstance(model_extra, dict):
            existing = model_extra.get("reasoning_content")
        merged = (existing if isinstance(existing, str) else "") + text

        with contextlib.suppress(Exception):
            delta.content = ""
        try:
            setattr(delta, "reasoning_content", merged)
        except Exception:
            if isinstance(model_extra, dict):
                with contextlib.suppress(Exception):
                    model_extra["reasoning_content"] = merged

        if getattr(delta, "content", None) in ("", None) and getattr(delta, "reasoning_content", None) == merged:
            return chunk

        # 冻结/不可变对象：用只读代理包一层
        new_extra = dict(model_extra, reasoning_content=merged) if isinstance(model_extra, dict) else model_extra
        delta_proxy = _ReadThroughProxy(delta, content="", reasoning_content=merged, model_extra=new_extra)
        choice_proxy = _ReadThroughProxy(choice, delta=delta_proxy)
        return _ReadThroughProxy(chunk, choices=[choice_proxy, *list(choices)[1:]])
    except Exception as exc:  # 归一化绝不能打断流式输出
        log.debug("thought chunk normalization failed: %r", exc)
        return chunk



def _patch_vertex_thought_stream_split() -> str:
    mod = _import("agent.chat_completion_helpers")
    orig = getattr(mod, "_iter_provider_stream_chunks", None)
    if orig is None:
        raise _Skip("agent.chat_completion_helpers._iter_provider_stream_chunks missing")
    if _is_patched(orig):
        return "applied"
    _require_sync(orig, "_iter_provider_stream_chunks")
    if len(_positional_params(orig)) < 1:
        raise _Mismatch("_iter_provider_stream_chunks expects (stream, ...)")

    @functools.wraps(orig)
    def _iter_provider_stream_chunks(stream: Any, *args: Any, **kwargs: Any) -> Any:
        for chunk in orig(stream, *args, **kwargs):
            yield _normalize_google_thought_chunk(chunk)

    mod._iter_provider_stream_chunks = _mark(_iter_provider_stream_chunks, "vertex_thought_stream_split")
    return "applied"


# --------------------------------------------------------------------------
# 4. 原生 Gemini thought signature 400 重试
# --------------------------------------------------------------------------

def _import_google_client() -> Any:
    name = "plugins.model_providers.google.client"
    try:
        return importlib.import_module(name)
    except ImportError:
        pass
    # Hermes 通过插件加载器注册 plugins.model_providers.*：先轻量引导一次再重试
    for boot in ("hermes_cli.runtime_provider", "plugins.model_providers"):
        try:
            importlib.import_module(boot)
        except Exception:
            continue
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        raise _Skip("google plugin unavailable") from exc


def _is_thought_signature_400(exc: BaseException) -> bool:
    msg = str(exc)
    is_400 = getattr(exc, "status_code", None) == 400 or "400" in msg
    return is_400 and "thought signature" in msg.lower()


def _skip_thought_signatures(steps: list[Any]) -> tuple[list[Any], bool]:
    changed = False
    out: list[Any] = []
    for step in steps:
        if (
            isinstance(step, dict)
            and step.get("type") == "thought"
            and step.get("signature") not in (None, "", _SKIP_SIG)
        ):
            out.append({**step, "signature": _SKIP_SIG})
            changed = True
        else:
            out.append(step)
    return out, changed


def _patch_gemini_thought_signature_retry() -> str:
    mod = _import_google_client()
    cls = getattr(mod, "GeminiClient", None)
    if not isinstance(cls, type):
        raise _Skip("GeminiClient class missing")
    orig = getattr(cls, "_interactions_stream", None)
    if orig is None:
        raise _Mismatch("GeminiClient._interactions_stream missing")
    if _is_patched(orig):
        return "applied"
    _require_sync(orig, "GeminiClient._interactions_stream")
    params = _positional_params(orig)
    if len(params) != 6:
        raise _Mismatch(
            f"_interactions_stream expects (self, model, url, request, timeout, max_hops), got {len(params)} params"
        )

    @functools.wraps(orig)
    def _interactions_stream(self: Any, model: Any, url: Any, request: Any, timeout: Any, max_hops: Any) -> Any:
        yielded_any = False
        try:
            for item in orig(self, model, url, request, timeout, max_hops):
                yielded_any = True
                yield item
            return
        except Exception as exc:
            if (
                yielded_any
                or not _is_thought_signature_400(exc)
                or not isinstance(request, dict)
                or not isinstance(request.get("input"), list)
            ):
                raise
            new_input, changed = _skip_thought_signatures(request["input"])
            if not changed:
                raise
            log.warning("Gemini rejected thought signature (%s); retrying once with %s", exc, _SKIP_SIG)
        # 只重试一次：直接调用原函数，不经过本包装
        yield from orig(self, model, url, {**request, "input": new_input}, timeout, max_hops)

    cls._interactions_stream = _mark(_interactions_stream, "gemini_thought_signature_retry")
    return "applied"


# --------------------------------------------------------------------------
# 5. DaemonThreadPoolExecutor 并行工具调用透传 contextvars
# --------------------------------------------------------------------------

def _patch_daemon_pool_contextvars() -> str:
    mod = _import("agent.daemon_pool")
    cls = getattr(mod, "DaemonThreadPoolExecutor", None)
    if not isinstance(cls, type):
        raise _Skip("agent.daemon_pool.DaemonThreadPoolExecutor missing")
    orig = getattr(cls, "submit", None)
    if orig is None:
        raise _Mismatch("DaemonThreadPoolExecutor.submit missing")
    if _is_patched(orig):
        return "applied"
    _require_sync(orig, "DaemonThreadPoolExecutor.submit")
    sig = _signature(orig)
    pos_params = _positional_params(orig)
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    if len(pos_params) < 2 and not has_var_pos:
        raise _Mismatch(
            f"DaemonThreadPoolExecutor.submit expects (self, fn, ...), got {len(pos_params)} positional params"
        )

    @functools.wraps(orig)
    def submit(self: Any, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        ctx = contextvars.copy_context()

        def _run_in_ctx() -> Any:
            return ctx.run(fn, *args, **kwargs)

        return orig(self, _run_in_ctx)

    cls.submit = _mark(submit, "daemon_pool_contextvars")
    return "applied"


# --------------------------------------------------------------------------
# 公共 API
# --------------------------------------------------------------------------

_PATCHES: tuple[tuple[str, Callable[[], str]], ...] = (
    ("vertex_multi_region_host", _patch_vertex_multi_region_host),
    ("vertex_fallback_base_url", _patch_vertex_fallback_base_url),
    ("vertex_thought_stream_split", _patch_vertex_thought_stream_split),
    ("gemini_thought_signature_retry", _patch_gemini_thought_signature_retry),
    ("daemon_pool_contextvars", _patch_daemon_pool_contextvars),
)


def _run_patch_unlocked(name: str, fn: Callable[[], str]) -> str:
    try:
        status = fn()
    except _Skip as exc:
        status = f"skipped: {exc}"
    except _Mismatch as exc:
        status = f"mismatch: {exc}"
    except Exception as exc:
        status = f"error: {type(exc).__name__}: {exc}"
    if status in OK_STATES:
        if _status.get(name) != status:
            log.info("hermes_compat %s: %s", name, status)
    else:
        log.warning("hermes_compat %s: %s", name, status)
    return status


def patch_daemon_pool_contextvars() -> str:
    """幂等补丁 ``DaemonThreadPoolExecutor.submit`` 以透传当前线程 ``contextvars``；从不抛异常。"""
    with _lock:
        status = _run_patch_unlocked("daemon_pool_contextvars", _patch_daemon_pool_contextvars)
        _status["daemon_pool_contextvars"] = status
        return status


def apply_all() -> dict[str, str]:
    """应用全部补丁并返回 ``{patch_name: status}``；幂等、线程安全、从不抛异常。"""
    with _lock:
        result: dict[str, str] = {}
        for name, fn in _PATCHES:
            result[name] = _run_patch_unlocked(name, fn)
        _status.clear()
        _status.update(result)
        return dict(result)


def compat_status() -> dict[str, str]:
    """返回最近一次 ``apply_all()`` 的状态副本；尚未调用时返回 ``{"_state": "not_applied"}``。"""
    with _lock:
        if not _status:
            return {"_state": "not_applied"}
        return dict(_status)


def _reset_for_tests() -> None:
    with _lock:
        _status.clear()
