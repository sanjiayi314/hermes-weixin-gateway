import asyncio
import contextlib
import copy
import json
import os
import random
import re
import struct
import time
import unittest
from datetime import datetime, time as dtime

from wechat_safe_guard import (
    AntiBanRateLimiter, HumanBehaviorSimulator, SendResult, _title_matches,
)
import wechat_onebot_bridge as bridge_mod
from wechat_onebot_bridge import (
    ChatItem, OneBotWSBridge, Rect, WeChatSingleWindowDriver, WindowInfo, WindowMessageTracker,
    build_behavior_config, build_hdrop, build_limiter_config, extract_mention, extract_mention_with_name,
    first_at_user, group_id_for_title, is_own_bubble, load_config, message_to_text, parse_message,
    render_text_to_png, split_sender, split_wechat_quote, tail_diff, user_id_for_name,
)

HERE = os.path.dirname(os.path.abspath(__file__))
NAMES = ["哈基米"]
SELF_ID = 100001

# 测试专用的固定设置：不读真 config.json，免得线上调参把测试搞坏
TEST_CONFIG = {
    "astrbot_ws_url": "ws://127.0.0.1:6199/ws",
    "bot_self_id": SELF_ID,
    "bot_names": list(NAMES),
    "allowed_groups": [],
    "poll_interval_s": 0.8,
    "limiter": {
        "quiet_start": "01:00", "quiet_end": "07:30", "quiet_mode": "silent",
        "user_cooldown_s": 20.0, "group_burst": 3, "group_per_minute": 4.0,
        "group_per_hour": 50, "daily_quota": 400,
    },
    "behavior": {
        "read_cps": 8.0, "type_cps": 4.5, "think_range": [1.2, 3.0], "min_delay_s": 1.5,
        "max_delay_s": 30.0, "long_text_threshold": 300, "split_min_chars": 45,
        "allowed_domains": ["github.com", "python.org"],
    },
}


def ts(h, m=0, day=5):
    """2026-11-<day> h:m 的本地 epoch 秒。14:00 既非夜间也非饭点。"""
    return datetime(2026, 11, day, h, m).timestamp()


class FakeClock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


# ======================================================================
# 一、@ 触发提取
# ======================================================================
class ExtractMentionTest(unittest.TestCase):
    def check(self, raw, expected, names=NAMES):
        self.assertEqual(extract_mention(raw, names), expected, repr(raw))

    def test_separators_after_mention(self):
        self.check("@哈基米\u2005你好", "你好")          # 微信 \u2005 四分之一空格
        self.check("@哈基米 你好", "你好")               # 普通空格
        self.check("@哈基米\u2005\u2005 你好", "你好")   # 混合多个空白
        self.check("@哈基米\n你好", "你好")              # 换行
        self.check("@哈基米你好", "你好")                # 直接紧接正文
        self.check("@哈基米，你好", "你好")              # 标点
        self.check("@哈基米: 你好", "你好")

    def test_end_of_line_gives_empty_prompt(self):
        self.check("@哈基米", "")
        self.check("@哈基米\u2005", "")

    def test_sender_prefix_is_dropped(self):
        self.check("张三: @哈基米 你好", "你好")
        self.check("张三：@哈基米\u2005你好", "你好")
        self.check("张三:\n@哈基米 你好", "你好")

    def test_mention_in_the_middle_keeps_surrounding_text(self):
        self.check("你好@哈基米帮我查一下", "你好 帮我查一下")
        self.check("帮我 @哈基米\u2005算一下 1+1", "帮我 算一下 1+1")

    def test_no_mention(self):
        self.check("你好", None)
        self.check("哈基米 你好", None)          # 没有 @
        self.check("@别人 你好", None)
        self.check("", None)
        self.check("@哈基米", None, names=[])
        self.check("@哈基米", None, names=["", "  "])

    def test_fullwidth_at_and_multiple_names(self):
        self.check("＠哈基米 你好", "你好")
        self.check("@小米 在吗", "在吗", names=["哈基米", "小米"])
        self.check("@哈基米 @小米 在吗", "在吗", names=["哈基米", "小米"])

    def test_longest_name_wins(self):
        self.check("@哈基米 你好", "你好", names=["哈基", "哈基米"])

    def test_ascii_name_boundary(self):
        self.check("@Bot hi", "hi", names=["Bot"])
        self.check("@bot hi", "hi", names=["Bot"])         # 不区分大小写
        self.check("@Bobby hi", None, names=["Bot"])
        self.check("@Bot2 hi", None, names=["Bot"])
        self.check("@Bot你好", "你好", names=["Bot"])
        self.check("a@Bot hi", None, names=["Bot"])        # 邮箱形态

    def test_regex_special_chars_in_name(self):
        self.check("@a.b+c 你好", "你好", names=["a.b+c"])
        self.check("@aXb+c 你好", None, names=["a.b+c"])

    def test_split_sender(self):
        self.assertEqual(split_sender("张三: @哈基米 你好"), ("张三", "@哈基米 你好"))
        self.assertEqual(split_sender("@哈基米 你好"), ("", "@哈基米 你好"))
        self.assertEqual(split_sender("纯文本"), ("", "纯文本"))


# ======================================================================
# 二、尾部序列差分 + 防自回环
# ======================================================================
class TailDiffTest(unittest.TestCase):
    def test_pure_function(self):
        self.assertEqual(tail_diff(["a", "b"], ["a", "b", "c"]), ["c"])
        self.assertEqual(tail_diff(["a", "b", "c"], ["b", "c", "d", "e"]), ["d", "e"])
        self.assertEqual(tail_diff(["a", "b"], ["a", "b"]), [])
        self.assertEqual(tail_diff(["a"], ["a", "a"]), ["a"])      # 相同内容重复发送
        self.assertEqual(tail_diff(["a", "b"], ["x", "y"]), [])    # 对不上
        self.assertEqual(tail_diff([], ["a"]), [])


class TrackerDiffTest(unittest.TestCase):
    def test_first_sight_is_silent_baseline(self):
        t = WindowMessageTracker()
        self.assertEqual(t.update(1, ["旧1", "旧2 @哈基米 历史"]), [])
        self.assertEqual(t.update(1, ["旧1", "旧2 @哈基米 历史"]), [])
        self.assertEqual(t.update(1, ["旧1", "旧2 @哈基米 历史", "新"]), ["新"])

    def test_same_mention_twice_is_detected_both_times(self):
        """旧 md5 集合方案的致命 Bug：隔几条消息再发一次相同内容会被当成旧消息。"""
        t = WindowMessageTracker()
        t.update(1, ["张三: 早"])
        self.assertEqual(t.update(1, ["张三: 早", "张三: @哈基米 你好"]), ["张三: @哈基米 你好"])
        msgs = ["张三: 早", "张三: @哈基米 你好", "李四: 哈哈"]
        self.assertEqual(t.update(1, msgs), ["李四: 哈哈"])
        msgs = msgs + ["张三: @哈基米 你好"]
        self.assertEqual(t.update(1, msgs), ["张三: @哈基米 你好"])

    def test_back_to_back_identical_messages(self):
        t = WindowMessageTracker()
        t.update(1, ["x"])
        self.assertEqual(t.update(1, ["x", "@哈基米 你好"]), ["@哈基米 你好"])
        self.assertEqual(t.update(1, ["x", "@哈基米 你好", "@哈基米 你好"]), ["@哈基米 你好"])

    def test_burst_of_several_new_messages(self):
        t = WindowMessageTracker()
        t.update(1, ["a", "b"])
        self.assertEqual(t.update(1, ["a", "b", "c", "d", "e"]), ["c", "d", "e"])

    def test_virtualized_list_scrolls_old_items_off_the_top(self):
        t = WindowMessageTracker()
        t.update(1, ["1", "2", "3"])
        self.assertEqual(t.update(1, ["2", "3", "4"]), ["4"])
        self.assertEqual(t.update(1, ["3", "4", "5", "6"]), ["5", "6"])

    def test_scrolling_up_then_down_does_not_replay_history(self):
        t = WindowMessageTracker()
        t.update(1, ["3", "4", "5"])
        self.assertEqual(t.update(1, ["1", "2", "3"]), [])           # 向上翻
        self.assertEqual(t.update(1, ["3", "4", "5", "6"]), ["6"])   # 回到底部，只有 6 是新的

    def test_scrolling_far_up_does_not_replay_history(self):
        t = WindowMessageTracker()
        t.update(1, [str(i) for i in range(10, 20)])
        t.update(1, [str(i) for i in range(10, 21)])                 # 时间线 10..20
        self.assertEqual(t.update(1, ["12", "13", "14"]), [])        # 翻到中间
        self.assertEqual(t.update(1, [str(i) for i in range(18, 23)]), ["21", "22"])

    def test_unrelated_list_rebases_and_recovers_unseen_tail_without_replaying_history(self):
        t = WindowMessageTracker()
        t.update(1, ["a", "b"])
        # 完全无关的新列表：重建基线，但把不在旧基线里的末尾消息作为「恢复消息」吐出（带标记，且有上限）
        self.assertEqual(t.update(1, ["x", "y", "@哈基米 z"]), ["x", "y", "@哈基米 z"])
        self.assertTrue(all(t.pop_recovered(1, r) for r in ("x", "y", "@哈基米 z")))
        self.assertEqual(t.unaligned_count, 1)
        # 基线已前进：之后只出新增
        self.assertEqual(t.update(1, ["x", "y", "@哈基米 z", "w"]), ["w"])
        self.assertFalse(t.pop_recovered(1, "w"))

    def test_transient_empty_read_keeps_baseline(self):
        t = WindowMessageTracker()
        t.update(1, ["a", "b"])
        self.assertEqual(t.update(1, []), [])
        self.assertEqual(t.update(1, ["a", "b", "c"]), ["c"])

    def test_empty_first_read_does_not_create_baseline(self):
        t = WindowMessageTracker()
        self.assertEqual(t.update(1, []), [])
        self.assertEqual(t.update(1, ["历史1", "历史2"]), [])        # 加载完成后的历史不能被当成新消息

    def test_windows_are_tracked_independently(self):
        t = WindowMessageTracker()
        t.update(1, ["a"])
        t.update(2, ["a"])
        self.assertEqual(t.update(1, ["a", "b"]), ["b"])
        self.assertEqual(t.update(2, ["a"]), [])

    def test_recall_near_tail_preserves_new_at_message(self):
        t = WindowMessageTracker()
        t.update(1, [ChatItem("m1", sender="a"), ChatItem("m2", sender="b"), ChatItem("bot1", is_own=True), ChatItem("bot2", is_own=True)])
        # 撤回 bot1, bot2 后紧接新消息 @哈基米 人呢
        self.assertEqual(
            t.update(1, [ChatItem("m1", sender="a"), ChatItem("m2", sender="b"), ChatItem("@哈基米\u2005人呢", sender="owner")]),
            ["owner: @哈基米\u2005人呢"],
        )
        # 仅撤回而不发新消息，下一轮再发 @ 也不应被吞
        t2 = WindowMessageTracker()
        t2.update(1, ["a", "b", "c", "d"])
        self.assertEqual(t2.update(1, ["a", "b", "c"]), [])
        self.assertEqual(t2.update(1, ["a", "b", "c", "@哈基米\u2005在吗"]), ["@哈基米\u2005在吗"])

    def test_recall_in_middle_with_top_scroll_preserves_new_message(self):
        t = WindowMessageTracker()
        t.update(1, ["1", "2", "3", "4", "5", "6"])
        # 顶部 1 滚出，中间 5 被撤回，底部新增 7
        self.assertEqual(t.update(1, ["2", "3", "4", "6", "7"]), ["7"])
        # 再来 8，已恢复严密对齐
        self.assertEqual(t.update(1, ["3", "4", "6", "7", "8"]), ["8"])

    def test_retain_forgets_closed_windows(self):
        t = WindowMessageTracker(retain_grace_s=0)   # 宽限期为 0：缺席一轮即清理（旧行为）
        t.update(1, ["a"])
        t.retain([])
        self.assertEqual(t.update(1, ["a", "b"]), [])                # 重新出现 -> 重新建立基线

    def test_history_is_capped(self):
        t = WindowMessageTracker(max_history=5)
        t.update(1, ["0"])
        for i in range(1, 30):
            t.update(1, [str(i - 1), str(i)])
        self.assertLessEqual(len(t._prev[1]), 5)


class SelfLoopTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(ts(14))
        self.t = WindowMessageTracker(self_sent_ttl_s=60, clock=self.clock)
        self.t.update(1, ["a"])

    def test_registered_text_is_skipped(self):
        self.t.register_self_sent("你好呀")
        self.assertEqual(self.t.update(1, ["a", "你好呀"]), [])

    def test_matching_ignores_whitespace_width_and_case(self):
        self.t.register_self_sent("Hello  World，你好")
        self.assertEqual(self.t.update(1, ["a", "ＨＥＬＬＯ\u2005World,你好"]), [])

    def test_sender_prefix_on_own_bubble(self):
        self.t.register_self_sent("你好呀")
        self.assertEqual(self.t.update(1, ["a", "我: 你好呀"]), [])

    def test_registration_is_consumed_once(self):
        self.t.register_self_sent("好的")
        self.assertEqual(self.t.update(1, ["a", "好的", "好的"]), ["好的"])

    def test_registration_expires(self):
        self.t.register_self_sent("好的")
        self.clock.advance(61)
        self.assertEqual(self.t.update(1, ["a", "好的"]), ["好的"])

    def test_registration_not_matched_early_does_not_hide_other_text(self):
        self.t.register_self_sent("好的")
        self.assertEqual(self.t.update(1, ["a", "张三: @哈基米 你好"]), ["张三: @哈基米 你好"])

    def test_own_reply_that_mentions_the_bot_does_not_loop(self):
        reply = "@哈基米 复读机"
        self.t.register_self_sent(reply)
        new = self.t.update(1, ["a", reply])
        self.assertEqual(new, [])

    def test_right_side_bubble_is_skipped_even_if_unregistered(self):
        new = self.t.update(1, ["a", ChatItem("@哈基米 我自己发的", True), ChatItem("张三: @哈基米 你好", False)])
        self.assertEqual(new, ["张三: @哈基米 你好"])

    def test_own_bubble_still_advances_the_baseline(self):
        self.t.update(1, ["a", ChatItem("mine", True)])
        self.assertEqual(self.t.update(1, ["a", ChatItem("mine", True), "b"]), ["b"])

    def test_is_own_bubble_geometry(self):
        lst = Rect(100, 0, 1100, 800)                                # 宽 1000，阈值 250
        self.assertFalse(is_own_bubble(Rect(110, 0, 400, 30), lst))
        self.assertFalse(is_own_bubble(Rect(350, 0, 600, 30), lst))  # 刚好 250，不算
        self.assertTrue(is_own_bubble(Rect(351, 0, 900, 30), lst))
        self.assertTrue(is_own_bubble(Rect(700, 0, 1090, 30), lst))
        self.assertFalse(is_own_bubble(None, lst))
        self.assertFalse(is_own_bubble(Rect(700, 0, 900, 30), Rect(0, 0, 0, 0)))


# ======================================================================
# 三、OneBot v11 消息解析
# ======================================================================
class ParseMessageTest(unittest.TestCase):
    def test_plain_string(self):
        self.assertEqual(parse_message("你好"), [{"type": "text", "data": {"text": "你好"}}])

    def test_cq_string(self):
        segs = parse_message("[CQ:at,qq=42] 你好[CQ:face,id=1]")
        self.assertEqual([s["type"] for s in segs], ["at", "text", "face"])
        self.assertEqual(segs[0]["data"], {"qq": "42"})
        self.assertEqual(message_to_text(segs), " 你好")
        self.assertEqual(first_at_user(segs), 42)

    def test_cq_escapes(self):
        segs = parse_message("a&#91;b&#93;c&amp;d&#44;e")
        self.assertEqual(message_to_text(segs), "a[b]c&d,e")
        segs = parse_message("[CQ:image,file=http://x/a.png?a=1&amp;b=2]")
        self.assertEqual(segs[0]["data"]["file"], "http://x/a.png?a=1&b=2")

    def test_array_format(self):
        msg = [{"type": "at", "data": {"qq": "7"}}, {"type": "text", "data": {"text": "你好"}},
               {"type": "image", "data": {"file": "x"}}, {"type": "text", "data": {"text": "世界"}}]
        segs = parse_message(msg)
        self.assertEqual(message_to_text(segs), "你好世界")
        self.assertEqual(first_at_user(segs), 7)

    def test_array_text_is_not_unescaped(self):
        self.assertEqual(message_to_text(parse_message([{"type": "text", "data": {"text": "&amp;"}}])), "&amp;")

    def test_single_dict_and_garbage(self):
        self.assertEqual(message_to_text(parse_message({"type": "text", "data": {"text": "x"}})), "x")
        self.assertEqual(parse_message(None), [])
        self.assertEqual(parse_message(123), [])
        self.assertEqual(parse_message([{"nope": 1}, 5]), [])

    def test_at_all_is_never_sent(self):
        segs = parse_message("[CQ:at,qq=all] 大家好")
        self.assertEqual(message_to_text(segs), " 大家好")
        self.assertIsNone(first_at_user(segs))


# ======================================================================
# 四、长文转图片 / CF_HDROP
# ======================================================================
class RenderTest(unittest.TestCase):
    def test_renders_valid_png_and_wraps(self):
        from PIL import Image
        short = render_text_to_png("你好")
        long = render_text_to_png("这是一段很长的中文文本。" * 60 + "\n第二段\n\n第四段")
        try:
            self.assertTrue(short.endswith(".png") and long.endswith(".png"))
            with open(long, "rb") as f:
                self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
            with Image.open(short) as a, Image.open(long) as b:
                self.assertEqual(a.size[0], 800)
                self.assertEqual(b.size[0], 800)
                self.assertGreater(b.size[1], a.size[1] * 5)         # 自动换行 -> 高度增长
                self.assertEqual(b.convert("RGB").getpixel((0, 0)), (255, 255, 255))
                self.assertIsNotNone(b.convert("L").point(lambda v: 255 if v < 100 else 0).getbbox())  # 有黑字
        finally:
            os.remove(short)
            os.remove(long)

    def test_every_call_makes_a_distinct_file(self):
        a, b = render_text_to_png("x"), render_text_to_png("x")
        try:
            self.assertNotEqual(a, b)
        finally:
            os.remove(a)
            os.remove(b)

    def test_build_hdrop_layout(self):
        data = build_hdrop(["a.png", "b dir/c.png"])
        pfiles, x, y, nc, wide = struct.unpack("<IiiII", data[:20])
        self.assertEqual((pfiles, x, y, nc, wide), (20, 0, 0, 0, 1))
        names = data[20:].decode("utf-16-le")
        self.assertTrue(names.endswith("\0\0"))
        self.assertEqual(names[:-2].split("\0"), [os.path.abspath("a.png"), os.path.abspath("b dir/c.png")])


# ======================================================================
# 五、源码约束与配置
# ======================================================================
class SourceAndConfigTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(HERE, "wechat_onebot_bridge.py"), encoding="utf-8") as f:
            self.src = f.read()

    def test_desktop_fix_is_at_the_very_top(self):
        self.assertTrue(self.src.startswith(
            'import ctypes\ntry:\n    _user32 = ctypes.windll.user32\n'
            '    _hdesk = _user32.OpenDesktopW("default", 0, False, 0x1FF)\n'
            '    if _hdesk:\n        _user32.SetThreadDesktop(_hdesk)\nexcept Exception:\n    pass\n'))
        pos = self.src.index("SetThreadDesktop(_hdesk)")
        for later in ("import uiautomation", "import win32", "import comtypes", "from wechat_safe_guard"):
            idx = self.src.find(later)
            self.assertTrue(idx == -1 or idx > pos, later)

    def test_no_process_memory_access(self):
        for api in ("OpenProcess", "ReadProcessMemory", "WriteProcessMemory", "VirtualAllocEx",
                    "CreateRemoteThread", "pymem", "frida"):
            self.assertNotIn(api, self.src)

    def test_real_config_json_is_usable(self):
        """检查配置模板（及本地存在时的真 config.json）必须有的项和类型，不比对具体数值。"""
        candidates = [
            p for p in (os.path.join(HERE, "config.example.json"), os.path.join(HERE, "config.json"))
            if os.path.isfile(p)
        ]
        self.assertTrue(candidates, "expected config.example.json or config.json")
        for path in candidates:
            c = load_config(path)
            self.assertTrue(str(c["astrbot_ws_url"]).startswith("ws://"), path)
            self.assertIsInstance(c["bot_self_id"], int, path)
            self.assertTrue(c["bot_names"] and all(isinstance(n, str) and n for n in c["bot_names"]), path)
            self.assertIsInstance(c["allowed_groups"], list, path)
            self.assertGreater(float(c["poll_interval_s"]), 0, path)
        build_limiter_config(c["limiter"])
        build_behavior_config(c["behavior"])

    def test_test_config_defaults(self):
        c = copy.deepcopy(TEST_CONFIG)
        self.assertEqual(c["astrbot_ws_url"], "ws://127.0.0.1:6199/ws")
        self.assertEqual(c["bot_self_id"], 100001)
        self.assertEqual(c["bot_names"], ["哈基米"])
        self.assertEqual(c["allowed_groups"], [])
        self.assertEqual(c["poll_interval_s"], 0.8)
        self.assertEqual(c["limiter"], {
            "quiet_start": "01:00", "quiet_end": "07:30", "quiet_mode": "silent",
            "user_cooldown_s": 20.0, "group_burst": 3, "group_per_minute": 4.0,
            "group_per_hour": 50, "daily_quota": 400})
        self.assertEqual(c["behavior"], {
            "read_cps": 8.0, "type_cps": 4.5, "think_range": [1.2, 3.0], "min_delay_s": 1.5,
            "max_delay_s": 30.0, "long_text_threshold": 300, "split_min_chars": 45,
            "allowed_domains": ["github.com", "python.org"]})

    def test_config_builds_safe_guard_objects(self):
        c = copy.deepcopy(TEST_CONFIG)
        lim = build_limiter_config(c["limiter"])
        self.assertEqual((lim.quiet_start, lim.quiet_end), (dtime(1, 0), dtime(7, 30)))
        self.assertEqual(lim.group_per_hour, 50)
        beh = build_behavior_config(c["behavior"])
        self.assertEqual(beh.think_range, (1.2, 3.0))
        self.assertEqual(beh.allowed_domains, ("github.com", "python.org"))
        with self.assertRaises(TypeError):
            build_limiter_config({"qiet_start": "01:00"})            # 拼写错误必须报错

    def test_bridge_requires_bot_names(self):
        with self.assertRaises(ValueError):
            OneBotWSBridge({"bot_names": []}, FakeWeChat())


# ======================================================================
# 六、驱动 + 桥接 + wechat_safe_guard 联动
# ======================================================================
class FakeWeChat(WeChatSingleWindowDriver):
    """覆写 UIA 原语，不需要 GUI；SafeRPADispatcher 与窗口过滤都是真实代码。"""

    def __init__(self, allowed_groups=()):
        super().__init__(allowed_groups, settle_s=0.0, sleep=lambda s: None)
        self.windows = {}          # hwnd -> {"title": str, "items": [ChatItem]}
        self.sent = []             # ("text"|"image", hwnd, payload)
        self.image_existed = []
        self.echo = "registered"   # registered: 以普通气泡回显；own: 右侧气泡；none: 不回显
        self.fail = False

    def add_window(self, hwnd, title, items=()):
        self.windows[hwnd] = {"title": title, "items": [ChatItem(i) if isinstance(i, str) else i for i in items]}

    def say(self, hwnd, text, own=False):
        self.windows[hwnd]["items"].append(ChatItem(text, own))

    @contextlib.contextmanager
    def thread_context(self):
        yield

    def _scan_raw(self):
        return [WindowInfo(h, w["title"]) for h, w in self.windows.items()]

    def read_items(self, hwnd):
        return list(self.windows[hwnd]["items"])

    def window_title(self, hwnd):
        w = self.windows.get(hwnd)
        return w["title"] if w else ""

    def _activate(self, hwnd):
        pass

    def _raw_send_text(self, hwnd, text):
        if self.fail:
            raise RuntimeError("boom")
        self.sent.append(("text", hwnd, text))
        if self.echo == "registered":
            self.say(hwnd, text)
        elif self.echo == "own":
            self.say(hwnd, text, own=True)

    def _raw_send_file(self, hwnd, path):
        if self.fail:
            raise RuntimeError("boom")
        self.image_existed.append(os.path.isfile(path))
        self.sent.append(("image", hwnd, path))


def make_bridge(driver, limiter_over=None, behavior_over=None, start=None):
    cfg = copy.deepcopy(TEST_CONFIG)
    cfg["limiter"].update(limiter_over or {})
    cfg["behavior"].update(behavior_over or {})
    clock = FakeClock(ts(14) if start is None else start)
    sleeps = []
    br = OneBotWSBridge(
        cfg, driver,
        limiter=AntiBanRateLimiter(build_limiter_config(cfg["limiter"]), clock),
        simulator=HumanBehaviorSimulator(build_behavior_config(cfg["behavior"]), rng=random.Random(7),
                                         render_to_image_cb=render_text_to_png),
        tracker=WindowMessageTracker(clock=clock), clock=clock, sleep=sleeps.append)
    br.test_clock, br.test_sleeps = clock, sleeps
    return br


def send_req(group_id, message, echo="e", action="send_group_msg"):
    return {"action": action, "params": {"group_id": group_id, "message": message}, "echo": echo}


