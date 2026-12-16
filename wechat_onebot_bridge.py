import ctypes
try:
    _user32 = ctypes.windll.user32
    _hdesk = _user32.OpenDesktopW("default", 0, False, 0x1FF)
    if _hdesk:
        _user32.SetThreadDesktop(_hdesk)
except Exception:
    pass

# 微信 4.1.15 纯 UIA（零内存修改）+ AstrBot OneBot v11 反向 WebSocket 桥接器。
#
# 上面的桌面隔离修复必须留在文件最顶部，早于任何 UI/COM 导入（uiautomation 在函数内懒加载）。
# SetThreadDesktop 只对调用线程生效，所以后台线程启动时会再调用一次 _bind_thread_desktop()。
#
# 只通过 UI Automation 读取气泡文本、通过剪贴板 + 键盘输入发送；不打开微信进程，不读写其内存。
#
# 数据流：
#   轮询线程: driver.scan_windows -> read_items -> WindowMessageTracker.update(尾部差分 + 防自回环)
#             -> extract_mention -> OneBot 群消息事件 -> WebSocket
#   AstrBot : send_group_msg 等 Action -> 立即返回 ok -> 发送队列
#   发送线程: HumanBehaviorSimulator.plan -> AntiBanRateLimiter.check -> SafeRPADispatcher 逐段发送
#
# 局限：AstrBot 若开启"分段回复"，会对同一用户连续调用多次 send_group_msg，
# 后几次会被 user_cooldown_s 拦截。请在 AstrBot 中关闭分段回复，由本桥按 split_min_chars 自行拆分。
import asyncio
import collections
import contextlib
import difflib
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
import queue
import re
import secrets
import struct
import sys
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import time as dtime
from typing import Any, Callable, NamedTuple, Optional, Sequence

from wechat_safe_guard import (
    AntiBanRateLimiter, BehaviorConfig, HumanBehaviorSimulator, LimiterConfig,
    SafeRPADispatcher, SendResult, _GLOBAL_RPA_LOCK, _title_matches,
)

log = logging.getLogger("wechat_onebot_bridge")

CHAT_WINDOW_CLASS = "mmui::ChatSingleWindow"
HEADER_TITLE_AUTOMATION_ID = (
    "content_view.top_content_view.title_h_view."
    "left_v_view.left_content_v_view.left_ui_.big_title_line_h_view"
)
_GENERIC_WINDOW_TITLES = {"", "weixin", "wechat", "微信"}
_TITLE_COUNT_RE = re.compile(r"\s*[(（]\d+[)）]\s*$")
INPUT_AUTOMATION_ID = "chat_input_field"
INPUT_CLASS_NAME = "mmui::ChatInputField"
ITEM_CLASS_KEYWORDS = (
    "ChatTextItemView",
    "ChatBubbleItemView",
    "ChatBubbleReferItemView",
    "ChatImageItemView",
    "ChatImageGroupItemView",
)
IMAGE_BUBBLE_NAMES = {"图片", "[图片]", "Image", "[Image]", "Photo", "[Photo]"}
# 群里 @机器人 的纯文字带这些词时，先等几秒看同一发信人是否紧接着发图（微信电脑端「文字+图」会先发文字）
GROUP_IMAGE_INTENT_WORDS = ("图", "截图", "这张", "看看", "照片", "发图")
STICKER_BUBBLE_NAMES = {
    "动画表情", "[动画表情]", "Sticker", "[Sticker]", "Animated Stickers", "Animated Sticker",
}
OWN_BUBBLE_RATIO = 0.25   # 气泡左边缘超过列表宽度的 25% 即视为本机右侧发出的气泡
CF_HDROP = 15
AVATAR_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "avatar_nick_cache.json")


def _bind_thread_desktop() -> None:
    """后台线程启动时调用：与文件顶部的桌面隔离修复相同（仅 Windows 生效）。"""
    u32 = globals().get("_user32")
    if u32 is None:
        return
    try:
        h = u32.OpenDesktopW("default", 0, False, 0x1FF)
        if h:
            u32.SetThreadDesktop(h)
    except Exception:
        pass


# --------------------------------------------------------------------------
# 一、@ 触发提取
# --------------------------------------------------------------------------

_BLANKS = "\\s\u200b\u2060\ufeff"   # \s 已含 \u2005（四分之一空格），再补零宽字符
_SENDER_RE = re.compile(r"^([^\n:：@＠]{1,32})[:：][" + _BLANKS + r"]*(.*)$", re.DOTALL)
_SENDER_ONLY_RE = re.compile(r"^[^\n:：@＠]{1,32}[:：][" + _BLANKS + r"]*$")
_LEADING_JUNK_RE = re.compile(r"^[" + _BLANKS + r",，:：]+")
_STRIP_CHARS = " \t\r\n\u2005\u3000\xa0\u200b\u2060\ufeff"
_AT_PREFIX_RE = re.compile(r"^[@＠]\S+[" + _BLANKS + r"]+")
_ELLIPSIS_TAIL_RE = re.compile(r"(?:\.{3,}|…+)$")
_WECHAT_QUOTE_LINE_RE = re.compile(
    r"(?:^|\n)((?:引用\s+([^\n]+?)\s+的消息|Quote\s+([^\n]+?)'s\s+message)\s*[:：]\s*)",
    re.DOTALL,
)
_mention_cache: dict = {}


def split_wechat_quote(text: str) -> tuple[str, str, str, str]:
    """拆分微信 4.x 原生引用后缀（中/英文）：返回 (当前正文, 完整引用行, 被引用人昵称, 被引用正文)。"""
    raw = text or ""
    last = None
    for m in _WECHAT_QUOTE_LINE_RE.finditer(raw):
        last = m
    if last is not None:
        main_part = raw[:last.start()]
        quote_line = raw[last.start(1):].strip(_STRIP_CHARS)
        ref_sender = (last.group(2) or last.group(3) or "").strip(_STRIP_CHARS)
        ref_body = raw[last.end():].strip(_STRIP_CHARS)
        return main_part, quote_line, ref_sender, ref_body
    return raw, "", "", ""


def _mention_pattern(bot_names: Sequence[str]):
    key = tuple(bot_names)
    if key not in _mention_cache:
        alts = []
        for name in sorted({n.strip() for n in key if n and n.strip()}, key=len, reverse=True):
            tail = r"(?![A-Za-z0-9_])" if re.match(r"[A-Za-z0-9_]", name[-1]) else ""
            alts.append(re.escape(name) + tail)
        _mention_cache[key] = (
            re.compile(r"(?<![A-Za-z0-9])[@＠](?:" + "|".join(alts) + r")[" + _BLANKS + "]*",
                       re.IGNORECASE) if alts else None)
    return _mention_cache[key]


def split_sender(raw_text: str) -> tuple:
    """'张三: 内容' -> ('张三', '内容')；没有发送者前缀时返回 ('', raw_text)。"""
    m = _SENDER_RE.match(raw_text or "")
    return (m.group(1).strip(), m.group(2)) if m else ("", raw_text or "")


def extract_mention_with_name(raw_text: str, bot_names: Sequence[str]) -> tuple[Optional[str], Optional[str]]:
    """返回 (匹配的 bot_name, 剥离 @ 后的正文)；未命中时返回 (None, None)。
    若带有微信原生引用尾巴（\\n引用 某某 的消息 : ...），仅在正文部分匹配 @，避免被引用旧消息中的 @ 误触发。
    """
    pat = _mention_pattern(bot_names)
    if not raw_text or pat is None:
        return None, None
    main_text, quote_line, _ref_sender, _ref_body = split_wechat_quote(raw_text)
    m = pat.search(main_text)
    if m is None:
        return None, None
    raw_matched = m.group(0).lstrip("@＠").strip(_STRIP_CHARS)
    matched_name = raw_matched
    for name in sorted({n.strip() for n in bot_names if n and n.strip()}, key=len, reverse=True):
        if raw_matched.casefold() == name.casefold():
            matched_name = name
            break
    if _SENDER_ONLY_RE.match(main_text[:m.start()]):
        main_text = main_text[m.start():]
    else:
        _, main_text = split_sender(main_text)
    parts = (p.strip(_STRIP_CHARS) for p in pat.split(main_text))
    cleaned = _LEADING_JUNK_RE.sub("", " ".join(p for p in parts if p))
    if quote_line:
        cleaned = f"{cleaned}\n[{quote_line}]" if cleaned else f"[{quote_line}]"
    return matched_name, cleaned


def extract_mention(raw_text: str, bot_names: Sequence[str]) -> Optional[str]:
    """文本里有 @<bot_name> 则返回剥离 @ 后的正文（可能为空串），否则返回 None。

    @ 后面可以是普通空格、\\u2005、换行、标点、行尾或直接接正文。名字以英文数字结尾时
    要求后面后面不是英文数字（@Bot 不匹配 @Bobby），中文名不做限制。
    紧贴 @ 之前的 "发送者:" 前缀会被丢弃。
    """
    _, cleaned = extract_mention_with_name(raw_text, bot_names)
    return cleaned


# --------------------------------------------------------------------------
# 二、增量差分 + 防自回环
# --------------------------------------------------------------------------

class Rect(NamedTuple):
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left


class ChatItem(NamedTuple):
    text: str
    is_own: bool = False   # 气泡位于列表右侧，即本机发出
    sender: str = ""       # 视觉/缓存识别到的群友昵称
    image_b64: str = ""    # 群友发出的「图片」气泡缩略图 base64://...（自动忽略「动画表情」）
    avatar_hash: str = ""  # 左侧头像 8x8 视觉哈希（旧版 8 位 md5，供管理员群聊防改名冒充校验）
    avatar_dhash: str = "" # 左侧头像 64 位 dHash "d:<16hex>"（汉明容差比对；头像被视口裁掉时为空）


def _strict_bool(val: Any, default: bool = False) -> bool:
    """安全开关的严格布尔解析：只认真正的 bool，字符串 "false"/"0" 等一律回落 default。"""
    return val if isinstance(val, bool) else default


_AVATAR_LEGACY_RE = re.compile(r"^[0-9a-f]{8}$")
_AVATAR_DHASH_RE = re.compile(r"^d:([0-9a-f]{16})$")


def compute_avatar_dhash(img) -> str:
    """64 位 dHash：灰度缩放到 9x8（LANCZOS），逐行比较相邻像素，返回 "d:<16位小写hex>"。"""
    from PIL import Image
    small = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    px = small.tobytes()   # L 模式：每像素 1 字节，行优先
    bits = 0
    for y in range(8):
        row = px[y * 9:(y + 1) * 9]
        for x in range(8):
            bits = (bits << 1) | (1 if row[x] > row[x + 1] else 0)
    return f"d:{bits:016x}"


def avatar_hash_matches(observed_hashes: Sequence[str], allowed: set, *, max_hamming: int = 6) -> bool:
    """观测到的头像哈希是否命中白名单。allowed 为空一律 False（绝不凭空放行）。

    allowed 中的 "d:<16hex>" 与观测到的 dHash 比汉明距离 <= max_hamming；
    旧版 8 位 hex 仍做精确比对（兼容既有配置）；其他格式按小写精确比对。
    """
    if not allowed:
        return False
    obs = [str(h).strip().lower() for h in (observed_hashes or ()) if h and str(h).strip()]
    if not obs:
        return False
    obs_d = [int(m.group(1), 16) for m in (_AVATAR_DHASH_RE.match(o) for o in obs) if m]
    for raw in allowed:
        a = str(raw).strip().lower()
        if not a:
            continue
        m = _AVATAR_DHASH_RE.match(a)
        if m:
            av = int(m.group(1), 16)
            if any(bin(av ^ o).count("1") <= max_hamming for o in obs_d):
                return True
        elif a in obs:
            return True
    return False


def is_own_bubble(item_rect: Optional[Rect], list_rect: Optional[Rect]) -> bool:
    if item_rect is None or list_rect is None or list_rect.width <= 0:
        return False
    return item_rect.left - list_rect.left > list_rect.width * OWN_BUBBLE_RATIO


def _align(prev: Sequence[str], cur: Sequence[str]) -> Optional[int]:
    """prev 的末尾 k 条等于 cur 的开头 k 条时的最大 k；对不上返回 None。"""
    for k in range(min(len(prev), len(cur)), 0, -1):
        if list(prev[-k:]) == list(cur[:k]):
            return k
    return None


def _align_head(prev: Sequence[str], cur: Sequence[str]) -> Optional[int]:
    """prev 的开头 k 条等于 cur 的末尾 k 条（向上翻出了更早的历史）时的最大 k。"""
    for k in range(min(len(prev), len(cur)), 0, -1):
        if list(prev[:k]) == list(cur[-k:]):
            return k
    return None


def tail_diff(prev: Sequence[str], cur: Sequence[str]) -> list:
    """最长后缀-前缀对齐，返回 cur 中新增的尾部消息。

    取最大的 k，所以同一句话隔几条消息再发一次仍会被识别为新消息。对不上时返回 []。
    """
    k = _align(prev, cur)
    return list(cur[k:]) if k else []


def _contains(seq: Sequence[str], sub: Sequence[str]) -> bool:
    n = len(sub)
    return n > 0 and any(list(seq[i:i + n]) == list(sub) for i in range(len(seq) - n + 1))


def _align_recalled_tail(prev: Sequence[str], texts: Sequence[str]) -> Optional[tuple[int, int]]:
    """当消息被撤回或删减导致末尾序列出现局部缺口时，通过公共锚点定位真实新增起点。

    仅在满足足够多有效锚点且缺口位于 prev 末尾附近时返回 (prev_head_idx, cur_new_idx)，
    防止上翻历史或切换聊天窗误触发重放。
    """
    if len(prev) < 2 or not texts:
        return None
    blocks = [
        b for b in difflib.SequenceMatcher(None, prev, texts, autojunk=False).get_matching_blocks()
        if b.size > 0
    ]
    if not blocks or sum(b.size for b in blocks) < 2:
        return None
    last = blocks[-1]
    last_i = last.a + last.size
    if (len(prev) - last_i) > 6:
        return None
    return blocks[0].a, last.b + last.size


_ZERO_WIDTH = "\u200b\u200c\u200d\u2060\ufeff"


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(ch for ch in text if not ch.isspace() and ch not in _ZERO_WIDTH)


_RECENT_SELF_SENT_TTL_S = 7200.0
_CARD_META_LINES = frozenset({
    "文件", "图片", "视频", "语音", "动画表情", "聊天记录", "位置", "名片", "链接", "小程序",
    "微信电脑版", "[图片]", "[文件]", "[视频]", "[语音]", "[动画表情]",
})
_FILE_SIZE_RE = re.compile(r"^\d+(?:\.\d+)?\s*(?:b|kb|mb|gb|tb|k|m|g)$", re.IGNORECASE)


def _extract_recent_keys(text: str) -> list[str]:
    """提取自发消息及其卡片多行中有意义片段的归一化 key（仅供 _recent_sent 使用）。"""
    raw = text or ""
    base = split_wechat_quote(raw)[0]
    _, body_full = split_sender(raw)
    _, body_base = split_sender(base)
    candidates = [
        raw, base, body_full, body_base,
        _AT_PREFIX_RE.sub("", body_full),
        _AT_PREFIX_RE.sub("", body_base),
    ]
    if "\n" in body_base:
        for line in body_base.splitlines():
            clean = line.strip(_STRIP_CHARS)
            if not clean or clean in _CARD_META_LINES or _FILE_SIZE_RE.fullmatch(clean):
                continue
            de_at = _AT_PREFIX_RE.sub("", clean)
            for part in (clean, de_at):
                if len(_norm(part)) >= 2:
                    candidates.append(part)
    seen = set()
    keys = []
    for cand in candidates:
        k = _norm(cand)
        if k and k not in seen:
            seen.add(k)
            keys.append(k)
    return keys


