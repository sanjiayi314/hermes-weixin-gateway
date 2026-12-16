import random
import threading
import time
import unittest
from datetime import datetime, time as dtime

from wechat_safe_guard import (
    AntiBanRateLimiter, BehaviorConfig, HumanBehaviorSimulator, LimiterConfig,
    SafeRPADispatcher, TokenBucket, truncated_gauss, _GLOBAL_RPA_LOCK, _title_matches,
)


def ts(h, m=0, day=5):
    """2026-11-<day> h:m 的本地 epoch 秒。2026-11-05 14:00 既非夜间也非饭点。"""
    return datetime(2026, 11, day, h, m).timestamp()


class FakeClock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def make_limiter(t=None, **kw):
    """默认放宽所有限制，每个测试只收紧自己关心的那一项。"""
    cfg = dict(user_cooldown_s=0.0, group_burst=100, group_per_minute=6000.0,
               group_per_hour=10 ** 6, daily_quota=10 ** 6)
    cfg.update(kw)
    clock = FakeClock(ts(14) if t is None else t)
    return AntiBanRateLimiter(LimiterConfig(**cfg), clock), clock


# ---------------------------------------------------------------- 令牌桶
class TokenBucketTest(unittest.TestCase):
    def test_burst_refill_and_cap(self):
        b = TokenBucket(capacity=3, refill_per_s=0.5, now=0.0)
        for _ in range(3):
            self.assertTrue(b.has())
            b.take()
        self.assertFalse(b.has())
        self.assertAlmostEqual(b.wait_for(), 2.0)
        b.refill(2.0)
        self.assertTrue(b.has())
        b.refill(1000.0)
        self.assertEqual(b.tokens, 3.0)  # 不超过容量

    def test_clock_going_backwards_does_not_drain(self):
        b = TokenBucket(3, 1.0, now=100.0)
        b.refill(50.0)
        self.assertEqual(b.tokens, 3.0)


class GroupLimitTest(unittest.TestCase):
    def test_burst_then_block_then_refill(self):
        lim, clock = make_limiter(group_burst=3, group_per_minute=6)  # 0.1 token/s
        for i in range(3):
            self.assertTrue(lim.check("g1", f"u{i}").allowed)
        d = lim.check("g1", "u9")
        self.assertFalse(d.allowed)
        self.assertEqual(d.reason, "group_bucket")
        self.assertAlmostEqual(d.retry_after_s, 10.0, places=3)
        clock.advance(10)
        self.assertTrue(lim.check("g1", "u9").allowed)

    def test_groups_are_isolated(self):
        lim, _ = make_limiter(group_burst=1, group_per_minute=1)
        self.assertTrue(lim.check("g1", "a").allowed)
        self.assertFalse(lim.check("g1", "b").allowed)
        self.assertTrue(lim.check("g2", "b").allowed)

    def test_hourly_cap(self):
        lim, clock = make_limiter(group_per_hour=5)
        for i in range(5):
            self.assertTrue(lim.check("g1", f"u{i}").allowed)
            clock.advance(1)
        d = lim.check("g1", "x")
        self.assertEqual((d.allowed, d.reason), (False, "group_hourly"))
        self.assertAlmostEqual(d.retry_after_s, 3600 - 5, places=3)
        clock.advance(3600)
        self.assertTrue(lim.check("g1", "x").allowed)

    def test_blocked_request_does_not_consume_token(self):
        lim, _ = make_limiter(user_cooldown_s=60, group_burst=2, group_per_minute=0.001)
        self.assertTrue(lim.check("g", "A").allowed)                 # 剩 1 个令牌
        self.assertEqual(lim.check("g", "A").reason, "user_cooldown")  # 不应扣令牌
        self.assertTrue(lim.check("g", "B").allowed)                 # 用掉最后 1 个
        self.assertEqual(lim.check("g", "C").reason, "group_bucket")

    def test_concurrent_checks_never_exceed_burst(self):
        lim, _ = make_limiter(group_burst=10, group_per_minute=0.001)
        results, barrier = [], threading.Barrier(50)

        def worker(i):
            barrier.wait()
            results.append(lim.check("g", f"u{i}"))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(50)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(r.allowed for r in results), 10)
        self.assertTrue(all(r.reason == "group_bucket" for r in results if not r.allowed))


# ---------------------------------------------------------------- 用户冷却
class UserCooldownTest(unittest.TestCase):
    def test_same_user_blocked_other_user_allowed(self):
        lim, clock = make_limiter(user_cooldown_s=20)
        self.assertTrue(lim.check("g", "troll").allowed)
        clock.advance(5)
        d = lim.check("g", "troll")
        self.assertEqual((d.allowed, d.reason), (False, "user_cooldown"))
        self.assertAlmostEqual(d.retry_after_s, 15.0)
        self.assertTrue(lim.check("g", "other").allowed)

    def test_cooldown_expires_and_blocked_attempts_do_not_extend_it(self):
        lim, clock = make_limiter(user_cooldown_s=20)
        self.assertTrue(lim.check("g", "u").allowed)   # t0
        clock.advance(10)
        self.assertFalse(lim.check("g", "u").allowed)  # t0+10 被拦，不应刷新
        clock.advance(10)
        self.assertTrue(lim.check("g", "u").allowed)   # t0+20 放行