class DriverTest(unittest.TestCase):
    def test_allowed_groups_filter_uses_title_matches(self):
        d = FakeWeChat(["测试群"])
        d.add_window(1, "测试群(23)")
        d.add_window(2, "无关群")
        d.add_window(3, "测试群2")
        d.add_window(4, "测试群")
        self.assertEqual([w.hwnd for w in d.scan_windows()], [1, 4])
        self.assertTrue(_title_matches("测试群", "测试群(23)"))

    def test_empty_allowed_groups_listens_to_all(self):
        d = FakeWeChat([])
        d.add_window(1, "A")
        d.add_window(2, "B")
        self.assertEqual(len(d.scan_windows()), 2)

    def test_send_text_goes_through_dispatcher(self):
        d = FakeWeChat()
        d.add_window(5, "测试群(23)")
        r = d.send_text(5, "测试群(23)", "你好")
        self.assertEqual(r, SendResult(True, "ok", 1))
        self.assertEqual(d.sent, [("text", 5, "你好")])

    def test_missing_window_is_not_sent(self):
        d = FakeWeChat()
        r = d.send_text(9, "不存在", "你好")
        self.assertFalse(r.ok)
        self.assertEqual(r.reason, "window_mismatch")
        self.assertEqual(d.sent, [])

    def test_title_mismatch_is_not_sent(self):
        d = FakeWeChat()
        d.add_window(5, "别的群")
        r = d.send_text(5, "测试群", "你好")
        self.assertEqual(r.reason, "window_mismatch")
        self.assertEqual(d.sent, [])

    def test_member_count_suffix_change_still_matches(self):
        d = FakeWeChat()
        d.add_window(5, "测试群(24)")
        self.assertTrue(d.send_text(5, "测试群", "x").ok)

    def test_target_hwnd_is_per_thread(self):
        import threading
        d = FakeWeChat()
        d.add_window(1, "A")
        d.add_window(2, "B")
        res = {}

        def go(h, t):
            res[h] = d.send_text(h, t, f"to{h}")
        ts_ = [threading.Thread(target=go, args=(1, "A")), threading.Thread(target=go, args=(2, "B"))]
        [t.start() for t in ts_]
        [t.join() for t in ts_]
        self.assertTrue(res[1].ok and res[2].ok)
        self.assertEqual(sorted(d.sent), [("text", 1, "to1"), ("text", 2, "to2")])

    def test_send_image_goes_through_dispatcher(self):
        d = FakeWeChat()
        d.add_window(5, "测试群")
        p = render_text_to_png("图")
        try:
            self.assertTrue(d.send_image(5, "测试群", p).ok)
            self.assertEqual(d.sent, [("image", 5, p)])
            self.assertFalse(d.send_image(6, "没有", p).ok)
        finally:
            os.remove(p)


class PollToEventTest(unittest.TestCase):
    def setUp(self):
        self.d = FakeWeChat()
        self.d.add_window(1, "测试群(23)", ["张三: 早", "李四: 午安"])
        self.br = make_bridge(self.d)

    def test_history_is_baseline_and_new_mention_becomes_event(self):
        self.assertEqual(self.br.poll_once(), [])
        self.d.say(1, "张三: @哈基米\u2005你好")
        events = self.br.poll_once()
        self.assertEqual(len(events), 1)
        ev = events[0]
        gid, uid = group_id_for_title("测试群(23)"), user_id_for_name("张三")
        self.assertEqual(ev["post_type"], "message")
        self.assertEqual(ev["message_type"], "group")
        self.assertEqual(ev["sub_type"], "normal")
        self.assertEqual(ev["self_id"], SELF_ID)
        self.assertEqual(ev["group_id"], gid)
        self.assertEqual(ev["user_id"], uid)
        self.assertEqual(ev["message"], [{"type": "at", "data": {"qq": str(SELF_ID)}},
                                         {"type": "text", "data": {"text": "你好"}}])
        self.assertEqual(ev["raw_message"], f"[CQ:at,qq={SELF_ID}] 你好")
        self.assertEqual(ev["sender"]["nickname"], "张三")
        self.assertIsInstance(ev["message_id"], int)
        json.dumps(ev, ensure_ascii=False)
        self.assertEqual(self.br.poll_once(), [])                    # 不重复上报

    def test_non_mention_messages_do_not_emit_but_advance_baseline(self):
        self.br.poll_once()
        self.d.say(1, "张三: 随便聊聊")
        self.assertEqual(self.br.poll_once(), [])
        self.d.say(1, "张三: @哈基米 hi")
        self.assertEqual(len(self.br.poll_once()), 1)

    def test_bare_mention_is_ignored(self):
        self.br.poll_once()
        self.d.say(1, "张三: @哈基米")
        self.assertEqual(self.br.poll_once(), [])

    def test_raw_message_escapes_cq_injection(self):
        self.br.poll_once()
        self.d.say(1, "张三: @哈基米 [CQ:at,qq=all] & 你好")
        ev = self.br.poll_once()[0]
        self.assertNotIn("[CQ:at,qq=all]", ev["raw_message"])
        self.assertIn("&#91;CQ:at,qq=all&#93; &amp; 你好", ev["raw_message"])
        self.assertEqual(ev["message"][1]["data"]["text"], "[CQ:at,qq=all] & 你好")

    def test_group_id_is_stable_positive_and_ignores_member_count(self):
        a, b = group_id_for_title("测试群(23)"), group_id_for_title("测试群（24）")
        self.assertEqual(a, b)
        self.assertGreater(a, 0)
        self.assertNotEqual(a, group_id_for_title("另一个群"))
        self.assertNotEqual(a, SELF_ID)

    def test_group_mapping_follows_window_title_and_hwnd(self):
        self.br.poll_once()
        gid = group_id_for_title("测试群")
        self.assertEqual(self.br._groups[gid], (1, "测试群(23)"))
        self.d.windows[1]["title"] = "测试群(24)"
        self.br.poll_once()
        self.assertEqual(self.br._groups[gid], (1, "测试群(24)"))

    def test_closed_and_reopened_window_does_not_replay(self):
        self.br.tracker.retain_grace_s = 0   # 关闭宽限期：窗口缺席即清基线，重开后重新建基线、不重放
        self.br.poll_once()
        saved = self.d.windows.pop(1)
        self.br.poll_once()
        saved["items"].append(ChatItem("张三: @哈基米 旧的"))
        self.d.windows[1] = saved
        self.assertEqual(self.br.poll_once(), [])

    def test_read_failure_in_one_window_does_not_break_others(self):
        self.d.add_window(2, "B群", ["x"])
        orig = self.d.read_items
        self.d.read_items = lambda h: (_ for _ in ()).throw(RuntimeError("uia")) if h == 1 else orig(h)
        self.br.poll_once()
        self.d.read_items = orig
        self.d.say(2, "李四: @哈基米 hi")
        self.assertEqual(len(self.br.poll_once()), 1)

    def test_allowed_groups_restrict_events(self):
        d = FakeWeChat(["测试群"])
        d.add_window(1, "测试群(23)", ["a"])
        d.add_window(2, "无关群", ["a"])
        br = make_bridge(d)
        br.poll_once()
        d.say(1, "张三: @哈基米 hi")
        d.say(2, "张三: @哈基米 hi")
        evs = br.poll_once()
        self.assertEqual([e["group_id"] for e in evs], [group_id_for_title("测试群")])


class ActionTest(unittest.TestCase):
    def setUp(self):
        self.d = FakeWeChat()
        self.d.add_window(1, "测试群(23)", ["a"])
        self.br = make_bridge(self.d)
        self.br.poll_once()
        self.gid = group_id_for_title("测试群")

    def test_get_login_info(self):
        r = self.br.handle_action({"action": "get_login_info", "echo": "x1"})
        self.assertEqual(r, {"status": "ok", "retcode": 0, "echo": "x1",
                             "data": {"user_id": SELF_ID, "nickname": "哈基米"}})

    def test_group_info_family_has_fallbacks(self):
        r = self.br.handle_action({"action": "get_group_info", "params": {"group_id": self.gid}, "echo": 1})
        self.assertEqual(r["data"]["group_name"], "测试群")
        self.assertEqual(r["data"]["group_id"], self.gid)
        self.assertGreater(r["data"]["member_count"], 0)
        unknown = self.br.handle_action({"action": "get_group_info", "params": {"group_id": 123}})
        self.assertEqual(unknown["status"], "ok")
        self.assertEqual(unknown["data"]["group_name"], "123")
        lst = self.br.handle_action({"action": "get_group_list"})
        self.assertEqual([g["group_id"] for g in lst["data"]], [self.gid])
        m = self.br.handle_action({"action": "get_group_member_info",
                                   "params": {"group_id": self.gid, "user_id": SELF_ID}})
        self.assertEqual(m["data"]["nickname"], "哈基米")
        self.assertEqual(m["data"]["role"], "member")
        ml = self.br.handle_action({"action": "get_group_member_list", "params": {"group_id": self.gid}})
        self.assertEqual([x["user_id"] for x in ml["data"]], [SELF_ID])

    def test_member_list_includes_seen_speakers(self):
        self.d.say(1, "张三: @哈基米 hi")
        self.br.poll_once()
        uid = user_id_for_name("张三")
        ml = self.br.handle_action({"action": "get_group_member_list", "params": {"group_id": self.gid}})
        self.assertIn(uid, [x["user_id"] for x in ml["data"]])
        mi = self.br.handle_action({"action": "get_group_member_info",
                                    "params": {"group_id": self.gid, "user_id": uid}})
        self.assertEqual(mi["data"]["nickname"], "张三")

    def test_bad_params_and_unknown_action(self):
        r = self.br.handle_action({"action": "get_group_info", "params": {"group_id": "abc"}, "echo": 5})
        self.assertEqual((r["status"], r["echo"]), ("failed", 5))
        r = self.br.handle_action({"action": "nope", "echo": 6})
        self.assertEqual((r["status"], r["retcode"], r["echo"]), ("failed", 1404, 6))

    def test_send_returns_immediately_with_message_id_and_queues_job(self):
        t0 = time.monotonic()
        r = self.br.handle_action(send_req(self.gid, [{"type": "text", "data": {"text": "你好"}}], echo="abc"))
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual((r["status"], r["retcode"], r["echo"]), ("ok", 0, "abc"))
        self.assertIsInstance(r["data"]["message_id"], int)
        self.assertEqual(self.d.sent, [])                            # 还没发
        self.assertEqual(self.br.test_sleeps, [])                    # 拟人延迟不在应答路径上
        job = self.br._send_q.get_nowait()
        self.assertEqual((job.group_id, job.hwnd, job.title, job.text), (self.gid, 1, "测试群(23)", "你好"))
        self.assertEqual(job.message_id, r["data"]["message_id"])

    def test_send_variants_all_accepted(self):
        for action, params in (
                ("send_group_msg", {"group_id": self.gid, "message": "[CQ:at,qq=5] 你好"}),
                ("send_msg", {"message_type": "group", "group_id": str(self.gid), "message": "你好"}),
                ("send_msg", {"group_id": self.gid, "message": [{"type": "text", "data": {"text": "你好"}}]}),
                ("send_private_msg", {"user_id": self.gid, "message": "你好"})):
            r = self.br.handle_action({"action": action, "params": params, "echo": 1})
            self.assertEqual(r["status"], "ok", (action, params))

    def test_private_msg_resolves_by_known_nickname(self):
        d = FakeWeChat()
        d.add_window(1, "张三", ["a"])
        br = make_bridge(d)
        br.poll_once()
        d.say(1, "张三: @哈基米 hi")
        br.poll_once()
        r = br.handle_action({"action": "send_private_msg",
                              "params": {"user_id": user_id_for_name("张三"), "message": "嗨"}})
        self.assertEqual(r["status"], "ok")
        self.assertEqual(br._send_q.get_nowait().hwnd, 1)

    def test_send_failures(self):
        r = self.br.handle_action(send_req(self.gid, "[CQ:image,file=x]"))     # 没有文本
        self.assertEqual(r["status"], "failed")
        r = self.br.handle_action(send_req(424242, "你好"))                     # 未知群
        self.assertEqual(r["status"], "failed")
        self.assertTrue(self.br._send_q.empty())

    def test_at_target_picks_limiter_user(self):
        self.br.handle_action(send_req(self.gid, "[CQ:at,qq=777] 你好"))
        self.assertEqual(self.br._send_q.get_nowait().user_id, 777)

    def test_user_falls_back_to_last_incoming_sender(self):
        self.d.say(1, "张三: @哈基米 hi")
        self.br.poll_once()
        self.br.handle_action(send_req(self.gid, "你好"))
        self.assertEqual(self.br._send_q.get_nowait().user_id, user_id_for_name("张三"))