class WindowMessageTracker:
    """按窗口（hwnd）保存消息时间线（最近 max_history 条），计算新增消息并过滤机器人自己发的消息。"""

    # 微信虚拟列表半渲染：一瞬间只渲染出几行（线上见过 prev=434 cur=4）。短暂收缩不重置基线。
    _RESET_SHRINK_MIN = 6      # cur 少于 min(该值, len(prev)) 才视为「疑似半渲染」
    _RESET_MAX_STRIKES = 2     # 连续忽略这么多次后仍对不上，才真的重建基线
    _RESET_RECOVER_MAX = 5     # 重建基线时最多把不在旧基线里的末尾几条当作恢复消息吐出

    def __init__(self, self_sent_ttl_s: float = 120.0, max_history: int = 500,
                 clock: Callable[[], float] = time.time, retain_grace_s: float = 60.0) -> None:
        self.self_sent_ttl_s = self_sent_ttl_s
        self.max_history = max_history
        self.retain_grace_s = retain_grace_s
        self._clock = clock
        self._lock = threading.Lock()
        self._prev: dict = {}
        self._sent: dict = {}          # 归一化文本 -> [过期时间, ...]（key=None 的全局登记）
        self._sent_by_key: dict = {}   # key -> {归一化文本 -> [过期时间, ...]}（按窗口隔离，防跨群误吞）
        self._recent_sent: dict = {}   # 归一化文本 -> 过期时间（供判断群友是否在直接引用机器人消息）
        self._recent_sent_by_key: dict = {}  # key -> {归一化文本 -> 过期时间}
        self._pending_images: dict = {}  # (key, out_str) -> [image_b64, ...]
        self._pending_avatars: dict = {} # (key, out_str) -> [avatar_hash, ...]
        self._pending_dhashes: dict = {} # (key, out_str) -> [avatar_dhash, ...]
        self._pending_recovered: dict = {}  # (key, out_str) -> 待消费的「恢复消息」计数
        self._reset_strikes: dict[Any, int] = {}   # key -> 连续忽略的瞬态收缩次数
        self._missing_since: dict = {}             # key -> 首次在 retain() 中缺席的时间
        self.unaligned_count: int = 0              # 真正重建基线（unaligned rebase）的累计次数

    @staticmethod
    def _bump(table: dict, norm_key: str, exp: float) -> None:
        if exp > table.get(norm_key, 0.0):
            table[norm_key] = exp

    def _record_recent_self_sent_unlocked(self, text: str, ttl_s: float = _RECENT_SELF_SENT_TTL_S,
                                          now: Optional[float] = None, key: Any = None) -> None:
        ts = self._clock() if now is None else now
        exp = ts + ttl_s
        table = self._recent_sent if key is None else self._recent_sent_by_key.setdefault(key, {})
        for k in _extract_recent_keys(text):
            self._bump(table, k, exp)

    # ---- 自发消息登记 ----
    def record_recent_self_sent(self, text: str, ttl_s: float = _RECENT_SELF_SENT_TTL_S,
                                key: Any = None) -> None:
        """仅登记到 _recent_sent 用于引用识别（不进入 _sent 防回环队列）。key 为窗口 hwnd，None 为全局。"""
        if not text:
            return
        now = self._clock()
        with self._lock:
            self._prune(now)
            self._record_recent_self_sent_unlocked(text, ttl_s=ttl_s, now=now, key=key)

    def register_self_sent(self, text: str, key: Any = None) -> None:
        """发送前调用。每次登记只抵消轮询里出现的一条同文本消息。

        传入 key（窗口 hwnd）时只抵消该窗口里的同文本消息，避免群 A 发出的话误吞群 B 群友的同文发言；
        key=None 保持旧的全局行为（任何窗口都可抵消）。
        """
        norm = _norm(text)
        if not norm:
            return
        now = self._clock()
        with self._lock:
            self._prune(now)
            table = self._sent if key is None else self._sent_by_key.setdefault(key, {})
            table.setdefault(norm, []).append(now + self.self_sent_ttl_s)
            self._record_recent_self_sent_unlocked(text, now=now, key=key)

    def is_recent_self_sent(self, text: str, key: Any = None) -> bool:
        """检查某段文本是否属于本机最近发出的消息（用于识别群友直接引用机器人气泡）。

        指定 key 时查全局登记 + 该窗口登记；key=None 时查全局 + 所有窗口（旧行为的超集）。
        """
        raw = (text or "").strip(_STRIP_CHARS)
        if not raw:
            return False
        base = split_wechat_quote(raw)[0].strip(_STRIP_CHARS)
        seeds = [raw, base, _AT_PREFIX_RE.sub("", raw), _AT_PREFIX_RE.sub("", base)]
        cands = []
        seen = set()
        for s in seeds:
            for variant in (s, _ELLIPSIS_TAIL_RE.sub("", s).strip(_STRIP_CHARS)):
                k = _norm(variant)
                if k and k not in seen:
                    seen.add(k)
                    cands.append(k)
        if not cands:
            return False
        now = self._clock()
        with self._lock:
            self._prune(now)
            if key is None:
                tables = [self._recent_sent, *self._recent_sent_by_key.values()]
            else:
                tables = [self._recent_sent, self._recent_sent_by_key.get(key, {})]
            long_cands = [c for c in cands if len(c) >= 4]
            for table in tables:
                if any(cand in table for cand in cands):
                    return True
                if long_cands:
                    for sent_key in table:
                        if len(sent_key) < 4:
                            continue
                        if any(cand.startswith(sent_key) or sent_key.startswith(cand) for cand in long_cands):
                            return True
        return False

    def _prune(self, now: float) -> None:
        def _prune_sent(table: dict) -> None:
            for k in list(table):
                alive = [t for t in table[k] if t > now]
                if alive:
                    table[k] = alive
                else:
                    del table[k]

        def _prune_recent(table: dict) -> None:
            for k in list(table):
                if table[k] <= now:
                    del table[k]

        _prune_sent(self._sent)
        for bucket_key in list(self._sent_by_key):
            _prune_sent(self._sent_by_key[bucket_key])
            if not self._sent_by_key[bucket_key]:
                del self._sent_by_key[bucket_key]
        _prune_recent(self._recent_sent)
        for bucket_key in list(self._recent_sent_by_key):
            _prune_recent(self._recent_sent_by_key[bucket_key])
            if not self._recent_sent_by_key[bucket_key]:
                del self._recent_sent_by_key[bucket_key]

    def _consume_self_sent(self, text: str, key: Any = None) -> bool:
        self._prune(self._clock())
        # 气泡可能带 "我: " 前缀、兜底 "@昵称 " 前缀或微信原生 "\n引用 ... 的消息 : ..." 后缀
        base = split_wechat_quote(text)[0]
        _, body_full = split_sender(text)
        _, body_base = split_sender(base)
        stripped_at = _AT_PREFIX_RE.sub("", body_base)
        # 先消耗本窗口的登记，再退回全局登记（key=None 登记）；其他窗口的登记绝不动
        tables = [t for t in (self._sent_by_key.get(key) if key is not None else None, self._sent) if t]
        for cand in (_norm(text), _norm(body_full), _norm(base), _norm(body_base), _norm(stripped_at)):
            if not cand:
                continue
            for table in tables:
                if cand in table:
                    table[cand].pop(0)
                    if not table[cand]:
                        del table[cand]
                    if not table and table is not self._sent:
                        self._sent_by_key.pop(key, None)
                    return True
        return False

    def _collect_new_items(self, key: Any, new_items: Sequence[ChatItem], recovered: bool = False) -> list:
        out = []
        for item in new_items:
            mine = self._consume_self_sent(item.text, key)   # 无论如何都要消耗登记
            if not (item.is_own or mine):
                guessed_sender, _ = split_sender(item.text)
                if item.sender and guessed_sender != item.sender:
                    out_str = f"{item.sender}: {item.text}"
                else:
                    out_str = item.text
                out.append(out_str)
                if item.image_b64:
                    self._pending_images.setdefault((key, out_str), []).append(item.image_b64)
                if item.avatar_hash:
                    self._pending_avatars.setdefault((key, out_str), []).append(item.avatar_hash)
                if item.avatar_dhash:
                    self._pending_dhashes.setdefault((key, out_str), []).append(item.avatar_dhash)
                if recovered:
                    self._pending_recovered[(key, out_str)] = self._pending_recovered.get((key, out_str), 0) + 1
        return out

    # ---- 轮询入口 ----
    def update(self, key: Any, items: Sequence) -> list:
        """返回本次新增且不是自己发的消息文本。items 元素可以是 str 或 ChatItem。

        首次看到某个 key：当前全部消息成为基线，返回 []。
        读到空列表（UIA 偶发读空）：保持原基线不变；首次就读空则不建立基线，
        否则下一次读到完整历史会被当成新消息整体重放。
        """
        cur = [
            i if isinstance(i, ChatItem)
            else (ChatItem(i.text, bool(getattr(i, "is_own", False)),
                           str(getattr(i, "sender", "") or ""),
                           str(getattr(i, "image_b64", "") or ""),
                           str(getattr(i, "avatar_hash", "") or ""),
                           str(getattr(i, "avatar_dhash", "") or ""))
                  if hasattr(i, "text") else ChatItem(str(i)))
            for i in items
        ]
        if not cur:
            return []
        texts = [i.text for i in cur]
        now = self._clock()
        with self._lock:
            self._prune(now)
            for item in cur:
                if item.is_own and item.text:
                    self._record_recent_self_sent_unlocked(item.text, now=now, key=key)
            prev = self._prev.get(key)
            if prev is None:
                self._prev[key] = texts[-self.max_history:]
                return []
            if not prev:
                self._prev[key] = texts[-self.max_history:]
                return self._collect_new_items(key, cur)
            k = _align(prev, texts)
            if k is None:
                # 对不上：先拦截上翻历史（子集或头部扩展），再尝试从撤回/局部缺口恢复底部增量，
                # 完全无关的列表才重建基线，宁可漏回也不重放历史
                if not _contains(prev, texts):
                    h = _align_head(prev, texts)
                    if h:
                        self._reset_strikes.pop(key, None)
                        self._prev[key] = (texts[:-h] + prev)[-self.max_history:]
                    else:
                        recalled = _align_recalled_tail(prev, texts)
                        if recalled is not None:
                            self._reset_strikes.pop(key, None)
                            head_i, new_j = recalled
                            self._prev[key] = (prev[:head_i] + texts)[-self.max_history:]
                            log.info("tracker recovered after gap: key=%s new=%d", key, len(cur) - new_j)
                            return self._collect_new_items(key, cur[new_j:])
                        strikes = self._reset_strikes.get(key, 0)
                        if len(texts) < min(self._RESET_SHRINK_MIN, len(prev)) and strikes < self._RESET_MAX_STRIKES:
                            # 半渲染的虚拟列表只露出寥寥几行：保留旧基线，等下一轮完整渲染再对齐，
                            # 否则重建基线会把紧随其后出现的新消息整个吞掉
                            self._reset_strikes[key] = strikes + 1
                            log.info("tracker transient shrink ignored: key=%s prev=%d cur=%d strike=%d/%d",
                                     key, len(prev), len(texts), strikes + 1, self._RESET_MAX_STRIKES)
                            return []
                        self._reset_strikes.pop(key, None)
                        log.warning("tracker baseline reset (unaligned): key=%s prev=%d cur=%d", key, len(prev), len(texts))
                        self.unaligned_count += 1
                        # 重建基线的同时，把不在旧基线（最近 200 条）里的末尾至多 N 条当作「恢复消息」吐出，
                        # 由 bridge 在事件上标 wx_recovered，避免真实新消息随基线重置被整个吞掉
                        prev_set = set(prev[-200:])
                        fresh = [it for it in cur if it.text not in prev_set]
                        self._prev[key] = texts[-self.max_history:]
                        recovered = fresh[-self._RESET_RECOVER_MAX:]
                        if recovered:
                            log.info("tracker rebase recovered %d message(s): key=%s", len(recovered), key)
                            return self._collect_new_items(key, recovered, recovered=True)
                else:
                    self._reset_strikes.pop(key, None)
                return []
            self._reset_strikes.pop(key, None)
            self._prev[key] = (prev + texts[k:])[-self.max_history:]
            return self._collect_new_items(key, cur[k:])

    def _pop_pending(self, table: dict, key: Any, raw_text: str) -> str:
        with self._lock:
            q = table.get((key, raw_text))
            if q:
                val = q.pop(0)
                if not q:
                    table.pop((key, raw_text), None)
                return val
        return ""

    def pop_image(self, key: Any, raw_text: str) -> str:
        """取出 update() 中对应新增消息附带的图片 base64://...（若有）。"""
        return self._pop_pending(self._pending_images, key, raw_text)

    def pop_avatar_hash(self, key: Any, raw_text: str) -> str:
        """取出 update() 中对应新增消息附带的发送者头像视觉哈希（若有）。"""
        return self._pop_pending(self._pending_avatars, key, raw_text)

    def pop_avatar_dhash(self, key: Any, raw_text: str) -> str:
        """取出 update() 中对应新增消息附带的发送者头像 64 位 dHash（"d:<16hex>"，若有）。"""
        return self._pop_pending(self._pending_dhashes, key, raw_text)

    def pop_recovered(self, key: Any, raw_text: str) -> bool:
        """该条新增消息是否来自「重建基线时的恢复」（每次调用消费一次标记）。"""
        with self._lock:
            n = self._pending_recovered.get((key, raw_text), 0)
            if n <= 0:
                return False
            if n == 1:
                self._pending_recovered.pop((key, raw_text), None)
            else:
                self._pending_recovered[(key, raw_text)] = n - 1
            return True

    def mark_seen_empty(self, key: Any) -> None:
        """确认会话窗口正常打开且当前无消息时建立空基线，避免首次私聊首条消息被当作基线吞掉。"""
        with self._lock:
            self._prev.setdefault(key, [])

    def retain(self, live_keys, retain_grace_s: Optional[float] = None) -> None:
        """丢弃已关闭窗口的基线。

        窗口持续缺席超过宽限期（默认 self.retain_grace_s=60s）才清理，单轮漏扫不丢基线；
        宽限期为 0 时立即清理（兼容旧行为）。
        """
        grace = self.retain_grace_s if retain_grace_s is None else retain_grace_s
        live = set(live_keys)
        now = self._clock()
        with self._lock:
            for k in live:
                self._missing_since.pop(k, None)
            for k in [k for k in self._prev if k not in live]:
                since = self._missing_since.setdefault(k, now)
                if grace <= 0 or now - since >= grace:
                    del self._prev[k]
                    self._missing_since.pop(k, None)
                    self._reset_strikes.pop(k, None)
            for k in [k for k in self._missing_since if k not in self._prev]:
                del self._missing_since[k]


# --------------------------------------------------------------------------
# 三、OneBot v11 消息解析
# --------------------------------------------------------------------------

_CQ_RE = re.compile(r"\[CQ:([A-Za-z0-9_]+)((?:,[^,\]=]+=[^,\]]*)*)\]")


def _cq_unescape(s: str) -> str:
    return s.replace("&#91;", "[").replace("&#93;", "]").replace("&#44;", ",").replace("&amp;", "&")


def _cq_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("[", "&#91;").replace("]", "&#93;")


def _parse_cq_string(s: str) -> list:
    segs, pos = [], 0
    for m in _CQ_RE.finditer(s):
        if m.start() > pos:
            segs.append({"type": "text", "data": {"text": _cq_unescape(s[pos:m.start()])}})
        data = {}
        for pair in m.group(2).split(",")[1:]:
            k, _, v = pair.partition("=")
            data[k] = _cq_unescape(v)
        segs.append({"type": m.group(1), "data": data})
        pos = m.end()
    if pos < len(s):
        segs.append({"type": "text", "data": {"text": _cq_unescape(s[pos:])}})
    return segs


def parse_message(message: Any) -> list:
    """字符串 CQ 码 / 消息段数组 / 单个消息段 -> 统一的消息段列表。"""
    if isinstance(message, str):
        return _parse_cq_string(message)
    if isinstance(message, dict):
        message = [message]
    out = []
    if isinstance(message, list):
        for seg in message:
            if isinstance(seg, str):
                out.extend(_parse_cq_string(seg))
            elif isinstance(seg, dict) and "type" in seg:
                out.append({"type": str(seg["type"]), "data": dict(seg.get("data") or {})})
    return out


def message_to_text(segments: Sequence[dict]) -> str:
    """只保留文本段。at/reply/image/face 等微信 UIA 发不出去的段被丢弃（尤其不会发 @所有人）。"""
    return "".join(str(s["data"].get("text", "")) for s in segments if s["type"] == "text")


def first_at_user(segments: Sequence[dict]) -> Optional[int]:
    for s in segments:
        qq = str(s["data"].get("qq", "")) if s["type"] == "at" else ""
        if qq.isdigit():
            return int(qq)
    return None


def first_reply_id(segments: Sequence[dict]) -> Optional[int]:
    for s in segments:
        rid = str(s["data"].get("id", "")).strip() if s.get("type") == "reply" else ""
        if rid.lstrip("-").isdigit():
            return int(rid)
    return None


# --------------------------------------------------------------------------
# 四、长文转图片 + 剪贴板
# --------------------------------------------------------------------------

_FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyh.ttf",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
)
_RESOLVED_FONT_SPEC: Optional[tuple[str, int]] = None


def _pick_ttc_index(ImageFont_mod, path: str, size: int) -> tuple[Any, int]:
    """优先在 .ttc 字体集合里挑选简体中文 (SC) 字面，否则回退 index=0。"""
    first_ok = None
    max_idx = 8 if path.lower().endswith(".ttc") else 1
    for idx in range(max_idx):
        try:
            f = ImageFont_mod.truetype(path, size, index=idx)
        except Exception:
            break
        if first_ok is None:
            first_ok = (f, idx)
        try:
            family = " ".join(str(x or "") for x in f.getname()).upper()
            if " SC" in family or family.endswith("SC") or "SIMPLIFIED" in family:
                return f, idx
        except Exception:
            pass
    if first_ok is not None:
        return first_ok
    raise OSError(f"cannot load font {path}")


def _fc_match_cjk_font() -> str:
    """当预设候选路径均不存在时，通过 fontconfig 自动查找系统 CJK 字体文件。"""
    import subprocess
    try:
        out = subprocess.check_output(
            ["fc-match", "-f", "%{file}", ":lang=zh"],
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        ).decode("utf-8", errors="ignore").strip()
        if out and os.path.exists(out):
            return out
    except Exception:
        pass
    return ""


def _load_font(size: int):
    global _RESOLVED_FONT_SPEC
    from PIL import ImageFont
    if _RESOLVED_FONT_SPEC is not None:
        fpath, fidx = _RESOLVED_FONT_SPEC
        if os.path.exists(fpath):
            try:
                return ImageFont.truetype(fpath, size, index=fidx)
            except Exception:
                _RESOLVED_FONT_SPEC = None
    candidates = list(_FONT_CANDIDATES)
    fc_path = _fc_match_cjk_font() if not any(os.path.exists(p) for p in candidates) else ""
    if fc_path:
        candidates.append(fc_path)
    for path in candidates:
        if os.path.exists(path):
            try:
                font, idx = _pick_ttc_index(ImageFont, path, size)
                _RESOLVED_FONT_SPEC = (path, idx)
                return font
            except Exception:
                continue
    try:
        return ImageFont.load_default(size)
    except TypeError:   # Pillow < 10.1
        return ImageFont.load_default()


def render_text_to_png(text: str, width: int = 800, font_size: int = 26, padding: int = 40) -> str:
    """把文本自动换行渲染成白底黑字长图，返回临时 PNG 路径（调用方负责删除）。"""
    from PIL import Image, ImageDraw
    font = _load_font(font_size)
    max_w = width - 2 * padding
    lines = []
    for para in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line, line_w = "", 0.0
        for ch in para:
            w = font.getlength(ch)
            if line and line_w + w > max_w:
                lines.append(line)
                line, line_w = "", 0.0
            line += ch
            line_w += w
        lines.append(line)
    line_h = int(font_size * 1.5)
    height = max(1, len(lines)) * line_h + 2 * padding
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)
    for i, line in enumerate(lines):
        draw.text((padding, padding + i * line_h), line, fill="black", font=font)
    fd, path = tempfile.mkstemp(prefix="wxbot_", suffix=".png")
    os.close(fd)
    try:
        img.save(path, "PNG")
    except Exception:
        os.remove(path)
        raise
    return path


def build_hdrop(paths: Sequence[str]) -> bytes:
    """CF_HDROP 数据：DROPFILES 头（20 字节，宽字符）+ 以双 NUL 结尾的 UTF-16 路径列表。"""
    files = "\0".join(os.path.abspath(p) for p in paths) + "\0\0"
    return struct.pack("<IiiII", 20, 0, 0, 0, 1) + files.encode("utf-16-le")


