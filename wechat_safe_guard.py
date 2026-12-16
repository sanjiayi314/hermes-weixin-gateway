"""微信群聊 AI 机器人防封号安全中间件 + RPA 守护引擎（仅依赖 Python 标准库）。

三个互相独立的组件，由调用方串起来：

    limiter = AntiBanRateLimiter()
    sim = HumanBehaviorSimulator(
        BehaviorConfig(allowed_domains=("example.com",)),
        on_high_risk=log_alert,                         # 可选告警回调；命中引流词只拦截当前回复
        render_to_image_cb=my_markdown_to_png,          # 可选
    )
    rpa = SafeRPADispatcher(
        switch_chat_cb=...,            # 切换到指定群（wxauto: ChatWith 一类）
        send_cb=...,                   # 向"当前"聊天窗口发送文本
        verify_active_window_cb=...,   # 返回当前聊天窗口标题
    )

    plan = sim.plan(incoming_text, reply_text, limiter.think_multiplier())
    if plan.ok:
        # 按实际会发出的消息条数扣减配额（图片算 1 条）
        d = limiter.check(group_id, user_id, cost=max(1, len(plan.segments)))
        if d.allowed:
            if plan.render_to_image:
                time.sleep(plan.delay_s)
                ...                              # 发送 plan.image
            else:
                for seg in plan.segments:
                    time.sleep(seg.delay_s)
                    r = rpa.send(group_title, seg.text)
                    ...                          # 连续 send_error 等底层异常 -> limiter.report_high_risk(...)
        elif d.reason == "night_delayed":
            ...                                  # d.retry_after_s 秒后重新入队

    # 微信弹出的系统风险提示 -> limiter.observe_text(notice)

约定：
- 时间全部由可注入的 ``clock``（返回 epoch 秒）提供，便于测试。
- ``AntiBanRateLimiter.check`` 只有在所有层级都放行时才扣减配额；被拦截的请求
  不消耗令牌、不刷新用户冷却。
- 全局熔断只由 ``report_high_risk()`` / ``observe_text()`` 触发。被动限流拦截
  （用户冷却、令牌桶、小时上限）没有向微信发出任何消息，不计入熔断，
  否则单个群友刷屏就能让所有群静默。
- ``SafeRPADispatcher`` 无法消除 ``send_cb`` 内部（粘贴 -> 回车）的极短竞争窗口，
  只能把窗口缩到最小；若你的 RPA 库支持，请在 ``send_cb`` 内部也做一次校验。
"""
from __future__ import annotations

import random
import re
import threading
import time
import unicodedata
from collections import deque
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from typing import Any, Callable, Optional, Sequence

__all__ = [
    "LimiterConfig", "Decision", "TokenBucket", "AntiBanRateLimiter",
    "BehaviorConfig", "Segment", "ReplyPlan", "HumanBehaviorSimulator",
    "truncated_gauss", "SendResult", "SafeRPADispatcher",
]

# --------------------------------------------------------------------------
# 公共工具
# --------------------------------------------------------------------------


def _in_window(t: dtime, start: dtime, end: dtime) -> bool:
    """t 是否落在 [start, end)；start > end 表示跨午夜。"""
    if start <= end:
        return start <= t < end
    return t >= start or t < end


def _seconds_until(now: datetime, t: dtime) -> float:
    """从 now 到下一个时刻 t 的秒数（严格晚于 now）。"""
    target = datetime.combine(now.date(), t)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


# --------------------------------------------------------------------------
# 一、四级风控熔断与限流器
# --------------------------------------------------------------------------

# 仅用于"微信系统通知"文本（见 observe_text），不要喂群聊内容，否则会被群友当作熔断开关。
SYSTEM_NOTICE_WORDS = ("操作频繁", "账号存在风险", "账号异常", "限制登录", "暂时限制", "微信安全中心")


