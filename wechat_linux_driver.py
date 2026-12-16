"""Linux 微信 4.x（Qt + AT-SPI2 + X11）无侵入 RPA 驱动。

实现与 Windows ``WeChatSingleWindowDriver`` 对齐的桥接驱动接口：
- 通过 ``pyatspi`` 只读遍历 WeChat Linux（``Weixin``）窗口与 ``Messages`` / ``Chats`` 控件树；
- 将 AT-SPI2 逻辑坐标按 X11 实测窗口几何等比换算为物理屏幕像素，兼容 Fractional/DPI 缩放；
- 复用 ``wechat_onebot_bridge._VisualChatDriverBase`` 完成左右头像区分、Tesseract 群昵称 OCR 与图片气泡抠图；
- 通过 ``xdotool`` + ``xclip``（禁用 stdout/stderr 阻塞）+ ``scrot`` 完成安全激活、引用与文本/图片/文件发送。
"""
from __future__ import annotations

import base64
import contextlib
import io
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

from wechat_onebot_bridge import (
    ChatItem,
    IMAGE_BUBBLE_NAMES,
    Rect,
    STICKER_BUBBLE_NAMES,
    WindowInfo,
    _GENERIC_WINDOW_TITLES,
    _SENDER_RE,
    _SYSTEM_CHAT_TITLES,
    _TITLE_COUNT_RE,
    _VisualChatDriverBase,
    _sanitize_sender_name,
    locate_quote_thumb,
    ocr_nicknames_tesseract,
    split_wechat_quote,
)
from wechat_safe_guard import _title_matches

log = logging.getLogger("wechat_linux_driver")

_atspi_error_lock = threading.Lock()
_atspi_error_total = 0   # 累计被 _safe_* 吞掉的 AT-SPI 读取异常，经 driver.atspi_errors 写入桥接心跳

_WECHAT_APP_KEYWORDS = ("wechat", "weixin")
_LOCK_KEYWORDS = ("is locked", "unlock to continue", "已锁定", "请解锁")
_MESSAGE_LIST_NAMES = {"Messages", "消息"}
_CHATS_LIST_NAMES = {"Chats", "聊天"}
_SEND_BTN_NAMES = {"Send", "发送"}
_SEND_FILE_BTN_NAMES = {"Send File", "发送文件"}
_DELETE_QUOTE_BTN_NAMES = {"Delete quote", "删除引用消息"}
_QUOTE_MENU_NAMES = {"Quote", "引用"}
_SEARCH_BOX_NAMES = {"Search", "搜索"}
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif"}
_NEW_MSG_PILL_RE = re.compile(r"(?:\d+\s*new message|条新消息)", re.IGNORECASE)
_UNREAD_BADGE_RE = re.compile(r"^\[\d+\+?\]$")
_XWININFO_CHILD_RE = re.compile(r"^\s*(0x[0-9a-fA-F]+)\s+.*?\(\)\s+(\d+)x(\d+)\+(-?\d+)\+(-?\d+)\b")
_SKIP_SUBTREE_NAMES = {
    "Official Accounts",
    "Network unavailable",
    "Combine and Forward",
    "One-by-One",
    "Navigation",
}


def _pyatspi():
    try:
        import pyatspi
    except ImportError as exc:
        raise RuntimeError("Linux 驱动需要安装 python3-pyatspi 与 gir1.2-atspi-2.0") from exc
    return pyatspi


def _x11_env(display: Optional[str] = None) -> dict:
    env = dict(os.environ)
    if display:
        env["DISPLAY"] = display
    else:
        env.setdefault("DISPLAY", ":1")
    return env


def _note_atspi_error() -> None:
    global _atspi_error_total
    with _atspi_error_lock:
        _atspi_error_total += 1


def atspi_error_count() -> int:
    """进程内累计的 AT-SPI 读错次数（节点已销毁/D-Bus 异常等被 _safe_* 吞掉的异常）。"""
    return _atspi_error_total


def _safe_name(node: Any) -> str:
    try:
        return str(node.name or "")
    except Exception:
        _note_atspi_error()
        return ""


def _safe_role(node: Any) -> str:
    try:
        return str(node.getRoleName() or "")
    except Exception:
        _note_atspi_error()
        return ""


def _safe_box(node: Any, pyatspi_mod: Any = None) -> Optional[Rect]:
    try:
        comp = node.queryComponent()
        coord = pyatspi_mod.DESKTOP_COORDS if pyatspi_mod is not None else 0
        ext = comp.getExtents(coord)
        return Rect(int(ext.x), int(ext.y), int(ext.x + ext.width), int(ext.y + ext.height))
    except NotImplementedError:   # 节点本来就没有 Component 接口，不算读错
        return None
    except Exception:
        _note_atspi_error()
        return None


def _safe_children(node: Any, limit: Optional[int] = None) -> list:
    out = []
    try:
        count = int(node.childCount)
    except Exception:
        _note_atspi_error()
        return out
    if limit is not None:
        count = min(count, limit)
    for idx in range(count):
        try:
            ch = node.getChildAtIndex(idx)
        except Exception:
            _note_atspi_error()
            continue
        if ch is not None:
            out.append(ch)
    return out


def _parse_xprop_client_list(stdout: str) -> list[int]:
    wids = []
    for tok in (stdout or "").replace(",", " ").split():
        if tok.startswith("0x"):
            with contextlib.suppress(ValueError):
                wids.append(int(tok, 16))
    return wids


def list_x11_windows(env: Optional[dict] = None) -> list[tuple[int, str, Rect]]:
    """枚举当前 X11 顶层可见窗口（优先 _NET_CLIENT_LIST，避免 Qt 临时子窗口触发 xdotool BadWindow）。"""
    run_env = env or _x11_env()
    wids: list[int] = []
    with contextlib.suppress(Exception):
        xprop_res = subprocess.run(
            ["xprop", "-root", "_NET_CLIENT_LIST"],
            capture_output=True, text=True, env=run_env, timeout=2,
        )
        if xprop_res.returncode == 0:
            wids = _parse_xprop_client_list(xprop_res.stdout)
    if not wids:
        with contextlib.suppress(Exception):
            res = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--name", ".*"],
                capture_output=True, text=True, env=run_env, timeout=3,
            )
            wids = [int(s.strip()) for s in (res.stdout or "").splitlines() if s.strip().isdigit()]

    windows = []
    for wid in wids:
        try:
            geo = subprocess.run(
                ["xdotool", "getwindowgeometry", "--shell", str(wid)],
                capture_output=True, text=True, env=run_env, timeout=2,
            ).stdout or ""
            vals = {}
            for gl in geo.splitlines():
                if "=" in gl:
                    k, v = gl.split("=", 1)
                    with contextlib.suppress(ValueError):
                        vals[k.strip()] = int(v.strip())
            w, h = vals.get("WIDTH", 0), vals.get("HEIGHT", 0)
            if w <= 0 or h <= 0:
                continue
            x, y = vals.get("X", 0), vals.get("Y", 0)
            title = subprocess.run(
                ["xdotool", "getwindowname", str(wid)],
                capture_output=True, text=True, env=run_env, timeout=2,
            ).stdout.strip()
            windows.append((wid, title, Rect(x, y, x + w, y + h)))
        except Exception:
            continue
    return windows


def capture_x11_region(rect: Rect, env: Optional[dict] = None):
    """使用 scrot 抓取整个虚拟屏幕后裁剪到指定物理矩形（避免 X11 BadMatch 与阴影偏移）。"""
    if rect.width <= 0 or rect.right <= rect.left or rect.bottom <= rect.top:
        return None
    from PIL import Image
    run_env = env or _x11_env()
    fd, tmp_path = tempfile.mkstemp(prefix="wxbot_linux_scr_", suffix=".png")
    os.close(fd)
    try:
        proc = subprocess.run(
            ["scrot", "-o", tmp_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=run_env, timeout=4,
        )
        if proc.returncode != 0 or not os.path.isfile(tmp_path):
            return None
        with Image.open(tmp_path) as full_img:
            rgb = full_img.convert("RGB")
        target_w = rect.right - rect.left
        target_h = rect.bottom - rect.top
        canvas = Image.new("RGB", (target_w, target_h), (238, 238, 240))
        sx1 = max(0, rect.left)
        sy1 = max(0, rect.top)
        sx2 = min(rgb.width, rect.right)
        sy2 = min(rgb.height, rect.bottom)
        if sx2 > sx1 and sy2 > sy1:
            part = rgb.crop((sx1, sy1, sx2, sy2))
            canvas.paste(part, (sx1 - rect.left, sy1 - rect.top))
        return canvas
    except Exception as exc:
        log.debug("capture_x11_region failed: %r", exc)
        return None
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)