def _with_clipboard(fn: Callable[[Any], None], retries: int = 10) -> None:
    import win32clipboard
    for attempt in range(retries):
        try:
            win32clipboard.OpenClipboard()
            break
        except Exception:   # 剪贴板被别的进程占用
            if attempt == retries - 1:
                raise
            time.sleep(0.05)
    try:
        win32clipboard.EmptyClipboard()
        fn(win32clipboard)
    finally:
        win32clipboard.CloseClipboard()


def set_clipboard_text(text: str) -> None:
    try:
        import pyperclip
    except ImportError:
        import win32con
        _with_clipboard(lambda cb: cb.SetClipboardData(win32con.CF_UNICODETEXT, text))
    else:
        pyperclip.copy(text)


def set_clipboard_files(paths: Sequence[str]) -> None:
    data = build_hdrop(paths)
    _with_clipboard(lambda cb: cb.SetClipboardData(CF_HDROP, data))


# --------------------------------------------------------------------------
# 五、微信 4.1.15 独立窗口纯 UIA 驱动
# --------------------------------------------------------------------------

def _uia():
    try:
        import uiautomation as auto
    except ImportError as exc:
        raise RuntimeError("需要安装 uiautomation: pip install uiautomation") from exc
    return auto


def _rect(r) -> Rect:
    return Rect(r.left, r.top, r.right, r.bottom)


def _capture_window_rgb(hwnd: int, width: int, height: int):
    """后台无感抓取独立聊天窗口图像（PW_RENDERFULLCONTENT=2），严格释放 GDI 句柄。"""
    if width <= 0 or height <= 0:
        return None
    from ctypes import wintypes
    from PIL import Image
    u = ctypes.windll.user32
    g = ctypes.windll.gdi32
    u.GetDC.restype = wintypes.HDC
    u.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    g.CreateCompatibleDC.argtypes = [wintypes.HDC]
    g.CreateCompatibleDC.restype = wintypes.HDC
    g.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    g.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    g.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    g.SelectObject.restype = wintypes.HGDIOBJ
    g.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    g.DeleteDC.argtypes = [wintypes.HDC]
    u.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    g.GetDIBits.argtypes = [
        wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
    ]
    hdc_screen = u.GetDC(0)
    if not hdc_screen:
        return None
    hdc_mem = g.CreateCompatibleDC(hdc_screen)
    hbmp = g.CreateCompatibleBitmap(hdc_screen, width, height) if hdc_mem else None
    try:
        if not hdc_mem or not hbmp:
            return None
        old_obj = g.SelectObject(hdc_mem, hbmp)
        try:
            if not u.PrintWindow(hwnd, hdc_mem, 2):
                return None
            bmi = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
            buf = ctypes.create_string_buffer(width * height * 4)
            g.GetDIBits(hdc_mem, hbmp, 0, height, buf, bmi, 0)
            return Image.frombuffer("RGBA", (width, height), buf, "raw", "BGRA", 0, 1).convert("RGB")
        finally:
            g.SelectObject(hdc_mem, old_obj)
    except Exception:
        return None
    finally:
        if hbmp:
            g.DeleteObject(hbmp)
        if hdc_mem:
            g.DeleteDC(hdc_mem)
        u.ReleaseDC(0, hdc_screen)


def _sanitize_sender_name(name: str) -> str:
    cleaned = re.sub(r"[\r\n:：@＠]+", "", (name or "")).strip(_STRIP_CHARS)
    return cleaned[:30]


def _clean_ocr_nickname(raw_txt: str) -> str:
    cand = re.sub(r"^用\s*户\s*\d+\s*[:：]?\s*", "", (raw_txt or "").strip())
    # 去掉单字/英文字母被 OCR 插入的空格（如 "L Y" -> "LY"）
    cand = re.sub(r"(?<![A-Za-z0-9])\s+|\s+(?![A-Za-z0-9])", "", cand)
    return _sanitize_sender_name(cand)


def ocr_nicknames_tesseract(crops: dict) -> dict:
    """Linux 侧使用 tesseract (chi_sim+eng) 识别未知头像对应的群昵称条。"""
    if not crops:
        return {}
    import shutil
    import subprocess
    from PIL import Image
    if not shutil.which("tesseract"):
        return {}
    out = {}
    for ahash, rgb_crop in crops.items():
        fd, tmp_path = tempfile.mkstemp(prefix="wxbot_nick_tess_", suffix=".png")
        os.close(fd)
        try:
            gray = rgb_crop.convert("L")
            gray = gray.point(lambda x: 0 if x <= 185 else (255 if x >= 230 else int((x - 185) * 255 / 45)))
            gray = gray.resize((max(1, gray.width * 3), max(1, gray.height * 3)), Image.Resampling.BICUBIC)
            gray.save(tmp_path)
            proc = subprocess.run(
                ["tesseract", tmp_path, "stdout", "-l", "chi_sim+eng", "--psm", "7"],
                capture_output=True, text=True, timeout=4,
            )
            cand = _clean_ocr_nickname(proc.stdout or "")
            if cand:
                out[ahash] = cand
        except Exception as exc:
            log.debug("tesseract nickname OCR skipped: %r", exc)
        finally:
            with contextlib.suppress(OSError):
                os.remove(tmp_path)
    return out


def _ocr_nicknames_batch(crops: dict) -> dict:
    """跨平台批量识别未知头像对应的群昵称条：Windows 用内置 OcrEngine，其他平台用 tesseract。"""
    if not crops:
        return {}
    if sys.platform != "win32":
        return ocr_nicknames_tesseract(crops)
    import subprocess
    from PIL import Image, ImageDraw
    ordered = list(crops.items())
    canvas_h = max(120, 80 * len(ordered) + 20)
    canvas = Image.new("L", (640, canvas_h), 255)
    draw = ImageDraw.Draw(canvas)
    font = _load_font(22)
    for idx, (_ahash, rgb_crop) in enumerate(ordered, 1):
        y_off = 20 + (idx - 1) * 80
        gray = rgb_crop.convert("L")
        gray = gray.point(lambda x: 0 if x <= 165 else (255 if x >= 240 else int((x - 165) * 255 / 75)))
        gray = gray.resize((gray.width * 2, gray.height * 2), Image.Resampling.BICUBIC)
        draw.text((20, y_off + 11), f"用户{idx}:", fill=0, font=font)
        canvas.paste(gray, (92, y_off))
    fd, tmp_path = tempfile.mkstemp(prefix="wxbot_nick_ocr_", suffix=".png")
    os.close(fd)
    try:
        canvas.save(tmp_path)
        escaped_path = tmp_path.replace("'", "''")
        ps_cmd = (
            "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
            "$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]; "
            "$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]; "
            "$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]; "
            "$asTaskG = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { "
            "$_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and "
            "$_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]; "
            "Function Await($t, $r) { $a = $asTaskG.MakeGenericMethod($r).Invoke($null, @($t)); $a.Wait(-1) | Out-Null; $a.Result }; "
            "$eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages(); "
            f"$f = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync('{escaped_path}')) ([Windows.Storage.StorageFile]); "
            "$s = Await ($f.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream]); "
            "$d = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($s)) ([Windows.Graphics.Imaging.BitmapDecoder]); "
            "$b = Await ($d.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap]); "
            "$res = Await ($eng.RecognizeAsync($b)) ([Windows.Media.Ocr.OcrResult]); "
            "foreach ($l in $res.Lines) { $w = $l.Words | Select-Object -First 1; Write-Output (\"{0}|{1}\" -f $w.BoundingRect.Y, $l.Text) }; "
            "$s.Dispose()"
        )
        proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd],
                              capture_output=True, text=True, timeout=6)
        out = {}
        for line in (proc.stdout or "").splitlines():
            if "|" not in line:
                continue
            y_str, raw_txt = line.split("|", 1)
            try:
                y_val = float(y_str.strip())
            except ValueError:
                continue
            row_idx = int(round((y_val - 40.0) / 80.0))
            if 0 <= row_idx < len(ordered):
                ahash = ordered[row_idx][0]
                m = re.search(r"[:：]\s*(.+)$", raw_txt.strip())
                cand = _clean_ocr_nickname(m.group(1) if m else raw_txt.strip())
                if cand:
                    out[ahash] = cand
        return out
    except Exception as exc:
        log.debug("nickname OCR skipped: %r", exc)
        return {}
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)


def _clear_stale_quote_in_window(win) -> None:
    """若输入框下方残留未发送的引用条，先点击『删除引用消息』清除。"""
    try:
        del_btn = win.ButtonControl(Name="删除引用消息", searchDepth=16)
        if del_btn.Exists(0, 0):
            del_btn.Click(simulateMove=False, waitTime=0.05)
    except Exception:
        pass


def _attach_wechat_quote_in_window(win, auto, quote_target: str,
                                   sleep: Callable[[float], Any] = time.sleep) -> Optional[str]:
    """在微信聊天列表可视区内定位 quote_target 气泡，右键点击『引用』。
    成功挂载原生引用时返回从 ReferView 提取到的发送者昵称（可能为空串），失败返回 None。
    """
    _clear_stale_quote_in_window(win)
    if not quote_target:
        return None
    try:
        lst = WeChatSingleWindowDriver._find_message_list(auto, win)
        if lst is None:
            return None
        lr = lst.BoundingRectangle
        target_main = split_wechat_quote(quote_target)[0].strip()
        target_ctl = None
        for ch in reversed(lst.GetChildren()):
            if not any(k in (ch.ClassName or "") for k in ITEM_CLASS_KEYWORDS) or not ch.Name:
                continue
            cr = ch.BoundingRectangle
            if cr.top < lr.top + 8 or cr.bottom > lr.bottom - 8:
                continue
            ch_main = split_wechat_quote(ch.Name)[0].strip()
            if ch.Name == quote_target or (target_main and ch_main == target_main):
                target_ctl = ch
                break
        if target_ctl is None:
            return None
        cr = target_ctl.BoundingRectangle
        orig_pt = auto.GetCursorPos()
        click_x = cr.left + 95
        click_y = min(cr.bottom - 12, cr.top + 48)
        try:
            auto.RightClick(click_x, click_y, waitTime=0.12)
            menu_item = win.MenuItemControl(Name="引用", searchDepth=6)
            if menu_item.Exists(0.6, 0.05):
                menu_item.Click(simulateMove=False, waitTime=0.12)
            else:
                auto.SendKeys("{Esc}", waitTime=0.05)
                return None
        finally:
            with contextlib.suppress(Exception):
                auto.SetCursorPos(*orig_pt)
        refer_view = win.CustomControl(ClassName="mmui::ReferView", searchDepth=16)
        if refer_view.Exists(0.4, 0.05):
            rname = (refer_view.Name or "").strip()
            m = re.match(r"^引用\s+(.+?)\s+的消息\s*:", rname)
            return _sanitize_sender_name(m.group(1)) if m else ""
    except Exception as exc:
        log.debug("attach wechat quote failed: %r", exc)
    return None


def _activate_and_focus_input(hwnd: int):
    """激活窗口并聚焦输入框，返回 uiautomation 模块。"""
    auto = _uia()
    win = auto.ControlFromHandle(hwnd)
    if win is None:
        raise RuntimeError(f"window {hwnd} not found")
    if hasattr(win, "SetActive"):
        win.SetActive()
    else:
        win.SwitchToThisWindow()
    edit = win.EditControl(AutomationId=INPUT_AUTOMATION_ID, searchDepth=20)
    if not edit.Exists(2, 0.2):
        edit = win.EditControl(ClassName=INPUT_CLASS_NAME, searchDepth=20)
        if not edit.Exists(2, 0.2):
            raise RuntimeError("chat input box not found")
    try:
        edit.SetFocus()
    except Exception:
        edit.Click(simulateMove=False)
    return auto


def send_text_to_window(hwnd: int, text: str, sleep: Callable[[float], Any] = time.sleep, *,
                        quote_target: str = "", quote_sender: str = "",
                        on_quote_nick: Optional[Callable[[str, str], None]] = None) -> None:
    """激活窗口 -> (可选)右键目标气泡点『引用』或兜底加 @昵称 -> 清空草稿 -> 剪贴板 -> Ctrl+V -> 回车。"""
    auto = _uia()
    win = auto.ControlFromHandle(hwnd)
    if win is None:
        raise RuntimeError(f"window {hwnd} not found")
    if hasattr(win, "SetActive"):
        win.SetActive()
    else:
        win.SwitchToThisWindow()
    if quote_target or quote_sender:
        quoted_nick = _attach_wechat_quote_in_window(win, auto, quote_target, sleep)
        if quoted_nick is not None:
            if quoted_nick and on_quote_nick and quote_target:
                with contextlib.suppress(Exception):
                    on_quote_nick(quote_target, quoted_nick)
        elif quote_sender and not quote_sender.startswith("群友") and not text.lstrip().startswith(("@", "＠")):
            text = f"@{quote_sender} {text}"
    else:
        _clear_stale_quote_in_window(win)
    edit = win.EditControl(AutomationId=INPUT_AUTOMATION_ID, searchDepth=20)
    if not edit.Exists(2, 0.2):
        edit = win.EditControl(ClassName=INPUT_CLASS_NAME, searchDepth=20)
        if not edit.Exists(2, 0.2):
            raise RuntimeError("chat input box not found")
    try:
        edit.SetFocus()
    except Exception:
        edit.Click(simulateMove=False)
    auto.SendKeys("{Ctrl}a{Delete}", waitTime=0.1)
    set_clipboard_text(text)
    auto.SendKeys("{Ctrl}v", waitTime=0.1)
    sleep(0.15)
    auto.SendKeys("{Enter}", waitTime=0.1)


def send_file_to_window(hwnd: int, file_path: str, sleep: Callable[[float], Any] = time.sleep) -> None:
    """通过剪贴板 CF_HDROP 把文件（图片）粘贴到独立窗口并发送。"""
    if not os.path.isfile(file_path):
        raise FileNotFoundError(file_path)
    auto = _activate_and_focus_input(hwnd)
    auto.SendKeys("{Ctrl}a{Delete}", waitTime=0.1)
    set_clipboard_files([file_path])
    auto.SendKeys("{Ctrl}v", waitTime=0.1)
    sleep(0.6)   # 图片粘贴后需要时间生成缩略图
    auto.SendKeys("{Enter}", waitTime=0.1)


_STRICT_TIMESTAMP_RE = re.compile(
    r"^\s*(?:(?:\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?\s*|昨天\s*|前天\s*|Yesterday\s*|"
    r"星期[一二三四五六日天]\s*|(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\s*))?"
    r"\d{1,2}:\d{2}(?:\s*[AP]M)?\s*$",
    re.IGNORECASE,
)
_DATE_ONLY_RE = re.compile(r"^\s*\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?\s*$")
_SYSTEM_NOTICE_ROW_RE = re.compile(
    r"(?:撤回了一条消息|recalled a message|加入了群聊|joined the group chat|"
    r"邀请.+加入群聊|以上是打招呼的内容|以下是新消息|开启了朋友验证)",
    re.IGNORECASE,
)