class FullPipelineTest(unittest.TestCase):
    """轮询 -> 事件 -> AstrBot Action -> 拟人规划 -> 限流 -> RPA 发送 -> 回显不自回环。"""

    def setUp(self):
        self.d = FakeWeChat()
        self.d.add_window(1, "测试群(23)", ["张三: 早"])
        self.br = make_bridge(self.d)
        self.br.poll_once()
        self.gid = group_id_for_title("测试群")

    def ask(self, text="张三: @哈基米 你好"):
        self.d.say(1, text)
        evs = self.br.poll_once()
        self.assertEqual(len(evs), 1, evs)
        return evs[0]

    def reply(self, text, **kw):
        r = self.br.handle_action(send_req(self.gid, text))
        self.assertEqual(r["status"], "ok")
        return self.br.process_job(self.br._send_q.get_nowait())

    def test_end_to_end_short_reply(self):
        self.ask()
        self.assertEqual(self.reply("你好呀"), "sent")
        self.assertEqual(self.d.sent, [("text", 1, "你好呀")])
        self.assertEqual(len(self.br.test_sleeps), 1)
        self.assertTrue(1.5 <= self.br.test_sleeps[0] <= 30.0)
        self.assertEqual(self.br.poll_once(), [])                    # 机器人自己的气泡不再触发

    def test_own_reply_containing_mention_text_does_not_loop(self):
        self.ask()
        self.assertEqual(self.reply("@哈基米 复读"), "sent")
        self.assertEqual(self.br.poll_once(), [])

    def test_own_right_side_bubble_does_not_loop(self):
        self.d.echo = "own"
        self.ask()
        self.assertEqual(self.reply("@哈基米 复读"), "sent")
        self.assertEqual(self.br.poll_once(), [])

    def test_same_question_five_minutes_later_is_answered_again(self):
        self.ask()
        self.assertEqual(self.reply("你好呀"), "sent")
        self.br.poll_once()
        self.br.test_clock.advance(300)
        self.ask()                                                   # 完全相同的 @哈基米 你好
        self.assertEqual(self.reply("又见面了"), "sent")
        self.assertEqual([s[2] for s in self.d.sent], ["你好呀", "又见面了"])

    def test_user_cooldown_blocks_second_reply_then_recovers(self):
        self.ask()
        self.assertEqual(self.reply("一"), "sent")
        self.ask("张三: @哈基米 再来")
        self.assertEqual(self.reply("二"), "dropped:user_cooldown")
        self.assertEqual([s[2] for s in self.d.sent], ["一"])
        self.br.test_clock.advance(21)
        self.assertEqual(self.reply("三"), "sent")

    def test_other_user_is_not_affected_by_cooldown(self):
        self.ask()
        self.assertEqual(self.reply("一"), "sent")
        self.ask("李四: @哈基米 我也要")
        self.assertEqual(self.reply("二"), "sent")

    def test_two_sentence_reply_is_split_and_costs_two(self):
        self.ask()
        text = "这是第一句话，" + "内容很长" * 5 + "。这是第二句话，" + "内容也很长" * 5 + "！"
        self.assertGreaterEqual(len(text), 45)
        self.assertEqual(self.reply(text), "sent")
        self.assertEqual(len(self.d.sent), 2)
        self.assertEqual("".join(s[2] for s in self.d.sent), text)
        self.assertEqual(len(self.br.test_sleeps), 2)
        self.assertEqual(self.br.poll_once(), [])                    # 两段回显都被识别为自己发的
        # 配额按 2 条扣：令牌桶 burst=3，已用 2，再要 2 条应被拦截
        self.br.limiter.cfg.user_cooldown_s = 0
        self.ask("张三: @哈基米 再来")
        self.assertEqual(self.reply(text), "dropped:group_bucket")

    def test_long_reply_becomes_png_and_temp_file_is_cleaned(self):
        self.ask()
        self.assertEqual(self.reply("很长的回答。" * 80), "sent")
        kind, hwnd, path = self.d.sent[0]
        self.assertEqual((kind, hwnd), ("image", 1))
        self.assertTrue(path.endswith(".png"))
        self.assertEqual(self.d.image_existed, [True])               # 发送时文件存在
        self.assertFalse(os.path.exists(path))                       # 发送后被删除
        self.assertEqual(len(self.br.test_sleeps), 1)

    def test_long_reply_blocked_by_limiter_still_cleans_up(self):
        import glob
        import tempfile
        pattern = os.path.join(tempfile.gettempdir(), "wxbot_*.png")
        self.ask()
        self.br.test_clock.t = ts(3)
        before = set(glob.glob(pattern))
        self.assertEqual(self.reply("很长的回答。" * 80), "dropped:night_silent")
        self.assertEqual(set(glob.glob(pattern)) - before, set())
        self.assertEqual(self.d.sent, [])

    def test_quiet_hours_are_silent(self):
        self.ask()
        self.br.test_clock.t = ts(3)
        self.assertEqual(self.reply("你好"), "dropped:night_silent")
        self.assertEqual(self.d.sent, [])

    def test_risk_word_and_unlisted_link_are_blocked(self):
        self.ask()
        self.assertEqual(self.reply("加微信 abc123"), "dropped:risk_word:加微信")
        self.assertEqual(self.reply("看这里 http://evil.example.top/x"), "sent")   # 链接被脱敏而非整条拦截
        self.assertNotIn("evil.example.top", self.d.sent[-1][2])
        self.assertEqual(self.d.sent, [("text", 1, "看这里 [链接已省略]")])

    def test_allowed_domain_link_is_kept(self):
        self.ask()
        self.assertEqual(self.reply("见 https://github.com/a/b"), "sent")
        self.assertIn("https://github.com/a/b", self.d.sent[0][2])

    def test_window_title_changed_means_nothing_is_sent(self):
        self.ask()
        self.br.handle_action(send_req(self.gid, "你好"))
        job = self.br._send_q.get_nowait()
        self.d.windows[1]["title"] = "完全不同的群"                      # 发送前窗口被换了
        self.assertEqual(self.br.process_job(job), "failed:window_mismatch")
        self.assertEqual(self.d.sent, [])

    def test_consecutive_send_errors_trip_the_breaker(self):
        self.ask()
        self.d.fail = True
        for _ in range(3):
            self.br.test_clock.advance(25)
            self.assertEqual(self.reply("你好"), "failed:send_error")
        self.assertGreater(self.br.limiter.circuit_remaining_s(), 0)
        self.assertEqual(self.br.limiter.last_trip_reason, "send_error_streak")
        self.br.test_clock.advance(25)
        self.assertEqual(self.reply("你好"), "dropped:circuit_open")

    def test_success_resets_error_streak(self):
        self.ask()
        self.d.fail = True
        for _ in range(2):
            self.br.test_clock.advance(25)
            self.reply("你好")
        self.d.fail = False
        self.br.test_clock.advance(25)
        self.assertEqual(self.reply("你好"), "sent")
        self.d.fail = True
        for _ in range(2):
            self.br.test_clock.advance(25)
            self.reply("你好")
        self.assertEqual(self.br.limiter.circuit_remaining_s(), 0)

    def test_failed_segment_aborts_the_rest(self):
        self.ask()
        self.d.fail = True
        text = "这是第一句话，" + "内容很长" * 5 + "。这是第二句话，" + "内容也很长" * 5 + "！"
        self.assertEqual(self.reply(text), "failed:send_error")
        self.assertEqual(len(self.br.test_sleeps), 1)

    def test_worker_thread_processes_queue(self):
        import threading
        self.ask()
        self.br.handle_action(send_req(self.gid, "你好"))
        th = threading.Thread(target=self.br._send_loop, daemon=True)
        th.start()
        end = time.monotonic() + 5
        while not self.d.sent and time.monotonic() < end:
            time.sleep(0.02)
        self.br._stopped.set()
        th.join(3)
        self.assertEqual(self.d.sent, [("text", 1, "你好")])


# ======================================================================
# 七、WebSocket 协议（本机 websockets 服务端，不需要 AstrBot）
# ======================================================================
async def until(pred, timeout=8.0):
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            raise AssertionError("timeout waiting for condition")
        await asyncio.sleep(0.02)