def xclip_set(data: bytes, mime: str = "", env: Optional[dict] = None) -> None:
    """写入 X11 剪贴板；必须重定向 stdout/stderr 以免 forked xclip 挂死 subprocess。"""
    cmd = ["xclip", "-selection", "clipboard", "-i"]
    if mime:
        cmd.extend(["-t", mime])
    proc = subprocess.run(
        cmd,
        input=data,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env or _x11_env(),
        timeout=3,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"xclip exited with code {proc.returncode} (mime={mime!r})")


def xdotool_cmd(*args: str, env: Optional[dict] = None) -> None:
    proc = subprocess.run(
        ["xdotool", *args],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        env=env or _x11_env(),
        timeout=4,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"xdotool {args} failed: {(proc.stderr or '').strip()}")


def _parse_chat_row(raw: str) -> Optional[tuple[str, bool, str]]:
    """解析 Chats 列表单条：返回 ``(会话名, 是否有未读标记, 最新预览行)``。"""
    if not raw:
        return None
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return None
    title = lines[0]
    has_unread = False
    preview = ""
    for ln in lines[1:]:
        if _UNREAD_BADGE_RE.match(ln):
            has_unread = True
            continue
        if ln in ("Mute Notifications", "免打扰") or re.match(r"^\d{1,2}:\d{2}$", ln):
            continue
        if not preview:
            preview = re.sub(r"^\[(?:Draft|草稿)\]\s*", "", ln)
    return title, has_unread, preview


def _parse_all_chats(chats_list: Any, pyatspi_mod: Any = None) -> list[tuple[Any, str, bool, str, Optional[Rect]]]:
    """枚举左侧 Chats 会话列表，返回 ``[(node, 会话名, 未读标志, 预览行, AT-SPI矩形), ...]``。"""
    if chats_list is None:
        return []
    out = []
    for ch in _safe_children(chats_list):
        parsed = _parse_chat_row(_safe_name(ch))
        if parsed is None:
            continue
        title, has_unread, preview = parsed
        box = _safe_box(ch, pyatspi_mod)
        out.append((ch, title, has_unread, preview, box))
    return out


def _chat_vhwnd(x11_wid: int, base_title: str) -> int:
    """为同一主窗口下非当前主群的其他会话生成稳定正整数虚拟 hwnd。"""
    import hashlib
    h = int(hashlib.md5(f"{x11_wid}:{base_title}".encode("utf-8")).hexdigest()[:8], 16)
    return 2_000_000_000 + (h % 2_000_000_000)


def _parse_chat_preview(chats_list: Any, group_title: str) -> Optional[tuple[str, str]]:
    """从左侧 Chats 列表匹配当前群的最后一条预览：返回 ``(真实昵称, 消息预览)``，不含 OCR 错字。"""
    if chats_list is None or not group_title:
        return None
    target_base = _TITLE_COUNT_RE.sub("", group_title).strip()
    for ch in _safe_children(chats_list):
        raw = _safe_name(ch)
        if not raw:
            continue
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        chat_base = _TITLE_COUNT_RE.sub("", lines[0]).strip()
        if not (_title_matches(target_base, chat_base) or _title_matches(chat_base, target_base)):
            continue
        for ln in lines[1:]:
            if _UNREAD_BADGE_RE.match(ln) or ln in ("Mute Notifications", "免打扰"):
                continue
            if re.match(r"^\d{1,2}:\d{2}$", ln):
                continue
            cleaned = re.sub(r"^\[(?:Draft|草稿)\]\s*", "", ln)
            m = _SENDER_RE.match(cleaned)
            if m:
                nick = _sanitize_sender_name(m.group(1))
                preview = m.group(2).strip()
                if nick and preview:
                    return nick, preview
    return None


def _preview_matches_item(preview: str, item_text: str) -> bool:
    p = (preview or "").strip()
    if not p:
        return False
    main_t = split_wechat_quote(item_text)[0].strip()
    if not main_t:
        return False
    if main_t == p:
        return True
    p_stem = p.rstrip("….")
    if p_stem and main_t.startswith(p_stem):
        return True
    if main_t in IMAGE_BUBBLE_NAMES and p in ("[Image]", "[图片]", "[Photo]"):
        return True
    if main_t in STICKER_BUBBLE_NAMES and p in ("[Sticker]", "[动画表情]"):
        return True
    return False


def _scale_rect(r: Rect, atspi_frame: Rect, phys_frame: Rect, sx: float, sy: float) -> Rect:
    """将 AT-SPI 逻辑坐标系矩形映射到 X11 物理屏幕坐标矩形。"""
    left = round(phys_frame.left + (r.left - atspi_frame.left) * sx)
    top = round(phys_frame.top + (r.top - atspi_frame.top) * sy)
    right = round(phys_frame.left + (r.right - atspi_frame.left) * sx)
    bottom = round(phys_frame.top + (r.bottom - atspi_frame.top) * sy)
    return Rect(left, top, max(left + 1, right), max(top + 1, bottom))


def _match_x11_window(
    frame_name: str,
    atspi_rect: Rect,
    x11_windows: Sequence[tuple[int, str, Rect]],
) -> tuple[int, Rect]:
    """将 AT-SPI 顶层 frame 匹配到最吻合的可见 X11 窗口，返回 ``(wid, phys_rect)``。"""
    candidates = [w for w in x11_windows if w[2].width > 120 and (w[2].bottom - w[2].top) > 120]
    if not candidates:
        return abs(hash(frame_name)) % (1 << 30) or 1, atspi_rect

    target_cf = (frame_name or "").strip().casefold()
    at_ratio = atspi_rect.width / max(1, atspi_rect.bottom - atspi_rect.top)

    def _score(item: tuple[int, str, Rect]) -> tuple[int, int, float, int]:
        _wid, title, rect = item
        t_cf = (title or "").strip().casefold()
        name_score = 2 if (target_cf and t_cf == target_cf) else (1 if t_cf in ("weixin", "wechat") else 0)
        has_title = 1 if t_cf else 0
        w_h = max(1, rect.bottom - rect.top)
        ratio_diff = abs((rect.width / w_h) - at_ratio)
        size_diff = abs(rect.width - atspi_rect.width) + abs(w_h - (atspi_rect.bottom - atspi_rect.top))
        return (name_score, has_title, -ratio_diff, -size_diff)

    best_wid, _title, best_rect = max(candidates, key=_score)
    return best_wid, best_rect


def _pick_header_title(
    header_labels: Sequence[tuple[str, Rect]],
    input_name: str,
    frame_name: str,
) -> str:
    """从消息列表上方候选标签里挑出真实群聊/联系人标题（保留 '(5)' 群人数后缀）。"""
    clean_input = _TITLE_COUNT_RE.sub("", (input_name or "").strip()).strip()
    candidates = []
    for text, r in header_labels:
        s = text.strip()
        if not s or s.casefold() in _GENERIC_WINDOW_TITLES:
            continue
        if s in _SEND_BTN_NAMES or s in _SEARCH_BOX_NAMES:
            continue
        base = _TITLE_COUNT_RE.sub("", s).strip()
        score = 0
        if clean_input and base == clean_input:
            score += 100
        if _TITLE_COUNT_RE.search(s):
            score += 20
        score += min(r.width, 500) // 20
        candidates.append((score, len(s), s))
    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][2]
    if clean_input and clean_input.casefold() not in _GENERIC_WINDOW_TITLES and clean_input not in _SEARCH_BOX_NAMES:
        return input_name.strip()
    return frame_name.strip()