def is_timestamp_or_system_row(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return True
    return bool(_STRICT_TIMESTAMP_RE.match(s) or _DATE_ONLY_RE.match(s) or _SYSTEM_NOTICE_ROW_RE.search(s))


def sample_chat_bg(win_img, y_hint: int = 120, x_hint: int = 12) -> tuple[int, int, int]:
    """从聊天列表左侧空白边距采样真实底色，兼容不同微信版本的浅灰/亮白主题。"""
    if win_img is None:
        return (243, 243, 243)
    sx = min(max(0, x_hint), max(0, win_img.width - 1))
    sy = min(max(0, y_hint), max(0, win_img.height - 1))
    px = win_img.getpixel((sx, sy))
    return (int(px[0]), int(px[1]), int(px[2]))


def locate_quote_thumb(win_img, win_rect, cr, list_top_rel: int, list_bot_rel: int,
                       ref_sender: str = "", list_rect: Optional[Rect] = None) -> tuple[int, int]:
    """在引用消息气泡中动态定位缩略图的屏幕中心坐标，不受引用昵称长度、列表左偏移与底边距影响。"""
    win_w = max(0, win_rect.right - win_rect.left)
    list_x1 = max(0, list_rect.left - win_rect.left) if list_rect is not None else 0
    list_x2 = min(win_w, list_rect.right - win_rect.left) if (list_rect is not None and win_w > 0) else win_w
    y1 = cr.top - win_rect.top
    y2 = cr.bottom - win_rect.top
    base_left = max(cr.left, win_rect.left + list_x1)
    fallback_x = base_left + min(260, 124 + max(0, len(ref_sender)) * 12)
    fallback_y = min(win_rect.top + list_bot_rel - 12, max(win_rect.top + list_top_rel + 12, cr.bottom - 32))
    if win_img is None or (list_x2 - list_x1) < 160:
        return fallback_x, fallback_y

    bg = sample_chat_bg(win_img, max(list_top_rel + 16, y1 + 16), x_hint=list_x1 + 12)
    bar_ys = []
    bx1 = max(list_x1 + 68, (cr.left - win_rect.left) + 64)
    bx2 = min(list_x2 - 60, bx1 + 16)
    vy1 = max(list_top_rel + 2, y1 + 24)
    vy2 = min(list_bot_rel - 2, y2 - 8)
    for bx in range(bx1, bx2):
        ys = [y for y in range(vy1, vy2)
              if max(abs(win_img.getpixel((bx, y))[c] - bg[c]) for c in range(3)) > 8]
        if len(ys) >= 12 and (max(ys) - min(ys)) >= 12:
            bar_ys = ys
            break
    if bar_ys:
        ry1 = max(list_top_rel + 2, min(bar_ys) - 2)
        ry2 = min(list_bot_rel - 2, max(bar_ys) + 2)
    else:
        ry1 = max(list_top_rel + 2, y1 + 28, y2 - 54)
        ry2 = min(list_bot_rel - 2, y2 - 12)

    cx1 = bx2 + 2
    cx2 = min(list_x2 - 60, list_x1 + 480)
    if (ry2 - ry1) < 10 or (cx2 - cx1) < 20:
        return fallback_x, fallback_y

    groups = []
    for x in range(cx1, cx2):
        ys = [y for y in range(ry1, ry2)
              if max(abs(win_img.getpixel((x, y))[c] - bg[c]) for c in range(3)) > 8]
        if not ys:
            continue
        miny, maxy = min(ys), max(ys)
        if not groups or x - groups[-1][1] > 4:
            groups.append([x, x, miny, maxy])
        else:
            g = groups[-1]
            g[1] = x
            g[2] = min(g[2], miny)
            g[3] = max(g[3], maxy)
    thumbs = [g for g in groups if (g[1] - g[0]) >= 14 and (g[3] - g[2]) >= 10]
    if thumbs:
        gx1, gx2, gy1, gy2 = thumbs[-1]
        return win_rect.left + (gx1 + gx2) // 2, win_rect.top + (gy1 + gy2) // 2
    return fallback_x, fallback_y


def crop_bubble_image_b64(win_img, win_w: int, list_top_rel: int, list_bot_rel: int,
                          y1: int, y2: int, *, has_quote: bool = False,
                          bg_rgb: tuple[int, int, int] = (243, 243, 243),
                          list_x1: int = 0, list_x2: Optional[int] = None,
                          top_offset: int = 26) -> str:
    """从窗口截图中抠出左侧『图片』气泡缩略图，返回 'base64://...'（PNG）；不在可视区或过小则返回 ''。"""
    if win_img is None:
        return ""
    right_bound = win_w if list_x2 is None else list_x2
    cy1 = max(list_top_rel, y1 + top_offset)
    cy2 = min(list_bot_rel, y2 - (36 if has_quote else 4))
    cx1 = list_x1 + 70
    cx2 = min(right_bound - 60, list_x1 + 480)
    if (cy2 - cy1) < 32 or (cx2 - cx1) < 32:
        return ""
    try:
        import base64
        import io
        from PIL import Image, ImageChops
        cand = win_img.crop((cx1, cy1, cx2, cy2))
        bg = Image.new("RGB", cand.size, bg_rgb)
        diff = ImageChops.difference(cand, bg).convert("L").point(lambda x: 255 if x > 6 else 0)
        bbox = diff.getbbox()
        if bbox and (bbox[2] - bbox[0]) >= 24 and (bbox[3] - bbox[1]) >= 24:
            cand = cand.crop(bbox)
        buf = io.BytesIO()
        cand.save(buf, format="PNG")
        return "base64://" + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""


def _count_crop_fg(img_crop, cx1: int, cy1: int, cx2: int, cy2: int,
                   bg_rgb: tuple[int, int, int], ignore_rects: Sequence[tuple[int, int, int, int]]) -> tuple[int, int]:
    """统计裁剪区域内非背景像素数与有效像素总数，跳过浮层遮挡矩形。"""
    hits = [r for r in ignore_rects if not (cx2 <= r[0] or cx1 >= r[2] or cy2 <= r[1] or cy1 >= r[3])]
    if not hits:
        pixels = getattr(img_crop, "get_flattened_data", img_crop.getdata)()
        fg = sum(1 for r, g, b in pixels
                 if max(abs(r - bg_rgb[0]), abs(g - bg_rgb[1]), abs(b - bg_rgb[2])) > 12)
        return fg, max(0, cx2 - cx1) * max(0, cy2 - cy1)
    fg = 0
    valid = 0
    px = img_crop.load()
    for yy in range(max(0, cy2 - cy1)):
        ay = cy1 + yy
        for xx in range(max(0, cx2 - cx1)):
            ax = cx1 + xx
            if any(r[0] <= ax < r[2] and r[1] <= ay < r[3] for r in hits):
                continue
            valid += 1
            r, g, b = px[xx, yy][:3]
            if max(abs(r - bg_rgb[0]), abs(g - bg_rgb[1]), abs(b - bg_rgb[2])) > 12:
                fg += 1
    return fg, valid


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    title: str
    is_private: bool = False


_SYSTEM_CHAT_TITLES = {
    "file transfer", "tencent news", "weixin team", "weixin", "wechat",
    "文件传输助手", "腾讯新闻", "微信团队", "微信",
}


class _VisualChatDriverBase:
    """Windows UIA 与 Linux AT-SPI 驱动共用的视觉头像/昵称缓存、图片抠图及安全发送调度基类。"""

    def __init__(self, allowed_groups: Sequence[str] = (), *,
                 allowed_private_users: Sequence[str] = (),
                 settle_s: float = 0.3,
                 sleep: Callable[[float], Any] = time.sleep) -> None:
        self.allowed_groups = tuple(allowed_groups or ())
        self.allowed_private_users = tuple(str(u).strip() for u in (allowed_private_users or ()) if str(u).strip())
        self._tls = threading.local()   # 当前线程正在发送的 (hwnd)，由 SafeRPADispatcher 的回调读取
        self._list_cache: dict = {}
        self._title_cache: dict = {}    # hwnd -> 真实群聊标题（防止后台/最小化时 Qt 返回默认 "Weixin"）
        self._frame_cache: dict = {}    # hwnd -> (tuple_of_names, list_of_ChatItem)
        self._item_meta_cache: dict = {}  # (hwnd, raw_name) -> (is_own, sender)
        self._msg_avatar_map: dict = {}   # raw_name -> avatar_hash
        self._avatar_cache: dict = self._load_avatar_cache()
        self._avatar_lock = threading.Lock()
        self._last_win_image: dict = {}     # hwnd -> base64://...
        self._last_sender_image: dict = {}  # (hwnd, sender) -> base64://...
        # 文本、文件发送与轮询读取共用同一把进程级全局 RPA 锁（剪贴板/焦点/单窗口当前会话是全系统单例）。
        # 普通 Lock 不可重入：持有 ui_lock 的轮询路径绝不能调用 send_text/send_image。
        self.ui_lock = _GLOBAL_RPA_LOCK
        self._text_rpa = SafeRPADispatcher(self._switch_cb, self._send_text_cb, self._verify_cb,
                                           lock=self.ui_lock, settle_s=settle_s, sleep=sleep)
        self._file_rpa = SafeRPADispatcher(self._switch_cb, self._send_file_cb, self._verify_cb,
                                           lock=self.ui_lock, settle_s=settle_s, sleep=sleep)

    @staticmethod
    def _load_avatar_cache() -> dict:
        if os.path.isfile(AVATAR_CACHE_PATH):
            with contextlib.suppress(Exception):
                with open(AVATAR_CACHE_PATH, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return {str(k): str(v) for k, v in data.items() if k and v}
        return {}

    def _save_avatar_cache(self) -> None:
        with contextlib.suppress(Exception):
            with open(AVATAR_CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(self._avatar_cache, f, ensure_ascii=False, indent=2)

    def _on_quote_nick(self, quote_target: str, exact_nick: str) -> None:
        """右键引用从 ReferView 提取到微信原生群昵称时，自动升级对应头像缓存。"""
        clean_nick = _sanitize_sender_name(exact_nick)
        if not clean_nick:
            return
        with self._avatar_lock:
            ahash = self._msg_avatar_map.get(quote_target)
            if ahash and self._avatar_cache.get(ahash) != clean_nick:
                self._avatar_cache[ahash] = clean_nick
                self._save_avatar_cache()

    def is_private_title(self, title: str) -> bool:
        t = (title or "").strip()
        if not t or t.casefold() in _SYSTEM_CHAT_TITLES:
            return False
        if _TITLE_COUNT_RE.search(t):
            return False
        return any(u == "*" or _title_matches(u, t) for u in self.allowed_private_users)

    def allowed(self, title: str) -> bool:
        if self.is_private_title(title):
            return True
        return not self.allowed_groups or any(_title_matches(g, title) for g in self.allowed_groups)

    def get_recent_image(self, hwnd: int, sender: str = "") -> str:
        """获取窗口内最近识别到的群友图片 base64://...（优先匹配 sender）。"""
        if sender and (hwnd, sender) in self._last_sender_image:
            return self._last_sender_image[(hwnd, sender)]
        return self._last_win_image.get(hwnd, "")

    def _build_visual_chat_items(
        self,
        hwnd: int,
        names_key: tuple,
        raw_rows: Sequence[tuple[str, Rect]],
        win_img,
        win_rect: Rect,
        list_rect: Rect,
        list_top_rel: int,
        list_bot_rel: int,
        *,
        avatar_left_x1: int = 24,
        avatar_left_x2: int = 64,
        avatar_right_pad: int = 14,
        nick_x_off: int = 72,
        drop_unavatared: bool = False,
        ignore_rects: Sequence[tuple[int, int, int, int]] = (),
        ocr_fn: Callable[[dict], dict] = _ocr_nicknames_batch,
        sender_override: str = "",
    ) -> list:
        """结合头像区域采样、OCR 群昵称与『图片』气泡抠图构建 ChatItem 列表，并更新帧/元数据缓存。"""
        win_w = max(0, win_rect.right - win_rect.left)
        list_x1 = max(0, list_rect.left - win_rect.left)
        list_x2 = min(win_w, list_rect.right - win_rect.left) if win_w > 0 else 0
        bg_rgb = sample_chat_bg(
            win_img,
            min(list_top_rel + 20, max(0, list_bot_rel - 20)),
            x_hint=list_x1 + 12,
        )

        av_w = max(1, avatar_left_x2 - avatar_left_x1)
        lx1 = list_x1 + avatar_left_x1
        lx2 = min(list_x2, list_x1 + avatar_left_x2)
        rx2 = max(list_x1, list_x2 - avatar_right_pad)
        rx1 = max(list_x1, rx2 - av_w)

        pending_ocr: dict = {}
        row_results: list = []   # (name, is_own, sender_or_ahash, is_ahash, img_b64, ahash, dhash)
        has_missing_image = False
        from PIL import Image

        for name, ir in raw_rows:
            y1 = ir.top - win_rect.top
            y2 = ir.bottom - win_rect.top
            main_name = split_wechat_quote(name)[0].strip()
            av_top = y1 + 6
            av_bot = min(y1 + 46, list_bot_rel)
            # 头像（y1+6 .. y1+46）必须完整落在列表可视区内，否则像素是被裁切的半截头像
            avatar_full = (y1 + 6) >= list_top_rel and (y1 + 46) <= list_bot_rel
            if (
                win_img is not None
                and av_top >= list_top_rel
                and (av_bot - av_top) >= 22
                and (y2 - y1) >= 34
                and lx2 > lx1
                and rx2 > rx1
            ):
                left_crop = win_img.crop((lx1, av_top, lx2, av_bot))
                right_crop = win_img.crop((rx1, av_top, rx2, av_bot))
                left_fg, left_valid = _count_crop_fg(left_crop, lx1, av_top, lx2, av_bot, bg_rgb, ignore_rects)
                right_fg, right_valid = _count_crop_fg(right_crop, rx1, av_top, rx2, av_bot, bg_rgb, ignore_rects)
                min_left = max(80, int(left_valid * 0.09)) if left_valid > 0 else 10**9
                min_right = max(80, int(right_valid * 0.09)) if right_valid > 0 else 10**9
                if drop_unavatared and left_fg <= min_left and right_fg <= min_right:
                    if is_timestamp_or_system_row(name) or (y2 - y1) <= 52:
                        continue
                if right_fg > min_right and right_fg > left_fg * 2:
                    meta = (True, "", "")
                    self._item_meta_cache[(hwnd, name)] = meta
                    row_results.append((name, True, "", False, "", "", ""))
                    continue
                if left_fg > min_left and left_fg > right_fg * 2:
                    if sender_override:
                        img_b64 = (
                            crop_bubble_image_b64(
                                win_img, win_w, list_top_rel, list_bot_rel, y1, y2,
                                has_quote=bool(split_wechat_quote(name)[1]), bg_rgb=bg_rgb,
                                list_x1=list_x1, list_x2=list_x2, top_offset=6,
                            )
                            if main_name in IMAGE_BUBBLE_NAMES else ""
                        )
                        if main_name in IMAGE_BUBBLE_NAMES and not img_b64:
                            has_missing_image = True
                        row_results.append((name, False, sender_override, False, img_b64, "", ""))
                        continue
                    if not avatar_full:
                        # 头像被列表可视区上/下沿裁掉半截：此时的像素不是真头像，算出的哈希只会
                        # 造出幽灵昵称与误判 spoof。不重算哈希、不做 OCR。
                        # 历史缓存仅可辅助显示昵称；认证哈希（ahash/dhash）绝不复用（fail-closed：
                        # 否则管理员发过相同文本后，普通群友的同文本裁切行会继承管理员身份）。
                        pm = self._item_meta_cache.get((hwnd, name))
                        part_img = (
                            crop_bubble_image_b64(
                                win_img, win_w, list_top_rel, list_bot_rel, y1, y2,
                                has_quote=bool(split_wechat_quote(name)[1]), bg_rgb=bg_rgb,
                                list_x1=list_x1, list_x2=list_x2,
                            )
                            if main_name in IMAGE_BUBBLE_NAMES else ""
                        )
                        if main_name in IMAGE_BUBBLE_NAMES and not part_img:
                            has_missing_image = True
                        if pm is not None and not pm[0]:
                            row_results.append((name, False, pm[1], False, part_img, "", ""))
                        else:
                            row_results.append((name, False, "", False, part_img, "", ""))
                        continue
                    small = left_crop.resize((8, 8), Image.Resampling.BILINEAR)
                    qbytes = bytes(b // 16 for b in small.tobytes())
                    ahash = hashlib.md5(qbytes).hexdigest()[:8]
                    with self._avatar_lock:
                        self._msg_avatar_map[name] = ahash
                        known_nick = self._avatar_cache.get(ahash)
                    if not known_nick and ahash not in pending_ocr:
                        nx1 = list_x1 + nick_x_off
                        nx2 = min(list_x1 + 320, list_x2 - 60)
                        if nx2 > nx1:
                            pending_ocr[ahash] = win_img.crop((nx1, y1 + 4, nx2, min(list_bot_rel, y1 + 26)))
                    img_b64 = (
                        crop_bubble_image_b64(
                            win_img, win_w, list_top_rel, list_bot_rel, y1, y2,
                            has_quote=bool(split_wechat_quote(name)[1]), bg_rgb=bg_rgb,
                            list_x1=list_x1, list_x2=list_x2,
                        )
                        if main_name in IMAGE_BUBBLE_NAMES else ""
                    )
                    if main_name in IMAGE_BUBBLE_NAMES and not img_b64:
                        has_missing_image = True
                    dhash = compute_avatar_dhash(left_crop)
                    row_results.append((name, False, known_nick or ahash, not bool(known_nick), img_b64, ahash, dhash))
                    continue

            prev_meta = self._item_meta_cache.get((hwnd, name))
            if drop_unavatared and prev_meta is None and is_timestamp_or_system_row(name):
                continue
            if prev_meta is not None:
                # 本次未能完整观测头像：缓存只用于显示昵称/own 标记，认证哈希一律置空（fail-closed）。
                row_results.append((name, prev_meta[0], prev_meta[1], False, "", "", ""))
            else:
                row_results.append((name, is_own_bubble(ir, list_rect), "", False, "", "", ""))

        if pending_ocr:
            ocr_map = ocr_fn(pending_ocr)
            if ocr_map:
                with self._avatar_lock:
                    self._avatar_cache.update(ocr_map)
                    self._save_avatar_cache()

        items = []
        for name, is_own, val, is_ahash, img_b64, ahash, dhash in row_results:
            if is_ahash:
                with self._avatar_lock:
                    sender = self._avatar_cache.get(val) or f"群友_{val[:4]}"
            else:
                sender = val
            if is_own or sender:
                self._item_meta_cache[(hwnd, name)] = (is_own, sender, ahash, dhash)
            if img_b64:
                self._last_win_image[hwnd] = img_b64
                if sender:
                    self._last_sender_image[(hwnd, sender)] = img_b64
            items.append(ChatItem(name, is_own, sender, img_b64, ahash, dhash))

        if len(self._item_meta_cache) > 1000:
            for k in list(self._item_meta_cache)[:400]:
                self._item_meta_cache.pop(k, None)
        if not has_missing_image:
            self._frame_cache[hwnd] = (names_key, items)
        return items

    def _switch_cb(self, _title: str) -> None:
        hwnd = self._tls.hwnd
        if not self.window_title(hwnd):
            raise RuntimeError(f"window {hwnd} is gone")
        self._activate(hwnd)

    def _activate(self, hwnd: int) -> None:
        raise NotImplementedError

    def window_title(self, hwnd: int) -> str:
        raise NotImplementedError

    def _raw_send_text(self, hwnd: int, text: str) -> None:
        raise NotImplementedError

    def _raw_send_file(self, hwnd: int, path: str) -> None:
        raise NotImplementedError

    def _verify_cb(self) -> str:
        actual = self.window_title(self._tls.hwnd)
        expected = getattr(self._tls, "expected_title", "") or ""
        if actual and expected.strip().casefold() in _GENERIC_WINDOW_TITLES:
            return expected
        return actual

    def _send_text_cb(self, text: str) -> None:
        self._raw_send_text(self._tls.hwnd, text)

    def _send_file_cb(self, path: str) -> None:
        self._raw_send_file(self._tls.hwnd, path)

    def _dispatch(self, rpa: SafeRPADispatcher, hwnd: int, title: str, payload: str, *,
                  quote_target: str = "", quote_sender: str = "") -> SendResult:
        if (title or "").strip().casefold() in _GENERIC_WINDOW_TITLES:
            real = self.window_title(hwnd)
            if real:
                title = real
        self._tls.hwnd = hwnd
        self._tls.expected_title = title
        self._tls.quote_target = quote_target
        self._tls.quote_sender = quote_sender
        try:
            return rpa.send(title, payload)
        finally:
            self._tls.hwnd = None
            self._tls.expected_title = None
            self._tls.quote_target = ""
            self._tls.quote_sender = ""

    def send_text(self, hwnd: int, title: str, text: str, *,
                  quote_target: str = "", quote_sender: str = "") -> SendResult:
        return self._dispatch(self._text_rpa, hwnd, title, text,
                              quote_target=quote_target, quote_sender=quote_sender)

    def send_image(self, hwnd: int, title: str, path: str) -> SendResult:
        return self._dispatch(self._file_rpa, hwnd, title, path)


class WeChatSingleWindowDriver(_VisualChatDriverBase):
    """扫描/读取/发送都按 hwnd 操作。UIA 细节集中在 _scan_raw/read_items/window_title/
    _raw_send_text/_raw_send_file 五个方法里，测试时覆写它们即可，不需要 GUI。"""

    # ---- 线程上下文（COM 初始化 + 桌面绑定） ----
    @contextlib.contextmanager
    def thread_context(self):
        _bind_thread_desktop()
        auto = _uia()
        init = getattr(auto, "UIAutomationInitializerInThread", None)
        if init is None:
            yield
        else:
            with init():
                yield

    def _resolve_win_title(self, win, hwnd: int) -> str:
        """解析独立聊天窗口真实标题。最小化/未激活时 Qt 顶层 Name 常为 'Weixin'，优先取内部标题栏或缓存。"""
        name = (win.Name or "").strip()
        if name.casefold() in _GENERIC_WINDOW_TITLES:
            try:
                tc = win.TextControl(AutomationId=HEADER_TITLE_AUTOMATION_ID, searchDepth=15)
                if tc.Exists(0, 0) and tc.Name:
                    inner = _TITLE_COUNT_RE.sub("", (tc.Name or "").strip()).strip()
                    if inner.casefold() not in _GENERIC_WINDOW_TITLES:
                        name = inner
            except Exception:
                pass
        if name.casefold() not in _GENERIC_WINDOW_TITLES:
            self._title_cache[hwnd] = name
            return name
        if hwnd in self._title_cache:
            return self._title_cache[hwnd]
        aid = (getattr(win, "AutomationId", "") or "").strip()
        return aid or name

    # ---- 扫描 ----
    def _scan_raw(self) -> list:
        res = []
        try:
            children = _uia().GetRootControl().GetChildren()
        except Exception:
            return res
        for c in children:
            try:
                if c.ClassName == CHAT_WINDOW_CLASS:
                    hwnd = c.NativeWindowHandle
                    title = self._resolve_win_title(c, hwnd)
                    res.append(WindowInfo(hwnd, title, is_private=self.is_private_title(title)))
            except Exception:
                continue
        return res

    def scan_windows(self) -> list:
        return [w for w in self._scan_raw() if self.allowed(w.title)]

    # ---- 读取 ----
    @staticmethod
    def _find_message_list(auto, win):
        for ctl, _depth in auto.WalkControl(win, includeTop=False, maxDepth=20):
            if ctl.ControlTypeName == "ListControl" and any(
                    any(k in (ch.ClassName or "") for k in ITEM_CLASS_KEYWORDS) for ch in ctl.GetChildren()):
                return ctl
        return None

    @staticmethod
    def _read_list(lst) -> list:
        list_rect = _rect(lst.BoundingRectangle)
        items = []
        for ch in lst.GetChildren():
            if any(k in (ch.ClassName or "") for k in ITEM_CLASS_KEYWORDS) and ch.Name:
                items.append(ChatItem(ch.Name, is_own_bubble(_rect(ch.BoundingRectangle), list_rect)))
        return items

    @staticmethod
    def _sample_chat_bg(win_img, y_hint: int = 120, x_hint: int = 12) -> tuple[int, int, int]:
        return sample_chat_bg(win_img, y_hint=y_hint, x_hint=x_hint)

    @staticmethod
    def _locate_quote_thumb(win_img, win_rect, cr, list_top_rel: int, list_bot_rel: int,
                            ref_sender: str = "", list_rect: Optional[Rect] = None) -> tuple[int, int]:
        return locate_quote_thumb(win_img, win_rect, cr, list_top_rel, list_bot_rel,
                                  ref_sender=ref_sender, list_rect=list_rect)

    @staticmethod
    def _crop_bubble_image_b64(win_img, win_w: int, list_top_rel: int, list_bot_rel: int,
                               y1: int, y2: int, *, has_quote: bool = False,
                               bg_rgb: tuple[int, int, int] = (243, 243, 243),
                               list_x1: int = 0, list_x2: Optional[int] = None) -> str:
        return crop_bubble_image_b64(win_img, win_w, list_top_rel, list_bot_rel, y1, y2,
                                     has_quote=has_quote, bg_rgb=bg_rgb, list_x1=list_x1, list_x2=list_x2)

    def capture_highres_image(self, hwnd: int, target_item_name: str = "", *,
                              is_quote_thumb: bool = False, sender: str = "") -> str:
        """点击图片气泡或『引用图片』底部的缩略图，瞬间弹出 mmui::PreviewWindow 抓取高清大图并自动按 Esc 关闭。"""
        try:
            import base64
            import io
            auto = _uia()
            win = auto.ControlFromHandle(hwnd)
            if win is None:
                return ""
            lst = self._find_message_list(auto, win)
            if lst is None:
                return ""
            wr = _rect(win.BoundingRectangle)
            win_w = max(0, wr.right - wr.left)
            win_h = max(0, wr.bottom - wr.top)
            lr = _rect(lst.BoundingRectangle)
            list_top_rel = max(65, lr.top - wr.top)
            list_bot_rel = min(win_h - 90, lr.bottom - wr.top) if win_h else 0
            target_main = split_wechat_quote(target_item_name or "")[0].strip()
            target_ctl = None
            for ch in reversed(lst.GetChildren()):
                if not any(k in (ch.ClassName or "") for k in ITEM_CLASS_KEYWORDS) or not ch.Name:
                    continue
                cr = _rect(ch.BoundingRectangle)
                # 最新消息的底部常紧贴 lr.bottom，仅排除几乎完全滚出可视区的项
                if cr.bottom < lr.top + 36 or cr.top > lr.bottom - 36:
                    continue
                ch_main = split_wechat_quote(ch.Name)[0].strip()
                if is_quote_thumb:
                    if ch.Name == target_item_name or (target_main and ch_main == target_main):
                        target_ctl = ch
                        break
                else:
                    if ch_main in IMAGE_BUBBLE_NAMES and not is_own_bubble(cr, lr):
                        target_ctl = ch
                        break
            if target_ctl is None:
                return ""
            cr = _rect(target_ctl.BoundingRectangle)
            self._activate(hwnd)
            time.sleep(0.15)
            orig_pt = auto.GetCursorPos()
            if is_quote_thumb:
                win_img = _capture_window_rgb(hwnd, win_w, win_h) if win_w > 120 and win_h > 120 else None
                click_x, click_y = self._locate_quote_thumb(
                    win_img, wr, cr, list_top_rel, list_bot_rel, ref_sender=sender,
                )
            else:
                click_x = cr.left + 115
                click_y = min(lr.bottom - 14, max(lr.top + 14, min(cr.bottom - 20, cr.top + 56)))
            if click_y < lr.top + 4 or click_y > lr.bottom - 4:
                return ""
            try:
                auto.Click(click_x, click_y, waitTime=0.1)
                preview_win = None
                for _ in range(8):
                    time.sleep(0.12)
                    for w in auto.GetRootControl().GetChildren():
                        if w.ClassName == "mmui::PreviewWindow":
                            preview_win = w
                            break
                    if preview_win is not None:
                        break
                if preview_win is None:
                    log.warning(
                        "capture_highres_image: PreviewWindow did not appear (is_quote_thumb=%s, click=(%s,%s))",
                        is_quote_thumb, click_x, click_y,
                    )
                    return ""
                pr = _rect(preview_win.BoundingRectangle)
                pw, ph = pr.right - pr.left, pr.bottom - pr.top
                pimg = _capture_window_rgb(preview_win.NativeWindowHandle, pw, ph)
                preview_win.SetActive() if hasattr(preview_win, "SetActive") else None
                auto.SendKeys("{Esc}", waitTime=0.05)
                if pimg is not None and pw > 80 and ph > 80:
                    cropped = pimg.crop((0, min(42, ph // 4), pw, ph))
                    buf = io.BytesIO()
                    cropped.save(buf, format="PNG")
                    b64 = "base64://" + base64.b64encode(buf.getvalue()).decode("ascii")
                    self._last_win_image[hwnd] = b64
                    if sender:
                        self._last_sender_image[(hwnd, sender)] = b64
                    return b64
            finally:
                with contextlib.suppress(Exception):
                    auto.SetCursorPos(*orig_pt)
        except Exception as exc:
            log.warning("capture_highres_image failed: %r", exc)
        return ""

    def _read_list_with_visual(self, hwnd: int, win, lst) -> list:
        list_rect = _rect(lst.BoundingRectangle)
        raw_rows = []
        for ch in lst.GetChildren():
            if any(k in (ch.ClassName or "") for k in ITEM_CLASS_KEYWORDS) and ch.Name:
                raw_rows.append((ch.Name, _rect(ch.BoundingRectangle)))
        if not raw_rows:
            return []
        names_key = tuple((r[0], r[1].bottom - r[1].top) for r in raw_rows)
        cached = self._frame_cache.get(hwnd)
        if cached is not None and cached[0] == names_key:
            return cached[1]

        win_rect = _rect(win.BoundingRectangle) if win is not None else list_rect
        win_w = max(0, win_rect.right - win_rect.left)
        win_h = max(0, win_rect.bottom - win_rect.top)
        win_img = _capture_window_rgb(hwnd, win_w, win_h) if win_w > 120 and win_h > 120 else None
        list_top_rel = max(65, list_rect.top - win_rect.top)
        list_bot_rel = min(win_h - 90, list_rect.bottom - win_rect.top) if win_h else 0
        cached_title = self._title_cache.get(hwnd, "")
        sender_override = cached_title if self.is_private_title(cached_title) else ""
        return self._build_visual_chat_items(
            hwnd, names_key, raw_rows, win_img, win_rect, list_rect, list_top_rel, list_bot_rel,
            avatar_left_x1=24, avatar_left_x2=64, avatar_right_pad=14, nick_x_off=72,
            sender_override=sender_override,
        )

    def read_items(self, hwnd: int) -> list:
        auto = _uia()
        win = auto.ControlFromHandle(hwnd)
        lst = self._list_cache.get(hwnd)
        if lst is not None:
            try:
                items = self._read_list_with_visual(hwnd, win, lst)
                if items:
                    return items
                self._list_cache.pop(hwnd, None)
            except Exception:   # 控件失效，重新定位
                self._list_cache.pop(hwnd, None)
        lst = self._find_message_list(auto, win) if win is not None else None
        if lst is None:
            return []
        self._list_cache[hwnd] = lst
        return self._read_list_with_visual(hwnd, win, lst)

    def window_title(self, hwnd: int) -> str:
        """窗口不存在或类名不是 mmui::ChatSingleWindow 时返回空串；偶发 COM 瞬断自动重试一次。"""
        for attempt in range(2):
            try:
                win = _uia().ControlFromHandle(hwnd)
                if win is None or win.ClassName != CHAT_WINDOW_CLASS:
                    return ""
                return self._resolve_win_title(win, hwnd)
            except Exception:
                if attempt == 0:
                    time.sleep(0.05)
        return ""

    # ---- 发送（经 SafeRPADispatcher） ----
    def _raw_send_text(self, hwnd: int, text: str) -> None:
        qt = getattr(self._tls, "quote_target", "") or ""
        qs = getattr(self._tls, "quote_sender", "") or ""
        if qt or qs:
            send_text_to_window(hwnd, text, quote_target=qt, quote_sender=qs,
                                on_quote_nick=self._on_quote_nick)
        else:
            send_text_to_window(hwnd, text)

    def _raw_send_file(self, hwnd: int, path: str) -> None:
        send_file_to_window(hwnd, path)

    def _activate(self, hwnd: int) -> None:
        win = _uia().ControlFromHandle(hwnd)
        if win is not None:
            win.SetActive() if hasattr(win, "SetActive") else win.SwitchToThisWindow()


# --------------------------------------------------------------------------
# 六、配置
# --------------------------------------------------------------------------

def load_config(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def build_limiter_config(d: Optional[dict]) -> LimiterConfig:
    d = dict(d or {})
    d.pop("exempt_private_admin", None)
    for k in ("quiet_start", "quiet_end"):
        if isinstance(d.get(k), str):
            hh, mm = d[k].split(":")
            d[k] = dtime(int(hh), int(mm))
    return LimiterConfig(**d)   # 未知键直接 TypeError，避免配置拼写错误被悄悄忽略


def build_behavior_config(d: Optional[dict]) -> BehaviorConfig:
    d = dict(d or {})
    for k in ("think_range", "allowed_domains", "risk_words"):
        if k in d:
            d[k] = tuple(d[k])
    return BehaviorConfig(**d)


# --------------------------------------------------------------------------
# 七、OneBot v11 反向 WebSocket 桥接器
# --------------------------------------------------------------------------

_TITLE_COUNT_RE = re.compile(r"\s*[(（]\d+[)）]\s*$")


def _stable_id(key: str) -> int:
    return 100_000_000 + int(hashlib.md5(key.encode("utf-8")).hexdigest()[:12], 16) % 9_000_000_000


def group_id_for_title(title: str) -> int:
    """群名 -> 确定性正整数。忽略尾部人数后缀，所以 "测试群(23)" 变成 "测试群(24)" 后 id 不变。"""
    return _stable_id("g:" + " ".join(_TITLE_COUNT_RE.sub("", title or "").split()).casefold())


def user_id_for_name(name: str) -> int:
    return _stable_id("u:" + " ".join((name or "").split()).casefold())


@dataclass
class SendJob:
    group_id: int
    hwnd: int
    title: str
    text: str
    user_id: int
    message_id: int
    image_path: Optional[str] = None
    quote_target: str = ""
    quote_sender: str = ""
    is_private: bool = False


def _import_ws_connect():
    try:
        from websockets.asyncio.client import connect
        return connect, "additional_headers"
    except ImportError:   # websockets < 13
        from websockets import connect
        return connect, "extra_headers"


class OneBotWSBridge:
    def __init__(self, config: dict, driver: WeChatSingleWindowDriver, *,
                 limiter: Optional[AntiBanRateLimiter] = None,
                 simulator: Optional[HumanBehaviorSimulator] = None,
                 tracker: Optional[WindowMessageTracker] = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], Any] = time.sleep) -> None:
        self.url = config.get("astrbot_ws_url", "ws://127.0.0.1:6199/ws")
        self.access_token = str(config.get("onebot_access_token") or os.environ.get("ONEBOT_ACCESS_TOKEN") or "").strip()
        self.self_id = int(config.get("bot_self_id", 100001))
        self.bot_names = [str(n) for n in config.get("bot_names", [])]
        if not self.bot_names:
            raise ValueError("bot_names must not be empty")
        self.admin_ids = {user_id_for_name(str(n)) for n in config.get("admin_users", []) if str(n).strip()}
        self.admin_avatar_hashes = {
            str(h).strip().lower() for h in (config.get("admin_avatar_hashes") or []) if str(h).strip()
        }
        self.exempt_private_admin: bool = bool((config.get("limiter") or {}).get("exempt_private_admin", True))
        # 默认安全：admin_avatar_hashes 为空时，群里「同昵称」绝不提权。只有显式开启该项才允许仅凭昵称认管理员。
        self.allow_unverified_group_admin: bool = _strict_bool(config.get("allow_unverified_group_admin"), False)
        self.allowed_private_users = tuple(
            str(n).strip() for n in config.get("allowed_private_users", config.get("admin_users", [])) if str(n).strip()
        )
        self.forward_all_group_messages: bool = bool(config.get("forward_all_group_messages", False))
        self.reply_on_quote_bot: bool = bool(config.get("reply_on_quote_bot", True))
        self.poll_interval_s = float(config.get("poll_interval_s", 0.8))
        self._limiter_raw: dict = dict(config.get("limiter") or {}) if isinstance(config.get("limiter"), dict) else {}
        self._behavior_raw: dict = dict(config.get("behavior") or {}) if isinstance(config.get("behavior"), dict) else {}
        self.driver = driver
        self.limiter = limiter or AntiBanRateLimiter(build_limiter_config(config.get("limiter")), clock)
        self.sim = simulator or HumanBehaviorSimulator(
            build_behavior_config(config.get("behavior")),
            on_high_risk=lambda reason: log.warning("reply blocked: %s", reason),
            render_to_image_cb=render_text_to_png)
        self.tracker = tracker or WindowMessageTracker(clock=clock)
        self._clock, self._sleep = clock, sleep

        self.heartbeat_interval_s = 15.0
        # 存活心跳文件：看门狗据此判断轮询线程是否卡死在 pyatspi/D-Bus 调用里。空串表示不写。
        self.heartbeat_file = str(config.get("heartbeat_file") or "").strip()
        self.heartbeat_write_interval_s = float(config.get("heartbeat_write_interval_s", 30.0))
        self._last_heartbeat_write: Optional[float] = None
        self.last_window_count = 0
        self.reconnect_base_s, self.reconnect_max_s = 1.0, 60.0
        self.stable_after_s = 10.0   # 连接维持这么久才重置退避

        self._lock = threading.Lock()
        self._groups: dict = {}          # group_id -> (hwnd, title)
        self._privates: dict = {}        # user_id -> (hwnd, title)
        self._users: dict = {}           # user_id -> nickname
        self._group_users: dict = {}     # group_id -> {user_id}
        self._last_incoming: dict = {}   # group_id -> (user_id, prompt)
        self._msg_store: dict = {}       # message_id -> (group_id, sender_nick, raw_item_name)
        self._recent_user_image: dict = {}   # (group_id, sender_nick) -> (image_b64, ts)
        self._recent_group_image: dict = {}  # group_id -> (image_b64, sender_nick, ts)
        # 私聊只收到图片气泡时先暂存几秒，等紧随其后的文字合并成一条（文字会自动点开大图）；
        # 超时没等到文字再单独发出，并尽量点开大图代替小缩略图。<=0 关闭。
        self.private_image_merge_s = float(config.get("private_image_merge_s", 5.0))
        self._pending_private_image: dict = {}  # user_id -> (hwnd, nick, body, thumb_b64, deadline)
        # 电脑端「图片+文字」一起发时微信会先发文字、后发图：私聊纯文字先等一小会，图到了就合并。<=0 关闭。
        self.private_text_wait_s = float(config.get("private_text_wait_s", 2.0))
        self._pending_private_text: dict = {}   # user_id -> (hwnd, nick, norm_body, body, deadline)
        # 群里 @机器人「看看这张图」但还没带图：暂存等同一发信人的后续图片合并。<=0 关闭。
        self.group_image_merge_s = float(config.get("group_image_merge_s", 5.0))
        # (gid, sender_key) -> (hwnd, sender, prompt, matched_name, raw_body, ahash, deadline)
        self._pending_group_text: dict = {}
        self._mid = 0
        self._send_q: queue.Queue = queue.Queue(maxsize=50)
        self._send_errors = 0
        self._stopped = threading.Event()
        self._connected = threading.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._out: Optional[asyncio.Queue] = None
        self._stop_async: Optional[asyncio.Event] = None
        # 有界发件箱：断连期间产生的消息事件先缓存，重连后按序补发（发送成功才出队），超期丢弃。
        self.outbox_ttl_s: float = 600.0
        self._outbox: collections.deque = collections.deque(maxlen=300)   # (ts, eid, json_str)
        self._outbox_lock = threading.Lock()
        self._outbox_evt: Optional[asyncio.Event] = None
        self._boot_id: str = secrets.token_hex(4)
        self.outbox_dropped: int = 0
        # 心跳可观测性：最近 30 次轮询耗时（毫秒）、驱动读错累计、连续轮询失败次数
        self._poll_ms: collections.deque = collections.deque(maxlen=30)
        self.read_errors: int = 0
        self._poll_fail_streak: int = 0
        self.driver_stall_s: float = 30.0      # 单轮轮询超过该时长视为驱动卡顿
        self.driver_stall_fails: int = 3       # 连续这么多轮轮询失败视为驱动卡死
        self._poll_read_ok: int = 0            # 当前这一轮轮询里读取成功 / 失败的窗口数
        self._poll_read_fail: int = 0
        self._perf: Callable[[], float] = time.perf_counter

    # ---- ids / 映射 ----
    def _next_mid(self) -> int:
        with self._lock:
            self._mid += 1
            return self._mid

    def _register_group(self, hwnd: int, title: str) -> int:
        gid = group_id_for_title(title)
        with self._lock:
            self._groups[gid] = (hwnd, title)
        return gid

    def _register_private(self, hwnd: int, title: str, nick: str) -> int:
        uid = user_id_for_name(nick or title or "?")
        with self._lock:
            self._privates[uid] = (hwnd, title)
            self._users[uid] = nick or title
        return uid

    # ---- 轮询 -> 事件 ----
    def _resolve_context_image(self, gid: int, hwnd: int, sender: str, prompt: str,
                               quote_line: str, ref_sender: str, ref_body: str,
                               raw_body: str = "", *, allow_highres: bool = True) -> str:
        """为群消息自动匹配上下文图片（支持引用图片打开预览窗抓高清图、同人连发看图、群内近期看图提问）。"""
        now = self._clock()
        ref_clean = (ref_body or "").strip()
        hr_fn = getattr(self.driver, "capture_highres_image", None) if allow_highres else None
        is_ref_img = ref_clean in IMAGE_BUBBLE_NAMES or ref_clean.startswith(("[图片", "[Image", "[Photo"))
        if quote_line and is_ref_img:
            if callable(hr_fn):
                hr_b64 = hr_fn(hwnd, raw_body, is_quote_thumb=True, sender=ref_sender)
                if hr_b64:
                    self._recent_user_image[(gid, ref_sender)] = (hr_b64, now)
                    self._recent_group_image[gid] = (hr_b64, ref_sender, now)
                    return hr_b64
            u_entry = self._recent_user_image.get((gid, ref_sender))
            if u_entry and (now - u_entry[1]) <= 1800.0:
                return u_entry[0]
            g_entry = self._recent_group_image.get(gid)
            if g_entry and (now - g_entry[2]) <= 1800.0:
                return g_entry[0]
            vis_fn = getattr(self.driver, "get_recent_image", None)
            if callable(vis_fn):
                return vis_fn(hwnd, ref_sender) or ""
        u_entry = self._recent_user_image.get((gid, sender))
        if allow_highres and u_entry and (now - u_entry[1]) <= 90.0:
            self._recent_user_image.pop((gid, sender), None)
            if callable(hr_fn):
                hr_b64 = hr_fn(hwnd, "", is_quote_thumb=False, sender=sender)
                if hr_b64:
                    return hr_b64
            return u_entry[0]
        g_entry = self._recent_group_image.get(gid)
        if g_entry and (now - g_entry[2]) <= 60.0:
            if any(k in (prompt or "") for k in (
                "图", "看", "这张", "这个", "上面", "楼上", "啥", "什么", "谁", "哪",
                "识", "翻译", "解", "算", "锐评", "评价", "意思",
            )):
                if callable(hr_fn):
                    hr_b64 = hr_fn(hwnd, "", is_quote_thumb=False, sender=g_entry[1])
                    if hr_b64:
                        return hr_b64
                return g_entry[0]
        return ""

    def _verify_group_admin(self, uid: int, nick: str, avatar_hash: str,
                            avatar_dhash: str = "") -> tuple[int, str]:
        """校验群聊发信人是否为真管理员（昵称 + 头像哈希双因子）。

        - 未配置 admin_avatar_hashes：默认一律降级为 member（同昵称不能提权），
          仅当显式设置 allow_unverified_group_admin=true 才退回仅凭昵称认管理员。
        - 已配置：头像哈希（旧 8 位精确 / 新 dHash 汉明容差）必须命中，否则视为改名冒充。
        降级后的 uid 换成 spoof 派生值，避免与真管理员 uid 相撞。
        """
        if uid not in self.admin_ids:
            return uid, "member"
        if not self.admin_avatar_hashes and self.allow_unverified_group_admin:
            return uid, "admin"
        ah = (avatar_hash or "").strip().lower()
        dh = (avatar_dhash or "").strip().lower()
        if avatar_hash_matches([ah, dh], self.admin_avatar_hashes):
            return uid, "admin"
        if ah or dh:
            log.warning(
                "group admin nickname spoof blocked: nick=%r uid=%s avatar_hash=%r avatar_dhash=%r%s",
                nick, uid, ah, dh, "" if self.admin_avatar_hashes else " (admin_avatar_hashes not configured)",
            )
        else:
            # 没观测到头像（被视口裁剪/读取失败）：不是冒充证据，只降权，不刷 spoof 告警
            log.info("group admin demoted, no avatar observed: nick=%r uid=%s", nick, uid)
        return user_id_for_name(f"spoof:{uid}:{ah or dh or 'none'}"), "member"

    def build_group_event(self, gid: int, sender: str, prompt: str, matched_name: str = "", *,
                          is_at: bool = True, raw_item_name: str = "", image_b64: str = "",
                          avatar_hash: str = "", avatar_dhash: str = "", recovered: bool = False) -> dict:
        raw_uid = user_id_for_name(sender or "?")
        nick = sender or "群友"
        uid, role = self._verify_group_admin(raw_uid, nick, avatar_hash, avatar_dhash)
        mid = self._next_mid()
        with self._lock:
            self._users[uid] = nick
            self._group_users.setdefault(gid, set()).add(uid)
            self._last_incoming[gid] = (uid, prompt)
            self._msg_store[mid] = (gid, nick, raw_item_name or prompt)
            if len(self._msg_store) > 300:
                for old_k in list(self._msg_store)[:100]:
                    self._msg_store.pop(old_k, None)
        if is_at:
            msg_segs = [{"type": "at", "data": {"qq": str(self.self_id)}},
                        {"type": "text", "data": {"text": prompt}}]
            raw_msg = f"[CQ:at,qq={self.self_id}] {_cq_escape(prompt)}"
        else:
            msg_segs = [{"type": "text", "data": {"text": prompt}}]
            raw_msg = _cq_escape(prompt)
        if image_b64:
            msg_segs.append({"type": "image", "data": {"file": image_b64, "url": image_b64}})
            raw_msg = f"{raw_msg} [CQ:image,file=base64]".strip()
        sender_obj = {"user_id": uid, "nickname": nick, "card": nick, "role": role}
        if avatar_hash:
            sender_obj["avatar_hash"] = avatar_hash
        if avatar_dhash:
            sender_obj["avatar_dhash"] = avatar_dhash
        ev = {
            "time": int(self._clock()), "self_id": self.self_id, "post_type": "message",
            "message_type": "group", "sub_type": "normal", "message_id": mid,
            "group_id": gid, "user_id": uid, "anonymous": None,
            "message": msg_segs,
            "raw_message": raw_msg,
            "font": 0,
            "sender": sender_obj,
        }
        if recovered:
            ev["wx_recovered"] = True   # 来自重建基线时的恢复，下游可据此降权/不自动回复
        return ev

    def build_private_event(self, uid: int, nick: str, prompt: str, *,
                            raw_item_name: str = "", image_b64: str = "", recovered: bool = False) -> dict:
        mid = self._next_mid()
        with self._lock:
            self._users[uid] = nick
            self._last_incoming[uid] = (uid, prompt)
            self._msg_store[mid] = (uid, nick, raw_item_name or prompt)
            if len(self._msg_store) > 300:
                for old_k in list(self._msg_store)[:100]:
                    self._msg_store.pop(old_k, None)
        msg_segs = [{"type": "text", "data": {"text": prompt}}] if prompt else []
        raw_msg = _cq_escape(prompt) if prompt else ""
        if image_b64:
            msg_segs.append({"type": "image", "data": {"file": image_b64, "url": image_b64}})
            raw_msg = f"{raw_msg} [CQ:image,file=base64]".strip()
        ev = {
            "time": int(self._clock()), "self_id": self.self_id, "post_type": "message",
            "message_type": "private", "sub_type": "friend", "message_id": mid,
            "user_id": uid,
            "message": msg_segs,
            "raw_message": raw_msg,
            "font": 0,
            "sender": {"user_id": uid, "nickname": nick, "sex": "unknown", "age": 0},
        }
        if recovered:
            ev["wx_recovered"] = True
        return ev

    def _ui_lock(self):
        """驱动与 SafeRPADispatcher 共用的进程级 UI 锁；测试替身没有 ui_lock 时退化为空上下文。"""
        return getattr(self.driver, "ui_lock", None) or contextlib.nullcontext()

    def poll_once(self) -> list:
        # 单窗口 Linux 微信里扫描/读取都可能点击左侧会话切窗，必须与发送线程的「切窗 -> 校验标题 -> 发送」事务互斥。
        # 锁粒度是「一个窗口」：窗口之间释放锁，让排队的发送及时插入；WebSocket 收发绝不在锁内（事件由 _poll_loop 发出）。
        t0 = self._perf()
        self._poll_read_ok = self._poll_read_fail = 0
        lock = self._ui_lock()
        with lock:
            windows = self.driver.scan_windows()
        events, live = [], set()
        for w in windows:
            live.add(w.hwnd)
            with lock:
                self._poll_window(w, events)
        self._flush_pending_private_images(events, live)
        self.tracker.retain(live)
        self.last_window_count = len(windows)
        self._poll_ms.append(max(0.0, (self._perf() - t0) * 1000.0))
        # 有窗口却一个都读不出来：算一次「轮询失败」，连续多次判定驱动卡死
        if windows and self._poll_read_ok == 0 and self._poll_read_fail > 0:
            self._poll_fail_streak += 1
        else:
            self._poll_fail_streak = 0
        self._write_heartbeat(len(windows))
        return events

    def _poll_window(self, w: WindowInfo, events: list) -> None:
        """读取并差分单个窗口，生成的事件追加到 events。调用方须持有 ui_lock。"""
        try:
            items = self.driver.read_items(w.hwnd)
        except Exception as exc:
            self.read_errors += 1
            self._poll_read_fail += 1
            log.warning("read %r failed: %r", w.title, exc)
            return
        self._poll_read_ok += 1
        is_priv = bool(getattr(w, "is_private", False))
        if not is_priv:
            is_priv_fn = getattr(self.driver, "is_private_title", None)
            if callable(is_priv_fn):
                is_priv = bool(is_priv_fn(w.title))
        if is_priv:
            nick = _TITLE_COUNT_RE.sub("", w.title or "").strip() or w.title
            uid = self._register_private(w.hwnd, w.title, nick)
            if not items:
                was_empty_fn = getattr(self.driver, "was_empty_chat", None)
                if callable(was_empty_fn) and was_empty_fn(w.hwnd):
                    self.tracker.mark_seen_empty(w.hwnd)
                return
            new_raws = self.tracker.update(w.hwnd, items)
            batch = [(raw, self.tracker.pop_image(w.hwnd, raw), self.tracker.pop_recovered(w.hwnd, raw))
                     for raw in new_raws]
            # 私聊不使用头像哈希，但 tracker 仍会为新增行入队，必须消费释放，否则 _pending_avatars/_pending_dhashes 持续增长。
            for raw in new_raws:
                self.tracker.pop_avatar_hash(w.hwnd, raw)
                self.tracker.pop_avatar_dhash(w.hwnd, raw)
            now = self._clock()
            for raw, img_b64, _rec in batch:
                if img_b64:
                    self._recent_user_image[(uid, nick)] = (img_b64, now)
                    self._recent_group_image[uid] = (img_b64, nick, now)
            # 若同一轮次里同时收到「图片气泡」与「提问文本」，图片已附着到提问文本上，跳过冗余的纯 Image 占位事件
            has_non_img_text = any(
                split_wechat_quote(split_sender(r)[1])[0].strip() not in (IMAGE_BUBBLE_NAMES | STICKER_BUBBLE_NAMES | {""})
                for r, _, _rec in batch
            )
            if has_non_img_text:
                # 文字到了：暂存的图片由文字轮次通过 _resolve_context_image 点开大图带上，不再单独发
                self._pending_private_image.pop(uid, None)
            for raw, img_b64, rec in batch:
                _s, body = split_sender(raw)
                main_b, quote_line, ref_sender, ref_body = split_wechat_quote(body)
                if main_b.strip() in STICKER_BUBBLE_NAMES and not quote_line:
                    continue
                if has_non_img_text and main_b.strip() in IMAGE_BUBBLE_NAMES and not quote_line:
                    continue
                if main_b.strip() in IMAGE_BUBBLE_NAMES and not quote_line and uid in self._pending_private_text:
                    # 文字先到、图后到：把图（尽量点开大图）并进刚才暂存的文字，一起发出
                    p_entry = self._pending_private_text.pop(uid)
                    p_nick, p_norm, p_body = p_entry[1], p_entry[2], p_entry[3]
                    img = self._capture_private_highres(w.hwnd, uid, p_nick) or img_b64
                    log.info("private %s msg from %s (img=%s, merged text+image): %r",
                             uid, p_nick, bool(img), p_norm[:60])
                    events.append(self.build_private_event(
                        uid, p_nick, p_norm, raw_item_name=p_body, image_b64=img,
                        recovered=rec or (len(p_entry) > 5 and bool(p_entry[5])),
                    ))
                    continue
                if self.private_image_merge_s > 0 and main_b.strip() in IMAGE_BUBBLE_NAMES and not quote_line:
                    self._pending_private_image[uid] = (
                        w.hwnd, nick, body, img_b64, now + self.private_image_merge_s, rec,
                    )
                    log.info("private %s image from %s held %.1fs to merge with follow-up text",
                             uid, nick, self.private_image_merge_s)
                    continue
                norm_body = f"{main_b.strip()}\n[{quote_line}]".strip() if quote_line else body.strip()
                attached_img = img_b64 or self._resolve_context_image(
                    uid, w.hwnd, nick, norm_body, quote_line, ref_sender, ref_body, raw_body=body,
                )
                if norm_body and not attached_img and self.private_text_wait_s > 0 \
                        and not norm_body.lstrip().startswith("/"):
                    prev = self._pending_private_text.pop(uid, None)
                    if prev is not None:
                        events.append(self._pending_text_event(uid, prev))
                    self._pending_private_text[uid] = (
                        w.hwnd, nick, norm_body, body, now + self.private_text_wait_s, rec,
                    )
                    continue
                if norm_body or attached_img:
                    log.info("private %s msg from %s (img=%s): %r", uid, nick, bool(attached_img), norm_body[:60])
                    events.append(self.build_private_event(
                        uid, nick, norm_body, raw_item_name=body, image_b64=attached_img, recovered=rec,
                    ))
            return

        gid = self._register_group(w.hwnd, w.title)
        new_raws = self.tracker.update(w.hwnd, items)   # 没有 @ 的消息也必须走差分，基线才会前进
        batch = [
            (raw, self.tracker.pop_image(w.hwnd, raw), self.tracker.pop_avatar_hash(w.hwnd, raw),
             self.tracker.pop_avatar_dhash(w.hwnd, raw), self.tracker.pop_recovered(w.hwnd, raw))
            for raw in new_raws
        ]
        now = self._clock()
        for raw, img_b64, _ahash, _dhash, _rec in batch:
            if img_b64:
                s_nick, _ = split_sender(raw)
                self._recent_user_image[(gid, s_nick)] = (img_b64, now)
                self._recent_group_image[gid] = (img_b64, s_nick, now)
        bot_norms = {_norm(n) for n in self.bot_names if _norm(n)}
        for raw, img_b64, ahash, dhash, rec in batch:
            matched_name, prompt = extract_mention_with_name(raw, self.bot_names)
            sender, body = split_sender(raw)
            main_b, quote_line, ref_sender, ref_body = split_wechat_quote(body)
            if matched_name is None and quote_line and self.bot_names and self.reply_on_quote_bot:
                ref_norm = _norm(ref_sender)
                is_bot_ref = (ref_norm in bot_norms) if ref_norm else False
                # 若群友直接右键引用了机器人的消息（未手打 @哈基米），在开启 reply_on_quote_bot 时自动视同 @ 唤醒机器人
                if is_bot_ref or self.tracker.is_recent_self_sent(ref_body, key=w.hwnd):
                    matched_name = self.bot_names[0]
                    prompt = f"{main_b.strip()}\n[{quote_line}]".strip() if main_b.strip() else f"[{quote_line}]"
            if main_b.strip() in STICKER_BUBBLE_NAMES and matched_name is None:
                continue   # 忽略未提及且未引用机器人的微信表情包
            if main_b.strip() in IMAGE_BUBBLE_NAMES and not quote_line and matched_name is None \
                    and self._pending_group_text:
                # 先 @ 机器人说「看看这张图」、随后补发图片：合并成一条带（尽量高清）图的 @ 事件
                pending = self._pop_matching_pending_group_text(gid, sender, ahash)
                if pending is not None:
                    events.append(self._merge_pending_group_image(gid, w.hwnd, pending, sender, img_b64))
                    continue
            if prompt:   # 显式 @（或引用机器人消息）且有内容
                sender_key = self._group_sender_key(sender, ahash)
                prev = self._pending_group_text.pop((gid, sender_key), None)
                if prev is not None:   # 同一人又 @ 了一条：先把之前暂存的文字发出，保持先后顺序
                    events.append(self._pending_group_event(gid, prev))
                attached_img = img_b64 or self._resolve_context_image(
                    gid, w.hwnd, sender, prompt, quote_line, ref_sender, ref_body, raw_body=body)
                own_text = prompt
                if quote_line and own_text.endswith(f"[{quote_line}]"):
                    own_text = own_text[: -len(f"[{quote_line}]")]
                ref_is_img = bool(quote_line) and (
                    ref_body.strip() in IMAGE_BUBBLE_NAMES or ref_body.strip().startswith(("[图片", "[Image", "[Photo")))
                if not attached_img and not ref_is_img and self.group_image_merge_s > 0 \
                        and self._has_group_image_intent(own_text):
                    self._pending_group_text[(gid, sender_key)] = (
                        w.hwnd, sender, prompt, matched_name or "", body, ahash, now + self.group_image_merge_s,
                        dhash, rec,
                    )
                    log.info("group %s at-msg from %s held %.1fs to merge with follow-up image: %r",
                             gid, sender, self.group_image_merge_s, prompt[:60])
                    continue
                log.info("group %s at-msg from %s (img=%s): %r", gid, sender, bool(attached_img), prompt[:60])
                events.append(self.build_group_event(gid, sender, prompt, matched_name or "",
                                                     is_at=True, raw_item_name=body, image_b64=attached_img,
                                                     avatar_hash=ahash, avatar_dhash=dhash, recovered=rec))
            elif self.forward_all_group_messages:
                if matched_name is not None:   # 空 @（只 @ 机器人没说话），交由群聊增强插件处理
                    attached_img = img_b64 or self._resolve_context_image(
                        gid, w.hwnd, sender, "", quote_line, ref_sender, ref_body, raw_body=body)
                    events.append(self.build_group_event(gid, sender, "", matched_name,
                                                         is_at=True, raw_item_name=body, image_b64=attached_img,
                                                         avatar_hash=ahash, avatar_dhash=dhash, recovered=rec))
                elif body.strip():             # 普通群聊消息（无 @），供群聊上下文感知与主动插话看图使用
                    norm_body = f"{main_b.strip()}\n[{quote_line}]".strip() if quote_line else body.strip()
                    attached_img = img_b64 or self._resolve_context_image(
                        gid, w.hwnd, sender, norm_body, quote_line, ref_sender, ref_body,
                        raw_body=body, allow_highres=False)
                    events.append(self.build_group_event(gid, sender, norm_body, "",
                                                         is_at=False, raw_item_name=body, image_b64=attached_img,
                                                         avatar_hash=ahash, avatar_dhash=dhash, recovered=rec))

    # ---- 群聊「@机器人 看看这张图」+ 随后补图 合并 ----
    @staticmethod
    def _has_group_image_intent(text: str) -> bool:
        s = (text or "").strip()
        if not s or s.startswith("/"):
            return False
        return any(w in s for w in GROUP_IMAGE_INTENT_WORDS)

    @staticmethod
    def _group_sender_key(sender: str, ahash: str) -> str:
        ah = (ahash or "").strip().lower()
        return f"ah:{ah}" if ah else f"nick:{sender}"

    def _pop_matching_pending_group_text(self, gid: int, sender: str, ahash: str) -> Optional[tuple]:
        """优先按头像哈希精确匹配；任一侧缺头像哈希时退回昵称匹配；两侧都有且不同则绝不匹配（防同名串人）。"""
        ah = (ahash or "").strip().lower()
        if ah:
            hit = self._pending_group_text.pop((gid, f"ah:{ah}"), None)
            if hit is not None:
                return hit
        hit = self._pending_group_text.pop((gid, f"nick:{sender}"), None)   # 暂存的文字没有头像哈希
        if hit is not None:
            return hit
        if not ah:   # 图片没有头像哈希：按昵称找带头像哈希的暂存文字
            for key, entry in list(self._pending_group_text.items()):
                if key[0] == gid and entry[1] == sender:
                    return self._pending_group_text.pop(key)
        return None

    def _pending_group_event(self, gid: int, entry: tuple) -> dict:
        _hw, sender, prompt, matched, body, ahash, _dl = entry[:7]
        dhash = entry[7] if len(entry) > 7 else ""
        rec = bool(entry[8]) if len(entry) > 8 else False
        log.info("group %s at-msg from %s (img=False, no follow-up image): %r", gid, sender, prompt[:60])
        return self.build_group_event(gid, sender, prompt, matched, is_at=True, raw_item_name=body,
                                      image_b64="", avatar_hash=ahash, avatar_dhash=dhash, recovered=rec)

    def _merge_pending_group_image(self, gid: int, hwnd: int, entry: tuple, img_sender: str, thumb: str) -> dict:
        """调用方须持有 ui_lock（点开大图是 UI 操作）。"""
        _hw, sender, prompt, matched, body, ahash, _dl = entry[:7]
        dhash = entry[7] if len(entry) > 7 else ""
        rec = bool(entry[8]) if len(entry) > 8 else False
        img = ""
        hr_fn = getattr(self.driver, "capture_highres_image", None)
        if callable(hr_fn):
            try:
                img = hr_fn(hwnd, "", is_quote_thumb=False, sender=sender) or ""
            except Exception as exc:
                log.warning("group highres capture failed: %r", exc)
        img = img or thumb
        now = self._clock()
        # 这张图已随本条 @ 消费，避免同一人下一条 @ 再次被自动附上
        self._recent_user_image.pop((gid, sender), None)
        self._recent_user_image.pop((gid, img_sender), None)
        if img:
            self._recent_group_image[gid] = (img, sender, now)
        log.info("group %s at-msg from %s (img=%s, merged text+image): %r", gid, sender, bool(img), prompt[:60])
        return self.build_group_event(gid, sender, prompt, matched, is_at=True, raw_item_name=body,
                                      image_b64=img, avatar_hash=ahash, avatar_dhash=dhash, recovered=rec)

    def _capture_private_highres(self, hwnd: int, uid: int, nick: str) -> str:
        """点开私聊里最新一张图的大图；成功则记入最近图片缓存，失败返回 ''。"""
        hr_fn = getattr(self.driver, "capture_highres_image", None)
        if not callable(hr_fn):
            return ""
        try:
            img = hr_fn(hwnd, "", is_quote_thumb=False, sender=nick) or ""
        except Exception as exc:
            log.warning("private highres capture failed: %r", exc)
            return ""
        if img:
            self._recent_user_image[(uid, nick)] = (img, self._clock())
        return img

    def _pending_text_event(self, uid: int, entry: tuple) -> dict:
        _hw, nick, norm_body, body, _dl = entry[:5]
        rec = bool(entry[5]) if len(entry) > 5 else False
        log.info("private %s msg from %s (img=False): %r", uid, nick, norm_body[:60])
        return self.build_private_event(uid, nick, norm_body, raw_item_name=body, image_b64="", recovered=rec)

    def _flush_pending_private_images(self, events: list, live: set) -> None:
        """暂存超时的私聊文字原样发出；暂存超时仍没等到文字的私聊图片：点开大图（失败退回缩略图）后单独发出。"""
        now = self._clock()
        for uid, entry in list(self._pending_private_text.items()):
            if entry[0] in live and now < entry[4]:
                continue
            self._pending_private_text.pop(uid, None)
            events.append(self._pending_text_event(uid, entry))
        for key, entry in list(self._pending_group_text.items()):
            if entry[0] in live and now < entry[6]:
                continue
            self._pending_group_text.pop(key, None)
            events.append(self._pending_group_event(key[0], entry))
        if not self._pending_private_image:
            return
        for uid, entry in list(self._pending_private_image.items()):
            hwnd, nick, body, thumb, deadline = entry[:5]
            rec = bool(entry[5]) if len(entry) > 5 else False
            if hwnd not in live:
                self._pending_private_image.pop(uid, None)
                continue
            if now < deadline:
                continue
            self._pending_private_image.pop(uid, None)
            img = ""
            hr_fn = getattr(self.driver, "capture_highres_image", None)
            if callable(hr_fn):
                try:
                    with self._ui_lock():   # 仅包住点开大图这一步 UI 操作
                        img = hr_fn(hwnd, "", is_quote_thumb=False, sender=nick) or ""
                except Exception as exc:
                    log.warning("private highres capture failed: %r", exc)
            if img:
                self._recent_user_image[(uid, nick)] = (img, now)
            img = img or thumb
            if not img:
                continue
            log.info("private %s msg from %s (img=True, highres=%s): %r",
                     uid, nick, img is not thumb, body[:60])
            events.append(self.build_private_event(uid, nick, body, raw_item_name=body, image_b64=img,
                                                   recovered=rec))

    def _poll_ms_p95(self) -> float:
        """最近 30 次轮询耗时（毫秒）的 p95（最近邻秩法）；还没有样本时为 0.0。"""
        samples = sorted(self._poll_ms)
        if not samples:
            return 0.0
        idx = max(0, min(len(samples) - 1, math.ceil(0.95 * len(samples)) - 1))
        return round(samples[idx], 1)

    def _atspi_errors(self) -> int:
        """累计驱动读错次数：驱动内部吞掉的 AT-SPI 异常 + bridge 捕获到的整窗读取失败 + 整轮轮询失败。"""
        try:
            drv = int(getattr(self.driver, "atspi_errors", 0) or 0)
        except (TypeError, ValueError):
            drv = 0
        return drv + self.read_errors

    def _heartbeat_status(self, window_count: int) -> str:
        """online / login_required（没有可读的微信聊天窗口）/ driver_stalled（连续轮询失败或单轮耗时过长）。"""
        last_s = (self._poll_ms[-1] / 1000.0) if self._poll_ms else 0.0
        if self._poll_fail_streak >= self.driver_stall_fails or last_s > self.driver_stall_s:
            return "driver_stalled"
        if window_count <= 0:
            return "login_required"
        return "online"

    def _write_heartbeat(self, window_count: int, *, force: bool = False) -> None:
        """原子写出存活心跳 JSON（tmp + os.replace），供看门狗识别 pyatspi/D-Bus 卡死。"""
        if not self.heartbeat_file:
            return
        now = self._clock()
        last = self._last_heartbeat_write
        if not force and last is not None and (now - last) < self.heartbeat_write_interval_s:
            return
        self._last_heartbeat_write = now   # 写失败也按间隔节流，避免每轮刷屏告警
        payload = {
            "ts": int(now),
            "windows": int(window_count),
            "logged_in": window_count > 0,
            "connected": self._connected.is_set(),
            "poll_ms_p95": self._poll_ms_p95(),
            "atspi_errors": self._atspi_errors(),
            "unaligned_count": int(getattr(self.tracker, "unaligned_count", 0) or 0),
            "outbox_len": len(self._outbox),
            "status": self._heartbeat_status(window_count),
        }
        tmp = f"{self.heartbeat_file}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, self.heartbeat_file)
        except OSError as exc:
            log.warning("heartbeat write failed: %r", exc)
            with contextlib.suppress(OSError):
                os.remove(tmp)

    # ---- Action ----
    @staticmethod
    def _resp(status: str, retcode: int, data: Any, echo: Any, msg: str = "") -> dict:
        r = {"status": status, "retcode": retcode, "data": data, "echo": echo}
        if msg:
            r["msg"] = r["wording"] = msg
        return r

    def _group_info(self, gid: int) -> dict:
        with self._lock:
            title = self._groups.get(gid, (0, str(gid)))[1]
        return {"group_id": gid, "group_name": _TITLE_COUNT_RE.sub("", title) or str(gid),
                "member_count": 100, "max_member_count": 500}   # 兜底数据

    def _member_info(self, gid: int, uid: int) -> dict:
        with self._lock:
            nick = self.bot_names[0] if uid == self.self_id else self._users.get(uid, str(uid))
        role = "admin" if uid in self.admin_ids else "member"
        return {"group_id": gid, "user_id": uid, "nickname": nick, "card": nick, "sex": "unknown",
                "age": 0, "area": "", "join_time": 0, "last_sent_time": 0, "level": "0",
                "role": role, "unfriendly": False, "title": "", "title_expire_time": 0,
                "card_changeable": False}

    def _stranger_info(self, uid: int) -> dict:
        with self._lock:
            nick = self.bot_names[0] if uid == self.self_id else self._users.get(uid, str(uid))
        return {"user_id": uid, "nickname": nick, "nick": nick, "sex": "unknown", "age": 0}

    def _resolve_target(self, params: dict) -> Optional[tuple]:
        """返回 (target_id, hwnd, title, is_private)；私聊优先查 _privates，再兜底按昵称匹配独立窗口。"""
        with self._lock:
            gid = params.get("group_id")
            if gid is not None and str(gid).lstrip("-").isdigit() and int(gid) in self._groups:
                return (int(gid), *self._groups[int(gid)], False)
            uid = params.get("user_id")
            if uid is not None and str(uid).isdigit():
                uid = int(uid)
                if uid in self._privates:
                    return (uid, *self._privates[uid], True)
                if uid in self._groups:
                    return (uid, *self._groups[uid], False)
                nick = self._users.get(uid)
                for g, (hwnd, title) in self._groups.items():
                    if nick and _title_matches(nick, title):
                        return (g, hwnd, title, False)
        return None

    @staticmethod
    def _cleanup_temp_media(path: Optional[str]) -> None:
        if not path:
            return
        p = str(path)
        if os.path.isfile(p):
            with contextlib.suppress(OSError):
                os.remove(p)
        parent = os.path.dirname(p)
        if os.path.basename(parent).startswith("wxbot_file_"):
            with contextlib.suppress(OSError):
                os.rmdir(parent)

    @staticmethod
    def _extract_image_to_temp(segs: Sequence[dict]) -> Optional[str]:
        import base64
        import shutil
        import urllib.parse
        for s in segs:
            stype = s.get("type")
            if stype not in ("image", "file"):
                continue
            data = s.get("data") or {}
            f = str(data.get("file") or data.get("path") or data.get("url") or "")
            raw_name = str(data.get("name") or data.get("file_name") or "").strip()
            try:
                if f.startswith("base64://"):
                    raw = base64.b64decode(f[len("base64://"):])
                    if stype == "file" and raw_name:
                        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", os.path.basename(raw_name)) or "file.bin"
                        tmp_dir = tempfile.mkdtemp(prefix="wxbot_file_")
                        path = os.path.join(tmp_dir, safe_name)
                        with open(path, "wb") as fp:
                            fp.write(raw)
                        return path
                    fd, path = tempfile.mkstemp(prefix="wxbot_img_", suffix=".png")
                    os.close(fd)
                    with open(path, "wb") as fp:
                        fp.write(raw)
                    return path
                local = ""
                if f.startswith("file:///"):
                    cand = urllib.parse.unquote(f[len("file:///"):])
                    if os.name != "nt" and not cand.startswith("/"):
                        cand = "/" + cand
                    if os.path.isfile(cand):
                        local = cand
                elif os.path.isfile(f):
                    local = f
                if local:
                    if stype == "file":
                        base = os.path.basename(raw_name) if raw_name else os.path.basename(local)
                        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base) or os.path.basename(local)
                        tmp_dir = tempfile.mkdtemp(prefix="wxbot_file_")
                        path = os.path.join(tmp_dir, safe_name)
                        shutil.copy2(local, path)
                        return path
                    fd, path = tempfile.mkstemp(prefix="wxbot_img_", suffix=os.path.splitext(local)[1] or ".png")
                    os.close(fd)
                    shutil.copy2(local, path)
                    return path
            except Exception as exc:
                log.warning("extract %s failed: %r", stype, exc)
        return None

    def _act_send(self, params: dict, echo: Any) -> dict:
        segs = parse_message(params.get("message"))
        text = message_to_text(segs).strip()
        image_path = self._extract_image_to_temp(segs)
        if not text and not image_path:
            return self._resp("failed", 100, None, echo, "empty message")
        target = self._resolve_target(params)
        if target is None:
            self._cleanup_temp_media(image_path)
            return self._resp("failed", 100, None, echo, "unknown target window")
        gid, hwnd, title, is_private = target
        at_uid = first_at_user(segs)
        reply_mid = first_reply_id(segs)
        quote_target, quote_sender = "", ""
        if reply_mid is not None:
            with self._lock:
                stored = self._msg_store.get(reply_mid)
            if stored and stored[0] == gid:
                _, quote_sender, quote_target = stored
        uid = at_uid if at_uid is not None else (gid if is_private else self._last_incoming.get(gid, (0, ""))[0])
        if not is_private and not quote_sender and (reply_mid is not None or at_uid is not None) and uid:
            with self._lock:
                quote_sender = self._users.get(uid, "")
        mid = self._next_mid()
        try:
            self._send_q.put_nowait(SendJob(gid, hwnd, title, text, uid, mid, image_path,
                                            quote_target=quote_target, quote_sender=quote_sender,
                                            is_private=is_private))
        except queue.Full:
            self._cleanup_temp_media(image_path)
            return self._resp("failed", 100, None, echo, "send queue full")
        return self._resp("ok", 0, {"message_id": mid}, echo)   # 立即应答，拟人延迟在后台线程里

    def handle_action(self, req: dict) -> dict:
        action, params, echo = req.get("action"), req.get("params") or {}, req.get("echo")
        try:
            if action == "get_login_info":
                return self._resp("ok", 0, {"user_id": self.self_id, "nickname": self.bot_names[0]}, echo)
            if action == "get_group_info":
                return self._resp("ok", 0, self._group_info(int(params.get("group_id", 0))), echo)
            if action == "get_group_list":
                with self._lock:
                    gids = list(self._groups)
                return self._resp("ok", 0, [self._group_info(g) for g in gids], echo)
            if action == "get_group_member_info":
                return self._resp("ok", 0, self._member_info(int(params.get("group_id", 0)),
                                                             int(params.get("user_id", 0))), echo)
            if action == "get_stranger_info":
                return self._resp("ok", 0, self._stranger_info(int(params.get("user_id", 0))), echo)
            if action == "get_group_member_list":
                gid = int(params.get("group_id", 0))
                with self._lock:
                    uids = sorted(self._group_users.get(gid, set()) | {self.self_id})
                return self._resp("ok", 0, [self._member_info(gid, u) for u in uids], echo)
            if action in ("send_group_msg", "send_private_msg", "send_msg"):
                return self._act_send(params, echo)
            if action in ("upload_group_file", "upload_private_file"):
                file_seg = {"type": "file", "data": {"file": params.get("file", ""), "name": params.get("name", "")}}
                return self._act_send({**params, "message": [file_seg]}, echo)
            if action == "reload_config":
                applied = self.apply_runtime_config(params)
                return self._resp("ok", 0, {"applied": applied}, echo)
        except (TypeError, ValueError) as exc:
            return self._resp("failed", 100, None, echo, f"bad params: {exc}")
        return self._resp("failed", 1404, None, echo, f"unsupported action: {action}")

    def apply_runtime_config(self, patch: dict) -> list[str]:
        """校验并热更新桥接运行时配置（由网关 Dashboard 经 OneBot reload_config 下发），失败不做部分修改。"""
        if not isinstance(patch, dict):
            raise ValueError("patch must be an object")
        allowed = {
            "bot_names", "allowed_groups", "allowed_private_users", "admin_users",
            "admin_avatar_hashes", "forward_all_group_messages", "reply_on_quote_bot",
            "poll_interval_s", "private_image_merge_s", "private_text_wait_s",
            "group_image_merge_s", "limiter", "behavior",
        }
        unknown = sorted(set(patch) - allowed)
        if unknown:
            raise ValueError(f"unsupported bridge config keys: {', '.join(unknown)}")

        def _str_list(key: str, *, allow_empty: bool = True) -> list[str]:
            val = patch[key]
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                raise ValueError(f"{key} must be a list of strings")
            cleaned = [x.strip() for x in val if x.strip()]
            if not allow_empty and not cleaned:
                raise ValueError(f"{key} must not be empty")
            return cleaned

        def _float_in(key: str, lo: float, hi: float) -> float:
            val = patch[key]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"{key} must be a number")
            num = float(val)
            if num != num or not lo <= num <= hi:
                raise ValueError(f"{key} out of range [{lo}, {hi}]")
            return num

        def _bool_val(key: str) -> bool:
            val = patch[key]
            if not isinstance(val, bool):
                raise ValueError(f"{key} must be a boolean")
            return val

        staged: dict[str, Any] = {}
        if "bot_names" in patch:
            staged["bot_names"] = _str_list("bot_names", allow_empty=False)
        for k in ("allowed_groups", "allowed_private_users", "admin_users", "admin_avatar_hashes"):
            if k in patch:
                staged[k] = _str_list(k, allow_empty=True)
        for k in ("forward_all_group_messages", "reply_on_quote_bot"):
            if k in patch:
                staged[k] = _bool_val(k)
        if "poll_interval_s" in patch:
            staged["poll_interval_s"] = _float_in("poll_interval_s", 0.2, 60.0)
        for k in ("private_image_merge_s", "private_text_wait_s", "group_image_merge_s"):
            if k in patch:
                staged[k] = _float_in(k, 0.0, 60.0)

        new_lim_cfg = None
        new_exempt_dm = None
        merged_lim: Optional[dict] = None
        if "limiter" in patch:
            if not isinstance(patch["limiter"], dict):
                raise ValueError("limiter must be an object")
            merged_lim = {**self._limiter_raw, **patch["limiter"]}
            if "exempt_private_admin" in merged_lim and not isinstance(merged_lim["exempt_private_admin"], bool):
                raise ValueError("limiter.exempt_private_admin must be a boolean")
            new_exempt_dm = bool(merged_lim.get("exempt_private_admin", self.exempt_private_admin))
            new_lim_cfg = build_limiter_config(merged_lim)

        new_sim = None
        merged_beh: Optional[dict] = None
        if "behavior" in patch:
            if not isinstance(patch["behavior"], dict):
                raise ValueError("behavior must be an object")
            merged_beh = {**self._behavior_raw, **patch["behavior"]}
            beh_cfg = build_behavior_config(merged_beh)
            new_sim = HumanBehaviorSimulator(
                beh_cfg,
                rng=getattr(self.sim, "_rng", None),
                on_high_risk=getattr(self.sim, "_on_high_risk", None),
                render_to_image_cb=getattr(self.sim, "_render_cb", render_text_to_png),
            )

        with self._lock:
            if "bot_names" in staged:
                self.bot_names = staged["bot_names"]
            if "allowed_groups" in staged and hasattr(self.driver, "allowed_groups"):
                self.driver.allowed_groups = tuple(staged["allowed_groups"])
            if "allowed_private_users" in staged:
                self.allowed_private_users = tuple(staged["allowed_private_users"])
                if hasattr(self.driver, "allowed_private_users"):
                    self.driver.allowed_private_users = self.allowed_private_users
            if "admin_users" in staged:
                self.admin_ids = {user_id_for_name(n) for n in staged["admin_users"]}
            if "admin_avatar_hashes" in staged:
                self.admin_avatar_hashes = {h.lower() for h in staged["admin_avatar_hashes"]}
            if "forward_all_group_messages" in staged:
                self.forward_all_group_messages = staged["forward_all_group_messages"]
            if "reply_on_quote_bot" in staged:
                self.reply_on_quote_bot = staged["reply_on_quote_bot"]
            if "poll_interval_s" in staged:
                self.poll_interval_s = staged["poll_interval_s"]
            if "private_image_merge_s" in staged:
                self.private_image_merge_s = staged["private_image_merge_s"]
            if "private_text_wait_s" in staged:
                self.private_text_wait_s = staged["private_text_wait_s"]
            if "group_image_merge_s" in staged:
                self.group_image_merge_s = staged["group_image_merge_s"]
            if new_lim_cfg is not None and merged_lim is not None:
                self._limiter_raw = merged_lim
                if new_exempt_dm is not None:
                    self.exempt_private_admin = new_exempt_dm
                upd = getattr(self.limiter, "update_config", None)
                if callable(upd):
                    upd(new_lim_cfg)
                else:
                    self.limiter = AntiBanRateLimiter(new_lim_cfg, self._clock)
            if new_sim is not None and merged_beh is not None:
                self._behavior_raw = merged_beh
                self.sim = new_sim
        applied = sorted(patch.keys())
        log.info("Bridge runtime config reloaded: %s", ", ".join(applied))
        return applied

    @staticmethod
    def _strip_leaked_thinking(text: str) -> str:
        """兜底剥离混入正文的 'Thinking Process:' 英文思考块，绝不发进微信群。"""
        stripped = (text or "").lstrip()
        if not stripped.startswith("Thinking Process:") or not re.search(r"(?m)^\s*(?:\d+\.\s+\*\*|\*\s+)", stripped):
            return text
        lines = stripped.split("\n")
        reply_lines = []
        idx = len(lines) - 1
        while idx >= 0:
            s = lines[idx].strip()
            if not s:
                if reply_lines:
                    break
                idx -= 1
                continue
            if ord(s[0]) >= 128 and not re.match(r"^(?:完美！|好的！|没问题！)$", s):
                reply_lines.append(lines[idx])
                idx -= 1
                continue
            if not reply_lines and ord(s[0]) < 128:
                m = re.search(r'[A-Za-z0-9%\)\]`"\'*][.!?:)*]+\s*([^\x00-\x7F].*)$', s)
                if m:
                    candidate = m.group(1).strip()
                    head_text = "\n".join(lines[:idx])
                    m2 = re.match(r"^[\u4e00-\u9fff]{1,4}[！!。]\s*(.+)$", candidate)
                    if m2 and m2.group(1)[:10] in head_text:
                        candidate = m2.group(1).strip()
                    return candidate
            break
        return "\n".join(reversed(reply_lines)).strip()

    # ---- 发送线程 ----
    def process_job(self, job: SendJob) -> str:
        """拟人规划 -> 限流 -> 逐段发送。返回 sent / dropped:<原因> / failed:<原因>，便于测试。"""
        _uid, incoming = self._last_incoming.get(job.group_id, (0, ""))
        clean_text = self._strip_leaked_thinking(job.text) if job.text else ""
        if not job.is_private and clean_text.lstrip().startswith(("LLM 响应错误", "[LLM 响应错误")):
            log.warning("suppressed LLM error message from group chat: %s", clean_text[:120])
            return "dropped:llm_error"
        plan = self.sim.plan(incoming, clean_text, self.limiter.think_multiplier()) if clean_text else None
        image = plan.image if (plan and plan.ok and plan.render_to_image) else None
        try:
            has_file = bool(job.image_path and os.path.isfile(job.image_path))
            text_ok = plan is not None and plan.ok
            if not has_file and not text_ok:
                return f"dropped:{plan.reason if plan else 'empty'}"
            # 无论纯图、纯文件、纯文本还是图文组合，发出任何内容之前都先过限流（日配额/群频率/熔断/夜间静默）
            cost = (1 if has_file else 0) + (max(1, len(plan.segments)) if text_ok else 0)
            d = self.limiter.check(str(job.group_id), str(job.user_id), cost=max(1, cost))
            if not d.allowed:
                is_exempt_dm = (
                    self.exempt_private_admin
                    and job.is_private
                    and (job.user_id in self.admin_ids or job.group_id in self.admin_ids)
                    and d.reason in ("night_silent", "night_delayed")
                )
                if not is_exempt_dm:
                    log.info("reply dropped by limiter: %s", d.reason)
                    return f"dropped:{d.reason}"
            if has_file:
                self._sleep(0.6)
                self.tracker.record_recent_self_sent(os.path.basename(job.image_path), key=job.hwnd)
                img_status = self._note(self.driver.send_image(job.hwnd, job.title, job.image_path))
                if not job.text or img_status != "sent":
                    return img_status
            if not text_ok:
                return f"dropped:{plan.reason if plan else 'empty'}"
            if image is not None:
                self._sleep(plan.delay_s)
                self.tracker.record_recent_self_sent(clean_text, key=job.hwnd)
                return self._note(self.driver.send_image(job.hwnd, job.title, image))
            for idx, seg in enumerate(plan.segments):
                self._sleep(seg.delay_s)
                self.tracker.register_self_sent(seg.text, key=job.hwnd)   # 先登记再发，轮询看到就跳过
                qt = job.quote_target if idx == 0 else ""
                qs = "" if job.is_private else (job.quote_sender if idx == 0 else "")
                status = self._note(self.driver.send_text(job.hwnd, job.title, seg.text,
                                                          quote_target=qt, quote_sender=qs))
                if status != "sent":
                    return status
            return "sent"
        finally:
            for tmp_img in (image, job.image_path):
                self._cleanup_temp_media(tmp_img)

    def _note(self, r: SendResult) -> str:
        if r.ok:
            self._send_errors = 0
            return "sent"
        log.warning("send failed: %s %s", r.reason, r.error)
        if r.reason == "send_error":
            self._send_errors += 1
            if self._send_errors >= 3:   # 连续底层发送异常：全局熔断
                self.limiter.report_high_risk("send_error_streak")
                self._send_errors = 0
        return f"failed:{r.reason}"

    def _send_loop(self) -> None:
        _bind_thread_desktop()
        with self.driver.thread_context():
            while not self._stopped.is_set():
                try:
                    job = self._send_q.get(timeout=0.5)
                except queue.Empty:
                    continue
                try:
                    log.info("job %s -> %s", job.message_id, self.process_job(job))
                except Exception:
                    log.exception("send job crashed")

    def _poll_loop(self) -> None:
        with self.driver.thread_context():
            while not self._stopped.is_set():
                try:
                    for ev in self.poll_once():
                        if not self.emit_event(ev):
                            log.warning("not connected, event buffered in outbox (len=%d)", len(self._outbox))
                except Exception:
                    log.exception("poll failed")
                    # scan_windows 等整轮失败：计入读错并连续计数，让心跳能报出 driver_stalled
                    self.read_errors += 1
                    self._poll_fail_streak += 1
                    with contextlib.suppress(Exception):
                        self._write_heartbeat(self.last_window_count)
                self._stopped.wait(self.poll_interval_s)

    # ---- WebSocket ----
    @staticmethod
    def _dumps(obj: dict) -> str:
        return json.dumps(obj, ensure_ascii=False)

    def emit_event(self, event: dict) -> bool:
        """线程安全：把事件放进有界发件箱，由当前（或重连后的）连接按序发送。

        断连期间事件不再丢弃：缓存在 deque(maxlen=300) 里，重连后补发，超过 outbox_ttl_s 的过期事件丢弃。
        消息事件带 wx_eid（boot_id:message_id），下游可据此去重。返回值仅表示此刻是否已连接。
        """
        if event.get("post_type") == "message":
            eid = str(event.get("wx_eid") or f"{self._boot_id}:{event.get('message_id') or self._next_mid()}")
            event["wx_eid"] = eid
        else:
            eid = str(event.get("wx_eid") or "")
        item = (self._clock(), eid, self._dumps(event))
        with self._outbox_lock:
            if len(self._outbox) >= (self._outbox.maxlen or 0):
                self.outbox_dropped += 1   # 满了：deque 会挤掉最老的一条
                log.warning("outbox full, oldest event dropped (total dropped=%d)", self.outbox_dropped)
            self._outbox.append(item)
        loop, evt = self._loop, self._outbox_evt
        if loop is not None and evt is not None:
            with contextlib.suppress(RuntimeError):   # 事件循环已关闭：留在发件箱里等下次连接
                loop.call_soon_threadsafe(evt.set)
        return self._connected.is_set()

    def _meta(self, **kw) -> dict:
        return {"time": int(self._clock()), "self_id": self.self_id, "post_type": "meta_event", **kw}

    async def _pump(self, ws, out: asyncio.Queue) -> None:
        while True:
            await ws.send(await out.get())

    async def _pump_outbox(self, ws) -> None:
        """按序发送发件箱：只有 ws.send 成功才出队，抛异常则保留队首，等重连后重发。"""
        evt = self._outbox_evt
        while True:
            evt.clear()
            while True:
                with self._outbox_lock:
                    if not self._outbox:
                        break
                    head = self._outbox[0]
                    if self._clock() - head[0] > self.outbox_ttl_s:
                        self._outbox.popleft()
                        self.outbox_dropped += 1
                        log.warning("outbox event %s expired, dropped (total dropped=%d)",
                                    head[1], self.outbox_dropped)
                        continue
                await ws.send(head[2])
                with self._outbox_lock:
                    # 发送期间队首可能因发件箱满被挤掉：只在队首仍是刚发的那条时才出队
                    if self._outbox and self._outbox[0] is head:
                        self._outbox.popleft()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(evt.wait(), timeout=1.0)   # 定时兜底：即便漏了一次唤醒也最多晚 1 秒

    async def _heartbeat(self, out: asyncio.Queue) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_interval_s)
            out.put_nowait(self._dumps(self._meta(
                meta_event_type="heartbeat", status={"online": True, "good": True},
                interval=int(self.heartbeat_interval_s * 1000))))

    async def _receive(self, ws, out: asyncio.Queue) -> None:
        async for raw in ws:
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            if isinstance(data, dict) and "action" in data:
                out.put_nowait(self._dumps(self.handle_action(data)))

    async def _session(self, ws) -> None:
        out: asyncio.Queue = asyncio.Queue()
        self._out = out
        # 每个连接用全新的 Event（它绑定创建它的事件循环）；唤醒丢失由 _pump_outbox 的定时兜底覆盖
        self._outbox_evt = asyncio.Event()
        await ws.send(self._dumps(self._meta(meta_event_type="lifecycle", sub_type="connect")))
        self._connected.set()
        tasks = [asyncio.create_task(self._pump(ws, out)), asyncio.create_task(self._pump_outbox(ws)),
                 asyncio.create_task(self._heartbeat(out)),
                 asyncio.create_task(self._receive(ws, out)), asyncio.create_task(self._stop_async.wait())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                t.result()
        finally:
            self._connected.clear()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run_forever(self) -> None:
        """连接 AstrBot，断线后指数退避重连，直到 stop()。"""
        connect, hdr_kw = _import_ws_connect()
        self._loop = asyncio.get_running_loop()
        self._stop_async = asyncio.Event()
        self._outbox_evt = asyncio.Event()
        if self._stopped.is_set():
            self._stop_async.set()
        headers = {"X-Self-ID": str(self.self_id), "X-Client-Role": "Universal"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        backoff = self.reconnect_base_s
        while not self._stop_async.is_set():
            started = time.monotonic()
            try:
                async with connect(self.url, **{hdr_kw: headers}) as ws:
                    log.info("connected to %s", self.url)
                    await self._session(ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("connection lost: %r", exc)
            if time.monotonic() - started >= self.stable_after_s:
                backoff = self.reconnect_base_s
            try:
                await asyncio.wait_for(self._stop_async.wait(), backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, self.reconnect_max_s)

    def stop(self) -> None:
        self._stopped.set()
        if self._loop is not None and self._stop_async is not None:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._stop_async.set)

    def run(self) -> None:
        threads = [threading.Thread(target=self._send_loop, daemon=True, name="wx-send"),
                   threading.Thread(target=self._poll_loop, daemon=True, name="wx-poll")]
        for t in threads:
            t.start()
        try:
            asyncio.run(self.run_forever())
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()


def create_driver(config: dict):
    """按配置或运行平台自动创建微信 RPA 驱动（Windows UIA / Linux AT-SPI2）。"""
    if __name__ == "__main__":
        # 以脚本方式运行 python wechat_onebot_bridge.py 时，确保子模块 import wechat_onebot_bridge 复用同一模块对象，
        # 避免生成两套不同的 ChatItem / WindowInfo 类。
        sys.modules.setdefault("wechat_onebot_bridge", sys.modules[__name__])
    allowed_groups = config.get("allowed_groups", [])
    allowed_private_users = config.get("allowed_private_users", config.get("admin_users", []))
    choice = str(config.get("driver", "auto") or "auto").strip().casefold()
    if choice == "auto":
        choice = "linux_atspi" if sys.platform.startswith("linux") else "windows_uia"
    if choice in ("linux", "linux_atspi", "atspi"):
        from wechat_linux_driver import WeChatLinuxATSPIDriver
        return WeChatLinuxATSPIDriver(allowed_groups, allowed_private_users=allowed_private_users)
    return WeChatSingleWindowDriver(allowed_groups, allowed_private_users=allowed_private_users)


def main(argv: Optional[Sequence[str]] = None) -> int:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    log_path = os.path.join(base_dir, "bridge.log")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            RotatingFileHandler(log_path, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"),
        ],
    )
    argv = list(sys.argv[1:] if argv is None else argv)
    path = argv[0] if argv else os.path.join(base_dir, "config.json")
    config = load_config(path)
    if "heartbeat_file" not in config:
        # 未显式配置时默认写到 config.json 同目录（VPS 上即 /opt/wechat-hermes/bridge_heartbeat.json，与 watchdog.sh 对齐）；
        # 显式配置为空串表示关闭心跳。
        config["heartbeat_file"] = os.path.join(os.path.dirname(os.path.abspath(path)), "bridge_heartbeat.json")
    OneBotWSBridge(config, create_driver(config)).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