@dataclass
class LimiterConfig:
    # 1. 生理作息：[quiet_start, quiet_end) 内静默；"silent" 直接丢弃，"delay" 返回距离醒来的秒数
    quiet_start: dtime = dtime(0, 0)
    quiet_end: dtime = dtime(7, 30)
    quiet_mode: str = "silent"
    meal_windows: tuple = ((dtime(11, 30), dtime(13, 0)), (dtime(17, 30), dtime(19, 30)))
    meal_think_multiplier: float = 1.5
    # 2. 单用户冷却
    user_cooldown_s: float = 20.0
    # 3. 单群令牌桶：突发容量 + 每分钟均值 + 每小时硬上限
    group_burst: int = 3
    group_per_minute: float = 4.0
    group_per_hour: int = 60
    # 4. 全局日配额 + 熔断器（仅由 report_high_risk / observe_text 触发）
    daily_quota: int = 400
    breaker_cooldown_s: float = 1800.0  # 30 分钟

    def __post_init__(self) -> None:
        if self.quiet_mode not in ("silent", "delay", "off"):
            raise ValueError("quiet_mode must be 'silent', 'delay', or 'off'")
        if (self.user_cooldown_s < 0 or self.group_burst < 1 or self.group_per_minute <= 0
                or self.group_per_hour < 1 or self.daily_quota < 1
                or self.breaker_cooldown_s <= 0 or self.meal_think_multiplier <= 0):
            raise ValueError("invalid LimiterConfig value")


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str                    # ok / circuit_open / night_silent / night_delayed /
                                   # user_cooldown / group_hourly / group_bucket / daily_quota
    retry_after_s: float = 0.0     # 0 表示不必重试（丢弃）
    think_multiplier: float = 1.0  # 传给 HumanBehaviorSimulator.plan


class TokenBucket:
    """令牌桶。非线程安全，由 AntiBanRateLimiter 的锁保护。"""

    _EPS = 1e-6  # 浮点容差，避免 0.9999999 个令牌被判为不足

    def __init__(self, capacity: float, refill_per_s: float, now: float) -> None:
        self.capacity = float(capacity)
        self.rate = float(refill_per_s)
        self.tokens = float(capacity)
        self._ts = now

    def refill(self, now: float) -> None:
        elapsed = max(0.0, now - self._ts)  # 系统时钟回拨时不倒扣
        self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
        self._ts = now

    def has(self, n: float = 1.0) -> bool:
        return self.tokens >= n - self._EPS

    def take(self, n: float = 1.0) -> None:
        self.tokens -= n

    def wait_for(self, n: float = 1.0) -> float:
        return max(0.0, (n - self.tokens) / self.rate)