class WebSocketTest(unittest.IsolatedAsyncioTestCase):
    async def start_server(self, handler):
        from websockets.asyncio.server import serve
        server = await serve(handler, "127.0.0.1", 0)
        self.addAsyncCleanup(self._close, server)
        return server, server.sockets[0].getsockname()[1]

    @staticmethod
    async def _close(server):
        server.close()
        await server.wait_closed()

    def make(self, port):
        d = FakeWeChat()
        d.add_window(1, "测试群", ["a"])
        br = make_bridge(d)
        br.url = f"ws://127.0.0.1:{port}/ws"
        br.heartbeat_interval_s = 0.1
        br.reconnect_base_s, br.reconnect_max_s = 0.05, 0.2
        br.poll_once()
        return br, d

    async def test_handshake_actions_events_and_heartbeat(self):
        frames, headers = [], {}
        gid = group_id_for_title("测试群")

        async def handler(ws):
            headers.update(self_id=ws.request.headers.get("X-Self-ID"),
                           role=ws.request.headers.get("X-Client-Role"))
            frames.append(json.loads(await ws.recv()))
            await ws.send(json.dumps({"action": "get_login_info", "params": {}, "echo": "e1"}))
            await ws.send(json.dumps(send_req(gid, "你好", echo="e2")))
            await ws.send("not json")
            async for raw in ws:
                frames.append(json.loads(raw))

        _, port = await self.start_server(handler)
        br, _d = self.make(port)
        task = asyncio.create_task(br.run_forever())
        try:
            await until(lambda: any(f.get("echo") == "e2" for f in frames) and
                        any(f.get("meta_event_type") == "heartbeat" for f in frames))
            self.assertEqual(headers, {"self_id": "100001", "role": "Universal"})
            self.assertEqual(frames[0]["post_type"], "meta_event")
            self.assertEqual(frames[0]["meta_event_type"], "lifecycle")
            self.assertEqual(frames[0]["sub_type"], "connect")
            self.assertEqual(frames[0]["self_id"], SELF_ID)
            login = next(f for f in frames if f.get("echo") == "e1")
            self.assertEqual(login["data"], {"user_id": SELF_ID, "nickname": "哈基米"})
            send = next(f for f in frames if f.get("echo") == "e2")
            self.assertEqual((send["status"], send["retcode"]), ("ok", 0))
            self.assertIn("message_id", send["data"])
            hb = next(f for f in frames if f.get("meta_event_type") == "heartbeat")
            self.assertEqual(hb["status"]["online"], True)
            self.assertEqual(br._send_q.qsize(), 1)

            ev = br.build_group_event(gid, "张三", "你好")
            self.assertTrue(br.emit_event(ev))
            await until(lambda: any(f.get("post_type") == "message" for f in frames))
            got = next(f for f in frames if f.get("post_type") == "message")
            self.assertEqual(got["raw_message"], f"[CQ:at,qq={SELF_ID}] 你好")
        finally:
            br.stop()
            await asyncio.wait_for(task, 5)
        self.assertFalse(br.emit_event(ev))                          # 断开后返回 False（事件留在发件箱等重连）

    async def test_reconnects_with_backoff_after_drop(self):
        conns = []

        async def handler(ws):
            conns.append(time.monotonic())
            await ws.recv()
            if len(conns) < 3:
                await ws.close()                                     # 前两次主动断开
            else:
                await ws.wait_closed()

        _, port = await self.start_server(handler)
        br, _d = self.make(port)
        task = asyncio.create_task(br.run_forever())
        try:
            await until(lambda: len(conns) >= 3)
            self.assertGreaterEqual(conns[1] - conns[0], 0.04)       # 退避间隔
            self.assertGreaterEqual(conns[2] - conns[1], 0.09)       # 指数增长
        finally:
            br.stop()
            await asyncio.wait_for(task, 5)

    async def test_outbox_buffered_while_down_is_flushed_in_order_after_connect(self):
        frames = []

        async def handler(ws):
            async for raw in ws:
                frames.append(json.loads(raw))

        _, port = await self.start_server(handler)
        br, _d = self.make(port)
        gid = group_id_for_title("测试群")
        # 还没连上（run_forever 尚未启动）时产生的消息不能丢
        evs = [br.build_group_event(gid, "张三", f"断连期消息{i}") for i in range(3)]
        for ev in evs:
            self.assertFalse(br.emit_event(ev))
        self.assertEqual(len(br._outbox), 3)
        task = asyncio.create_task(br.run_forever())
        try:
            await until(lambda: sum(1 for f in frames if f.get("post_type") == "message") == 3)
            got = [f for f in frames if f.get("post_type") == "message"]
            self.assertEqual([g["message_id"] for g in got], [e["message_id"] for e in evs])
            self.assertTrue(all(g["wx_eid"].startswith(f"{br._boot_id}:") for g in got))
            await until(lambda: len(br._outbox) == 0)
        finally:
            br.stop()
            await asyncio.wait_for(task, 5)

    async def test_retries_while_server_is_down(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        br, _d = self.make(port)
        task = asyncio.create_task(br.run_forever())
        await asyncio.sleep(0.3)
        self.assertFalse(task.done())                                # 连不上也不崩溃
        br.stop()
        await asyncio.wait_for(task, 5)


class QuoteReplyTest(unittest.TestCase):
    def test_split_wechat_quote_variants(self):
        self.assertEqual(
            split_wechat_quote("解释一下\n引用 哈基米 的消息 : 早上好"),
            ("解释一下", "引用 哈基米 的消息 : 早上好", "哈基米", "早上好"),
        )
        # 无前导换行 + 全角冒号
        self.assertEqual(
            split_wechat_quote("引用 哈基米 的消息：早上好"),
            ("", "引用 哈基米 的消息：早上好", "哈基米", "早上好"),
        )
        # 正文里含手打“引用 ...”，从末尾真实原生引用切分
        self.assertEqual(
            split_wechat_quote("我说了引用 路人 的消息 : 假的\n引用 哈基米 的消息 : 真的"),
            ("我说了引用 路人 的消息 : 假的", "引用 哈基米 的消息 : 真的", "哈基米", "真的"),
        )
        # 多行正文 + 多行被引用内容
        self.assertEqual(
            split_wechat_quote("第一行\n第二行\n引用 哈基米 的消息 : 原文1\n原文2"),
            ("第一行\n第二行", "引用 哈基米 的消息 : 原文1\n原文2", "哈基米", "原文1\n原文2"),
        )
        self.assertEqual(split_wechat_quote("普通文本"), ("普通文本", "", "", ""))

    def test_record_recent_self_sent_does_not_pollute_sent_and_handles_cards(self):
        clk = FakeClock(ts(14))
        t = WindowMessageTracker(clock=clk)
        card = "文件\n广工835材料科学基础_交互式核心考点背诵系统.html\n12.3M\n微信电脑版"
        t.record_recent_self_sent(card)

        self.assertTrue(t.is_recent_self_sent("广工835材料科学基础_交互式核心考点背诵系统.html"))
        self.assertFalse(t.is_recent_self_sent("文件"))
        self.assertFalse(t.is_recent_self_sent("12.3M"))
        self.assertFalse(t.is_recent_self_sent("微信电脑版"))

        # 仅进 _recent_sent，不进入 _sent 防回环队列
        t.update(1, ["张三: 早"])
        self.assertEqual(
            t.update(1, ["张三: 早", ChatItem("广工835材料科学基础_交互式核心考点背诵系统.html", sender="张三")]),
            ["张三: 广工835材料科学基础_交互式核心考点背诵系统.html"],
        )

    def test_is_recent_self_sent_strips_at_ellipsis_and_prefix(self):
        clk = FakeClock(ts(14))
        t = WindowMessageTracker(clock=clk)
        t.register_self_sent("今天天气真不错，我们一起去公园散步吧")
        t.register_self_sent("收到")

        self.assertTrue(t.is_recent_self_sent("@张三 今天天气真不错，我们一起去公园散步吧"))
        self.assertTrue(t.is_recent_self_sent("今天天气真不错，我们一起..."))
        self.assertTrue(t.is_recent_self_sent("今天天气真不错，我们一起…"))
        self.assertTrue(t.is_recent_self_sent("@张三 收到"))
        # 低于 4 字符不做误前缀匹配
        self.assertFalse(t.is_recent_self_sent("收"))
        # 超过 120s 后 _sent 过期，但 _recent_sent 延长到 7200s 仍可识别
        clk.advance(3600)
        self.assertTrue(t.is_recent_self_sent("今天天气真不错，我们一起..."))
        clk.advance(3700)
        self.assertFalse(t.is_recent_self_sent("今天天气真不错，我们一起..."))

    def test_collect_new_items_and_own_baseline_recording(self):
        t = WindowMessageTracker()
        file_card = "文件\n考点汇总.html\n2.1M\n微信电脑版"
        # 首次基线中的 is_own 气泡也应记录到 _recent_sent
        self.assertEqual(t.update(1, [ChatItem(file_card, is_own=True), ChatItem("张三: 早")]), [])
        self.assertTrue(t.is_recent_self_sent("考点汇总.html"))

        # 正文包含冒号（URL/中文冒号）时，只要 split_sender 猜出的前缀 != item.sender，就保留真实 sender
        out = t.update(1, [
            ChatItem(file_card, is_own=True),
            ChatItem("张三: 早"),
            ChatItem("https://example.com", sender="张三"),
            ChatItem("问题：怎么解决", sender="李四"),
            ChatItem("王五: 已经带了前缀", sender="王五"),
            ChatItem("@赵六 好的呀", is_own=True),
        ])
        self.assertEqual(out, [
            "张三: https://example.com",
            "李四: 问题：怎么解决",
            "王五: 已经带了前缀",
        ])
        self.assertTrue(t.is_recent_self_sent("好的呀"))

    def test_poll_once_quote_emoji_alias_and_own_file_card(self):
        d = FakeWeChat()
        d.add_window(1, "测试群(23)", [
            ChatItem("文件\n广工835考点.html\n12.3M\n微信电脑版", is_own=True),
            ChatItem("今天天气真不错，我们一起去公园散步吧", is_own=True),
        ])
        br = make_bridge(d)
        br.forward_all_group_messages = False
        br.bot_names = ["哈基米", "Bot"]
        self.assertEqual(br.poll_once(), [])

        # 1) 引用 bot 历史文件卡片 + 动画表情：不应被表情过滤跳过，必须作为 @ 事件唤醒
        d.say(1, "张三: 动画表情\n引用 别人显示名 的消息 : 广工835考点.html")
        # 2) 普通未引用动画表情：仍然忽略
        d.say(1, "张三: 动画表情")
        # 3) ref_sender 带空白/大小写差异，通过 _norm 命中 bot_names
        d.say(1, "李四: 再说说\n引用 bot\u2005 的消息 : 任意前文")
        # 4) 群友引用 bot 长消息被微信截断 + 省略号
        d.say(1, "王五: 展开讲讲\n引用 未知昵称 的消息 : 今天天气真不错，我们一起...")
        # 5) 群友引用其他群友消息：不应误触发唤醒
        d.say(1, "赵六: 确实\n引用 张三 的消息 : 随便一句话")

        events = br.poll_once()
        self.assertEqual(len(events), 3)
        self.assertEqual([e["sender"]["nickname"] for e in events], ["张三", "李四", "王五"])
        self.assertTrue(all(e["message"][0]["type"] == "at" for e in events))
        self.assertIn("动画表情", events[0]["raw_message"])
        self.assertIn("广工835考点.html", events[0]["raw_message"])

        # 无前导换行且全角冒号的直接引用也能命中
        d.say(1, "张三: 引用 哈基米 的消息：早上好")
        events2 = br.poll_once()
        self.assertEqual(len(events2), 1)
        self.assertEqual(events2[0]["message"][0]["type"], "at")
        self.assertIn("引用 哈基米 的消息：早上好", events2[0]["raw_message"])

    def test_process_job_records_image_and_long_text_to_recent_sent(self):
        d = FakeWeChat()
        d.add_window(1, "测试群", ["张三: 早"])
        br = make_bridge(d, limiter_over={"user_cooldown_s": 0})
        br.poll_once()
        gid = group_id_for_title("测试群")
        img = render_text_to_png("附件图片")
        try:
            name = os.path.basename(img)
            res = br.process_job(bridge_mod.SendJob(gid, 1, "测试群", "", 101, 1, image_path=img))
            self.assertEqual(res, "sent")
            self.assertTrue(br.tracker.is_recent_self_sent(name))
        finally:
            if os.path.exists(img):
                os.remove(img)

        long_text = "这是一段很长的测试回复内容" * 30
        res2 = br.process_job(bridge_mod.SendJob(gid, 1, "测试群", long_text, 102, 2))
        self.assertEqual(res2, "sent")
        self.assertTrue(br.tracker.is_recent_self_sent("这是一段很长的测试回复内容这是一段..."))

    def test_locate_quote_thumb_tracks_dynamic_nickname_offset(self):
        from PIL import Image, ImageDraw
        win_img = Image.new("RGB", (600, 500), (250, 250, 250))
        draw = ImageDraw.Draw(win_img)
        # 模拟引用左竖线 (x=78..80, y=380..418) + 长昵称文字区 (90..180) + 较靠右的缩略图 (192..232, 390..412)
        draw.rectangle((78, 380, 80, 418), fill=(220, 220, 220))
        draw.rectangle((92, 386, 178, 396), fill=(160, 160, 160))
        draw.rectangle((192, 390, 232, 412), fill=(120, 170, 220))

        win_rect = bridge_mod.Rect(100, 50, 700, 550)
        cr = bridge_mod.Rect(100, 350, 700, 480)
        cx, cy = bridge_mod.WeChatSingleWindowDriver._locate_quote_thumb(
            win_img, win_rect, cr, 65, 450, ref_sender="很长的群友昵称",
        )
        # 期望屏幕中心落在缩略图矩形 (100+212, 50+401) = (312, 451) 附近
        self.assertTrue(292 <= cx <= 332, f"unexpected thumb x={cx}")
        self.assertTrue(440 <= cy <= 462, f"unexpected thumb y={cy}")

    def test_quote_image_prefers_highres_capture(self):
        d = FakeWeChat()
        d.add_window(1, "测试群", ["张三: 早"])
        calls = []

        def fake_hr(hwnd, target_item_name="", *, is_quote_thumb=False, sender=""):
            calls.append((hwnd, target_item_name, is_quote_thumb, sender))
            return "base64://QUFB"

        d.capture_highres_image = fake_hr
        br = make_bridge(d)
        br.poll_once()
        d.say(1, "李四: @哈基米\u2005会赢吗\n引用 张三 的消息 : 图片")
        events = br.poll_once()
        self.assertEqual(len(events), 1)
        self.assertTrue(calls and calls[0][2] is True and calls[0][3] == "张三")
        self.assertTrue(any(seg.get("type") == "image" and seg["data"]["file"] == "base64://QUFB"
                            for seg in events[0]["message"]))

    def test_reply_on_quote_bot_false_and_reload_config_action(self):
        d = FakeWeChat()
        d.add_window(1, "测试群", ["张三: 早"])
        br = make_bridge(d)
        br.reply_on_quote_bot = False
        br.forward_all_group_messages = True
        br.poll_once()
        d.say(1, "李四: 同意\n引用 哈基米 的消息 : 早上好")
        events = br.poll_once()
        self.assertEqual(len(events), 1)
        # reply_on_quote_bot=False 时仅作为普通无 @ 群消息转发，不再自动视同 @ 唤醒
        self.assertFalse(any(seg.get("type") == "at" for seg in events[0]["message"]))

        # reload_config 热更新全部桥接参数
        resp = br.handle_action({
            "action": "reload_config",
            "echo": "rc-1",
            "params": {
                "bot_names": ["新名字"],
                "allowed_groups": ["新群"],
                "allowed_private_users": ["Alice"],
                "admin_users": ["Alice"],
                "admin_avatar_hashes": ["AABBCCDD"],
                "reply_on_quote_bot": True,
                "forward_all_group_messages": False,
                "poll_interval_s": 1.5,
                "limiter": {"quiet_mode": "off", "daily_quota": 123},
                "behavior": {"allowed_domains": ["*"], "split_enabled": False, "t2i_enabled": False},
            },
        })
        self.assertEqual(resp["status"], "ok")
        self.assertEqual(br.bot_names, ["新名字"])
        self.assertEqual(br.allowed_private_users, ("Alice",))
        self.assertEqual(br.admin_avatar_hashes, {"aabbccdd"})
        self.assertTrue(br.reply_on_quote_bot)
        self.assertFalse(br.forward_all_group_messages)
        self.assertEqual(br.poll_interval_s, 1.5)
        self.assertEqual(br.limiter.cfg.quiet_mode, "off")
        self.assertEqual(br.limiter.cfg.daily_quota, 123)
        self.assertTrue(br.sim._allow_all_links)
        self.assertFalse(br.sim.cfg.split_enabled)

        # 非法字段原子拒绝，不做部分修改
        bad = br.handle_action({
            "action": "reload_config",
            "echo": "rc-2",
            "params": {"bot_names": ["不该生效"], "onebot_access_token": "hacked"},
        })
        self.assertEqual(bad["status"], "failed")
        self.assertEqual(br.bot_names, ["新名字"])


# ======================================================================
# 七、Wave 1：稳定性与安全加固
# ======================================================================
class TrackerShrinkDebounceTest(unittest.TestCase):
    """半渲染防抖：prev=434 cur=4 这类瞬态收缩不重置基线，也不吞随后出现的新消息。"""

    HIST = [f"m{i}" for i in range(434)]
    HALF = ["g1", "g2", "g3", "@哈基米 半渲染里的新消息"]

    def test_transient_shrink_is_ignored_then_aligns_and_delivers_new_message(self):
        t = WindowMessageTracker()
        t.update(1, self.HIST)
        with self.assertLogs("wechat_onebot_bridge", "INFO") as cm:
            self.assertEqual(t.update(1, self.HALF), [])
        self.assertTrue(any("tracker transient shrink ignored" in m for m in cm.output))
        self.assertEqual(len(t._prev[1]), 434)                       # 旧基线原样保留
        self.assertEqual(t.unaligned_count, 0)
        self.assertEqual(t._reset_strikes[1], 1)
        # 下一轮完整渲染 + 一条真正的新消息：被正常对齐并送出，strike 清零
        self.assertEqual(t.update(1, self.HIST + ["张三: @哈基米 在吗"]), ["张三: @哈基米 在吗"])
        self.assertNotIn(1, t._reset_strikes)
        self.assertFalse(t.pop_recovered(1, "张三: @哈基米 在吗"))

    def test_second_example_prev287_cur1(self):
        t = WindowMessageTracker()
        hist = [f"h{i}" for i in range(287)]
        t.update(7, hist)
        self.assertEqual(t.update(7, ["孤零零一行"]), [])
        self.assertEqual(len(t._prev[7]), 287)
        self.assertEqual(t.update(7, hist + ["新"]), ["新"])

    def test_strikes_exhausted_then_rebase_recovers_tail_with_marker(self):
        t = WindowMessageTracker()
        t.update(1, self.HIST)
        self.assertEqual(t.update(1, ["x1", "x2"]), [])
        self.assertEqual(t.update(1, ["x1", "x2"]), [])
        self.assertEqual(t.unaligned_count, 0)
        with self.assertLogs("wechat_onebot_bridge", "WARNING") as cm:
            out = t.update(1, ["x1", "x2"])                           # 第 3 次：strike 用尽，真正重建基线
        self.assertTrue(any("baseline reset" in m for m in cm.output))
        self.assertEqual(out, ["x1", "x2"])
        self.assertTrue(t.pop_recovered(1, "x1") and t.pop_recovered(1, "x2"))
        self.assertFalse(t.pop_recovered(1, "x1"))                    # 标记只消费一次
        self.assertEqual(t.unaligned_count, 1)
        self.assertEqual(t._prev[1], ["x1", "x2"])
        self.assertNotIn(1, t._reset_strikes)
        self.assertEqual(t.update(1, ["x1", "x2", "x3"]), ["x3"])

    def test_successful_alignment_resets_strike_counter(self):
        t = WindowMessageTracker()
        t.update(1, self.HIST)
        t.update(1, ["x1"])
        t.update(1, ["x1"])
        self.assertEqual(t._reset_strikes[1], 2)
        self.assertEqual(t.update(1, self.HIST + ["ok"]), ["ok"])     # 恢复正常
        self.assertEqual(t.update(1, ["y1"]), [])                     # 又能容忍 2 次
        self.assertEqual(t.update(1, ["y1"]), [])
        self.assertEqual(t.unaligned_count, 0)

    def test_real_rebase_recovers_at_most_five_unseen_messages(self):
        t = WindowMessageTracker()
        t.update(1, self.HIST)
        fresh = [f"n{i}" for i in range(10)]                          # 10 行无关列表：不是瞬态收缩
        out = t.update(1, fresh)
        self.assertEqual(out, fresh[-5:])
        self.assertEqual(t.unaligned_count, 1)
        self.assertEqual(t._prev[1], fresh)

    def test_rebase_only_recovers_messages_not_in_old_baseline(self):
        t = WindowMessageTracker()
        t.update(1, ["a", "b", "c", "d", "e", "f", "g", "h"])
        # 与旧基线几乎无关的新列表，其中混有一条旧消息 a：旧内容绝不重放，且恢复数量封顶 5 条
        cur = ["a", "x1", "x2", "x3", "x4", "x5", "x6", "新来的"]
        out = t.update(1, cur)
        self.assertEqual(out, ["x3", "x4", "x5", "x6", "新来的"])
        self.assertNotIn("a", out)
        self.assertTrue(t.pop_recovered(1, "新来的"))
        self.assertFalse(t.pop_recovered(1, "x1"))                    # 被封顶截掉的不带标记

    def test_rebase_still_filters_own_and_self_sent(self):
        t = WindowMessageTracker()
        t.update(1, self.HIST)
        t.register_self_sent("机器人刚发的", key=1)
        cur = [ChatItem(f"n{i}", sender="a") for i in range(6)] + [
            ChatItem("机器人刚发的"), ChatItem("我的气泡", is_own=True), ChatItem("a: 真新消息")]
        out = t.update(1, cur)
        self.assertEqual(out[-1], "a: 真新消息")
        self.assertNotIn("机器人刚发的", out)
        self.assertNotIn("我的气泡", out)

    def test_bridge_marks_recovered_event_and_shrink_does_not_swallow_message(self):
        d = FakeWeChat()
        hist = [f"旧{i}" for i in range(30)]
        d.add_window(1, "测试群", hist)
        br = make_bridge(d)
        br.poll_once()
        gid = group_id_for_title("测试群")
        # 半渲染 -> 无事件；随后完整渲染带新 @ 消息 -> 正常事件（没有 wx_recovered）
        d.windows[1]["items"] = [ChatItem("半渲染a"), ChatItem("半渲染b")]
        self.assertEqual(br.poll_once(), [])
        d.windows[1]["items"] = [ChatItem(x) for x in hist] + [ChatItem("张三: @哈基米 你好")]
        evs = br.poll_once()
        self.assertEqual(len(evs), 1)
        self.assertNotIn("wx_recovered", evs[0])
        self.assertEqual(br.tracker.unaligned_count, 0)
        # 彻底换了一批内容（非瞬态）：重建基线，@ 消息作为恢复事件送出并标记 wx_recovered
        d.windows[1]["items"] = [ChatItem(f"全新{i}") for i in range(12)] + [ChatItem("李四: @哈基米 救命")]
        evs = br.poll_once()
        self.assertEqual(len(evs), 1)
        self.assertIs(evs[0]["wx_recovered"], True)
        self.assertEqual(evs[0]["group_id"], gid)
        self.assertEqual(br.tracker.unaligned_count, 1)

    def test_retain_grace_keeps_baseline_through_brief_disappearance(self):
        clk = FakeClock(1000.0)
        t = WindowMessageTracker(clock=clk)
        self.assertEqual(t.retain_grace_s, 60.0)
        t.update(1, ["a", "b"])
        t.retain([])                                                  # 单轮漏扫
        clk.advance(30)
        t.retain([])
        self.assertEqual(t.update(1, ["a", "b", "c"]), ["c"])         # 基线仍在，新消息不丢
        t.retain([1])
        self.assertNotIn(1, t._missing_since)

    def test_retain_cleans_after_grace_expired_and_param_override(self):
        clk = FakeClock(1000.0)
        t = WindowMessageTracker(clock=clk)
        t.update(1, ["a"])
        t.retain([])
        clk.advance(61)
        t.retain([])
        self.assertNotIn(1, t._prev)
        self.assertNotIn(1, t._missing_since)
        t2 = WindowMessageTracker(clock=clk)
        t2.update(2, ["a"])
        t2.retain([], retain_grace_s=0)                               # 传参覆盖：立即清理
        self.assertNotIn(2, t2._prev)


class SelfSentIsolationTest(unittest.TestCase):
    def test_keyed_registration_only_swallows_in_its_own_window(self):
        t = WindowMessageTracker()
        t.update(1, ["x"])
        t.update(2, ["x"])
        t.register_self_sent("收到收到收到", key=1)
        # 群 B 里群友说了同样的话：不能被群 A 的登记误吞
        self.assertEqual(t.update(2, ["x", "李四: 收到收到收到"]), ["李四: 收到收到收到"])
        self.assertEqual(t.update(1, ["x", "收到收到收到"]), [])       # 群 A 自己的回显照常被吞
        self.assertEqual(t.update(1, ["x", "收到收到收到", "收到收到收到"]), ["收到收到收到"])  # 登记已被消耗

    def test_unkeyed_registration_keeps_legacy_global_behaviour(self):
        t = WindowMessageTracker()
        t.update(1, ["x"])
        t.update(2, ["x"])
        t.register_self_sent("好的好的")
        self.assertEqual(t.update(2, ["x", "好的好的"]), [])
        self.assertEqual(t.update(1, ["x", "好的好的"]), ["好的好的"])

    def test_keyed_bucket_is_consumed_before_global_bucket(self):
        t = WindowMessageTracker()
        t.update(1, ["x"])
        t.register_self_sent("同文本消息", key=1)
        t.register_self_sent("同文本消息")
        self.assertEqual(t.update(1, ["x", "同文本消息", "同文本消息"]), [])
        self.assertFalse(t._sent_by_key or t._sent)

    def test_recent_self_sent_is_isolated_by_key(self):
        t = WindowMessageTracker()
        t.record_recent_self_sent("今天天气真不错我们去公园吧", key=1)
        self.assertTrue(t.is_recent_self_sent("今天天气真不错我们去公园吧", key=1))
        self.assertFalse(t.is_recent_self_sent("今天天气真不错我们去公园吧", key=2))
        self.assertTrue(t.is_recent_self_sent("今天天气真不错我们去公园吧"))   # key=None：旧行为的超集
        t.register_self_sent("另一句足够长的机器人回复", key=2)
        self.assertTrue(t.is_recent_self_sent("另一句足够长的机器人回复", key=2))
        self.assertFalse(t.is_recent_self_sent("另一句足够长的机器人回复", key=1))

    def test_keyed_entries_expire(self):
        clk = FakeClock(ts(14))
        t = WindowMessageTracker(self_sent_ttl_s=10, clock=clk)
        t.register_self_sent("临时登记", key=1)
        clk.advance(11)
        t.update(1, ["x"])
        self.assertEqual(t.update(1, ["x", "临时登记"]), ["临时登记"])
        self.assertEqual(t._sent_by_key, {})

    def test_process_job_isolates_self_loop_between_groups(self):
        d = FakeWeChat()
        d.add_window(1, "A群", ["a"])
        d.add_window(2, "B群", ["b"])
        br = make_bridge(d, limiter_over={"user_cooldown_s": 0})
        br.forward_all_group_messages = True
        br.poll_once()
        gid_a, gid_b = group_id_for_title("A群"), group_id_for_title("B群")
        self.assertEqual(br.process_job(bridge_mod.SendJob(gid_a, 1, "A群", "收到收到收到", 101, 1)), "sent")
        d.say(2, "李四: 收到收到收到")                                   # B 群群友恰好说了同样的话
        evs = br.poll_once()
        self.assertEqual([(e["group_id"], e["sender"]["nickname"]) for e in evs], [(gid_b, "李四")])
        self.assertEqual(br.tracker.unaligned_count, 0)


class OutboxTest(unittest.TestCase):
    def _bridge(self):
        d = FakeWeChat()
        d.add_window(1, "测试群", ["a"])
        br = make_bridge(d)
        br.poll_once()
        return br, group_id_for_title("测试群")

    def test_defaults(self):
        br, _ = self._bridge()
        self.assertEqual(br._outbox.maxlen, 300)
        self.assertIsNone(br._outbox_evt)
        self.assertEqual(len(br._boot_id), 8)
        self.assertEqual(br.outbox_dropped, 0)

    def test_emit_while_disconnected_buffers_and_injects_wx_eid(self):
        br, gid = self._bridge()
        ev = br.build_group_event(gid, "张三", "你好")
        self.assertFalse(br.emit_event(ev))                           # 返回值只表示是否已连接
        self.assertEqual(len(br._outbox), 1)
        ts_, eid, payload = br._outbox[0]
        self.assertEqual(eid, f"{br._boot_id}:{ev['message_id']}")
        self.assertEqual(ev["wx_eid"], eid)
        self.assertEqual(json.loads(payload)["wx_eid"], eid)
        self.assertEqual(ts_, br._clock())

    def test_existing_wx_eid_is_preserved_and_non_message_gets_none(self):
        br, gid = self._bridge()
        ev = br.build_group_event(gid, "张三", "你好")
        ev["wx_eid"] = "custom:1"
        br.emit_event(ev)
        self.assertEqual(br._outbox[0][1], "custom:1")
        meta = br._meta(meta_event_type="heartbeat")
        br.emit_event(meta)
        self.assertNotIn("wx_eid", meta)

    def test_connected_state_is_returned(self):
        br, gid = self._bridge()
        br._connected.set()
        self.assertTrue(br.emit_event(br.build_group_event(gid, "张三", "x")))

    def test_bounded_outbox_counts_overflow(self):
        br, gid = self._bridge()
        for i in range(305):
            br.emit_event(br.build_group_event(gid, "张三", f"m{i}"))
        self.assertEqual(len(br._outbox), 300)
        self.assertEqual(br.outbox_dropped, 5)
        self.assertIn("m5", br._outbox[0][2])                         # 最老的 5 条被挤掉


class _FlakyWS:
    def __init__(self, fail_first: int = 0):
        self.sent, self.fail = [], fail_first

    async def send(self, data):
        if self.fail > 0:
            self.fail -= 1
            raise ConnectionError("down")
        self.sent.append(data)


class OutboxPumpTest(unittest.IsolatedAsyncioTestCase):
    def _bridge(self):
        d = FakeWeChat()
        d.add_window(1, "测试群", ["a"])
        br = make_bridge(d)
        br.poll_once()
        br._outbox_evt = asyncio.Event()
        br._loop = asyncio.get_running_loop()
        return br, group_id_for_title("测试群")

    async def test_failed_send_keeps_head_and_resends_after_reconnect(self):
        br, gid = self._bridge()
        evs = [br.build_group_event(gid, "张三", f"m{i}") for i in range(3)]
        for ev in evs:
            br.emit_event(ev)
        bad = _FlakyWS(fail_first=1)
        with self.assertRaises(ConnectionError):
            await br._pump_outbox(bad)
        self.assertEqual(len(br._outbox), 3)                          # 发送失败：队首原样保留
        good = _FlakyWS()
        task = asyncio.create_task(br._pump_outbox(good))
        try:
            await until(lambda: len(good.sent) == 3 and not br._outbox)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual([json.loads(s)["message_id"] for s in good.sent], [e["message_id"] for e in evs])

    async def test_expired_events_are_dropped_and_counted(self):
        br, gid = self._bridge()
        old = br.build_group_event(gid, "张三", "过期的")
        br.emit_event(old)
        br.test_clock.advance(601)
        fresh = br.build_group_event(gid, "张三", "新鲜的")
        br.emit_event(fresh)
        ws = _FlakyWS()
        task = asyncio.create_task(br._pump_outbox(ws))
        try:
            await until(lambda: len(ws.sent) == 1 and not br._outbox)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(json.loads(ws.sent[0])["message_id"], fresh["message_id"])
        self.assertEqual(br.outbox_dropped, 1)

    async def test_event_within_ttl_is_still_sent(self):
        br, gid = self._bridge()
        br.emit_event(br.build_group_event(gid, "张三", "刚好没过期"))
        br.test_clock.advance(600)
        ws = _FlakyWS()
        task = asyncio.create_task(br._pump_outbox(ws))
        try:
            await until(lambda: len(ws.sent) == 1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(br.outbox_dropped, 0)

    async def test_emit_from_poll_thread_wakes_the_pump(self):
        br, gid = self._bridge()
        ws = _FlakyWS()
        task = asyncio.create_task(br._pump_outbox(ws))
        try:
            await asyncio.sleep(0.05)                                 # 泵已进入等待
            ev = br.build_group_event(gid, "张三", "跨线程")
            await asyncio.to_thread(br.emit_event, ev)
            await until(lambda: len(ws.sent) == 1, timeout=0.8)       # 靠 call_soon_threadsafe 即时唤醒，而非 1s 兜底
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(json.loads(ws.sent[0])["wx_eid"], ev["wx_eid"])


class ExplicitMediaLimiterTest(unittest.TestCase):
    """显式图片/文件发送必须与文本同走限流、熔断与夜间静默；被拦截时临时媒体仍被清理。"""

    def _setup(self, **kw):
        d = FakeWeChat()
        d.add_window(1, "测试群", ["a"])
        limiter_over = {"user_cooldown_s": 0}
        limiter_over.update(kw.pop("limiter_over", {}))
        br = make_bridge(d, limiter_over=limiter_over, **kw)
        br.poll_once()
        return d, br, group_id_for_title("测试群")

    def _img(self):
        path = render_text_to_png("附件")
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        return path

    def _job(self, gid, text="", image=None, **kw):
        return bridge_mod.SendJob(gid, 1, "测试群", text, kw.pop("user", 101), 1, image_path=image, **kw)

    def test_pure_image_is_blocked_by_night_silence_and_cleaned_up(self):
        d, br, gid = self._setup(start=ts(3))
        img = self._img()
        self.assertEqual(br.process_job(self._job(gid, image=img)), "dropped:night_silent")
        self.assertEqual(d.sent, [])
        self.assertFalse(os.path.exists(img))

    def test_image_plus_text_is_blocked_at_night_before_anything_is_sent(self):
        d, br, gid = self._setup(start=ts(3))
        img = self._img()
        self.assertEqual(br.process_job(self._job(gid, "配文", img)), "dropped:night_silent")
        self.assertEqual(d.sent, [])
        self.assertFalse(os.path.exists(img))

    def test_pure_image_daytime_is_sent_and_counts_toward_daily_quota(self):
        d, br, gid = self._setup(limiter_over={"daily_quota": 1})
        img1, img2 = self._img(), self._img()
        self.assertEqual(br.process_job(self._job(gid, image=img1)), "sent")
        self.assertEqual(br.process_job(self._job(gid, image=img2)), "dropped:daily_quota")
        self.assertEqual([k for k, *_ in d.sent], ["image"])
        self.assertFalse(os.path.exists(img1) or os.path.exists(img2))

    def test_image_and_text_cost_covers_both(self):
        d, br, gid = self._setup(limiter_over={"daily_quota": 2})
        img = self._img()
        self.assertEqual(br.process_job(self._job(gid, "好的", img)), "sent")
        self.assertEqual([k for k, *_ in d.sent], ["image", "text"])
        self.assertEqual(br.process_job(self._job(gid, "再来一条")), "dropped:daily_quota")
        d2, br2, gid2 = self._setup(limiter_over={"daily_quota": 1})
        img2 = self._img()
        self.assertEqual(br2.process_job(self._job(gid2, "好的", img2)), "dropped:daily_quota")
        self.assertEqual(d2.sent, [])
        self.assertFalse(os.path.exists(img2))

    def test_circuit_breaker_blocks_explicit_image(self):
        d, br, gid = self._setup()
        br.limiter.report_high_risk("test")
        img = self._img()
        self.assertEqual(br.process_job(self._job(gid, image=img)), "dropped:circuit_open")
        self.assertEqual(d.sent, [])
        self.assertFalse(os.path.exists(img))

    def test_group_burst_blocks_image(self):
        d, br, gid = self._setup(limiter_over={"group_burst": 1, "group_per_minute": 1.0})
        self.assertEqual(br.process_job(self._job(gid, "第一条")), "sent")
        img = self._img()
        self.assertEqual(br.process_job(self._job(gid, image=img)), "dropped:group_bucket")
        self.assertFalse(os.path.exists(img))

    def test_admin_private_night_exemption_still_applies_to_images(self):
        d, br, gid = self._setup(start=ts(3))
        br.admin_ids = {101}
        img = self._img()
        self.assertEqual(br.process_job(self._job(gid, image=img, is_private=True)), "sent")
        self.assertEqual([k for k, *_ in d.sent], ["image"])
        img2 = self._img()                                            # 非私聊管理员：不豁免
        self.assertEqual(br.process_job(self._job(gid, image=img2)), "dropped:night_silent")

    def test_missing_file_and_no_text_is_empty_drop(self):
        d, br, gid = self._setup()
        self.assertEqual(br.process_job(self._job(gid, image="Z:/不存在.png")), "dropped:empty")


class AvatarDhashTest(unittest.TestCase):
    @staticmethod
    def _img(kind):
        from PIL import Image
        w, h = 90, 80
        img = Image.new("L", (w, h))
        px = img.load()
        for y in range(h):
            for x in range(w):
                px[x, y] = {"desc": 255 - x * 2, "asc": x * 2}[kind]
        return img.convert("RGB")

    def test_compute_avatar_dhash_format_and_direction(self):
        desc = bridge_mod.compute_avatar_dhash(self._img("desc"))
        asc = bridge_mod.compute_avatar_dhash(self._img("asc"))
        self.assertRegex(desc, r"^d:[0-9a-f]{16}$")
        self.assertEqual(desc, "d:ffffffffffffffff")                  # 左比右亮：每一位都是 1
        self.assertEqual(asc, "d:0000000000000000")
        self.assertEqual(desc, bridge_mod.compute_avatar_dhash(self._img("desc")))   # 确定性

    def test_hamming_tolerance(self):
        m = bridge_mod.avatar_hash_matches
        allowed = {"d:ffffffffffffffff"}
        self.assertTrue(m(["d:ffffffffffffffff"], allowed))
        self.assertTrue(m(["d:ffffffffffffffc0"], allowed))            # 6 位不同：命中
        self.assertFalse(m(["d:ffffffffffffff80"], allowed))           # 7 位不同
        self.assertTrue(m(["d:ffffffffffffff80"], allowed, max_hamming=7))
        self.assertFalse(m(["d:ffffffffffffffc0"], allowed, max_hamming=5))
        self.assertTrue(m(["D:FFFFFFFFFFFFFFC0"], {"D:ffffffffffffffff"}))   # 大小写无关

    def test_legacy_8hex_is_exact_match_only(self):
        m = bridge_mod.avatar_hash_matches
        self.assertTrue(m(["6514106f"], {"6514106f"}))
        self.assertTrue(m(["6514106F"], {"6514106f"}))
        self.assertFalse(m(["6514106e"], {"6514106f"}))                # 差 1 位也不行
        self.assertTrue(m(["deadbeef", "d:0000000000000000"], {"6514106f", "deadbeef"}))
        self.assertFalse(m(["d:ffffffffffffffff"], {"6514106f"}))      # 新旧格式互不混比

    def test_empty_allowed_or_empty_observed_never_match(self):
        m = bridge_mod.avatar_hash_matches
        self.assertFalse(m(["6514106f"], set()))
        self.assertFalse(m(["d:ffffffffffffffff"], set()))
        self.assertFalse(m([], {"6514106f"}))
        self.assertFalse(m(["", ""], {"6514106f", "d:ffffffffffffffff"}))
        self.assertFalse(m([""], {""}))                                # 空串不能匹配空串

    def test_viewport_clipped_avatar_gets_no_hash_and_full_avatar_gets_both(self):
        from PIL import Image, ImageDraw
        d = FakeWeChat()
        win = Rect(0, 0, 400, 600)
        lst = Rect(0, 100, 400, 500)
        img = Image.new("RGB", (400, 600), (238, 238, 240))
        draw = ImageDraw.Draw(img)

        def avatar(y1):
            draw.rectangle((24, y1 + 6, 63, y1 + 45), fill=(40, 90, 160))
            draw.rectangle((30, y1 + 12, 45, y1 + 28), fill=(250, 200, 20))
            draw.rectangle((44, y1 + 30, 58, y1 + 40), fill=(220, 40, 40))

        avatar(120)   # 头像 126..166：完整落在可视区 100..500 内
        avatar(470)   # 头像 476..516：下半截被 500 的可视区下沿裁掉
        rows = [("张三: 完整可见", Rect(0, 120, 400, 200)), ("李四: 被裁半截", Rect(0, 470, 400, 550))]
        items = d._build_visual_chat_items(
            1, ("k",), [(n.split(": ")[1], r) for n, r in rows], img, win, lst, 100, 500,
            ocr_fn=lambda crops: {},
        )
        full, clipped = items
        self.assertRegex(full.avatar_hash, r"^[0-9a-f]{8}$")
        self.assertRegex(full.avatar_dhash, r"^d:[0-9a-f]{16}$")
        self.assertEqual(clipped.avatar_hash, "")
        self.assertEqual(clipped.avatar_dhash, "")
        self.assertFalse(clipped.is_own)
        # 该行之后以完整头像重新读到时才拿到哈希（并不会被缓存的空值污染）
        img2 = Image.new("RGB", (400, 600), (238, 238, 240))
        draw = ImageDraw.Draw(img2)
        avatar(300)
        again = d._build_visual_chat_items(
            1, ("k2",), [("再来一条", Rect(0, 300, 400, 380))], img2, win, lst, 100, 500, ocr_fn=lambda crops: {})[0]
        self.assertTrue(again.avatar_dhash.startswith("d:"))
        self.assertEqual(again.avatar_dhash, full.avatar_dhash)        # 同一头像、同一位置：哈希稳定

    def test_clipped_row_keeps_cached_nick_but_never_reuses_auth_hash(self):
        from PIL import Image, ImageDraw
        d = FakeWeChat()
        win, lst = Rect(0, 0, 400, 600), Rect(0, 100, 400, 500)

        def frame(y1):
            img = Image.new("RGB", (400, 600), (238, 238, 240))
            dr = ImageDraw.Draw(img)
            dr.rectangle((24, y1 + 6, 63, y1 + 45), fill=(40, 90, 160))
            dr.rectangle((30, y1 + 12, 45, y1 + 28), fill=(250, 200, 20))
            return img

        first = d._build_visual_chat_items(1, ("a",), [("同一条消息", Rect(0, 300, 400, 380))],
                                           frame(300), win, lst, 100, 500, ocr_fn=lambda c: {})[0]
        later = d._build_visual_chat_items(1, ("b",), [("同一条消息", Rect(0, 470, 400, 550))],
                                           frame(470), win, lst, 100, 500, ocr_fn=lambda c: {})[0]
        self.assertTrue(first.avatar_hash and first.avatar_dhash)
        self.assertEqual(later.sender, first.sender)                   # 昵称仅用于显示
        self.assertEqual((later.avatar_hash, later.avatar_dhash), ("", ""))

    def test_unobservable_row_fallback_never_reuses_cached_hash(self):
        from PIL import Image, ImageDraw
        d = FakeWeChat()
        win, lst = Rect(0, 0, 400, 600), Rect(0, 100, 400, 500)
        img = Image.new("RGB", (400, 600), (238, 238, 240))
        dr = ImageDraw.Draw(img)
        dr.rectangle((24, 306, 63, 345), fill=(40, 90, 160))
        dr.rectangle((30, 312, 45, 328), fill=(250, 200, 20))
        first = d._build_visual_chat_items(1, ("a",), [("同一条消息", Rect(0, 300, 400, 380))],
                                           img, win, lst, 100, 500, ocr_fn=lambda c: {})[0]
        self.assertTrue(first.avatar_hash)
        # 截图失败（win_img=None）：走缓存回落路径，昵称可显示，哈希必须为空
        again = d._build_visual_chat_items(1, ("b",), [("同一条消息", Rect(0, 300, 400, 380))],
                                           None, win, lst, 100, 500, ocr_fn=lambda c: {})[0]
        self.assertEqual(again.sender, first.sender)
        self.assertEqual((again.avatar_hash, again.avatar_dhash), ("", ""))

    def test_clipped_member_with_same_text_never_inherits_admin_identity(self):
        from PIL import Image, ImageDraw
        d = FakeWeChat()
        win, lst = Rect(0, 0, 400, 600), Rect(0, 100, 400, 500)

        def frame(y1):
            img = Image.new("RGB", (400, 600), (238, 238, 240))
            dr = ImageDraw.Draw(img)
            dr.rectangle((24, y1 + 6, 63, y1 + 45), fill=(40, 90, 160))
            dr.rectangle((30, y1 + 12, 45, y1 + 28), fill=(250, 200, 20))
            return img

        # 管理员 Alice 完整可见地发了一句话
        admin_row = d._build_visual_chat_items(
            1, ("a",), [("收到请回复", Rect(0, 300, 400, 380))], frame(300), win, lst, 100, 500,
            ocr_fn=lambda c: {h: "Alice" for h in c})[0]
        self.assertEqual(admin_row.sender, "Alice")
        cfg = copy.deepcopy(TEST_CONFIG)
        cfg.update(admin_users=["Alice"],
                   admin_avatar_hashes=[admin_row.avatar_dhash, admin_row.avatar_hash])
        br = OneBotWSBridge(cfg, FakeWeChat(), clock=FakeClock(ts(14)), sleep=lambda s: None)
        gid = group_id_for_title("测试群")
        ok = br.build_group_event(gid, "Alice", "收到请回复", avatar_hash=admin_row.avatar_hash,
                                  avatar_dhash=admin_row.avatar_dhash)
        self.assertEqual(ok["sender"]["role"], "admin")
        # 普通群友随后发完全相同文本，头像被视口裁切：不得继承管理员
        clipped = d._build_visual_chat_items(
            1, ("b",), [("收到请回复", Rect(0, 470, 400, 550))], frame(470), win, lst, 100, 500,
            ocr_fn=lambda c: {})[0]
        self.assertEqual((clipped.avatar_hash, clipped.avatar_dhash), ("", ""))
        ev = br.build_group_event(gid, clipped.sender, "收到请回复",
                                  avatar_hash=clipped.avatar_hash, avatar_dhash=clipped.avatar_dhash)
        self.assertEqual(ev["sender"]["role"], "member")
        self.assertNotEqual(ev["user_id"], user_id_for_name("Alice"))


class StrictBoolAndConfigTest(unittest.TestCase):
    def test_strict_bool_only_accepts_real_bool(self):
        sb = bridge_mod._strict_bool
        self.assertTrue(sb(True))
        self.assertFalse(sb(False, True))
        for bad in ("false", "False", "0", "no", "true", "1", 1, 0, None, [], {}):
            self.assertFalse(sb(bad), bad)
        self.assertTrue(sb("true", True))                              # 非 bool 一律回落 default

    def test_string_false_does_not_enable_unverified_admin(self):
        for raw in ("false", "0", "true", "1", 1):
            cfg = copy.deepcopy(TEST_CONFIG)
            cfg.update(admin_users=["Alice"], admin_avatar_hashes=[], allow_unverified_group_admin=raw)
            br = OneBotWSBridge(cfg, FakeWeChat(), clock=FakeClock(ts(14)), sleep=lambda s: None)
            self.assertFalse(br.allow_unverified_group_admin, raw)
            with self.assertLogs("wechat_onebot_bridge", "INFO"):
                ev = br.build_group_event(group_id_for_title("测试群"), "Alice", "hi")
            self.assertEqual(ev["sender"]["role"], "member")

    def test_null_admin_avatar_hashes_does_not_crash(self):
        cfg = copy.deepcopy(TEST_CONFIG)
        cfg.update(admin_users=["Alice"], admin_avatar_hashes=None)
        br = OneBotWSBridge(cfg, FakeWeChat(), clock=FakeClock(ts(14)), sleep=lambda s: None)
        self.assertEqual(br.admin_avatar_hashes, set())

    def test_private_branch_releases_pending_avatar_queues(self):
        class PrivFake(FakeWeChat):
            def is_private_title(self, title):
                return title == "Alice"

        d = PrivFake()
        d.add_window(1, "Alice", ["seed"])
        br = make_bridge(d)
        br.poll_once()                                                 # 建立基线
        d.windows[1]["items"].append(
            ChatItem("你好呀", False, "Alice", "", "aabbccdd", "d:" + "0" * 16))
        br.poll_once()
        self.assertEqual(br.tracker._pending_avatars, {})
        self.assertEqual(br.tracker._pending_dhashes, {})

class GroupAdminVerificationTest(unittest.TestCase):
    def _br(self, hashes=(), **extra):
        cfg = copy.deepcopy(TEST_CONFIG)
        cfg.update(admin_users=["Alice"], admin_avatar_hashes=list(hashes), **extra)
        br = OneBotWSBridge(cfg, FakeWeChat(), clock=FakeClock(ts(14)), sleep=lambda s: None)
        return br, group_id_for_title("测试群")

    def test_empty_hash_list_never_promotes_by_nickname_alone(self):
        br, gid = self._br()
        self.assertEqual(br.admin_avatar_hashes, set())
        with self.assertLogs("wechat_onebot_bridge", "WARNING"):
            ev = br.build_group_event(gid, "Alice", "hi", avatar_hash="aaaa1111", avatar_dhash="d:" + "0" * 16)
        self.assertEqual(ev["sender"]["role"], "member")
        self.assertNotEqual(ev["user_id"], user_id_for_name("Alice"))
        ev2 = br.build_group_event(gid, "Alice", "hi")                 # 连头像都没观测到
        self.assertEqual(ev2["sender"]["role"], "member")
        self.assertNotEqual(ev2["user_id"], user_id_for_name("Alice"))

    def test_explicit_opt_in_allows_nickname_only_admin(self):
        br, gid = self._br(allow_unverified_group_admin=True)
        ev = br.build_group_event(gid, "Alice", "hi")
        self.assertEqual((ev["sender"]["role"], ev["user_id"]), ("admin", user_id_for_name("Alice")))

    def test_opt_in_does_not_weaken_configured_hashes(self):
        br, gid = self._br(hashes=["6514106f"], allow_unverified_group_admin=True)
        ev = br.build_group_event(gid, "Alice", "hi", avatar_hash="deadbeef")
        self.assertEqual(ev["sender"]["role"], "member")

    def test_non_admin_nickname_is_member_either_way(self):
        br, gid = self._br()
        ev = br.build_group_event(gid, "路人", "hi", avatar_hash="aaaa1111")
        self.assertEqual((ev["sender"]["role"], ev["user_id"]), ("member", user_id_for_name("路人")))

    def test_legacy_hash_exact_and_dhash_hamming(self):
        base = "d:" + "f" * 16
        br, gid = self._br(hashes=["6514106f", base])
        real = br.build_group_event(gid, "Alice", "a", avatar_hash="6514106F")
        self.assertEqual((real["sender"]["role"], real["user_id"]), ("admin", user_id_for_name("Alice")))
        near = br.build_group_event(gid, "Alice", "b", avatar_hash="deadbeef", avatar_dhash="d:" + "f" * 14 + "c0")
        self.assertEqual(near["sender"]["role"], "admin")              # dHash 6 位以内：命中
        self.assertEqual(near["sender"]["avatar_dhash"], "d:" + "f" * 14 + "c0")
        self.assertEqual(near["sender"]["avatar_hash"], "deadbeef")
        far = br.build_group_event(gid, "Alice", "c", avatar_hash="deadbeef", avatar_dhash="d:" + "0" * 16)
        self.assertEqual(far["sender"]["role"], "member")
        self.assertNotEqual(far["user_id"], user_id_for_name("Alice"))

    def test_missing_avatar_with_configured_hashes_demotes_without_spoof_warning(self):
        br, gid = self._br(hashes=["6514106f"])
        with self.assertNoLogs("wechat_onebot_bridge", "WARNING"):
            ev = br.build_group_event(gid, "Alice", "hi")             # 头像被视口裁掉：无哈希
        self.assertEqual(ev["sender"]["role"], "member")
        self.assertNotIn("avatar_hash", ev["sender"])
        self.assertNotIn("avatar_dhash", ev["sender"])

    def test_dhash_travels_poll_to_event(self):
        d = FakeWeChat()
        d.add_window(1, "测试群", ["a"])
        br = make_bridge(d)
        br.poll_once()
        d.windows[1]["items"].append(ChatItem("张三: @哈基米 你好", False, "", "", "aaaa1111", "d:" + "a" * 16))
        ev = br.poll_once()[0]
        self.assertEqual(ev["sender"]["avatar_hash"], "aaaa1111")
        self.assertEqual(ev["sender"]["avatar_dhash"], "d:" + "a" * 16)


class HeartbeatObservabilityTest(unittest.TestCase):
    def _bridge(self, td, **drv_attrs):
        d = FakeWeChat()
        d.add_window(1, "测试群", ["a"])
        for k, v in drv_attrs.items():
            setattr(d, k, v)
        cfg = copy.deepcopy(TEST_CONFIG)
        cfg["heartbeat_file"] = os.path.join(td, "hb.json")
        clock = FakeClock(1_800_000_000.0)
        br = OneBotWSBridge(cfg, d, clock=clock, sleep=lambda s: None,
                            limiter=AntiBanRateLimiter(build_limiter_config(cfg["limiter"]), clock))
        return br, d, clock

    @staticmethod
    def _read(br):
        with open(br.heartbeat_file, encoding="utf-8") as f:
            return json.load(f)

    def test_new_fields_and_legacy_fields_present(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            br, d, _clk = self._bridge(td, atspi_errors=4)
            br.poll_once()
            hb = self._read(br)
            for k in ("ts", "windows", "logged_in", "connected"):      # watchdog.sh / Dashboard 依赖的老字段
                self.assertIn(k, hb)
            self.assertEqual((hb["windows"], hb["logged_in"], hb["connected"]), (1, True, False))
            self.assertEqual(hb["status"], "online")
            self.assertEqual(hb["atspi_errors"], 4)
            self.assertEqual((hb["unaligned_count"], hb["outbox_len"]), (0, 0))
            self.assertIsInstance(hb["poll_ms_p95"], float)
            self.assertGreaterEqual(hb["poll_ms_p95"], 0.0)

    def test_p95_over_last_30_polls(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            br, _d, _clk = self._bridge(td)
            br._poll_ms.extend(range(1, 41))                           # 只保留最近 30 次：11..40
            self.assertEqual(len(br._poll_ms), 30)
            self.assertEqual(br._poll_ms_p95(), 39.0)                  # ceil(0.95*30)=29 -> 第 29 个 = 39
            br._poll_ms.clear()
            self.assertEqual(br._poll_ms_p95(), 0.0)
            br._poll_ms.append(12.34)
            self.assertEqual(br._poll_ms_p95(), 12.3)

    def test_poll_duration_is_measured_in_milliseconds(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            br, _d, _clk = self._bridge(td)
            ticks = iter([10.0, 10.25])
            br._perf = lambda: next(ticks)
            br.poll_once()
            self.assertEqual(list(br._poll_ms), [250.0])
            self.assertEqual(self._read(br)["poll_ms_p95"], 250.0)

    def test_counts_unaligned_and_outbox_len(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            br, d, _clk = self._bridge(td)
            d.windows[1]["items"] = [ChatItem(f"h{i}") for i in range(20)]
            br.poll_once()
            d.windows[1]["items"] = [ChatItem(f"n{i}") for i in range(10)]     # 非瞬态：真重建基线
            br.poll_once()
            br.emit_event(br.build_group_event(group_id_for_title("测试群"), "张三", "x"))
            br._write_heartbeat(1, force=True)
            hb = self._read(br)
            self.assertEqual(hb["unaligned_count"], 1)
            self.assertEqual(hb["outbox_len"], 1)

    def test_status_login_required_when_no_windows(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            br, d, _clk = self._bridge(td)
            d.windows.clear()
            br.poll_once()
            hb = self._read(br)
            self.assertEqual((hb["windows"], hb["logged_in"], hb["status"]), (0, False, "login_required"))

    def test_status_driver_stalled_after_consecutive_failed_polls(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            br, d, clk = self._bridge(td)
            d.read_items = lambda h: (_ for _ in ()).throw(RuntimeError("atspi hang"))
            for _ in range(3):
                with self.assertLogs("wechat_onebot_bridge", "WARNING"):
                    br.poll_once()
                clk.advance(31)                                        # 越过写入节流
            hb = self._read(br)
            self.assertEqual(hb["status"], "driver_stalled")
            self.assertEqual(hb["atspi_errors"], 3)                    # 每次整窗读取失败都计入
            d.read_items = lambda h: [ChatItem("a")]
            br.poll_once()
            br._write_heartbeat(1, force=True)
            self.assertEqual(self._read(br)["status"], "online")       # 恢复后回到 online

    def test_status_driver_stalled_when_single_poll_is_too_slow(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            br, _d, _clk = self._bridge(td)
            ticks = iter([0.0, 45.0])
            br._perf = lambda: next(ticks)
            br.poll_once()
            self.assertEqual(self._read(br)["status"], "driver_stalled")

    def test_non_numeric_driver_attribute_is_ignored(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            br, _d, _clk = self._bridge(td, atspi_errors="n/a")
            self.assertEqual(br._atspi_errors(), 0)


class BridgeSegMarkerTest(unittest.TestCase):
    def test_process_job_sends_each_seg_marker_part_as_own_message(self):
        d = FakeWeChat()
        d.add_window(1, "测试群", ["a"])
        br = make_bridge(d, limiter_over={"user_cooldown_s": 0})
        br.poll_once()
        gid = group_id_for_title("测试群")
        res = br.process_job(bridge_mod.SendJob(gid, 1, "测试群", "先说这个{{SEG}}再说那个{{SEG}}最后一句{{SEG", 101, 1))
        self.assertEqual(res, "sent")
        self.assertEqual([p for k, _h, p in d.sent if k == "text"], ["先说这个", "再说那个", "最后一句"])
        self.assertEqual(br.poll_once(), [])                          # 三段回显都被防自回环吞掉，没有残留标记


if __name__ == "__main__":
    unittest.main(verbosity=2)