@dataclass
class _LinuxChatFrame:
    hwnd: int
    title: str
    frame_rect: Rect
    atspi_frame_rect: Rect
    scale_x: float
    scale_y: float
    frame_node: Any
    msg_list: Any
    msg_list_rect: Rect
    chats_list: Any = None
    header_node: Any = None
    input_node: Any = None
    input_rect: Optional[Rect] = None
    send_node: Any = None
    send_rect: Optional[Rect] = None
    send_file_rect: Optional[Rect] = None
    delete_quote_node: Any = None
    delete_quote_rect: Optional[Rect] = None
    lock_nodes: tuple[Any, ...] = ()
    overlay_rects_rel: tuple[tuple[int, int, int, int], ...] = ()
    discovered_at: float = 0.0

    def scale(self, r: Rect) -> Rect:
        return _scale_rect(r, self.atspi_frame_rect, self.frame_rect, self.scale_x, self.scale_y)


class WeChatLinuxATSPIDriver(_VisualChatDriverBase):
    """基于 AT-SPI2 + X11 的 Linux 版微信单窗口/主面板驱动。"""

    def __init__(
        self,
        allowed_groups: Sequence[str] = (),
        *,
        allowed_private_users: Sequence[str] = (),
        display: Optional[str] = None,
        desktop_factory: Optional[Callable[[], Any]] = None,
        x11_lister: Optional[Callable[[], list[tuple[int, str, Rect]]]] = None,
        capture_fn: Optional[Callable[[Rect], Any]] = None,
        xclip_fn: Optional[Callable[[bytes, str], None]] = None,
        xdotool_fn: Optional[Callable[..., None]] = None,
        ocr_fn: Optional[Callable[[dict], dict]] = None,
        settle_s: float = 0.3,
        sleep: Callable[[float], Any] = time.sleep,
        cache_ttl_s: float = 300.0,
    ) -> None:
        super().__init__(
            allowed_groups,
            allowed_private_users=allowed_private_users,
            settle_s=settle_s,
            sleep=sleep,
        )
        self._display = display
        self._sleep = sleep
        self._desktop_factory = desktop_factory
        self._x11_lister = x11_lister
        self._capture_fn = capture_fn or (lambda r: capture_x11_region(r, _x11_env(self._display)))
        self._xclip_fn = xclip_fn or (lambda data, mime="": xclip_set(data, mime, _x11_env(self._display)))
        self._xdotool_fn = xdotool_fn or (lambda *a: xdotool_cmd(*a, env=_x11_env(self._display)))
        self._ocr_fn = ocr_fn or ocr_nicknames_tesseract
        self._cache_ttl_s = cache_ttl_s
        self._frame_snapshot_cache: dict[int, _LinuxChatFrame] = {}
        self._last_x11_wids: Optional[tuple[int, ...]] = None
        self._primary_group_by_x11: dict[int, str] = {}
        self._known_groups: dict[str, tuple[int, str]] = {}   # base_cf -> (x11_wid, full_title)
        self._vhwnd_map: dict[int, tuple[int, str, bool]] = {}  # vhwnd -> (x11_wid, base_title, is_private)
        self._last_chat_preview: dict[str, str] = {}          # base_cf -> preview_line
        self._baselined_chats: set[int] = set()
        self._empty_chats: set[int] = set()
        self._last_read_discarded = False   # 最近一次 _read_active_frame_items 因中途切窗丢弃了读取结果
        # ui_lock 由 _VisualChatDriverBase.__init__ 设为 wechat_safe_guard._GLOBAL_RPA_LOCK，
        # _text_rpa/_file_rpa 两个 SafeRPADispatcher 也显式复用它，轮询与发送天然互斥。

    @property
    def atspi_errors(self) -> int:
        """累计 AT-SPI 读错次数（节点失效、D-Bus 异常等），供 bridge 心跳 bridge_heartbeat.json 上报。"""
        return atspi_error_count()

    @contextlib.contextmanager
    def thread_context(self):
        if self._display:
            os.environ["DISPLAY"] = self._display
        else:
            os.environ.setdefault("DISPLAY", ":1")
        yield

    def _get_desktop(self) -> tuple[Any, Any]:
        if self._desktop_factory is not None:
            return self._desktop_factory(), None
        pyatspi = _pyatspi()
        return pyatspi.Registry.getDesktop(0), pyatspi

    def _list_x11(self) -> list[tuple[int, str, Rect]]:
        if self._x11_lister is not None:
            return self._x11_lister()
        return list_x11_windows(_x11_env(self._display))

    def _inspect_frame_node(
        self,
        frame_node: Any,
        pyatspi_mod: Any,
        x11_windows: Sequence[tuple[int, str, Rect]],
    ) -> Optional[_LinuxChatFrame]:
        frame_box = _safe_box(frame_node, pyatspi_mod)
        if frame_box is None or frame_box.width <= 120 or (frame_box.bottom - frame_box.top) <= 120:
            return None
        frame_name = _safe_name(frame_node)

        locked = False
        msg_list = None
        msg_box = None
        chats_list = None
        input_boxes: list[tuple[Any, str, Rect]] = []
        send_node, send_box = None, None
        send_file_box = None
        delete_quote_node, delete_quote_box = None, None
        labels: list[tuple[Any, str, Rect]] = []
        buttons: list[tuple[str, Rect]] = []
        lock_nodes: list[Any] = []

        stack: list[tuple[Any, int]] = [(frame_node, 0)]
        seen_nodes = 0
        while stack and seen_nodes < 1200:
            node, depth = stack.pop()
            seen_nodes += 1
            if depth > 28:
                continue
            role = _safe_role(node)
            name = _safe_name(node)
            box = _safe_box(node, pyatspi_mod)
            visible = box is not None and box.width > 0 and (box.bottom - box.top) > 0

            if role == "label":
                low = name.casefold()
                if any(k in low for k in _LOCK_KEYWORDS):
                    lock_nodes.append(node)
                    if visible:
                        locked = True
                        break
                elif visible and name.strip():
                    labels.append((node, name, box))
            elif role == "list":
                if visible and name in _MESSAGE_LIST_NAMES and box.width > 100 and (box.bottom - box.top) > 100:
                    msg_list, msg_box = node, box
                elif visible and name in _CHATS_LIST_NAMES and box.width > 80 and (box.bottom - box.top) > 100:
                    chats_list = node
                continue   # 所有 list 子节点在需要时单独读取，绝不拖慢主树遍历
            elif visible and role == "text":
                if box.width > 120 and (box.bottom - box.top) >= 36 and name not in _SEARCH_BOX_NAMES:
                    input_boxes.append((node, name, box))
            elif visible and role == "push button":
                buttons.append((name, box))
                if name in _SEND_BTN_NAMES:
                    send_node, send_box = node, box
                elif name in _SEND_FILE_BTN_NAMES:
                    send_file_box = box
                elif name in _DELETE_QUOTE_BTN_NAMES:
                    delete_quote_node, delete_quote_box = node, box

            if role in ("table", "menu", "menu item") or name in _SKIP_SUBTREE_NAMES:
                continue
            for ch in reversed(_safe_children(node, limit=40)):
                stack.append((ch, depth + 1))

        if locked or (msg_list is None and chats_list is None):
            return None

        wid, phys_rect = _match_x11_window(frame_name, frame_box, x11_windows)
        at_h = max(1, frame_box.bottom - frame_box.top)
        ph_h = max(1, phys_rect.bottom - phys_rect.top)
        sx = phys_rect.width / max(1, frame_box.width)
        sy = ph_h / at_h
        if not (0.5 <= sx <= 3.0 and 0.5 <= sy <= 3.0):
            sx = sy = 1.0

        def _s(r: Optional[Rect]) -> Optional[Rect]:
            return _scale_rect(r, frame_box, phys_rect, sx, sy) if r is not None else None

        if msg_list is None or msg_box is None:
            return _LinuxChatFrame(
                hwnd=wid,
                title="",
                frame_rect=phys_rect,
                atspi_frame_rect=frame_box,
                scale_x=sx,
                scale_y=sy,
                frame_node=frame_node,
                msg_list=None,
                msg_list_rect=Rect(0, 0, 0, 0),
                chats_list=chats_list,
                lock_nodes=tuple(lock_nodes),
                discovered_at=time.monotonic(),
            )

        phys_msg = _s(msg_box)
        input_node, input_name, input_box = (None, "", None)
        for nd, nm, ib in input_boxes:
            if ib.top >= msg_box.top:
                input_node, input_name, input_box = nd, nm, ib
                break
        if input_box is None and input_boxes:
            input_node, input_name, input_box = input_boxes[0]

        header_candidates = [
            (nd, nm, lb) for nd, nm, lb in labels
            if lb.left >= msg_box.left - 10 and lb.bottom <= msg_box.top + 8 and lb.width >= 8
            and not re.fullmatch(r"\(\d+\)", nm.strip())
        ]
        title = _pick_header_title([(nm, lb) for _nd, nm, lb in header_candidates], input_name, frame_name)
        header_node = None
        for nd, nm, _lb in header_candidates:
            if nm.strip() == title:
                header_node = nd
                break

        overlay_rel: list[tuple[int, int, int, int]] = []
        for bname, bbox in buttons:
            if _NEW_MSG_PILL_RE.search(bname) or (
                bbox.left >= msg_box.left and bbox.right <= msg_box.right
                and bbox.top >= msg_box.top and bbox.bottom <= msg_box.top + 80
            ):
                sb = _scale_rect(bbox, frame_box, phys_rect, sx, sy)
                overlay_rel.append((
                    sb.left - phys_rect.left,
                    sb.top - phys_rect.top,
                    sb.right - phys_rect.left,
                    sb.bottom - phys_rect.top,
                ))

        return _LinuxChatFrame(
            hwnd=wid,
            title=title,
            frame_rect=phys_rect,
            atspi_frame_rect=frame_box,
            scale_x=sx,
            scale_y=sy,
            frame_node=frame_node,
            msg_list=msg_list,
            msg_list_rect=phys_msg,
            chats_list=chats_list,
            header_node=header_node,
            input_node=input_node,
            input_rect=_s(input_box),
            send_node=send_node,
            send_rect=_s(send_box),
            send_file_rect=_s(send_file_box),
            delete_quote_node=delete_quote_node,
            delete_quote_rect=_s(delete_quote_box),
            lock_nodes=tuple(lock_nodes),
            overlay_rects_rel=tuple(overlay_rel),
            discovered_at=time.monotonic(),
        )

    def _refresh_cached_frame(
        self,
        cached: _LinuxChatFrame,
        x11_windows: Sequence[tuple[int, str, Rect]],
    ) -> Optional[_LinuxChatFrame]:
        """复用已发现的 AT-SPI 控件句柄快速刷新坐标与标题（~50ms），异常或失效时返回 None 触发全量重扫。"""
        if self._desktop_factory is not None:
            return None
        if time.monotonic() - cached.discovered_at > self._cache_ttl_s:
            return None
        pyatspi_mod = None
        with contextlib.suppress(Exception):
            pyatspi_mod = _pyatspi()
        frame_box = _safe_box(cached.frame_node, pyatspi_mod)
        msg_box = _safe_box(cached.msg_list, pyatspi_mod)
        if (
            frame_box is None or frame_box.width <= 120 or (frame_box.bottom - frame_box.top) <= 120
            or msg_box is None or msg_box.width <= 100 or (msg_box.bottom - msg_box.top) <= 100
        ):
            return None
        for lk in cached.lock_nodes:
            lbox = _safe_box(lk, pyatspi_mod)
            if lbox is not None and lbox.width > 0 and (lbox.bottom - lbox.top) > 0:
                return None

        wid, phys_rect = _match_x11_window(_safe_name(cached.frame_node), frame_box, x11_windows)
        if wid != cached.hwnd:
            return None
        sx = phys_rect.width / max(1, frame_box.width)
        sy = (phys_rect.bottom - phys_rect.top) / max(1, frame_box.bottom - frame_box.top)
        if not (0.5 <= sx <= 3.0 and 0.5 <= sy <= 3.0):
            sx = sy = 1.0

        def _s(r: Optional[Rect]) -> Optional[Rect]:
            return _scale_rect(r, frame_box, phys_rect, sx, sy) if r is not None else None

        title = cached.title
        if cached.header_node is not None:
            hname = _safe_name(cached.header_node).strip()
            if hname:
                title = hname
        elif cached.input_node is not None:
            iname = _safe_name(cached.input_node).strip()
            if iname and iname not in _SEARCH_BOX_NAMES:
                title = iname

        dq_rect = None
        if cached.delete_quote_node is not None:
            dq_box = _safe_box(cached.delete_quote_node, pyatspi_mod)
            if dq_box is not None and dq_box.width > 0 and (dq_box.bottom - dq_box.top) > 0:
                dq_rect = _s(dq_box)

        return _LinuxChatFrame(
            hwnd=wid,
            title=title,
            frame_rect=phys_rect,
            atspi_frame_rect=frame_box,
            scale_x=sx,
            scale_y=sy,
            frame_node=cached.frame_node,
            msg_list=cached.msg_list,
            msg_list_rect=_s(msg_box),
            chats_list=cached.chats_list,
            header_node=cached.header_node,
            input_node=cached.input_node,
            input_rect=_s(_safe_box(cached.input_node, pyatspi_mod)) if cached.input_node is not None else cached.input_rect,
            send_node=cached.send_node,
            send_rect=_s(_safe_box(cached.send_node, pyatspi_mod)) if cached.send_node is not None else cached.send_rect,
            send_file_rect=cached.send_file_rect,
            delete_quote_node=cached.delete_quote_node,
            delete_quote_rect=dq_rect,
            lock_nodes=cached.lock_nodes,
            overlay_rects_rel=cached.overlay_rects_rel,
            discovered_at=cached.discovered_at,
        )

    def _inspect_all_frames(self, *, force: bool = False) -> list[_LinuxChatFrame]:
        x11_windows = self._list_x11()
        cur_wids = tuple(sorted(w[0] for w in x11_windows))
        if not force and self._frame_snapshot_cache and cur_wids == self._last_x11_wids:
            refreshed = []
            all_ok = True
            for cached in list(self._frame_snapshot_cache.values()):
                rf = self._refresh_cached_frame(cached, x11_windows)
                if rf is None:
                    all_ok = False
                    break
                refreshed.append(rf)
            if all_ok and refreshed:
                for rf in refreshed:
                    self._frame_snapshot_cache[rf.hwnd] = rf
                    if rf.title and rf.title.casefold() not in _GENERIC_WINDOW_TITLES:
                        self._title_cache[rf.hwnd] = rf.title
                return refreshed

        try:
            desktop, pyatspi_mod = self._get_desktop()
        except Exception as exc:
            log.debug("AT-SPI desktop unavailable: %r", exc)
            return []
        frames: list[_LinuxChatFrame] = []
        new_cache: dict[int, _LinuxChatFrame] = {}
        for app in _safe_children(desktop):
            aname = _safe_name(app).casefold()
            if not any(k in aname for k in _WECHAT_APP_KEYWORDS):
                continue
            for win_node in _safe_children(app):
                role = _safe_role(win_node)
                if role and role not in ("frame", "dialog", "window", "application"):
                    continue
                parsed = self._inspect_frame_node(win_node, pyatspi_mod, x11_windows)
                if parsed is not None:
                    frames.append(parsed)
                    new_cache[parsed.hwnd] = parsed
                    if parsed.title and parsed.title.casefold() not in _GENERIC_WINDOW_TITLES:
                        self._title_cache[parsed.hwnd] = parsed.title
        self._frame_snapshot_cache = new_cache
        self._last_x11_wids = cur_wids
        if frames:
            self._dismiss_logout_dialog(desktop, pyatspi_mod, frames[0])
        return frames

    def _dismiss_logout_dialog(self, desktop: Any, pyatspi_mod: Any, ref_frame: _LinuxChatFrame) -> bool:
        """若微信意外弹出 'You won't be notified... Log out?' 确认框，自动点 Cancel 关闭以免阻塞后续发消息。"""
        for app in _safe_children(desktop):
            if not any(k in _safe_name(app).casefold() for k in _WECHAT_APP_KEYWORDS):
                continue
            for top in _safe_children(app):
                if top is ref_frame.frame_node:
                    continue
                is_logout_dlg = False
                cancel_box: Optional[Rect] = None
                stack = [(top, 0)]
                while stack:
                    nd, dep = stack.pop()
                    if dep > 8:
                        continue
                    role = _safe_role(nd)
                    nm = _safe_name(nd).strip()
                    low = nm.casefold()
                    if "logging out" in low or "log out?" in low or "退出登录" in nm:
                        is_logout_dlg = True
                    if role in ("push button", "button") and nm in ("Cancel", "取消"):
                        b = _safe_box(nd, pyatspi_mod)
                        if b is not None and b.width > 0 and (b.bottom - b.top) > 0:
                            cancel_box = b
                    for ch in _safe_children(nd, limit=20):
                        stack.append((ch, dep + 1))
                if is_logout_dlg and cancel_box is not None:
                    phys = ref_frame.scale(cancel_box)
                    cx = (phys.left + phys.right) // 2
                    cy = (phys.top + phys.bottom) // 2
                    log.warning("Detected accidental WeChat Log out dialog; clicking Cancel at (%d, %d)", cx, cy)
                    with contextlib.suppress(Exception):
                        self._xdotool_fn("mousemove", str(cx), str(cy), "click", "1")
                        self._sleep(0.2)
                    return True
        return False

    def _resolve_vhwnd(self, hwnd: int) -> tuple[int, str, bool]:
        """将群主句柄或虚拟私聊句柄解析为 ``(x11_wid, target_base_title, is_private)``。"""
        if hwnd in self._vhwnd_map:
            return self._vhwnd_map[hwnd]
        return hwnd, "", False

    def _find_frame(self, hwnd: int, *, force: bool = False) -> Optional[_LinuxChatFrame]:
        x11_wid, _base, _priv = self._resolve_vhwnd(hwnd)
        frames = self._inspect_all_frames(force=force)
        for f in frames:
            if f.hwnd == x11_wid:
                return f
        if len(frames) == 1 and x11_wid in self._frame_snapshot_cache:
            return frames[0]
        return None

    def _reparse_frame(self, frame: _LinuxChatFrame) -> Optional[_LinuxChatFrame]:
        """直接重解析当前 frame_node（切会话后 Qt 替换标题/消息列表时，避免枚举整个 desktop）。"""
        if self._desktop_factory is not None or frame.frame_node is None:
            return self._find_frame(frame.hwnd, force=True)
        pyatspi_mod = None
        if self._desktop_factory is None:
            with contextlib.suppress(Exception):
                pyatspi_mod = _pyatspi()
        x11_windows = self._list_x11()
        parsed = self._inspect_frame_node(frame.frame_node, pyatspi_mod, x11_windows)
        if parsed is not None:
            self._frame_snapshot_cache[parsed.hwnd] = parsed
            if parsed.title and parsed.title.casefold() not in _GENERIC_WINDOW_TITLES:
                self._title_cache[parsed.hwnd] = parsed.title
            return parsed
        return self._find_frame(frame.hwnd, force=True)

    def _click_chat_row(self, frame: _LinuxChatFrame, target_base: str) -> bool:
        """在左侧 Chats 列表定位并点击 ``target_base`` 会话切换过去（若已在该会话则绝不重复点击，防止 Linux 微信反选）。"""
        if not target_base:
            return False
        cur = self._reparse_frame(frame) or frame
        if cur.msg_list is not None and cur.title:
            cur_base = _TITLE_COUNT_RE.sub("", cur.title).strip()
            if _title_matches(target_base, cur_base) or _title_matches(cur_base, target_base):
                return True
        chats_list = cur.chats_list or frame.chats_list
        if chats_list is None:
            return False
        pyatspi_mod = None
        if self._desktop_factory is None:
            with contextlib.suppress(Exception):
                pyatspi_mod = _pyatspi()
        for _ch, ctitle, _unread, _prev, cbox in _parse_all_chats(chats_list, pyatspi_mod):
            c_base = _TITLE_COUNT_RE.sub("", ctitle).strip()
            if not (_title_matches(target_base, c_base) or _title_matches(c_base, target_base)):
                continue
            if cbox is None or cbox.width <= 0 or (cbox.bottom - cbox.top) <= 0:
                continue
            phys = cur.scale(cbox)
            cx = (phys.left + phys.right) // 2
            cy = (phys.top + phys.bottom) // 2
            with contextlib.suppress(Exception):
                self._xdotool_fn("windowactivate", str(cur.hwnd))
                self._sleep(0.05)
                self._xdotool_fn("mousemove", str(cx), str(cy), "click", "1")
                self._sleep(0.30)
                self._frame_snapshot_cache.pop(cur.hwnd, None)
                return True
        return False

    def _vhwnd_for_chat(self, x11_wid: int, full_title: str, is_priv: bool) -> int:
        base = _TITLE_COUNT_RE.sub("", (full_title or "")).strip()
        if not is_priv:
            primary = self._primary_group_by_x11.get(x11_wid)
            if primary is None or primary.casefold() == base.casefold():
                self._primary_group_by_x11[x11_wid] = base
                self._vhwnd_map[x11_wid] = (x11_wid, base, False)
                return x11_wid
        vhwnd = _chat_vhwnd(x11_wid, base)
        self._vhwnd_map[vhwnd] = (x11_wid, base, is_priv)
        return vhwnd

    def was_empty_chat(self, hwnd: int) -> bool:
        return hwnd in self._empty_chats

    def _try_switch_single_allowed_chat(self, frame: _LinuxChatFrame) -> Optional[_LinuxChatFrame]:
        """当配置了单一允许群或右侧停在未选中空白页时，点击左侧 Chats 列表切入目标群。"""
        target = ""
        if len(self.allowed_groups) == 1:
            target = self.allowed_groups[0]
        elif frame.msg_list is None and self._known_groups:
            target = next(iter(self._known_groups.values()))[1]
            target = _TITLE_COUNT_RE.sub("", target).strip()
        elif frame.msg_list is None and not self.allowed_groups and frame.chats_list is not None:
            for _ch, ctitle, _u, _p, cbox in _parse_all_chats(frame.chats_list):
                if cbox is not None and (cbox.width <= 0 or (cbox.bottom - cbox.top) <= 0):
                    continue
                c_base = _TITLE_COUNT_RE.sub("", ctitle).strip()
                if not c_base or c_base.casefold() in _SYSTEM_CHAT_TITLES:
                    continue
                if not self.is_private_title(c_base):
                    target = c_base
                    break
        if not target or frame.chats_list is None:
            return None
        if not self._click_chat_row(frame, target):
            return None
        return self._reparse_frame(frame)

    # ---- 扫描 / 标题 ----
    def scan_windows(self) -> list:
        frames = self._inspect_all_frames()
        out = []
        seen_vhwnds: set[int] = set()
        for f in frames:
            if f.msg_list is not None and self.allowed(f.title):
                is_priv = self.is_private_title(f.title)
                base = _TITLE_COUNT_RE.sub("", f.title).strip()
                if not is_priv and base.casefold() not in _SYSTEM_CHAT_TITLES:
                    self._known_groups[base.casefold()] = (f.hwnd, f.title)
                vh = self._vhwnd_for_chat(f.hwnd, f.title, is_priv)
                if vh not in seen_vhwnds:
                    out.append(WindowInfo(vh, f.title, is_private=is_priv))
                    seen_vhwnds.add(vh)
            elif (len(self.allowed_groups) == 1 and not self.is_private_title(f.title)) or f.msg_list is None:
                switched = self._try_switch_single_allowed_chat(f)
                if switched is not None and switched.msg_list is not None and self.allowed(switched.title):
                    is_priv_sw = self.is_private_title(switched.title)
                    base = _TITLE_COUNT_RE.sub("", switched.title).strip()
                    if not is_priv_sw and base.casefold() not in _SYSTEM_CHAT_TITLES:
                        self._known_groups[base.casefold()] = (switched.hwnd, switched.title)
                    vh = self._vhwnd_for_chat(switched.hwnd, switched.title, is_priv_sw)
                    if vh not in seen_vhwnds:
                        out.append(WindowInfo(vh, switched.title, is_private=is_priv_sw))
                        seen_vhwnds.add(vh)

            # 扫描左侧 Chats 列表中配置了私聊的联系人（如管理员私聊）及已追踪/允许的群聊
            for _ch, ctitle, _unread, _prev, cbox in _parse_all_chats(f.chats_list):
                if cbox is not None and (cbox.width <= 0 or (cbox.bottom - cbox.top) <= 0):
                    continue
                c_base = _TITLE_COUNT_RE.sub("", ctitle).strip()
                if not c_base or c_base.casefold() in _SYSTEM_CHAT_TITLES:
                    continue
                is_priv = self.is_private_title(ctitle)
                is_allowed_grp = (
                    (not is_priv and any(_title_matches(g, c_base) for g in self.allowed_groups))
                    or c_base.casefold() in self._known_groups
                )
                if not (is_priv or is_allowed_grp):
                    continue
                full_t = ctitle if is_priv else self._known_groups.get(c_base.casefold(), (f.hwnd, ctitle))[1]
                vh = self._vhwnd_for_chat(f.hwnd, full_t, is_priv)
                if vh not in seen_vhwnds:
                    out.append(WindowInfo(vh, full_t, is_private=is_priv))
                    seen_vhwnds.add(vh)
        return out

    def window_title(self, hwnd: int) -> str:
        x11_wid, target_base, _is_priv = self._resolve_vhwnd(hwnd)
        for attempt in range(2):
            try:
                frame = self._find_frame(x11_wid)
                if frame is not None and frame.title:
                    if not target_base:
                        self._title_cache[hwnd] = frame.title
                        return frame.title
                    active_base = _TITLE_COUNT_RE.sub("", frame.title).strip()
                    if _title_matches(target_base, active_base) or _title_matches(active_base, target_base):
                        self._title_cache[hwnd] = frame.title
                        return frame.title
                    return ""
            except Exception:
                _note_atspi_error()
            if attempt == 0:
                self._sleep(0.05)
        return ""

    # ---- 读取 ----
    def read_items(self, hwnd: int) -> list:
        x11_wid, target_base, is_priv = self._resolve_vhwnd(hwnd)
        frame = self._find_frame(x11_wid)
        if frame is None or (frame.msg_list is None and frame.chats_list is None):
            return []

        prev_active_base = _TITLE_COUNT_RE.sub("", frame.title or "").strip() if frame.msg_list is not None else ""
        switched_for_baseline = False
        switched_to_read = False

        if target_base:
            is_active = (
                frame.msg_list is not None
                and (_title_matches(target_base, prev_active_base) or _title_matches(prev_active_base, target_base))
            )
            if not is_active:
                # 仅在首次建立基线、有未读红点或预览文本变化时才切去读取，闲置时零点击
                row_info = None
                for _ch, ctitle, unread, preview, _box in _parse_all_chats(frame.chats_list):
                    c_base = _TITLE_COUNT_RE.sub("", ctitle).strip()
                    if _title_matches(target_base, c_base) or _title_matches(c_base, target_base):
                        row_info = (unread, preview)
                        break
                if row_info is None:
                    return self._frame_cache.get(hwnd, (None, []))[1]
                unread, preview = row_info
                needs_baseline = hwnd not in self._baselined_chats
                preview_changed = preview != self._last_chat_preview.get(target_base.casefold(), "")
                if frame.msg_list is not None and not (needs_baseline or unread or preview_changed):
                    return self._frame_cache.get(hwnd, (None, []))[1]
                if not self._click_chat_row(frame, target_base):
                    return self._frame_cache.get(hwnd, (None, []))[1]
                frame = self._reparse_frame(frame)
                if frame is None or frame.msg_list is None:
                    return []
                new_base = _TITLE_COUNT_RE.sub("", frame.title or "").strip()
                if not (_title_matches(target_base, new_base) or _title_matches(new_base, target_base)):
                    return self._frame_cache.get(hwnd, (None, []))[1]
                switched_to_read = True
                switched_for_baseline = bool(prev_active_base) and needs_baseline and not unread
        elif frame.msg_list is None:
            return []

        try:
            return self._read_active_frame_items(hwnd, frame, target_base, is_priv)
        finally:
            if switched_for_baseline and prev_active_base:
                with contextlib.suppress(Exception):
                    if self._click_chat_row(frame, prev_active_base):
                        self._reparse_frame(frame)
            elif switched_to_read and not self._last_read_discarded:
                # 更新当前激活的聊天预览基线（本轮读取被丢弃时保留旧预览，下一轮继续切过去重读）
                for _ch, ctitle, _u, preview, _b in _parse_all_chats(frame.chats_list):
                    c_base = _TITLE_COUNT_RE.sub("", ctitle).strip()
                    if _title_matches(target_base, c_base) or _title_matches(c_base, target_base):
                        self._last_chat_preview[target_base.casefold()] = preview
                        break

    def _read_active_frame_items(self, hwnd: int, frame: _LinuxChatFrame, target_base: str, is_priv: bool) -> list:
        pyatspi_mod = None
        if self._desktop_factory is None:
            with contextlib.suppress(Exception):
                pyatspi_mod = _pyatspi()

        raw_rows: list[tuple[str, Rect]] = []
        lr = frame.msg_list_rect
        for ch in _safe_children(frame.msg_list):
            name = _safe_name(ch)
            if not name or not name.strip():
                continue
            box = _safe_box(ch, pyatspi_mod)
            if box is None or box.width <= 0 or (box.bottom - box.top) <= 0:
                continue
            ir = frame.scale(box)
            if ir.bottom <= lr.top or ir.top >= lr.bottom:
                continue
            raw_rows.append((name, ir))

        # 低开销标题复核：读取 msg_list 的过程中若会话已被切走（用户手点、微信自动跳转等），
        # 这批行属于另一个会话或是半渲染状态，喂给 tracker 会触发 baseline reset (unaligned)，直接丢弃。
        # 标题读空（节点瞬时无名）时不判定，避免误丢。
        self._last_read_discarded = False
        if target_base and frame.header_node is not None:
            now_title = _safe_name(frame.header_node).strip()
            now_base = _TITLE_COUNT_RE.sub("", now_title).strip()
            if now_base and not (_title_matches(target_base, now_base) or _title_matches(now_base, target_base)):
                log.warning("chat switched mid-read (%r -> %r); discarding %d rows",
                            target_base, now_title, len(raw_rows))
                self._last_read_discarded = True
                return self._frame_cache.get(hwnd, (None, []))[1]

        self._baselined_chats.add(hwnd)
        if target_base:
            for _ch, ctitle, _u, preview, _b in _parse_all_chats(frame.chats_list, pyatspi_mod):
                c_base = _TITLE_COUNT_RE.sub("", ctitle).strip()
                if _title_matches(target_base, c_base) or _title_matches(c_base, target_base):
                    self._last_chat_preview[target_base.casefold()] = preview
                    break

        if not raw_rows:
            self._empty_chats.add(hwnd)
            return []
        self._empty_chats.discard(hwnd)

        names_key = tuple((r[0], r[1].bottom - r[1].top) for r in raw_rows)
        cached = self._frame_cache.get(hwnd)
        if cached is not None and cached[0] == names_key:
            return cached[1]

        wr = frame.frame_rect
        win_w = wr.width
        win_h = wr.bottom - wr.top
        win_img = self._capture_fn(wr) if win_w > 120 and win_h > 120 else None
        list_top_rel = max(0, lr.top - wr.top)
        list_bot_rel = min(win_h, lr.bottom - wr.top) if win_h else 0

        sender_override = target_base if (is_priv and target_base) else ""
        items = self._build_visual_chat_items(
            hwnd,
            names_key,
            raw_rows,
            win_img,
            wr,
            lr,
            list_top_rel,
            list_bot_rel,
            avatar_left_x1=16,
            avatar_left_x2=58,
            avatar_right_pad=16,
            nick_x_off=68,
            drop_unavatared=True,
            ignore_rects=frame.overlay_rects_rel,
            ocr_fn=self._ocr_fn,
            sender_override=sender_override,
        )
        if not is_priv:
            items = self._heal_sender_from_chats(hwnd, frame, names_key, items)
        return items

    def _heal_sender_from_chats(
        self,
        hwnd: int,
        frame: _LinuxChatFrame,
        names_key: tuple,
        items: list,
    ) -> list:
        """利用左侧 Chats 列表自带的 UTF-8 原文昵称，自动修复缺 emoji 字体导致的 OCR 误识（如 揚🐑 -> 揭办）。"""
        if not items or frame.chats_list is None:
            return items
        last = items[-1]
        if last.is_own:
            return items
        parsed = _parse_chat_preview(frame.chats_list, frame.title)
        if parsed is None:
            return items
        chat_nick, chat_preview = parsed
        if not chat_nick or chat_nick == last.sender or not _preview_matches_item(chat_preview, last.text):
            return items

        with self._avatar_lock:
            last_ahash = self._msg_avatar_map.get(last.text)
            if last_ahash and self._avatar_cache.get(last_ahash) != chat_nick:
                self._avatar_cache[last_ahash] = chat_nick
                self._save_avatar_cache()

        healed = []
        for idx, it in enumerate(items):
            same_user = (
                idx == len(items) - 1
                or (last_ahash and self._msg_avatar_map.get(it.text) == last_ahash)
            )
            if same_user and not it.is_own:
                # 认证哈希只取本次真实观测值；缺失保持 ""（绝不用旧缓存/消息映射回填，fail-closed）。
                keep_ahash = it.avatar_hash or ""
                self._item_meta_cache[(hwnd, it.text)] = (False, chat_nick, keep_ahash, it.avatar_dhash)
                if it.image_b64:
                    self._last_sender_image[(hwnd, chat_nick)] = it.image_b64
                healed.append(ChatItem(it.text, it.is_own, chat_nick, it.image_b64, keep_ahash, it.avatar_dhash))
            else:
                healed.append(it)
        if hwnd in self._frame_cache:
            self._frame_cache[hwnd] = (names_key, healed)
        return healed

    def _list_popup_x11_windows(self) -> list[tuple[int, str, Rect]]:
        wins = list(self._list_x11())
        if self._x11_lister is not None:
            return wins
        seen = {w[0] for w in wins}
        with contextlib.suppress(Exception):
            res = subprocess.run(
                ["xwininfo", "-root", "-children"],
                capture_output=True, text=True, env=_x11_env(self._display), timeout=2,
            )
            for line in (res.stdout or "").splitlines():
                m = _XWININFO_CHILD_RE.match(line)
                if not m:
                    continue
                wid = int(m.group(1), 16)
                w, h, x, y = int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5))
                if wid in seen or w <= 80 or h <= 80 or (w >= 1270 and h >= 890):
                    continue
                wins.append((wid, "", Rect(x, y, x + w, y + h)))
                seen.add(wid)
        return wins

    def capture_highres_image(self, hwnd: int, target_item_name: str = "", *,
                              is_quote_thumb: bool = False, sender: str = "") -> str:
        """点击图片气泡或『引用图片』底部的缩略图，弹出预览窗口抓取高清大图并按 Esc 关闭。"""
        try:
            frame = self._find_frame(hwnd)
            if frame is None or frame.msg_list is None:
                return ""
            pyatspi_mod = None
            if self._desktop_factory is None:
                with contextlib.suppress(Exception):
                    pyatspi_mod = _pyatspi()
            lr = frame.msg_list_rect
            wr = frame.frame_rect
            win_h = wr.bottom - wr.top
            list_top_rel = max(0, lr.top - wr.top)
            list_bot_rel = min(win_h, lr.bottom - wr.top) if win_h else 0
            target_main = split_wechat_quote(target_item_name or "")[0].strip()

            win_img = self._capture_fn(wr) if wr.width > 120 and win_h > 120 else None
            target_rect = None
            for ch in reversed(_safe_children(frame.msg_list)):
                cname = _safe_name(ch)
                if not cname:
                    continue
                box = _safe_box(ch, pyatspi_mod)
                if box is None:
                    continue
                cr = frame.scale(box)
                if cr.bottom < lr.top + 36 or cr.top > lr.bottom - 36:
                    continue
                ch_main = split_wechat_quote(cname)[0].strip()
                if is_quote_thumb:
                    if cname == target_item_name or (target_main and ch_main == target_main):
                        target_rect = cr
                        break
                else:
                    if ch_main in IMAGE_BUBBLE_NAMES:
                        # 排除右侧自身图片气泡：若缓存明确标记 is_own 则跳过
                        meta = self._item_meta_cache.get((hwnd, cname))
                        if meta is not None and meta[0]:
                            continue
                        target_rect = cr
                        break
            if target_rect is None:
                return ""

            self._activate(hwnd)
            self._sleep(0.15)
            if is_quote_thumb:
                click_x, click_y = locate_quote_thumb(
                    win_img, wr, target_rect, list_top_rel, list_bot_rel,
                    ref_sender=sender, list_rect=lr,
                )
            else:
                click_x = lr.left + 120
                click_y = min(lr.bottom - 14, max(lr.top + 14, min(target_rect.bottom - 20, target_rect.top + 56)))
            if click_y < lr.top + 4 or click_y > lr.bottom - 4:
                return ""

            before_wids = {w[0] for w in self._list_popup_x11_windows()}
            self._xdotool_fn("mousemove", str(click_x), str(click_y), "click", "1")

            preview_rect = None
            for _ in range(8):
                self._sleep(0.12)
                for wid, title, rect in self._list_popup_x11_windows():
                    if wid in before_wids or wid == hwnd:
                        continue
                    if rect.width > 80 and (rect.bottom - rect.top) > 80:
                        preview_rect = rect
                        break
                if preview_rect is not None:
                    break

            if preview_rect is None:
                log.warning(
                    "linux capture_highres_image: preview window did not appear (is_quote_thumb=%s, click=(%s,%s))",
                    is_quote_thumb, click_x, click_y,
                )
                return ""

            pimg = self._capture_fn(preview_rect)
            with contextlib.suppress(Exception):
                self._xdotool_fn("key", "Escape")
            pw = preview_rect.width
            ph = preview_rect.bottom - preview_rect.top
            if pimg is not None and pw > 80 and ph > 80:
                cropped = pimg.crop((0, min(42, ph // 4), pw, ph))
                buf = io.BytesIO()
                cropped.save(buf, format="PNG")
                b64 = "base64://" + base64.b64encode(buf.getvalue()).decode("ascii")
                self._last_win_image[hwnd] = b64
                if sender:
                    self._last_sender_image[(hwnd, sender)] = b64
                return b64
        except Exception as exc:
            log.warning("linux capture_highres_image failed: %r", exc)
        return ""

    # ---- 发送 ----
    def _switch_cb(self, _title: str) -> None:
        hwnd = self._tls.hwnd
        x11_wid, target_base, _priv = self._resolve_vhwnd(hwnd)
        frame = self._find_frame(x11_wid)
        if frame is None:
            raise RuntimeError(f"window {hwnd} is gone")
        self._activate(hwnd)

    def _activate(self, hwnd: int) -> None:
        x11_wid, target_base, _priv = self._resolve_vhwnd(hwnd)
        self._xdotool_fn("windowactivate", str(x11_wid))
        with contextlib.suppress(Exception):
            self._xdotool_fn("windowfocus", str(x11_wid))
        self._sleep(0.08)
        if target_base:
            frame = self._find_frame(x11_wid)
            if frame is not None:
                active_base = _TITLE_COUNT_RE.sub("", frame.title or "").strip()
                if frame.msg_list is None or not (_title_matches(target_base, active_base) or _title_matches(active_base, target_base)):
                    if self._click_chat_row(frame, target_base):
                        self._reparse_frame(frame)

    def _attach_quote_if_possible(self, frame: _LinuxChatFrame, quote_target: str) -> Optional[str]:
        if frame.delete_quote_rect is not None:
            dq = frame.delete_quote_rect
            with contextlib.suppress(Exception):
                self._xdotool_fn("mousemove", str((dq.left + dq.right) // 2), str((dq.top + dq.bottom) // 2), "click", "1")
                self._sleep(0.05)
        if not quote_target:
            return None
        pyatspi_mod = None
        if self._desktop_factory is None:
            with contextlib.suppress(Exception):
                pyatspi_mod = _pyatspi()
        target_main = split_wechat_quote(quote_target)[0].strip()
        target_rect = None
        lr = frame.msg_list_rect
        for ch in reversed(_safe_children(frame.msg_list)):
            cname = _safe_name(ch)
            if not cname:
                continue
            box = _safe_box(ch, pyatspi_mod)
            if box is None:
                continue
            cr = frame.scale(box)
            if cr.top < lr.top + 8 or cr.bottom > lr.bottom - 8:
                continue
            ch_main = split_wechat_quote(cname)[0].strip()
            if cname == quote_target or (target_main and ch_main == target_main):
                target_rect = cr
                break
        if target_rect is None:
            return None

        click_x = lr.left + 110
        click_y = min(target_rect.bottom - 12, target_rect.top + 48)
        self._xdotool_fn("mousemove", str(click_x), str(click_y), "click", "3")
        self._sleep(0.15)
        menu_opened = False
        try:
            desktop, pyatspi_mod = self._get_desktop()
            self._dismiss_logout_dialog(desktop, pyatspi_mod, frame)
            for app in _safe_children(desktop):
                if not any(k in _safe_name(app).casefold() for k in _WECHAT_APP_KEYWORDS):
                    continue
                stack = []
                for top in _safe_children(app):
                    # 只搜索新弹出的非主面板顶层节点或浅层 menu，避免无 menu 时遍历整棵主窗口树卡顿 20 秒
                    if top is frame.frame_node:
                        for sub in _safe_children(top, limit=12):
                            if _safe_role(sub) in ("menu", "popup menu", "menu item"):
                                stack.append((sub, 1))
                    else:
                        stack.append((top, 0))
                while stack:
                    node, depth = stack.pop()
                    if depth > 6:
                        continue
                    role = _safe_role(node)
                    name = _safe_name(node).strip()
                    if role in ("menu", "popup menu", "menu item"):
                        menu_opened = True
                    if role in ("menu item", "push button") and name in _QUOTE_MENU_NAMES:
                        mbox = _safe_box(node, pyatspi_mod)
                        if mbox is not None and mbox.width > 0:
                            phys = frame.scale(mbox) if mbox.left < frame.atspi_frame_rect.right else mbox
                            self._xdotool_fn(
                                "mousemove",
                                str((phys.left + phys.right) // 2),
                                str((phys.top + phys.bottom) // 2),
                                "click", "1",
                            )
                            self._sleep(0.12)
                            return _sanitize_sender_name(getattr(self._tls, "quote_sender", "") or "")
                    for ch in _safe_children(node, limit=25):
                        stack.append((ch, depth + 1))
        except Exception:
            pass
        # 绝不在未确认弹出右键菜单时向 Linux 微信主窗口发送 Escape（否则会触发 Log out 确认框）
        if menu_opened:
            with contextlib.suppress(Exception):
                self._xdotool_fn("key", "Escape")
        return None

    def _focus_and_clear_input(self, frame: _LinuxChatFrame) -> None:
        if frame.input_rect is not None:
            ix = (frame.input_rect.left + frame.input_rect.right) // 2
            iy = (frame.input_rect.top + frame.input_rect.bottom) // 2
        else:
            ix = (frame.msg_list_rect.left + frame.msg_list_rect.right) // 2
            iy = max(frame.msg_list_rect.bottom + 30, frame.frame_rect.bottom - 75)
        self._xdotool_fn("mousemove", str(ix), str(iy), "click", "1")
        self._sleep(0.05)
        self._xdotool_fn("key", "--clearmodifiers", "ctrl+a", "BackSpace")
        self._sleep(0.05)

    def _trigger_send(self, frame: _LinuxChatFrame) -> None:
        if frame.send_rect is not None:
            sx = (frame.send_rect.left + frame.send_rect.right) // 2
            sy = (frame.send_rect.top + frame.send_rect.bottom) // 2
            self._xdotool_fn("mousemove", str(sx), str(sy), "click", "1")
        else:
            self._xdotool_fn("key", "Return")

    def _raw_send_text(self, hwnd: int, text: str) -> None:
        x11_wid, target_base, is_priv = self._resolve_vhwnd(hwnd)
        frame = self._find_frame(x11_wid)
        if frame is None:
            raise RuntimeError(f"window {hwnd} not found")
        self._activate(hwnd)
        if target_base:
            frame = self._reparse_frame(frame) or self._find_frame(x11_wid, force=True) or frame
            if frame.msg_list is None:
                raise RuntimeError(f"chat {target_base!r} has no message list after switch")
        qt = getattr(self._tls, "quote_target", "") or ""
        qs = getattr(self._tls, "quote_sender", "") or ""
        if qt or qs:
            quoted_nick = self._attach_quote_if_possible(frame, qt)
            if quoted_nick is not None:
                if quoted_nick and qt:
                    with contextlib.suppress(Exception):
                        self._on_quote_nick(qt, quoted_nick)
            elif not is_priv and qs and not qs.startswith("群友") and not text.lstrip().startswith(("@", "＠")):
                text = f"@{qs} {text}"
        elif frame.delete_quote_rect is not None:
            self._attach_quote_if_possible(frame, "")

        with contextlib.suppress(Exception):
            desktop, pyatspi_mod = self._get_desktop()
            self._dismiss_logout_dialog(desktop, pyatspi_mod, frame)
        self._focus_and_clear_input(frame)
        self._xclip_fn(text.encode("utf-8"), "")
        self._xdotool_fn("key", "--clearmodifiers", "ctrl+v")
        self._sleep(0.15)
        self._trigger_send(frame)

    def _raw_send_file(self, hwnd: int, path: str) -> None:
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        x11_wid, target_base, _priv = self._resolve_vhwnd(hwnd)
        frame = self._find_frame(x11_wid)
        if frame is None:
            raise RuntimeError(f"window {hwnd} not found")
        self._activate(hwnd)
        if target_base:
            frame = self._reparse_frame(frame) or self._find_frame(x11_wid, force=True) or frame
            if frame.msg_list is None:
                raise RuntimeError(f"chat {target_base!r} has no message list after switch")
        self._focus_and_clear_input(frame)

        ext = os.path.splitext(path)[1].casefold()
        if ext in _IMAGE_EXTS:
            if ext == ".png":
                with open(path, "rb") as fp:
                    png_bytes = fp.read()
            else:
                from PIL import Image
                buf = io.BytesIO()
                with Image.open(path) as img:
                    img.convert("RGBA").save(buf, format="PNG")
                png_bytes = buf.getvalue()
            self._xclip_fn(png_bytes, "image/png")
        else:
            uri_bytes = f"file://{os.path.abspath(path)}\r\n".encode("utf-8")
            self._xclip_fn(uri_bytes, "text/uri-list")

        self._xdotool_fn("key", "--clearmodifiers", "ctrl+v")
        self._sleep(0.6)
        self._trigger_send(frame)