# ---------------------------------------------------------------- 作息
class QuietHoursTest(unittest.TestCase):
    def test_silent_mode_and_boundaries(self):
        lim, clock = make_limiter()  # 默认 00:00 - 07:30
        for h, m, allowed in [(0, 0, False), (2, 0, False), (7, 29, False),
                              (7, 30, True), (14, 0, True), (23, 59, True)]:
            clock.t = ts(h, m)
            d = lim.check("g", f"u{h}{m}")
            self.assertEqual(d.allowed, allowed, f"{h}:{m:02d}")
            if not allowed:
                self.assertEqual((d.reason, d.retry_after_s), ("night_silent", 0.0))

    def test_delay_mode_returns_seconds_until_wakeup(self):
        lim, _ = make_limiter(ts(2), quiet_mode="delay")
        d = lim.check("g", "u")
        self.assertEqual((d.allowed, d.reason), (False, "night_delayed"))
        self.assertAlmostEqual(d.retry_after_s, 5.5 * 3600)

    def test_window_crossing_midnight(self):
        lim, clock = make_limiter(ts(23, 30), quiet_start=dtime(23, 0), quiet_end=dtime(7, 0),
                                  quiet_mode="delay")
        d = lim.check("g", "a")
        self.assertEqual(d.reason, "night_delayed")
        self.assertAlmostEqual(d.retry_after_s, 7.5 * 3600)
        clock.t = ts(3)
        self.assertEqual(lim.check("g", "b").reason, "night_delayed")
        clock.t = ts(12)
        self.assertTrue(lim.check("g", "c").allowed)

    def test_night_blocks_do_not_trip_breaker_or_consume(self):
        lim, clock = make_limiter(ts(2), group_burst=1, group_per_minute=0.001)
        for i in range(10):
            self.assertEqual(lim.check("g", f"u{i}").reason, "night_silent")
        self.assertEqual(lim.circuit_remaining_s(), 0.0)
        clock.t = ts(14)
        self.assertTrue(lim.check("g", "x").allowed)  # 令牌未被夜间请求消耗


class MealTimeTest(unittest.TestCase):
    def test_think_multiplier(self):
        cases = [(11, 29, 1.0), (11, 30, 1.5), (12, 59, 1.5), (13, 0, 1.0),
                 (14, 0, 1.0), (17, 30, 1.5), (19, 29, 1.5), (19, 30, 1.0)]
        for h, m, expected in cases:
            lim, _ = make_limiter(ts(h, m))
            d = lim.check("g", "u")
            self.assertTrue(d.allowed)
            self.assertEqual(d.think_multiplier, expected, f"{h}:{m:02d}")
            self.assertEqual(lim.think_multiplier(), expected, f"{h}:{m:02d}")