class AntiBanRateLimiter:
    """四级风控：熔断 -> 作息 -> 用户冷却 -> 群令牌桶/小时上限 -> 日配额。线程安全。

    熔断器只由 ``report_high_risk`` / ``observe_text`` 触发；被动限流拦截不计入熔断。
    """

    _PRUNE_AT = 4096

    def __init__(self, config: Optional[LimiterConfig] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.cfg = config or LimiterConfig()
        self._clock = clock
        self._lock = threading.Lock()
        self._user_last: dict = {}
        self._buckets: dict = {}
        self._group_hour: dict = {}
        self._day = None
        self._day_count = 0
        self._open_until = 0.0
        self.last_trip_reason = ""

    def _multiplier_at(self, t: dtime) -> float:
        cfg = self.cfg
        return (cfg.meal_think_multiplier
                if any(_in_window(t, s, e) for s, e in cfg.meal_windows) else 1.0)

    def think_multiplier(self) -> float:
        """当前时刻的思考时间系数（饭点 > 1），供 ``plan()`` 在 ``check()`` 之前使用。"""
        return self._multiplier_at(datetime.fromtimestamp(self._clock()).time())

    # ---- 主入口 ----
    def check(self, group_id: str, user_id: str, cost: int = 1) -> Decision:
        """cost 为这次回复实际会发出的消息条数（拆成 2 段则传 2），按 cost 校验并扣减配额。

        cost 超过 group_burst / group_per_hour / daily_quota 时永远无法放行。
        """
        if isinstance(cost, bool) or not isinstance(cost, int) or cost < 1:
            raise ValueError("cost must be an int >= 1")
        cfg = self.cfg
        with self._lock:
            now = self._clock()
            if now < self._open_until:
                return Decision(False, "circuit_open", self._open_until - now)

            dt = datetime.fromtimestamp(now)
            t = dt.time()

            # 1. 作息静默
            if cfg.quiet_mode != "off" and _in_window(t, cfg.quiet_start, cfg.quiet_end):
                if cfg.quiet_mode == "delay":
                    return Decision(False, "night_delayed", _seconds_until(dt, cfg.quiet_end))
                return Decision(False, "night_silent")
            multiplier = self._multiplier_at(t)

            # 2. 用户冷却（被拦截的尝试不刷新冷却，否则刷屏者会永久被拉长）
            last = self._user_last.get(user_id)
            if last is not None and now - last < cfg.user_cooldown_s:
                return Decision(False, "user_cooldown", cfg.user_cooldown_s - (now - last))

            # 3. 群级：小时上限 + 令牌桶
            bucket = self._buckets.get(group_id)
            if bucket is None:
                bucket = self._buckets[group_id] = TokenBucket(
                    cfg.group_burst, cfg.group_per_minute / 60.0, now)
            bucket.refill(now)
            hour = self._group_hour.setdefault(group_id, deque())
            while hour and now - hour[0] >= 3600:
                hour.popleft()
            if len(hour) + cost > cfg.group_per_hour:
                if hour:  # 等最早的若干条滑出窗口后才有 cost 条空位
                    idx = min(len(hour) + cost - cfg.group_per_hour - 1, len(hour) - 1)
                    retry = 3600 - (now - hour[idx])
                else:
                    retry = 3600.0
                return Decision(False, "group_hourly", max(0.0, retry))
            if not bucket.has(cost):
                return Decision(False, "group_bucket", bucket.wait_for(cost))

            # 4. 全局日配额
            if self._day != dt.date():
                self._day, self._day_count = dt.date(), 0
            if self._day_count + cost > cfg.daily_quota:
                return Decision(False, "daily_quota", _seconds_until(dt, dtime(0, 0)))

            # 全部放行后统一扣减
            bucket.take(cost)
            hour.extend([now] * cost)
            self._day_count += cost
            self._user_last[user_id] = now
            if len(self._user_last) > self._PRUNE_AT:
                self._user_last = {u: ts for u, ts in self._user_last.items()
                                   if now - ts < cfg.user_cooldown_s}
            return Decision(True, "ok", 0.0, multiplier)

    # ---- 熔断器 ----
    def _trip(self, now: float, reason: str) -> None:
        self._open_until = now + self.cfg.breaker_cooldown_s
        self.last_trip_reason = reason

    def report_high_risk(self, reason: str = "high_risk") -> None:
        """检测到高危信号（系统风险提示、底层连续发送异常等）：立即进入全局静默冷却。"""
        with self._lock:
            self._trip(self._clock(), reason)

    def observe_text(self, text: str) -> bool:
        """扫描微信系统通知文本，命中风控提示词则熔断。返回是否触发。"""
        hit = next((w for w in SYSTEM_NOTICE_WORDS if w in text), None)
        if hit:
            self.report_high_risk(f"system_notice:{hit}")
        return hit is not None

    def circuit_remaining_s(self) -> float:
        with self._lock:
            return max(0.0, self._open_until - self._clock())

    def update_config(self, new_cfg: LimiterConfig) -> None:
        """热更新限流参数，保留当日已消耗配额、历史计数与熔断状态。"""
        with self._lock:
            now = self._clock()
            self.cfg = new_cfg
            new_rate = new_cfg.group_per_minute / 60.0
            new_cap = float(new_cfg.group_burst)
            for bucket in self._buckets.values():
                bucket.refill(now)
                bucket.capacity = new_cap
                bucket.rate = new_rate
                bucket.tokens = min(bucket.tokens, new_cap)


# --------------------------------------------------------------------------
# 二、拟人化时序与内容净化器
# --------------------------------------------------------------------------

DEFAULT_RISK_WORDS = (
    "加微信", "加我微信", "加v信", "加vx", "加威信", "加薇信", "扫码", "私聊我",
    "微信号", "返利", "刷单", "博彩", "赌博", "代充", "进群领", "免费领取",
)

def _squash(s: str) -> str:
    """NFKC + casefold，只保留字母和数字：抵御全角、标点分隔、空白与零宽字符的拆字绕过。"""
    s = unicodedata.normalize("NFKC", s).casefold()
    return "".join(ch for ch in s if unicodedata.category(ch)[0] in "LN")


_URL_CHARS = r"[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]"
# 常见文件扩展名不当作域名（main.py、README.md 等）。其中 py/md/sh/rs 恰好也是真实 TLD，
# 这是为避免误伤技术讨论而接受的取舍；需要时可从此处删除。
_FILE_EXTS = ("py|pyc|js|jsx|ts|tsx|md|txt|json|yaml|yml|toml|ini|cfg|conf|log|csv|xml|html|htm|"
              "css|sh|bat|exe|dll|so|jar|jpg|jpeg|png|gif|svg|bmp|pdf|doc|docx|xls|xlsx|ppt|pptx|"
              "zip|rar|gz|tar|rs|go|java|kt|cpp|hpp|rb|php|sql|db|bak|tmp|lock")
_TLD = r"(?!(?:" + _FILE_EXTS + r")(?![a-z0-9\-]))[a-z]{2,24}"
_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
_TAIL = r"(?::[0-9]+)?(?:/" + _URL_CHARS + r"*)?"
_LINK_RE = re.compile(
    r"(?:https?://|www\.)" + _URL_CHARS + r"+"
    r"|(?<![A-Za-z0-9@.\-])(?:[a-z0-9\-]+\.)+" + _TLD + r"(?![A-Za-z0-9\-])" + _TAIL
    + r"|(?<![0-9.])(?:" + _OCTET + r"\.){3}" + _OCTET + r"(?![0-9])" + _TAIL,
    re.IGNORECASE | re.ASCII,
)
_SENTENCE_SPLIT = re.compile(r"(?<=[。！？!?\n])(?![。！？!?\n])")
# 模型主动插入的输出标记：{{SEG}} 是硬分段；其余 {{...}}（含未闭合、被截断的）一律清掉，绝不发进微信。
_SEG_RE = re.compile(r"\s*\{\{\s*SEG(?![A-Za-z0-9_])\s*(?:\}\}|\})?\s*", re.IGNORECASE)
_STRAY_MARK_RE = re.compile(
    r"\{\{[^{}\n]{0,40}\}\}"            # 闭合的 {{FOO}} / {{ foo bar }}
    r"|\{\{\s*[A-Za-z_]\w{0,30}\}?"      # 未闭合的 {{FOO 或 {{FOO}（后面还有正文）
    r"|\{\{[^{}\n]{0,40}$"               # 结尾处被截断的 {{xxx
)
_MAX_HARD_SEGMENTS = 3      # {{SEG}} 最多保留 3 段，超出部分并入第 3 段
_MAX_TOTAL_SEGMENTS = 4     # 硬分段后段内再拆句的总段数安全上限


def _strip_out_marks(text: str) -> str:
    """去掉全部输出标记（{{SEG}} 与其他 {{...}}），仅用于风险词检测等只读视图。"""
    return _STRAY_MARK_RE.sub("", _SEG_RE.sub("", text or ""))


@dataclass
class BehaviorConfig:
    read_cps: float = 8.0               # 阅读速度（字/秒）
    type_cps: float = 4.0               # 打字速度（字/秒）
    think_range: tuple = (1.0, 3.0)     # 思考耗时（秒），均匀分布
    jitter_sigma: float = 1.0           # 截断高斯抖动
    jitter_bound: float = 2.0           # 抖动取值范围 [-bound, +bound]
    min_delay_s: float = 1.5
    max_delay_s: float = 45.0
    long_text_threshold: int = 300      # 严格大于该字数才转图
    split_min_chars: int = 40           # 低于该字数不拆分
    allowed_domains: Sequence[str] = ()  # 已报备域名（含其子域）
    risk_words: Sequence[str] = DEFAULT_RISK_WORDS
    link_placeholder: str = "[链接已省略]"
    split_enabled: bool = True          # 是否启用长句自然拆分为 2 段
    t2i_enabled: bool = True            # 超长文本是否转为图片发送
    risk_check_enabled: bool = True     # 是否拦截内置/自定义引流风险词

    def __post_init__(self) -> None:
        if self.read_cps <= 0 or self.type_cps <= 0:
            raise ValueError("read_cps and type_cps must be > 0")
        if len(self.think_range) != 2 or not 0 <= self.think_range[0] <= self.think_range[1]:
            raise ValueError("think_range must be (lo, hi) with 0 <= lo <= hi")
        if self.jitter_sigma < 0 or self.jitter_bound < 0:
            raise ValueError("jitter_sigma and jitter_bound must be >= 0")
        if self.min_delay_s < 0 or self.max_delay_s < self.min_delay_s:
            raise ValueError("require 0 <= min_delay_s <= max_delay_s")
        if self.long_text_threshold < 1 or self.split_min_chars < 0:
            raise ValueError("long_text_threshold must be >= 1 and split_min_chars >= 0")
        for name in ("allowed_domains", "risk_words"):
            value = getattr(self, name)
            if isinstance(value, str):  # 单个字符串会被逐字符迭代，几乎一定是误用
                raise ValueError(f"{name} must be a sequence of strings, not a str")
        if not isinstance(self.link_placeholder, str):
            raise ValueError("link_placeholder must be a str")


@dataclass(frozen=True)
class Segment:
    text: str
    delay_s: float  # 发送该段之前应等待的秒数


@dataclass(frozen=True)
class ReplyPlan:
    ok: bool
    reason: str = "ok"                  # ok / empty / obfuscated_link / image_unavailable / risk_word:<词>
    text: str = ""                      # 脱敏后的全文
    segments: tuple = ()
    render_to_image: bool = False
    image: Any = None                   # render_to_image_cb 的返回值
    high_risk: bool = False
    delay_s: float = 0.0                # 转图时发图前应等待的秒数（文本回复见 segments[i].delay_s）


def truncated_gauss(rng: Any, mu: float, sigma: float, lo: float, hi: float) -> float:
    """截断高斯：拒绝采样 16 次，仍越界则退化为 mu 夹到 [lo, hi]。"""
    if lo > hi:
        raise ValueError("lo must be <= hi")
    for _ in range(16):
        v = rng.gauss(mu, sigma)
        if lo <= v <= hi:
            return v
    return min(max(mu, lo), hi)


class HumanBehaviorSimulator:
    def __init__(self, config: Optional[BehaviorConfig] = None, rng: Any = None,
                 on_high_risk: Optional[Callable[[str], Any]] = None,
                 render_to_image_cb: Optional[Callable[[str], Any]] = None) -> None:
        self.cfg = config or BehaviorConfig()
        self._rng = rng or random.Random()
        self._on_high_risk = on_high_risk
        self._render_cb = render_to_image_cb
        self._domains = tuple(str(d).strip().lower().lstrip(".") for d in self.cfg.allowed_domains if str(d).strip())
        self._allow_all_links = "*" in self._domains
        pairs = ((w, _squash(w)) for w in self.cfg.risk_words)
        self._risk = tuple((w, nw) for w, nw in pairs if nw)  # 归一化后为空的词会匹配一切，丢弃

    # ---- 拟人延迟 ----
    def _jitter(self) -> float:
        c = self.cfg
        return truncated_gauss(self._rng, 0.0, c.jitter_sigma, -c.jitter_bound, c.jitter_bound)

    def _clamp(self, v: float) -> float:
        return min(max(v, self.cfg.min_delay_s), self.cfg.max_delay_s)

    def delay(self, incoming_chars: int, reply_chars: int, think_multiplier: float = 1.0) -> float:
        """ReadTime + ThinkTime + TypeTime + TruncatedGaussianJitter，夹在 [min, max]。"""
        c = self.cfg
        read = max(0, incoming_chars) / c.read_cps
        think = self._rng.uniform(*c.think_range) * think_multiplier
        typing = max(0, reply_chars) / c.type_cps
        return self._clamp(read + think + typing + self._jitter())

    # ---- 内容脱敏 ----
    def _link_allowed(self, link: str) -> bool:
        if self._allow_all_links:
            return True
        s = re.sub(r"^[a-z][a-z0-9+.\-]*://", "", link, flags=re.IGNORECASE)
        s = re.split(r"[/?#]", s, maxsplit=1)[0]
        host = s.rsplit("@", 1)[-1].split(":", 1)[0].lower()  # 去 userinfo / 端口
        if host.startswith("www."):
            host = host[4:]
        return any(host == d or host.endswith("." + d) for d in self._domains)

    def _redact_once(self, text: str) -> str:
        if self._allow_all_links:
            return text
        ph = self.cfg.link_placeholder
        return _LINK_RE.sub(lambda m: m.group(0) if self._link_allowed(m.group(0)) else ph, text)

    def _has_blocked_link(self, text: str) -> bool:
        if self._allow_all_links:
            return False
        return any(not self._link_allowed(m.group(0)) for m in _LINK_RE.finditer(text))

    def redact_links(self, text: str) -> str:
        if self._allow_all_links:
            return text
        out = self._redact_once(text)
        # 复检：全角字符（evil．top、ｈｔｔｐ：／／…）归一化后才会现出原形。
        # 仅当归一化文本里又发现新链接时才采用它，避免无谓地改写全角标点。
        norm = unicodedata.normalize("NFKC", out)
        again = self._redact_once(norm)
        return again if again != norm else out

    def find_risk_word(self, text: str) -> Optional[str]:
        if not self.cfg.risk_check_enabled:
            return None
        norm = _squash(text)
        return next((w for w, nw in self._risk if nw in norm), None)

    # ---- 分段 ----
    @staticmethod
    def split_hard_segments(text: str) -> list:
        """按模型主动插入的 {{SEG}} 硬分段标记切分（最多 3 段，超出部分合并进第 3 段），并清掉残留/未闭合的 {{...}} 标记。

        没有任何标记时返回 [text.strip()]（文本全空则返回 []）。空段被丢弃。
        """
        parts = [_STRAY_MARK_RE.sub("", p).strip() for p in _SEG_RE.split(text or "")]
        parts = [p for p in parts if p]
        if len(parts) > _MAX_HARD_SEGMENTS:
            parts = parts[:_MAX_HARD_SEGMENTS - 1] + ["\n".join(parts[_MAX_HARD_SEGMENTS - 1:])]
        return parts

    def split_text(self, text: str) -> list:
        """先按 {{SEG}} 硬分段（≤3 段）；每段内部再按自然句号拆为 1~2 段（取最接近中点的句界）。

        split_enabled=False 时只剥离 {{SEG}}（各段以换行连接）而不分段；段内不足 split_min_chars 时不拆；
        总段数不超过 _MAX_TOTAL_SEGMENTS。
        """
        hard = self.split_hard_segments(text)
        if not hard:
            return [""]
        if not self.cfg.split_enabled:
            return ["\n".join(hard)]
        if len(hard) == 1:
            return self._split_sentences(hard[0])
        out: list = []
        for i, part in enumerate(hard):
            remaining_hard = len(hard) - i - 1   # 后面每段至少占 1 个名额
            pieces = self._split_sentences(part)
            if len(pieces) > 1 and len(out) + len(pieces) + remaining_hard > _MAX_TOTAL_SEGMENTS:
                pieces = [part]
            out.extend(pieces)
        return out

    def _split_sentences(self, text: str) -> list:
        text = text.strip()
        if not self.cfg.split_enabled or len(text) < self.cfg.split_min_chars:
            return [text]
        sentences = [s for s in _SENTENCE_SPLIT.split(text) if s.strip()]
        if len(sentences) < 2:
            return [text]
        half, acc, best = len(text) / 2, 0, None
        for i in range(1, len(sentences)):
            acc += len(sentences[i - 1])
            if best is None or abs(acc - half) < best[0]:
                best = (abs(acc - half), i)
        i = best[1]
        return ["".join(sentences[:i]).strip(), "".join(sentences[i:]).strip()]

    # ---- 总入口 ----
    def plan(self, incoming_text: str, reply_text: str, think_multiplier: float = 1.0) -> ReplyPlan:
        # 风险词检查看不到分段标记：否则「加{{SEG}}微信」归一化后变成「加seg微信」而绕过关键词
        word = self.find_risk_word(_strip_out_marks(reply_text))
        if word:
            # 只拦截当前回复；是否告警/熔断由调用方通过可选回调决定
            reason = f"risk_word:{word}"
            if self._on_high_risk:
                self._on_high_risk(reason)
            return ReplyPlan(False, reason, high_risk=True)

        redacted = self._redact_once(reply_text).strip()
        hard = self.split_hard_segments(redacted)
        if not hard:
            return ReplyPlan(False, "empty")
        clean = "\n".join(hard)   # 脱敏且去掉分段标记后的全文
        # 全角点号/冒号等混淆写法，NFKC 归一化后才暴露为未报备链接：整条拒发，不做部分改写
        if self._has_blocked_link(unicodedata.normalize("NFKC", clean)):
            return ReplyPlan(False, "obfuscated_link")

        if self.cfg.t2i_enabled and len(clean) > self.cfg.long_text_threshold:
            delay_s = self.delay(len(incoming_text), len(clean), think_multiplier)
            image = None
            if self._render_cb is not None:
                try:
                    image = self._render_cb(clean)
                except Exception:
                    image = None
            if image is None:  # 无回调、回调抛异常或没有产出图片：不回退为超长文本
                return ReplyPlan(False, "image_unavailable")
            return ReplyPlan(True, text=clean, segments=(Segment(clean, delay_s),),
                             render_to_image=True, image=image, delay_s=delay_s)

        parts = self.split_text(redacted)
        segments = [Segment(parts[0], self.delay(len(incoming_text), len(parts[0]), think_multiplier))]
        for p in parts[1:]:  # 续发段：已在"思考"，只剩打字 + 抖动
            segments.append(Segment(p, self._clamp(len(p) / self.cfg.type_cps + self._jitter())))
        return ReplyPlan(True, text=clean, segments=tuple(segments))


# --------------------------------------------------------------------------
# 三、RPA 防串群安全发送器
# --------------------------------------------------------------------------

# 剪贴板与前台焦点是整个操作系统的单例资源，所以默认锁是进程级全局锁。
_GLOBAL_RPA_LOCK = threading.Lock()
_TITLE_COUNT_SUFFIX_RE = re.compile(r"\s*[(（]\d+[)）]")  # 群名后的人数后缀，如 "测试群(23)"


def _clean_title(title: Optional[str]) -> str:
    return " ".join((title or "").split()).casefold()


def _title_matches(target: str, current: str) -> bool:
    """current 等于 target，或仅在 target 之后多出一个 (数字)/（数字） 人数后缀。

    不剥离 target 自身的括号数字，所以目标 "项目群(1)" 不会匹配窗口 "项目群(2)"。
    """
    target, current = _clean_title(target), _clean_title(current)
    if not target or not current:
        return False
    if current == target:
        return True
    return current.startswith(target) and _TITLE_COUNT_SUFFIX_RE.fullmatch(current[len(target):]) is not None


@dataclass(frozen=True)
class SendResult:
    ok: bool
    reason: str = "ok"  # ok / empty_target / empty_text / lock_timeout /
                        # window_mismatch / window_changed / send_error
    attempts: int = 0   # 切换窗口尝试次数
    error: str = ""     # 回调抛出的异常摘要


class SafeRPADispatcher:
    """线程级互斥 + 发送前窗口标题二次校验；任何不确定情况一律不发（fail closed）。"""

    def __init__(self, switch_chat_cb: Callable[[str], Any],
                 send_cb: Callable[[str], Any],
                 verify_active_window_cb: Callable[[], str],
                 *, lock: Optional[Any] = None, lock_timeout_s: float = 30.0,
                 max_switch_retries: int = 2, settle_s: float = 0.3,
                 sleep: Callable[[float], Any] = time.sleep) -> None:
        if lock_timeout_s < 0 or max_switch_retries < 0 or settle_s < 0:
            raise ValueError("lock_timeout_s, max_switch_retries and settle_s must be >= 0")
        self._switch = switch_chat_cb
        self._send = send_cb
        self._verify = verify_active_window_cb
        self._lock = lock if lock is not None else _GLOBAL_RPA_LOCK
        self.lock_timeout_s = lock_timeout_s
        self.max_switch_retries = max_switch_retries
        self.settle_s = settle_s
        self._sleep = sleep

    def _is_active(self, group_title: str, errors: list) -> bool:
        try:
            current = self._verify()
        except Exception as exc:  # 校验失败视为不匹配
            errors.append(f"verify: {exc!r}")
            return False
        return _title_matches(group_title, current)

    def send(self, group_title: str, text: str) -> SendResult:
        if not _clean_title(group_title):
            return SendResult(False, "empty_target")
        if not text or not text.strip():
            return SendResult(False, "empty_text")
        if not self._lock.acquire(timeout=self.lock_timeout_s):
            return SendResult(False, "lock_timeout")
        errors: list = []
        try:
            attempts, matched = 0, False
            while not matched and attempts <= self.max_switch_retries:
                attempts += 1
                try:
                    self._switch(group_title)
                except Exception as exc:
                    errors.append(f"switch: {exc!r}")
                    self._sleep(self.settle_s)  # 异常后同样退避，避免窗口还没稳定就连续重试
                    continue
                self._sleep(self.settle_s)
                matched = self._is_active(group_title, errors)
            if not matched:
                return SendResult(False, "window_mismatch", attempts, "; ".join(errors))

            # 二次校验：紧贴发送前再确认一次，拦截切换后弹窗/通知造成的焦点跳变
            if not self._is_active(group_title, errors):
                return SendResult(False, "window_changed", attempts, "; ".join(errors))
            try:
                self._send(text)
            except Exception as exc:
                errors.append(f"send: {exc!r}")
                return SendResult(False, "send_error", attempts, "; ".join(errors))
            return SendResult(True, "ok", attempts)
        finally:
            self._lock.release()