# ---------------------------------------------------------------- 按条数扣减 (cost)
class CostTest(unittest.TestCase):
    def test_bucket_consumes_cost_tokens(self):
        lim, _ = make_limiter(group_burst=3, group_per_minute=0.001)
        self.assertTrue(lim.check("g", "a", cost=2).allowed)   # 剩 1 个
        d = lim.check("g", "b", cost=2)                         # 不够 2 个，且不扣减
        self.assertEqual((d.allowed, d.reason), (False, "group_bucket"))
        self.assertTrue(lim.check("g", "c", cost=1).allowed)   # 最后 1 个仍在
        self.assertEqual(lim.check("g", "d").reason, "group_bucket")

    def test_hourly_counts_cost(self):
        lim, clock = make_limiter(group_per_hour=5)
        self.assertTrue(lim.check("g", "a", cost=2).allowed)
        clock.advance(10)
        self.assertTrue(lim.check("g", "b", cost=2).allowed)
        clock.advance(10)
        d = lim.check("g", "c", cost=2)  # 4 + 2 > 5
        self.assertEqual((d.allowed, d.reason), (False, "group_hourly"))
        # 需要最早 1 条滑出窗口：第一条发于 20 秒前
        self.assertAlmostEqual(d.retry_after_s, 3600 - 20, places=3)
        self.assertTrue(lim.check("g", "c", cost=1).allowed)  # 4 + 1 == 5

    def test_daily_quota_counts_cost(self):
        lim, _ = make_limiter(daily_quota=5)
        self.assertTrue(lim.check("g", "a", cost=2).allowed)
        self.assertTrue(lim.check("g", "b", cost=2).allowed)
        d = lim.check("g", "c", cost=2)
        self.assertEqual((d.allowed, d.reason), (False, "daily_quota"))
        self.assertTrue(lim.check("g", "c", cost=1).allowed)
        self.assertEqual(lim.check("g", "d").reason, "daily_quota")

    def test_invalid_cost_rejected(self):
        lim, _ = make_limiter()
        for bad in (0, -1, 1.5, True, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                lim.check("g", "u", cost=bad)

    def test_think_multiplier_method_matches_clock(self):
        lim, clock = make_limiter(ts(12, 0))
        self.assertEqual(lim.think_multiplier(), 1.5)
        clock.t = ts(14)
        self.assertEqual(lim.think_multiplier(), 1.0)


# ---------------------------------------------------------------- 日配额
class DailyQuotaTest(unittest.TestCase):
    def test_quota_and_next_day_reset(self):
        lim, clock = make_limiter(daily_quota=3)
        for i in range(3):
            self.assertTrue(lim.check("g", f"u{i}").allowed)
        d = lim.check("g", "u9")
        self.assertEqual((d.allowed, d.reason), (False, "daily_quota"))
        self.assertAlmostEqual(d.retry_after_s, 10 * 3600)  # 14:00 -> 次日 00:00
        clock.t = ts(10, day=6)
        self.assertTrue(lim.check("g", "u9").allowed)


# ---------------------------------------------------------------- 熔断器
class CircuitBreakerTest(unittest.TestCase):
    def test_passive_blocks_never_trip_breaker(self):
        # 单个群友连发消息（用户冷却）+ 桶耗尽 + 小时上限，都不应让其他人/其他群静默
        lim, clock = make_limiter(user_cooldown_s=100, group_burst=2, group_per_minute=0.001,
                                  group_per_hour=2)
        self.assertTrue(lim.check("g1", "troll").allowed)
        for _ in range(20):
            clock.advance(1)
            self.assertEqual(lim.check("g1", "troll").reason, "user_cooldown")
        self.assertTrue(lim.check("g1", "other").allowed)
        for i in range(10):
            self.assertIn(lim.check("g1", f"x{i}").reason, ("group_bucket", "group_hourly"))
        self.assertEqual(lim.circuit_remaining_s(), 0.0)
        self.assertEqual(lim.last_trip_reason, "")
        self.assertTrue(lim.check("g2", "someone").allowed)

    def test_removed_breaker_options(self):
        for name in ("breaker_threshold", "breaker_window_s"):
            with self.assertRaises(TypeError):
                LimiterConfig(**{name: 3})
        self.assertFalse(hasattr(make_limiter()[0], "_blocks"))

    def test_report_high_risk_trips_immediately(self):
        lim, clock = make_limiter()
        lim.report_high_risk("manual")
        self.assertEqual(lim.last_trip_reason, "manual")
        d = lim.check("g", "u")
        self.assertEqual((d.allowed, d.reason), (False, "circuit_open"))
        self.assertAlmostEqual(d.retry_after_s, 1800.0)
        self.assertAlmostEqual(lim.circuit_remaining_s(), 1800.0)
        clock.advance(1799)
        self.assertEqual(lim.check("g", "u").reason, "circuit_open")
        clock.advance(2)
        self.assertTrue(lim.check("g", "u").allowed)

    def test_observe_text_only_trips_on_system_notice(self):
        lim, _ = make_limiter()
        self.assertFalse(lim.observe_text("今天吃什么"))
        self.assertEqual(lim.circuit_remaining_s(), 0.0)
        self.assertTrue(lim.observe_text("你的账号操作频繁，请稍后再试"))
        self.assertGreater(lim.circuit_remaining_s(), 0)

    def test_quota_exhaustion_does_not_trip(self):
        lim, _ = make_limiter(daily_quota=1)
        lim.check("g", "a")
        for i in range(5):
            self.assertEqual(lim.check("g", f"b{i}").reason, "daily_quota")
        self.assertEqual(lim.circuit_remaining_s(), 0.0)

    def test_config_validation(self):
        with self.assertRaises(ValueError):
            LimiterConfig(quiet_mode="bogus")
        with self.assertRaises(ValueError):
            LimiterConfig(group_burst=0)

    def test_config_validation(self):
        with self.assertRaises(ValueError):
            LimiterConfig(quiet_mode="bogus")
        with self.assertRaises(ValueError):
            LimiterConfig(group_burst=0)


# ---------------------------------------------------------------- 拟人延迟
class StubRng:
    def __init__(self, uniform=2.0, gauss=0.0):
        self.u, self.g = uniform, gauss

    def uniform(self, a, b):
        return self.u

    def gauss(self, mu, sigma):
        return self.g


class DelayModelTest(unittest.TestCase):
    def sim(self, **rng):
        return HumanBehaviorSimulator(rng=StubRng(**rng))

    def test_formula(self):
        # read 80/8=10, think 2, type 40/4=10, jitter 0
        self.assertAlmostEqual(self.sim().delay(80, 40), 22.0)

    def test_meal_multiplier_applies_to_think_only(self):
        self.assertAlmostEqual(self.sim().delay(80, 40, think_multiplier=1.5), 23.0)

    def test_lower_bound(self):
        self.assertEqual(self.sim(uniform=0.0, gauss=-2.0).delay(0, 0), 1.5)

    def test_upper_bound(self):
        self.assertEqual(self.sim().delay(0, 4000), 45.0)

    def test_negative_lengths_are_safe(self):
        self.assertEqual(self.sim(uniform=0.0).delay(-5, -5), 1.5)

    def test_truncated_gauss_falls_back_when_out_of_range(self):
        self.assertEqual(truncated_gauss(StubRng(gauss=100), 0.0, 1.0, -2.0, 2.0), 0.0)
        self.assertEqual(truncated_gauss(StubRng(gauss=100), 5.0, 1.0, -2.0, 2.0), 2.0)
        with self.assertRaises(ValueError):
            truncated_gauss(StubRng(), 0, 1, 2, -2)

    def test_real_rng_stays_within_bounds(self):
        rng = random.Random(42)
        for _ in range(2000):
            v = truncated_gauss(rng, 0.0, 1.0, -2.0, 2.0)
            self.assertTrue(-2.0 <= v <= 2.0)
        sim = HumanBehaviorSimulator(rng=random.Random(7))
        for n in (0, 5, 50, 500):
            for _ in range(500):
                self.assertTrue(1.5 <= sim.delay(n, n, 1.5) <= 45.0)


# ---------------------------------------------------------------- 脱敏
class ContentSafetyTest(unittest.TestCase):
    def sim(self, **cfg):
        return HumanBehaviorSimulator(BehaviorConfig(**cfg), rng=StubRng())

    def test_bare_links_are_redacted(self):
        s = self.sim()
        for raw in ["https://evil.com/a?b=1", "HTTPS://EVIL.COM", "http://1.2.3.4:8080/x",
                    "www.evil.cn", "evil.com", "evil.com/path", "sub.evil.xyz"]:
            out = s.redact_links(f"请看{raw}谢谢")
            self.assertEqual(out, "请看[链接已省略]谢谢", raw)

    def test_sentence_punctuation_not_swallowed(self):
        self.assertEqual(self.sim().redact_links("见 https://a.com/x。"), "见 [链接已省略]。")

    def test_non_links_untouched(self):
        s = self.sim()
        for txt in ["打开 main.py 看看", "版本 3.5 发布", "联系 a@b.com", "没有链接",
                    "改 README.md 和 app.js", "版本 1.2.3", "地址 999.1.1.1 无效"]:
            self.assertEqual(s.redact_links(txt), txt)

    def test_generic_tld_and_ipv4_are_redacted(self):
        s = self.sim()
        for raw in ["evil.shop", "evil.store", "a.b.online", "evil.xn", "evil.dev/x?y=1",
                    "1.2.3.4", "192.168.0.1:8080", "10.0.0.1/path"]:
            self.assertEqual(s.redact_links(f"看{raw}吧"), "看[链接已省略]吧", raw)

    def test_fullwidth_obfuscated_links_are_redacted(self):
        s = self.sim()
        self.assertEqual(s.redact_links("看evil．top吧"), "看[链接已省略]吧")
        self.assertEqual(s.redact_links("ｗｗｗ．ｅｖｉｌ．ｃｏｍ"), "[链接已省略]")
        self.assertEqual(s.redact_links("ｈｔｔｐｓ：／／ｅｖｉｌ．ｃｏｍ／ａ"), "[链接已省略]")
        self.assertEqual(s.redact_links("１．２．３．４"), "[链接已省略]")

    def test_fullwidth_punctuation_preserved_when_no_link(self):
        self.assertEqual(self.sim().redact_links("你好，世界！ＡＢＣ"), "你好，世界！ＡＢＣ")

    def test_allowed_domains_kept_including_subdomains(self):
        s = self.sim(allowed_domains=("python.org",))
        self.assertEqual(s.redact_links("https://docs.python.org/3"), "https://docs.python.org/3")
        self.assertEqual(s.redact_links("python.org"), "python.org")
        self.assertEqual(s.redact_links("www.python.org"), "www.python.org")

    def test_allowlist_cannot_be_spoofed(self):
        s = self.sim(allowed_domains=("python.org",))
        for raw in ["https://evilpython.org", "https://python.org.evil.com/",
                    "https://python.org@evil.com/", "https://evil.com/python.org"]:
            self.assertEqual(s.redact_links(raw), "[链接已省略]", raw)

    def test_wildcard_allowed_domains_keeps_links_but_still_blocks_risk_words(self):
        s = self.sim(allowed_domains=("*",))
        msg = "参考 https://www.bilibili.com/video/BV1xx 和 zhihu.com/question/1"
        self.assertEqual(s.redact_links(msg), msg)
        plan = s.plan("查一下", msg)
        self.assertTrue(plan.ok)
        self.assertEqual(plan.text, msg)
        # 放行链接的同时，风险词拦截依然生效
        risk_plan = s.plan("hi", "加微信看 https://example.com")
        self.assertFalse(risk_plan.ok)
        self.assertTrue(risk_plan.high_risk)

    def test_risk_word_detection_resists_obfuscation(self):
        s = self.sim()
        self.assertEqual(s.find_risk_word("来加微信吧"), "加微信")
        self.assertEqual(s.find_risk_word("加 微 信"), "加微信")
        self.assertEqual(s.find_risk_word("加\u200b微\u200b信"), "加微信")
        self.assertEqual(s.find_risk_word("请 扫码 领取"), "扫码")
        self.assertEqual(s.find_risk_word("加VX"), "加vx")
        self.assertEqual(s.find_risk_word("加.微.信"), "加微信")
        self.assertEqual(s.find_risk_word("加-v-x"), "加vx")
        self.assertEqual(s.find_risk_word("加ｖｘ"), "加vx")
        self.assertEqual(s.find_risk_word("加ＶＸ"), "加vx")
        self.assertEqual(s.find_risk_word("加，微。信"), "加微信")
        self.assertIsNone(s.find_risk_word("今天天气不错"))

    def test_risk_word_matching_ignores_empty_normalized_words(self):
        s = self.sim(risk_words=("...", "扫码"))
        self.assertIsNone(s.find_risk_word("今天天气不错"))
        self.assertEqual(s.find_risk_word("扫 码"), "扫码")

    def test_risk_word_blocks_plan_and_fires_callback(self):
        calls = []
        s = HumanBehaviorSimulator(rng=StubRng(), on_high_risk=calls.append)
        plan = s.plan("hi", "想赚钱就加微信")
        self.assertFalse(plan.ok)
        self.assertTrue(plan.high_risk)
        self.assertEqual(plan.reason, "risk_word:加微信")
        self.assertEqual(plan.segments, ())
        self.assertEqual(calls, ["risk_word:加微信"])

    def test_risk_word_without_callback_just_blocks(self):
        plan = HumanBehaviorSimulator(rng=StubRng()).plan("hi", "加.微.信")
        self.assertEqual((plan.ok, plan.reason, plan.high_risk), (False, "risk_word:加微信", True))

    def test_empty_reply_is_rejected(self):
        plan = self.sim().plan("hi", "  \n ")
        self.assertEqual((plan.ok, plan.reason), (False, "empty"))

    def test_behavior_config_validation(self):
        bad = [dict(read_cps=0), dict(type_cps=-1), dict(think_range=(3.0, 1.0)),
               dict(think_range=(1.0,)), dict(think_range=(-1.0, 1.0)), dict(jitter_sigma=-1),
               dict(jitter_bound=-0.1), dict(min_delay_s=-1), dict(min_delay_s=10, max_delay_s=5),
               dict(long_text_threshold=0), dict(split_min_chars=-1),
               dict(allowed_domains="example.com"), dict(risk_words="加微信"),
               dict(link_placeholder=None)]
        for kw in bad:
            with self.assertRaises(ValueError, msg=str(kw)):
                BehaviorConfig(**kw)
        BehaviorConfig()  # 默认值合法


# ---------------------------------------------------------------- 分段 / 转图
class SegmentationTest(unittest.TestCase):
    def sim(self, **kw):
        return HumanBehaviorSimulator(rng=StubRng(), **kw)

    def test_short_text_single_segment(self):
        plan = self.sim().plan("你好吗", "你好呀！")
        self.assertTrue(plan.ok)
        self.assertEqual([s.text for s in plan.segments], ["你好呀！"])
        self.assertAlmostEqual(plan.segments[0].delay_s, 3 / 8 + 2.0 + 4 / 4)

    def test_medium_text_splits_into_two_at_sentence_boundary(self):
        text = "甲" * 30 + "。" + "乙" * 30 + "。"
        plan = self.sim().plan("hi", text)
        self.assertEqual([s.text for s in plan.segments], ["甲" * 30 + "。", "乙" * 30 + "。"])
        self.assertAlmostEqual(plan.segments[1].delay_s, 31 / 4)  # 仅打字时间
        self.assertFalse(plan.render_to_image)

    def test_never_more_than_two_segments_and_nothing_lost(self):
        text = "".join(f"第{i}句话内容。" for i in range(1, 9))
        parts = self.sim().split_text(text)
        self.assertEqual(len(parts), 2)
        self.assertEqual("".join(parts), text)

    def test_split_prefers_balanced_halves(self):
        text = "短。" + "长" * 20 + "。" + "长" * 20 + "。"
        parts = self.sim().split_text(text)
        self.assertEqual(parts[0], "短。" + "长" * 20 + "。")

    def test_no_split_for_single_sentence_or_below_min(self):
        s = self.sim()
        self.assertEqual(len(s.split_text("长" * 100 + "。")), 1)
        self.assertEqual(len(s.split_text("好。好。")), 1)

    def test_consecutive_punctuation_not_split_apart(self):
        parts = self.sim().split_text("甲" * 25 + "！！！" + "乙" * 25 + "？？")
        self.assertEqual(parts, ["甲" * 25 + "！！！", "乙" * 25 + "？？"])

    def test_exactly_300_chars_is_not_rendered(self):
        text = "这是一句话。" * 50
        self.assertEqual(len(text), 300)
        plan = self.sim().plan("hi", text)
        self.assertFalse(plan.render_to_image)
        self.assertEqual(len(plan.segments), 2)

    def test_over_300_chars_triggers_render_to_image_with_human_delay(self):
        seen = []
        sim = self.sim(render_to_image_cb=lambda t: seen.append(t) or "IMG")
        text = "这是一句话。" * 51
        plan = sim.plan("hi", text)
        self.assertTrue(plan.ok)
        self.assertTrue(plan.render_to_image)
        self.assertEqual(plan.image, "IMG")
        self.assertEqual(seen, [text])
        self.assertEqual(len(plan.segments), 1)
        self.assertEqual(plan.segments[0].text, text)
        self.assertEqual(plan.segments[0].delay_s, 45.0)  # 2/8 + 2 + 306/4 夹到上限
        self.assertEqual(plan.delay_s, 45.0)

    def test_obfuscated_link_in_plan_is_rejected(self):
        for raw in ["看evil．top吧", "ｅｖｉｌ．ｃｏｍ", "ｈｔｔｐｓ：／／ｅｖｉｌ．ｃｏｍ／ａ"]:
            plan = self.sim().plan("hi", raw)
            self.assertEqual((plan.ok, plan.reason, plan.segments), (False, "obfuscated_link", ()), raw)

    def test_obfuscated_allowed_domain_is_not_rejected(self):
        sim = HumanBehaviorSimulator(BehaviorConfig(allowed_domains=("python.org",)), rng=StubRng())
        plan = sim.plan("hi", "见 ｐｙｔｈｏｎ．ｏｒｇ")
        self.assertTrue(plan.ok)

    def test_image_delay_uses_think_multiplier(self):
        sim = HumanBehaviorSimulator(
            BehaviorConfig(long_text_threshold=10, max_delay_s=1000), rng=StubRng(),
            render_to_image_cb=lambda t: "IMG")
        text = "字" * 20
        base = sim.plan("hi", text, 1.0).segments[0].delay_s
        meal = sim.plan("hi", text, 1.5).segments[0].delay_s
        self.assertAlmostEqual(base, 2 / 8 + 2.0 + 20 / 4)
        self.assertAlmostEqual(meal - base, 1.0)

    def test_long_text_without_callback_is_image_unavailable(self):
        plan = self.sim().plan("hi", "字" * 301)
        self.assertEqual((plan.ok, plan.reason, plan.segments), (False, "image_unavailable", ()))
        self.assertFalse(plan.render_to_image)

    def test_long_text_callback_failure_is_image_unavailable(self):
        def boom(text):
            raise RuntimeError("render failed")

        for cb in (boom, lambda t: None):
            plan = self.sim(render_to_image_cb=cb).plan("hi", "字" * 301)
            self.assertEqual((plan.ok, plan.reason), (False, "image_unavailable"))

    def test_length_counted_after_redaction(self):
        long_url = "https://evil.com/" + "a" * 400
        plan = self.sim().plan("hi", "看这个 " + long_url)
        self.assertFalse(plan.render_to_image)
        self.assertEqual(plan.text, "看这个 [链接已省略]")

    def test_think_multiplier_reaches_first_segment_only(self):
        s = self.sim()
        base = s.plan("hi", "甲" * 30 + "。" + "乙" * 30 + "。", 1.0).segments
        meal = s.plan("hi", "甲" * 30 + "。" + "乙" * 30 + "。", 1.5).segments
        self.assertAlmostEqual(meal[0].delay_s - base[0].delay_s, 1.0)
        self.assertAlmostEqual(meal[1].delay_s, base[1].delay_s)


# ---------------------------------------------------------------- {{SEG}} 主动分段标记
class SegMarkerTest(unittest.TestCase):
    def sim(self, **kw):
        cfg = kw.pop("cfg", {})
        return HumanBehaviorSimulator(BehaviorConfig(**cfg), rng=StubRng(), **kw)

    def texts(self, plan):
        return [s.text for s in plan.segments]

    def test_seg_marker_hard_splits_into_segments(self):
        plan = self.sim().plan("hi", "第一句{{SEG}}第二句")
        self.assertTrue(plan.ok)
        self.assertEqual(self.texts(plan), ["第一句", "第二句"])
        self.assertEqual(plan.text, "第一句\n第二句")
        self.assertGreater(plan.segments[0].delay_s, 0)

    def test_marker_tolerates_spaces_case_and_surrounding_whitespace(self):
        plan = self.sim().plan("hi", "甲 \n{{ seg }}\n 乙{{SEG}}丙")
        self.assertEqual(self.texts(plan), ["甲", "乙", "丙"])

    def test_at_most_three_segments_extras_merge_into_third(self):
        plan = self.sim().plan("hi", "一{{SEG}}二{{SEG}}三{{SEG}}四{{SEG}}五")
        self.assertEqual(self.texts(plan), ["一", "二", "三\n四\n五"])

    def test_empty_segments_are_dropped(self):
        plan = self.sim().plan("hi", "{{SEG}}甲{{SEG}}{{SEG}} {{SEG}}乙{{SEG}}")
        self.assertEqual(self.texts(plan), ["甲", "乙"])
        self.assertEqual(self.sim().plan("hi", "{{SEG}}{{SEG}}").reason, "empty")

    def test_stray_and_unclosed_markers_are_stripped_and_never_sent(self):
        sim = self.sim()
        self.assertEqual(self.texts(sim.plan("hi", "你好{{NOTE: x}}世界")), ["你好世界"])
        self.assertEqual(self.texts(sim.plan("hi", "你好{{SEG")), ["你好"])            # 结尾被截断的 {{SEG
        self.assertEqual(self.texts(sim.plan("hi", "你好{{FO")), ["你好"])             # 未闭合
        self.assertEqual(self.texts(sim.plan("hi", "你好{{SEG}世界")), ["你好", "世界"])  # 单花括号残缺
        self.assertEqual(self.texts(sim.plan("hi", "甲{{SEGMENT}}乙")), ["甲乙"])       # 不是 SEG，按普通标记清除
        self.assertEqual(self.texts(sim.plan("hi", "甲{{SEG}}乙{{TAIL")), ["甲", "乙"])
        for seg in sim.plan("hi", "a{{X}}b{{SEG}}c{{").segments:
            self.assertNotIn("{{", seg.text)
            self.assertNotIn("}}", seg.text)

    def test_split_disabled_still_strips_marker_without_splitting(self):
        sim = self.sim(cfg={"split_enabled": False})
        plan = sim.plan("hi", "第一句{{SEG}}第二句{{SEG}}第三句")
        self.assertEqual(self.texts(plan), ["第一句\n第二句\n第三句"])
        self.assertNotIn("{{", plan.segments[0].text)
        self.assertEqual(sim.split_text("甲{{SEG}}乙"), ["甲\n乙"])

    def test_inner_long_sentence_split_is_kept_per_segment(self):
        a = "甲" * 30 + "。" + "乙" * 30 + "。"
        plan = self.sim().plan("hi", a + "{{SEG}}短句")
        self.assertEqual(self.texts(plan), ["甲" * 30 + "。", "乙" * 30 + "。", "短句"])
        self.assertAlmostEqual(plan.segments[1].delay_s, 31 / 4)

    def test_total_segments_are_capped(self):
        a = "甲" * 30 + "。" + "乙" * 30 + "。"
        plan = self.sim().plan("hi", f"{a}{{{{SEG}}}}{a}{{{{SEG}}}}{a}")
        self.assertEqual(len(plan.segments), 4)                         # 上限 4，而不是 6
        joined = "".join(self.texts(plan))
        self.assertEqual(joined, a * 3)                                 # 一个字也不丢

    def test_split_text_api_handles_markers(self):
        s = self.sim()
        self.assertEqual(s.split_text("甲{{SEG}}乙"), ["甲", "乙"])
        self.assertEqual(s.split_text("{{SEG}}"), [""])
        self.assertEqual(s.split_text("普通文本"), ["普通文本"])
        self.assertEqual(s.split_hard_segments("甲{{SEG}}乙{{SEG}}丙{{SEG}}丁"), ["甲", "乙", "丙\n丁"])

    def test_no_marker_behaviour_is_unchanged(self):
        s = self.sim()
        text = "甲" * 30 + "。" + "乙" * 30 + "。"
        self.assertEqual(s.split_text(text), ["甲" * 30 + "。", "乙" * 30 + "。"])
        self.assertEqual(self.texts(s.plan("hi", "你好呀！")), ["你好呀！"])

    def test_risk_word_cannot_hide_behind_seg_marker(self):
        reasons = []
        sim = self.sim(on_high_risk=reasons.append)
        for raw in ("来加{{SEG}}微信聊", "加{{ SEG }}我微信", "扫{{SEG}}码"):
            plan = sim.plan("hi", raw)
            self.assertFalse(plan.ok, raw)
            self.assertTrue(plan.high_risk, raw)
        self.assertEqual(len(reasons), 3)

    def test_blocked_link_cannot_be_assembled_across_segments_or_hidden_by_marker(self):
        sim = self.sim()
        plan = sim.plan("hi", "看 https://evil.com/a{{SEG}}好吗")
        self.assertEqual(self.texts(plan), ["看 [链接已省略]", "好吗"])
        self.assertEqual(sim.plan("hi", "ｅｖｉｌ．ｃｏｍ{{SEG}}x").reason, "obfuscated_link")

    def test_long_text_with_markers_renders_image_without_markers(self):
        seen = []
        sim = self.sim(render_to_image_cb=lambda t: seen.append(t) or "IMG")
        text = "这是一句话。" * 30 + "{{SEG}}" + "这是一句话。" * 30
        plan = sim.plan("hi", text)
        self.assertTrue(plan.render_to_image)
        self.assertEqual(len(seen), 1)
        self.assertNotIn("{{", seen[0])
        self.assertEqual(len(plan.segments), 1)


# ---------------------------------------------------------------- RPA 发送器
class FakeWeChat:
    """模拟单一前台窗口：switch 改变 title，send 记录消息实际去向。"""

    def __init__(self, switch_latency=0.0, send_latency=0.0):
        self.title = ""
        self.sent = []
        self.switch_calls = []
        self.switch_latency, self.send_latency = switch_latency, send_latency

    def switch(self, t):
        self.switch_calls.append(t)
        time.sleep(self.switch_latency)
        self.title = t

    def verify(self):
        return self.title

    def send(self, text):
        time.sleep(self.send_latency)
        self.sent.append((self.title, text))


def make_dispatcher(wx, verify=None, **kw):
    kw.setdefault("lock", threading.Lock())
    kw.setdefault("sleep", lambda s: None)
    kw.setdefault("settle_s", 0)
    return SafeRPADispatcher(wx.switch, wx.send, verify or wx.verify, **kw)


def scripted(values):
    it = iter(values)
    return lambda: next(it)


class SafeRPADispatcherTest(unittest.TestCase):
    def test_happy_path(self):
        wx = FakeWeChat()
        r = make_dispatcher(wx).send("目标群", "hello")
        self.assertTrue(r.ok)
        self.assertEqual(r.attempts, 1)
        self.assertEqual(wx.sent, [("目标群", "hello")])

    def test_wrong_window_never_sends(self):
        wx = FakeWeChat()
        r = make_dispatcher(wx, verify=lambda: "别的群", max_switch_retries=2).send("目标群", "secret")
        self.assertEqual((r.ok, r.reason, r.attempts), (False, "window_mismatch", 3))
        self.assertEqual(wx.sent, [])
        self.assertEqual(len(wx.switch_calls), 3)

    def test_retry_switch_then_succeed(self):
        wx = FakeWeChat()
        r = make_dispatcher(wx, verify=scripted(["别的群", "目标群", "目标群"])).send("目标群", "hi")
        self.assertEqual((r.ok, r.attempts), (True, 2))
        self.assertEqual(len(wx.sent), 1)

    def test_focus_jump_between_checks_is_caught_by_second_verification(self):
        wx = FakeWeChat()
        r = make_dispatcher(wx, verify=scripted(["目标群", "弹窗通知"])).send("目标群", "hi")
        self.assertEqual((r.ok, r.reason), (False, "window_changed"))
        self.assertEqual(wx.sent, [])

    def test_member_count_suffix_is_ignored_but_other_names_rejected(self):
        for shown in ["测试群(23)", "测试群（23）", " 测试群 (5) "]:
            wx = FakeWeChat()
            self.assertTrue(make_dispatcher(wx, verify=lambda s=shown: s).send("测试群", "x").ok, shown)
        for shown in ["测试群2", "测试群B(3)", "测试群(abc)", "测试群(1)(2)x", "", None]:
            wx = FakeWeChat()
            r = make_dispatcher(wx, verify=lambda s=shown: s).send("测试群", "x")
            self.assertEqual(r.reason, "window_mismatch", repr(shown))
            self.assertEqual(wx.sent, [])

    def test_title_matches_does_not_strip_target_own_number(self):
        self.assertFalse(_title_matches("项目群(1)", "项目群(2)"))
        self.assertFalse(_title_matches("项目群(2)", "项目群(1)"))
        self.assertFalse(_title_matches("项目群(1)", "项目群"))
        self.assertTrue(_title_matches("项目群(1)", "项目群(1)"))
        self.assertTrue(_title_matches("项目群(1)", "项目群(1)(23)"))
        self.assertTrue(_title_matches("项目群", "项目群(1)"))
        self.assertTrue(_title_matches("项目群", "项目群（12）"))
        self.assertTrue(_title_matches("Team A", "team  a (3)"))
        self.assertFalse(_title_matches("项目群", "项目群 2"))
        self.assertFalse(_title_matches("", ""))
        self.assertFalse(_title_matches("项目群", ""))
        self.assertFalse(_title_matches("项目群", None))

    def test_same_name_with_number_groups_never_cross_send(self):
        wx = FakeWeChat()
        r = make_dispatcher(wx, verify=lambda: "项目群(2)").send("项目群(1)", "secret")
        self.assertEqual((r.ok, r.reason), (False, "window_mismatch"))
        self.assertEqual(wx.sent, [])

    def test_verify_exception_fails_closed(self):
        def boom():
            raise RuntimeError("uia gone")

        wx = FakeWeChat()
        r = make_dispatcher(wx, verify=boom).send("目标群", "x")
        self.assertEqual((r.ok, r.reason), (False, "window_mismatch"))
        self.assertIn("uia gone", r.error)
        self.assertEqual(wx.sent, [])

    def test_switch_exception_is_retried_then_fails_with_backoff(self):
        wx = FakeWeChat()
        sleeps = []

        def bad_switch(t):
            raise OSError("no window")

        d = SafeRPADispatcher(bad_switch, wx.send, wx.verify, lock=threading.Lock(),
                              sleep=sleeps.append, settle_s=0.3, max_switch_retries=1)
        r = d.send("目标群", "x")
        self.assertEqual((r.ok, r.reason, r.attempts), (False, "window_mismatch", 2))
        self.assertIn("no window", r.error)
        self.assertEqual(sleeps, [0.3, 0.3])  # 每次切换异常后都退避

    def test_send_exception_reported_and_lock_released(self):
        wx = FakeWeChat()
        lock = threading.Lock()
        fail = {"on": True}

        def flaky_send(text):
            if fail["on"]:
                raise RuntimeError("paste failed")
            wx.send(text)

        d = SafeRPADispatcher(wx.switch, flaky_send, wx.verify, lock=lock, sleep=lambda s: None)
        r = d.send("g", "x")
        self.assertEqual((r.ok, r.reason), (False, "send_error"))
        self.assertFalse(lock.locked())
        fail["on"] = False
        self.assertTrue(d.send("g", "y").ok)

    def test_lock_timeout_does_nothing(self):
        wx = FakeWeChat()
        lock = threading.Lock()
        lock.acquire()
        r = make_dispatcher(wx, lock=lock, lock_timeout_s=0.05).send("g", "x")
        self.assertEqual((r.ok, r.reason), (False, "lock_timeout"))
        self.assertEqual(wx.switch_calls, [])
        lock.release()

    def test_empty_inputs_rejected(self):
        wx = FakeWeChat()
        d = make_dispatcher(wx)
        self.assertEqual(d.send("  ", "x").reason, "empty_target")
        self.assertEqual(d.send("g", "  ").reason, "empty_text")
        self.assertEqual(wx.switch_calls, [])

    def test_concurrent_sends_never_cross_groups(self):
        wx = FakeWeChat(switch_latency=0.01, send_latency=0.005)
        # 两个分发器共用默认的进程级全局锁
        dispatchers = [SafeRPADispatcher(wx.switch, wx.send, wx.verify) for _ in range(2)]
        self.assertIs(dispatchers[0]._lock, dispatchers[1]._lock)
        self.assertIs(dispatchers[0]._lock, _GLOBAL_RPA_LOCK)

        results = [None] * 8
        barrier = threading.Barrier(8)

        def worker(i):
            barrier.wait()
            results[i] = dispatchers[i % 2].send(f"群{i}", f"msg{i}")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]

        self.assertTrue(all(r.ok for r in results), results)
        self.assertEqual(len(wx.sent), 8)
        for title, text in wx.sent:  # 每条消息都落在它预期的群
            self.assertEqual(text, "msg" + title[1:])


# ---------------------------------------------------------------- 组件联动
class IntegrationTest(unittest.TestCase):
    def test_risk_word_in_reply_blocks_reply_but_does_not_trip_limiter(self):
        lim, _ = make_limiter()
        alerts = []
        sim = HumanBehaviorSimulator(rng=StubRng(), on_high_risk=alerts.append)
        self.assertTrue(lim.check("g", "u1").allowed)
        self.assertFalse(sim.plan("hi", "扫码领红包").ok)
        self.assertEqual(alerts, ["risk_word:扫码"])
        self.assertEqual(lim.circuit_remaining_s(), 0.0)
        self.assertTrue(lim.check("g", "u2").allowed)

    def test_explicitly_bound_callback_still_trips_breaker(self):
        lim, clock = make_limiter()
        sim = HumanBehaviorSimulator(rng=StubRng(), on_high_risk=lim.report_high_risk)
        self.assertFalse(sim.plan("hi", "扫码领红包").ok)
        self.assertEqual(lim.check("g", "u2").reason, "circuit_open")
        clock.advance(1800)
        self.assertTrue(lim.check("g", "u2").allowed)

    def test_full_pipeline(self):
        lim, _ = make_limiter(ts(12, 0), group_burst=3, group_per_minute=0.001)  # 饭点
        sim = HumanBehaviorSimulator(rng=StubRng())
        wx = FakeWeChat()
        rpa = make_dispatcher(wx)
        plan = sim.plan("你好", "甲" * 30 + "。" + "乙" * 30 + "。 详见 https://evil.com",
                        lim.think_multiplier())
        self.assertEqual(len(plan.segments), 2)
        d = lim.check("g", "u", cost=len(plan.segments))
        self.assertTrue(d.allowed)
        for seg in plan.segments:
            self.assertTrue(rpa.send("目标群", seg.text).ok)
        self.assertEqual(len(wx.sent), 2)
        self.assertNotIn("evil.com", "".join(t for _, t in wx.sent))
        # 两条消息已扣 2 个令牌，只剩 1 个
        self.assertTrue(lim.check("g", "v", cost=1).allowed)
        self.assertEqual(lim.check("g", "w", cost=1).reason, "group_bucket")

    def test_quiet_mode_off_and_update_config_preserves_quota_and_breaker(self):
        lim, clock = make_limiter(ts(2, 0), quiet_mode="off", daily_quota=2, group_burst=5)
        self.assertTrue(lim.check("g", "u1").allowed)
        # 热更新配额但不重置当日已用次数
        lim.update_config(LimiterConfig(quiet_mode="off", daily_quota=2, group_burst=5, group_per_minute=4.0))
        self.assertTrue(lim.check("g", "u2").allowed)
        self.assertEqual(lim.check("g", "u3").reason, "daily_quota")
        # 熔断状态同样保留
        lim.report_high_risk("notice")
        lim.update_config(LimiterConfig(quiet_mode="off", daily_quota=100, group_burst=5))
        self.assertEqual(lim.check("g", "u4").reason, "circuit_open")

    def test_behavior_toggles_split_t2i_and_risk(self):
        long_text = "第一句内容。" * 20 + "第二句内容。" * 20
        # 关闭分段与长文转图、关闭风险词拦截
        sim = HumanBehaviorSimulator(
            BehaviorConfig(
                long_text_threshold=50,
                t2i_enabled=False,
                split_enabled=False,
                split_min_chars=10,
                risk_check_enabled=False,
            ),
            rng=StubRng(),
        )
        p1 = sim.plan("hi", long_text)
        self.assertTrue(p1.ok)
        self.assertFalse(p1.render_to_image)
        self.assertEqual(len(p1.segments), 1)
        p2 = sim.plan("hi", "扫码领红包")
        self.assertTrue(p2.ok)


if __name__ == "__main__":
    unittest.main(verbosity=2)
