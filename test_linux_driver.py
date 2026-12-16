"""WeChatLinuxATSPIDriver 与跨平台视觉抽象单元测试（离线可跑，无需 GUI / pyatspi）。"""
import base64
import io
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageDraw

from wechat_linux_driver import (
    WeChatLinuxATSPIDriver,
    _parse_xprop_client_list,
    _scale_rect,
    xclip_set,
)
from wechat_onebot_bridge import (
    ChatItem,
    OneBotWSBridge,
    Rect,
    WeChatSingleWindowDriver,
    WindowInfo,
    WindowMessageTracker,
    create_driver,
    crop_bubble_image_b64,
    is_timestamp_or_system_row,
    locate_quote_thumb,
    ocr_nicknames_tesseract,
    split_wechat_quote,
    user_id_for_name,
)


class _FakeExtents:
    def __init__(self, x: int, y: int, w: int, h: int) -> None:
        self.x, self.y, self.width, self.height = x, y, w, h


class _FakeComponent:
    def __init__(self, box: tuple[int, int, int, int]) -> None:
        self._box = box

    def getExtents(self, _coord=0):
        return _FakeExtents(*self._box)


class _FakeNode:
    def __init__(self, role: str, name: str = "", box: tuple[int, int, int, int] = (0, 0, 0, 0),
                 children=None, *, dead: bool = False) -> None:
        self._role = role
        self._name = name
        self._box = box
        self._children = list(children or [])
        self._dead = dead

    def getRoleName(self) -> str:
        if self._dead:
            raise RuntimeError("atspi_error: No such object path")
        return self._role

    @property
    def name(self) -> str:
        if self._dead:
            raise RuntimeError("atspi_error: No such object path")
        return self._name

    @property
    def childCount(self) -> int:
        if self._dead:
            raise RuntimeError("atspi_error: No such object path")
        return len(self._children)

    def getChildAtIndex(self, idx: int):
        if self._dead:
            raise RuntimeError("atspi_error: No such object path")
        return self._children[idx]

    def queryComponent(self):
        if self._dead:
            raise RuntimeError("atspi_error: No such object path")
        return _FakeComponent(self._box)


def _build_fake_weixin_desktop(
    *,
    title: str = "demo-group(5)",
    input_name: str = "demo-group",
    locked: bool = False,
    messages=None,
    chats=None,
    new_msg_pill: bool = True,
    with_dead_sibling: bool = True,
    quote_menu: bool = False,
):
    msg_items = list(messages if messages is not None else [
        _FakeNode("list item", "10:04", (475, 195, 578, 41)),
        _FakeNode("list item", "你好呀", (475, 236, 578, 72)),
        _FakeNode("list item", "图片", (475, 308, 578, 120)),
        _FakeNode("list item", "我的回复", (475, 428, 578, 72)),
    ])
    chat_items = list(chats if chats is not None else [
        _FakeNode("list item", "File Transfer\n\n\n", (235, 193, 240, 65)),
        _FakeNode("list item", "demo-group\nowner: 消防栓\n10:22\n", (235, 323, 240, 65)),
    ])
    inner_children = [
        _FakeNode("label", title, (491, 159, 408, 18)),
        _FakeNode("list", "Messages", (475, 193, 578, 418), msg_items),
        _FakeNode("list", "Chats", (235, 193, 240, 558), chat_items),
        _FakeNode("text", input_name, (495, 620, 542, 79)),
        _FakeNode("push button", "Send", (978, 709, 55, 24)),
        _FakeNode("push button", "Send File", (563, 707, 28, 28)),
        _FakeNode("label", "Weixin for Linux is locked.", (300, 300, 260, 24) if locked else (0, 0, 0, 0)),
    ]
    if new_msg_pill:
        inner_children.append(_FakeNode("push button", "16 new message(s)", (861, 193, 178, 48)))
    if with_dead_sibling:
        inner_children.insert(1, _FakeNode("panel", "", (0, 0, 0, 0), dead=True))

    frame = _FakeNode("frame", "Weixin", (174, 112, 880, 640), [
        _FakeNode("panel", "", (174, 112, 880, 640), inner_children),
    ])
    app_children = [frame]
    if quote_menu:
        app_children.append(_FakeNode("menu", "", (560, 320, 120, 180), [
            _FakeNode("menu item", "Quote", (565, 340, 110, 28)),
        ]))
    app = _FakeNode("application", "wechat", (0, 0, 0, 0), app_children)
    return _FakeNode("desktop", "", (0, 0, 1280, 900), [app])


def _render_fake_linux_window_img(frame_rect: Rect, msg_list_rect: Rect, rows: list[tuple[str, Rect]], *,
                                  has_pill: bool = True) -> Image.Image:
    """合成与 AT-SPI 物理坐标对齐的假微信主界面图像，验证抠图、左右头像、浮层屏蔽与高分辨率采样。"""
    w = frame_rect.right - frame_rect.left
    h = frame_rect.bottom - frame_rect.top
    bg = (238, 238, 240)
    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)
    # 左侧栏与聊天列表分界区涂深色
    lx1 = msg_list_rect.left - frame_rect.left
    lx2 = msg_list_rect.right - frame_rect.left
    draw.rectangle([0, 0, lx1 - 1, h - 1], fill=(247, 247, 247))

    for kind, ir in rows:
        y1 = ir.top - frame_rect.top
        if kind == "timestamp":
            # 居中时间戳无头像
            draw.rectangle([lx1 + 260, y1 + 14, lx1 + 310, y1 + 26], fill=(150, 150, 150))
        elif kind == "other_text":
            draw.rectangle([lx1 + 20, y1 + 8, lx1 + 56, y1 + 44], fill=(40, 120, 210))
            draw.rectangle([lx1 + 74, y1 + 8, lx1 + 125, y1 + 22], fill=(130, 130, 130))
            draw.rectangle([lx1 + 74, y1 + 28, lx1 + 240, y1 + 64], fill=(255, 255, 255))
        elif kind == "other_image":
            draw.rectangle([lx1 + 20, y1 + 8, lx1 + 56, y1 + 44], fill=(210, 90, 60))
            draw.rectangle([lx1 + 74, y1 + 8, lx1 + 125, y1 + 22], fill=(130, 130, 130))
            draw.rectangle([lx1 + 74, y1 + 30, lx1 + 210, y1 + 110], fill=(20, 180, 120))
        elif kind == "self_text":
            draw.rectangle([lx2 - 56, y1 + 8, lx2 - 20, y1 + 44], fill=(80, 160, 70))
            draw.rectangle([lx2 - 210, y1 + 16, lx2 - 74, y1 + 56], fill=(149, 236, 105))

    if has_pill:
        # 右上角 "16 new message(s)" 浮层按钮
        draw.rectangle([lx2 - 190, msg_list_rect.top - frame_rect.top + 4, lx2 - 10, msg_list_rect.top - frame_rect.top + 50],
                       fill=(255, 255, 255), outline=(200, 200, 200))
    return img


class LinuxDriverUnitTest(unittest.TestCase):
    def setUp(self):
        self._tmp_cache = tempfile.NamedTemporaryFile(prefix="wxbot_test_av_", suffix=".json", delete=False)
        self._tmp_cache.close()
        os.remove(self._tmp_cache.name)
        self._patcher = patch("wechat_onebot_bridge.AVATAR_CACHE_PATH", self._tmp_cache.name)
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        if os.path.exists(self._tmp_cache.name):
            os.remove(self._tmp_cache.name)

    def test_create_driver_selection_and_timestamp_helpers(self):
        with patch.object(sys, "platform", "linux"):
            drv = create_driver({"allowed_groups": ["demo-group"]})
            self.assertIsInstance(drv, WeChatLinuxATSPIDriver)
            self.assertEqual(drv.allowed_groups, ("demo-group",))

        with patch.object(sys, "platform", "win32"):
            drv_win = create_driver({"allowed_groups": ["测试群"]})
            self.assertIsInstance(drv_win, WeChatSingleWindowDriver)
            drv_forced = create_driver({"driver": "linux_atspi", "allowed_groups": ["测试群"]})
            self.assertIsInstance(drv_forced, WeChatLinuxATSPIDriver)

        self.assertTrue(is_timestamp_or_system_row("10:04"))
        self.assertTrue(is_timestamp_or_system_row("Yesterday 21:15"))
        self.assertTrue(is_timestamp_or_system_row("2026年11月24日 09:05"))
        self.assertTrue(is_timestamp_or_system_row("张三 撤回了一条消息"))
        self.assertFalse(is_timestamp_or_system_row("10:04 在吗"))
        self.assertFalse(is_timestamp_or_system_row("0881"))

    def test_shared_visual_helpers_support_list_x1_offset(self):
        # 构造左偏 list_x1=300 的窗口图，验证 crop_bubble_image_b64 与 locate_quote_thumb 不再写死 x=0
        wr = Rect(100, 50, 1000, 700)
        lr = Rect(400, 130, 980, 620)
        bg = (238, 238, 240)
        img = Image.new("RGB", (900, 650), bg)
        draw = ImageDraw.Draw(img)
        # 左侧导航涂白以免干扰
        draw.rectangle([0, 0, 290, 649], fill=(245, 245, 245))
        # list_x1=300 处气泡：x = 300+80 .. 300+200, y = 120..210
        draw.rectangle([380, 120, 500, 210], fill=(30, 140, 220))
        b64 = crop_bubble_image_b64(img, 900, 80, 570, 90, 220, bg_rgb=bg, list_x1=300, list_x2=880)
        self.assertTrue(b64.startswith("base64://"))
        decoded = Image.open(io.BytesIO(base64.b64decode(b64[len("base64://"):])))
        self.assertGreaterEqual(decoded.width, 100)

        # 引用竖线在 list_x1+72 (=372), 缩略图在 list_x1+140..180 (=440..480)
        draw.rectangle([372, 260, 374, 300], fill=(180, 180, 180))
        draw.rectangle([440, 265, 476, 298], fill=(220, 70, 50))
        cr = Rect(400, 280, 980, 375)
        cx, cy = locate_quote_thumb(img, wr, cr, 80, 570, ref_sender="张三", list_rect=lr)
        # 预期命中 100 + (440+476)//2 = 558
        self.assertAlmostEqual(cx, 558, delta=4)
        self.assertAlmostEqual(cy, 50 + (265 + 298) // 2, delta=4)

    def test_scan_windows_dpi_scaling_lock_and_dead_node_resilience(self):
        phys_rect = Rect(181, 117, 1098, 784)  # 917x667 (~1.042x of 880x640)
        x11_windows = [
            (4194754, "", phys_rect),
            (16777233, "Weixin", phys_rect),
        ]

        unlocked_desktop = _build_fake_weixin_desktop(locked=False, with_dead_sibling=True)
        drv = WeChatLinuxATSPIDriver(
            ["demo-group"],
            desktop_factory=lambda: unlocked_desktop,
            x11_lister=lambda: x11_windows,
        )
        wins = drv.scan_windows()
        self.assertEqual(wins, [WindowInfo(16777233, "demo-group(5)")])
        self.assertEqual(drv.window_title(16777233), "demo-group(5)")
        scaled = _scale_rect(Rect(475, 193, 1053, 611), Rect(174, 112, 1054, 752), phys_rect, 917 / 880, 667 / 640)
        self.assertAlmostEqual(scaled.left, 495, delta=1)
        self.assertAlmostEqual(scaled.top, 201, delta=1)

        # 锁屏状态必须返回空列表和空标题
        locked_desktop = _build_fake_weixin_desktop(locked=True)
        drv_locked = WeChatLinuxATSPIDriver(
            ["demo-group"],
            desktop_factory=lambda: locked_desktop,
            x11_lister=lambda: x11_windows,
        )
        self.assertEqual(drv_locked.scan_windows(), [])
        self.assertEqual(drv_locked.window_title(16777233), "")

    def test_read_items_visual_filters_timestamps_masks_pill_and_ocr(self):
        phys_rect = Rect(181, 117, 1098, 784)
        desktop = _build_fake_weixin_desktop(new_msg_pill=True)
        drv = WeChatLinuxATSPIDriver(
            ["demo-group"],
            desktop_factory=lambda: desktop,
            x11_lister=lambda: [(16777233, "Weixin", phys_rect)],
            ocr_fn=lambda crops: {h: f"昵称_{idx}" for idx, h in enumerate(crops, 1)},
        )
        frame = drv._find_frame(16777233)
        self.assertIsNotNone(frame)
        # 按 AT-SPI 行坐标缩放构造完美对齐的虚拟窗口截图
        img_rows = [
            ("timestamp", frame.scale(Rect(475, 195, 1053, 236))),
            ("other_text", frame.scale(Rect(475, 236, 1053, 308))),
            ("other_image", frame.scale(Rect(475, 308, 1053, 428))),
            ("self_text", frame.scale(Rect(475, 428, 1053, 500))),
        ]
        fake_img = _render_fake_linux_window_img(phys_rect, frame.msg_list_rect, img_rows, has_pill=True)
        drv._capture_fn = lambda _r: fake_img

        items = drv.read_items(16777233)
        # 10:04 时间戳行被滤除，剩余 3 条有效消息
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0].text, "你好呀")
        self.assertFalse(items[0].is_own)
        self.assertTrue(items[0].sender.startswith("昵称_"))

        self.assertEqual(items[1].text, "图片")
        self.assertFalse(items[1].is_own)
        self.assertTrue(items[1].image_b64.startswith("base64://"))

        self.assertEqual(items[2].text, "我的回复")
        self.assertTrue(items[2].is_own)
        self.assertEqual(items[2].sender, "")

    def test_read_items_exposes_avatar_dhash_and_survives_nick_healing(self):
        phys_rect = Rect(181, 117, 1098, 784)
        msgs = [
            _FakeNode("list item", "10:04", (475, 195, 578, 41)),
            _FakeNode("list item", "哪来的", (475, 236, 578, 72)),
        ]
        chats = [_FakeNode("list item", "demo-group\n[2]\n揚🐑: 哪来的\n14:21\n", (235, 193, 240, 65))]
        desktop = _build_fake_weixin_desktop(messages=msgs, chats=chats, new_msg_pill=False)
        drv = WeChatLinuxATSPIDriver(
            ["demo-group"], desktop_factory=lambda: desktop,
            x11_lister=lambda: [(16777233, "Weixin", phys_rect)],
            ocr_fn=lambda crops: {h: "揭办" for h in crops},
            xclip_fn=lambda *_a: None, xdotool_fn=lambda *_a: None, settle_s=0.0, sleep=lambda _s: None,
        )
        frame = drv._find_frame(16777233)
        rows = [("other_text", frame.scale(Rect(475, 236, 1053, 308)))]
        drv._capture_fn = lambda _r: _render_fake_linux_window_img(phys_rect, frame.msg_list_rect, rows, has_pill=False)
        item = drv.read_items(16777233)[0]
        self.assertEqual(item.sender, "揚🐑")                          # Chats 预览自愈后的昵称
        self.assertRegex(item.avatar_hash, r"^[0-9a-f]{8}$")           # 旧 8 位 md5 照旧透传
        self.assertRegex(item.avatar_dhash, r"^d:[0-9a-f]{16}$")       # 新 64 位 dHash 同样透传
        meta = drv._item_meta_cache[(16777233, "哪来的")]
        self.assertEqual((meta[1], meta[2], meta[3]), ("揚🐑", item.avatar_hash, item.avatar_dhash))

    def test_read_items_skips_hash_for_avatar_clipped_by_list_viewport(self):
        phys_rect = Rect(181, 117, 1098, 784)
        msgs = [
            _FakeNode("list item", "完整可见的一行", (475, 236, 578, 72)),
            _FakeNode("list item", "被底边裁掉半截头像", (475, 580, 578, 72)),   # 列表底边 y=611
        ]
        desktop = _build_fake_weixin_desktop(messages=msgs, new_msg_pill=False)
        drv = WeChatLinuxATSPIDriver(
            ["demo-group"], desktop_factory=lambda: desktop,
            x11_lister=lambda: [(16777233, "Weixin", phys_rect)],
            ocr_fn=lambda crops: {h: "昵称" for h in crops},
            xclip_fn=lambda *_a: None, xdotool_fn=lambda *_a: None, settle_s=0.0, sleep=lambda _s: None,
        )
        frame = drv._find_frame(16777233)
        rows = [("other_text", frame.scale(Rect(475, 236, 1053, 308))),
                ("other_text", frame.scale(Rect(475, 580, 1053, 652)))]
        drv._capture_fn = lambda _r: _render_fake_linux_window_img(phys_rect, frame.msg_list_rect, rows, has_pill=False)
        items = drv.read_items(16777233)
        self.assertEqual([i.text for i in items], ["完整可见的一行", "被底边裁掉半截头像"])
        self.assertTrue(items[0].avatar_hash and items[0].avatar_dhash.startswith("d:"))
        self.assertEqual((items[1].avatar_hash, items[1].avatar_dhash), ("", ""))   # 被裁剪：不算哈希
        self.assertFalse(items[1].is_own)

    def test_heal_sender_never_backfills_cached_hash_into_unobserved_avatar(self):
        phys_rect = Rect(181, 117, 1098, 784)
        msgs = [
            _FakeNode("list item", "10:04", (475, 195, 578, 41)),
            _FakeNode("list item", "哪来的", (475, 236, 578, 72)),
        ]
        chats = [_FakeNode("list item", "demo-group\n[2]\n揚🐑: 哪来的\n14:21\n", (235, 193, 240, 65))]
        desktop = _build_fake_weixin_desktop(messages=msgs, chats=chats, new_msg_pill=False)
        drv = WeChatLinuxATSPIDriver(
            ["demo-group"], desktop_factory=lambda: desktop,
            x11_lister=lambda: [(16777233, "Weixin", phys_rect)],
            ocr_fn=lambda crops: {}, xclip_fn=lambda *_a: None, xdotool_fn=lambda *_a: None,
            settle_s=0.0, sleep=lambda _s: None,
        )
        frame = drv._find_frame(16777233)
        # 历史上同文本在别处被完整观测过（可能是管理员）：msg_avatar_map 里留有旧哈希
        drv._msg_avatar_map["哪来的"] = "aabbccdd"
        items = [ChatItem("哪来的", False, "揭办", "", "", "")]      # 本次头像未观测到
        healed = drv._heal_sender_from_chats(16777233, frame, ("k",), items)
        self.assertEqual(healed[-1].sender, "揚🐑")                    # 昵称仍可自愈
        self.assertEqual((healed[-1].avatar_hash, healed[-1].avatar_dhash), ("", ""))
        meta = drv._item_meta_cache[(16777233, "哪来的")]
        self.assertEqual((meta[2], meta[3]), ("", ""))

        # 本次真实观测到的哈希则原样保留
        obs = [ChatItem("哪来的", False, "揭办", "", "11223344", "d:" + "f" * 16)]
        healed2 = drv._heal_sender_from_chats(16777233, frame, ("k2",), obs)
        self.assertEqual((healed2[-1].avatar_hash, healed2[-1].avatar_dhash), ("11223344", "d:" + "f" * 16))

    def test_atspi_read_errors_are_counted_for_heartbeat(self):
        from wechat_linux_driver import _safe_box, _safe_children, _safe_name, _safe_role, atspi_error_count

        before = atspi_error_count()
        dead = _FakeNode("label", "x", (0, 0, 10, 10), dead=True)
        self.assertEqual(_safe_name(dead), "")
        self.assertEqual(_safe_role(dead), "")
        self.assertIsNone(_safe_box(dead))
        self.assertEqual(_safe_children(dead), [])
        self.assertEqual(atspi_error_count() - before, 4)

        class _NoComponent:
            def queryComponent(self):
                raise NotImplementedError

        self.assertIsNone(_safe_box(_NoComponent()))                   # 节点本来就没有 Component：不算读错
        self.assertEqual(atspi_error_count() - before, 4)

        drv = WeChatLinuxATSPIDriver(["demo-group"], desktop_factory=lambda: dead)
        self.assertEqual(drv.atspi_errors, atspi_error_count())
        br = OneBotWSBridge({"bot_names": ["哈基米"]}, drv, sleep=lambda _s: None)
        self.assertEqual(br._atspi_errors(), atspi_error_count())      # 桥接心跳上报的就是驱动累计读错数

    def test_scan_windows_auto_clicks_single_allowed_group_in_chats(self):
        phys_rect = Rect(181, 117, 1098, 784)
        state = {"active": "File Transfer"}
        cmds = []

        def desktop_fn():
            return _build_fake_weixin_desktop(
                title=state["active"],
                input_name=state["active"],
            )

        def fake_xdotool(*args):
            cmds.append(args)
            if args[0] == "mousemove":
                state["active"] = "demo-group(5)"

        drv = WeChatLinuxATSPIDriver(
            ["demo-group"],
            desktop_factory=desktop_fn,
            x11_lister=lambda: [(16777233, "Weixin", phys_rect)],
            xdotool_fn=fake_xdotool,
            sleep=lambda _s: None,
        )
        wins = drv.scan_windows()
        self.assertEqual(wins, [WindowInfo(16777233, "demo-group(5)")])
        self.assertTrue(any(c[0] == "mousemove" and c[-1] == "1" for c in cmds))

    def test_send_text_quote_fallback_and_send_file(self):
        phys_rect = Rect(181, 117, 1098, 784)
        clip_calls = []
        xdotool_calls = []

        desktop = _build_fake_weixin_desktop(quote_menu=False)
        drv = WeChatLinuxATSPIDriver(
            ["demo-group"],
            desktop_factory=lambda: desktop,
            x11_lister=lambda: [(16777233, "Weixin", phys_rect)],
            xclip_fn=lambda data, mime="": clip_calls.append((mime, data)),
            xdotool_fn=lambda *a: xdotool_calls.append(a),
            settle_s=0.0,
            sleep=lambda _s: None,
        )
        res = drv.send_text(16777233, "demo-group(5)", "你好", quote_target="不存在的消息", quote_sender="张三")
        self.assertTrue(res.ok)
        self.assertEqual(clip_calls[-1], ("", "@张三 你好".encode("utf-8")))
        self.assertIn(("key", "--clearmodifiers", "ctrl+v"), xdotool_calls)
        # Send 按钮物理坐标应经过缩放落在右侧发送按钮上 (> 1000)
        click_xs = [int(a[1]) for a in xdotool_calls if a[0] == "mousemove" and a[-1] == "1"]
        self.assertTrue(any(x > 1000 for x in click_xs))

        # 若 AT-SPI 出现原生 Quote 菜单，则点击 Quote 且不重复加 @张三
        clip_calls.clear()
        desktop_quote = _build_fake_weixin_desktop(quote_menu=True)
        drv._desktop_factory = lambda: desktop_quote
        res_q = drv.send_text(16777233, "demo-group(5)", "收到", quote_target="你好呀", quote_sender="张三")
        self.assertTrue(res_q.ok)
        self.assertEqual(clip_calls[-1], ("", "收到".encode("utf-8")))

        # 图片转 PNG 剪贴板；普通文件走 text/uri-list
        with tempfile.TemporaryDirectory() as td:
            jpg_path = os.path.join(td, "pic.jpg")
            Image.new("RGB", (20, 20), (10, 20, 30)).save(jpg_path)
            doc_path = os.path.join(td, "report.html")
            with open(doc_path, "w", encoding="utf-8") as f:
                f.write("<html>ok</html>")

            clip_calls.clear()
            self.assertTrue(drv.send_image(16777233, "demo-group(5)", jpg_path).ok)
            self.assertEqual(clip_calls[-1][0], "image/png")
            self.assertTrue(clip_calls[-1][1].startswith(b"\x89PNG"))

            clip_calls.clear()
            self.assertTrue(drv.send_image(16777233, "demo-group(5)", doc_path).ok)
            self.assertEqual(clip_calls[-1][0], "text/uri-list")
            self.assertIn("report.html", clip_calls[-1][1].decode("utf-8"))

    def test_capture_highres_image_preview_window(self):
        phys_rect = Rect(181, 117, 1098, 784)
        preview_rect = Rect(200, 100, 700, 600)
        desktop = _build_fake_weixin_desktop()
        state = {"preview_open": False}
        xdotool_calls = []

        def x11_fn():
            wins = [(16777233, "Weixin", phys_rect)]
            if state["preview_open"]:
                wins.append((99999, "Preview", preview_rect))
            return wins

        def xdo_fn(*args):
            xdotool_calls.append(args)
            if args[0] == "mousemove":
                state["preview_open"] = True

        def cap_fn(rect: Rect):
            return Image.new("RGB", (rect.width, rect.bottom - rect.top), (60, 120, 180))

        drv = WeChatLinuxATSPIDriver(
            ["demo-group"],
            desktop_factory=lambda: desktop,
            x11_lister=x11_fn,
            capture_fn=cap_fn,
            xdotool_fn=xdo_fn,
            sleep=lambda _s: None,
        )
        b64 = drv.capture_highres_image(16777233, sender="LY")
        self.assertTrue(b64.startswith("base64://"))
        self.assertIn(("key", "Escape"), xdotool_calls)
        self.assertEqual(drv.get_recent_image(16777233, "LY"), b64)

    def test_xclip_set_uses_devnull_and_tesseract_ocr_fallback(self):
        with patch("wechat_linux_driver.subprocess.run") as mock_run:
            mock_run.return_value = SimpleNamespace(returncode=0)
            xclip_set(b"hello", "text/plain", env={"DISPLAY": ":1"})
            _, kw = mock_run.call_args
            self.assertEqual(kw["input"], b"hello")
            import subprocess as _sp
            self.assertEqual(kw["stdout"], _sp.DEVNULL)
            self.assertEqual(kw["stderr"], _sp.DEVNULL)

        with patch("shutil.which", return_value=None):
            self.assertEqual(ocr_nicknames_tesseract({"a": Image.new("RGB", (40, 20))}), {})

        self.assertEqual(
            _parse_xprop_client_list("_NET_CLIENT_LIST(WINDOW): window id # 0x1000011, 0x100fb84\n"),
            [16777233, 16841604],
        )

        # 验证 __main__ 与模块双加载场景下异构 ChatItem 对象不会被 str() 序列化污染
        tracker = WindowMessageTracker()
        foreign_base = SimpleNamespace(text="旧消息", is_own=False, sender="张三", image_b64="")
        self.assertEqual(tracker.update(1, [foreign_base]), [])
        foreign_new = SimpleNamespace(text="@哈基米 test", is_own=False, sender="owner", image_b64="")
        self.assertEqual(tracker.update(1, [foreign_base, foreign_new]), ["owner: @哈基米 test"])

        # 验证 _activate 不使用 --sync 以防 Openbox/Xvfb 阻塞超时
        calls = []
        drv_act = WeChatLinuxATSPIDriver(["demo-group"], xdotool_fn=lambda *a: calls.append(a), sleep=lambda _s: None)
        drv_act._activate(16777233)
        self.assertEqual(calls[0], ("windowactivate", "16777233"))
        self.assertNotIn("--sync", calls[0])

    def test_english_image_quote_unmentioned_context_and_chats_nick_healing(self):
        # 1. 英文 Quote 格式与中文 Quote 格式均能正确拆解
        self.assertEqual(
            split_wechat_quote("在哪买的\nQuote 揚🐑's message: [Image]"),
            ("在哪买的", "Quote 揚🐑's message: [Image]", "揚🐑", "[Image]"),
        )

        # 2. 英文 "Image" 气泡抠图 + Chats 原文昵称自愈把 OCR 误识的 "揭办" 修正为 "揚🐑"
        phys_rect = Rect(181, 117, 1098, 784)
        msgs = [
            _FakeNode("list item", "10:04", (475, 195, 578, 41)),
            _FakeNode("list item", "Image", (475, 236, 578, 120)),
            _FakeNode("list item", "哪来的", (475, 356, 578, 72)),
        ]
        chats = [
            _FakeNode("list item", "demo-group\n[2]\n揚🐑: 哪来的\n14:21\n", (235, 193, 240, 65)),
        ]
        desktop = _build_fake_weixin_desktop(messages=msgs, chats=chats, new_msg_pill=False)
        drv = WeChatLinuxATSPIDriver(
            ["demo-group"],
            desktop_factory=lambda: desktop,
            x11_lister=lambda: [(16777233, "Weixin", phys_rect)],
            ocr_fn=lambda crops: {h: "揭办" for h in crops},
            xclip_fn=lambda *_a: None,
            xdotool_fn=lambda *_a: None,
            settle_s=0.0,
            sleep=lambda _s: None,
        )
        frame = drv._find_frame(16777233)
        img_rows = [
            ("timestamp", frame.scale(Rect(475, 195, 1053, 236))),
            ("other_image", frame.scale(Rect(475, 236, 1053, 356))),
            ("other_text", frame.scale(Rect(475, 356, 1053, 428))),
        ]
        drv._capture_fn = lambda _r: _render_fake_linux_window_img(phys_rect, frame.msg_list_rect, img_rows, has_pill=False)

        items = drv.read_items(16777233)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].text, "Image")
        self.assertTrue(items[0].image_b64.startswith("base64://"))
        self.assertEqual(items[1].text, "哪来的")
        self.assertEqual(items[1].sender, "揚🐑")

        # 3. 无 @ 触发的 "哪来的" 在 forward_all_group_messages=True 下也应关联楼上刚发的 Image
        class _FakeBridgeDriver:
            def __init__(self):
                self._step = 0
                self.captured = 0
            def scan_windows(self):
                return [WindowInfo(16777233, "demo-group(5)")]
            def read_items(self, _hwnd):
                self._step += 1
                if self._step == 1:
                    return [ChatItem("旧消息", sender="owner")]
                return [
                    ChatItem("旧消息", sender="owner"),
                    ChatItem("Image", sender="owner", image_b64="base64://AAAA"),
                    ChatItem("哪来的", sender="揚🐑"),
                ]
            def capture_highres_image(self, *_a, **_kw):
                self.captured += 1
                return "base64://HIGHRES"

        fd = _FakeBridgeDriver()
        br = OneBotWSBridge({"bot_names": ["哈基米"], "forward_all_group_messages": True}, fd)
        self.assertEqual(br.poll_once(), [])
        evs = br.poll_once()
        self.assertEqual(len(evs), 2)
        self.assertEqual(fd.captured, 0)  # 非 @ 普通转发不主动点击打开大图预览窗，直接带缩略图
        self.assertEqual(evs[1]["message"][0]["data"]["text"], "哪来的")
        self.assertEqual(evs[1]["message"][1]["type"], "image")
        self.assertEqual(evs[1]["message"][1]["data"]["file"], "base64://AAAA")

        # 4. quote_sender 为占位符 "群友_717e" 时绝不拼接 "@群友_717e "，且无右键菜单时不触发 Escape
        sent = []
        xdo_log = []
        drv._xclip_fn = lambda data, _mime="": sent.append(data.decode("utf-8"))
        drv._xdotool_fn = lambda *a: xdo_log.append(a)
        drv.send_text(16777233, "demo-group(5)", "你好", quote_target="不存在", quote_sender="群友_717e")
        self.assertEqual(sent[-1], "你好")
        self.assertNotIn(("key", "Escape"), xdo_log)

        # 5. 若微信出现意外的 Log out? 确认框，扫描时自动点击 Cancel 而不是 OK
        dlg_desktop = _build_fake_weixin_desktop(new_msg_pill=False)
        dlg_desktop.getChildAtIndex(0)._children.append(
            _FakeNode("dialog", "", (493, 356, 294, 188), [
                _FakeNode("label", "You won't be notified of any new messages after logging out. Log out?", (498, 382, 232, 52)),
                _FakeNode("push button", "OK", (498, 458, 112, 30)),
                _FakeNode("push button", "Cancel", (618, 458, 112, 30)),
            ])
        )
        dlg_clicks = []
        drv_dlg = WeChatLinuxATSPIDriver(
            ["demo-group"],
            desktop_factory=lambda: dlg_desktop,
            x11_lister=lambda: [(16777233, "Weixin", phys_rect)],
            xdotool_fn=lambda *a: dlg_clicks.append(a),
            sleep=lambda _s: None,
        )
        self.assertEqual(drv_dlg.scan_windows(), [WindowInfo(16777233, "demo-group(5)")])
        self.assertTrue(any(c[0] == "mousemove" and int(c[1]) > 650 and c[-1] == "1" for c in dlg_clicks))

    def test_private_chat_switching_and_onebot_private_events(self):
        phys_rect = Rect(181, 117, 1098, 784)
        # 模拟主界面同时存在群 "demo-group(5)" 和私聊 "owner"，最初打开在 demo-group，owner 当前无消息（空聊天）
        state = {
            "active": "demo-group(5)",
            "owner_unread": False,
            "owner_preview": "",
            "owner_msgs": [],
        }
        clicks = []

        def build_desktop():
            if state["active"].startswith("demo-group"):
                msgs = [_FakeNode("list item", "群内旧消息", (475, 236, 578, 72))]
            else:
                msgs = [_FakeNode("list item", m, (475, 236 + i * 80, 578, 72)) for i, m in enumerate(state["owner_msgs"])]
            owner_str = (
                f"owner\n[1]\n{state['owner_preview']}\n15:00\n"
                if state["owner_unread"]
                else (f"owner\n{state['owner_preview']}\n15:00\n" if state["owner_preview"] else "owner\n\n\n")
            )
            chats = [
                _FakeNode("list item", "demo-group\n揚🐑: 群内旧消息\n14:21\n", (235, 193, 240, 65)),
                _FakeNode("list item", owner_str, (235, 388, 240, 65)),
                _FakeNode("list item", "File Transfer\n\n\n", (235, 258, 240, 65)),
            ]
            in_name = "demo-group" if state["active"].startswith("demo-group") else "owner"
            return _build_fake_weixin_desktop(
                title=state["active"],
                input_name=in_name,
                messages=msgs,
                chats=chats,
                new_msg_pill=False,
            )

        def fake_xdo(*args):
            clicks.append(args)
            if args[0] == "mousemove" and args[-1] == "1":
                y = int(args[2])
                if y > 400:  # owner 行 y=388 缩放后 > 400
                    state["active"] = "owner"
                    state["owner_unread"] = False
                elif y < 320:  # demo-group 行 y=193 缩放后 ~235
                    state["active"] = "demo-group(5)"

        def fake_cap(_rect):
            img = Image.new("RGB", (phys_rect.width, phys_rect.bottom - phys_rect.top), (238, 238, 240))
            if not state["active"].startswith("demo-group") and state["owner_msgs"]:
                # 在私聊窗口画出左侧头像，验证私聊不依赖 OCR 直接给出发送者 'owner'
                draw = ImageDraw.Draw(img)
                lx1 = 495 - phys_rect.left
                y1 = 117 + round((236 - 112) * (667 / 640)) - phys_rect.top
                draw.rectangle([lx1 + 20, y1 + 8, lx1 + 56, y1 + 44], fill=(40, 120, 210))
                draw.rectangle([lx1 + 74, y1 + 10, lx1 + 210, y1 + 48], fill=(255, 255, 255))
            return img

        xclip_calls = []
        drv = WeChatLinuxATSPIDriver(
            ["demo-group"],
            allowed_private_users=["owner"],
            desktop_factory=build_desktop,
            x11_lister=lambda: [(16777233, "Weixin", phys_rect)],
            capture_fn=fake_cap,
            xclip_fn=lambda data, mime="": xclip_calls.append((mime, data.decode("utf-8", "ignore"))),
            xdotool_fn=fake_xdo,
            ocr_fn=lambda _c: {},
            settle_s=0.0,
            sleep=lambda _s: None,
        )
        br = OneBotWSBridge(
            {
                "bot_names": ["哈基米"],
                "allowed_groups": ["demo-group"],
                "allowed_private_users": ["owner"],
                "forward_all_group_messages": True,
                "limiter": {"user_cooldown_s": 0.0, "quiet_start": "00:00", "quiet_end": "00:00"},
                "behavior": {"think_range": [0.0, 0.0], "min_delay_s": 0.0, "max_delay_s": 0.0},
            },
            drv,
            sleep=lambda _s: None,
        )

        # 第 1 次轮询：建立群基线 + 空私聊基线并自动切回 demo-group
        self.assertEqual(br.poll_once(), [])
        self.assertEqual(state["active"], "demo-group(5)")

        # 第 2 次轮询：无未读时零点击
        clicks_before = len(clicks)
        self.assertEqual(br.poll_once(), [])
        self.assertEqual(len(clicks), clicks_before)

        # owner 发来私聊指令 '/help'（无需 @哈基米）
        state["owner_unread"] = True
        state["owner_preview"] = "/help"
        state["owner_msgs"] = ["/help"]

        evs = br.poll_once()
        self.assertEqual(len(evs), 1)
        ev = evs[0]
        self.assertEqual(ev["message_type"], "private")
        self.assertEqual(ev["sub_type"], "friend")
        self.assertEqual(ev["user_id"], user_id_for_name("owner"))
        self.assertEqual(ev["sender"]["nickname"], "owner")
        self.assertEqual(ev["raw_message"], "/help")
        self.assertNotIn("group_id", ev)

        # AstrBot 下发 send_private_msg 回复（即便带 reply，私聊也不加 @owner 前缀，且不吞 LLM 报错）
        resp = br.handle_action({
            "action": "send_private_msg",
            "params": {"user_id": user_id_for_name("owner"), "message": f"[CQ:reply,id={ev['message_id']}]LLM 响应错误: 测试直出"},
            "echo": "p1",
        })
        self.assertEqual(resp["status"], "ok")
        job = br._send_q.get_nowait()
        self.assertEqual(br.process_job(job), "sent")
        self.assertEqual(xclip_calls[-1][1], "LLM 响应错误: 测试直出")

    def test_placeholder_screen_on_fresh_login_auto_selects_first_group(self):
        # 刚扫码/手机确认登录时微信右侧是空白占位页（Messages 隐藏、仅左侧 Chats 可见），
        # scan_windows 必须不因 _LinuxChatFrame 缺参崩溃，而是自动点进第一个非系统/非私聊会话。
        selected = {"group": False}

        def desktop_fn():
            chat_items = [
                _FakeNode("list item", "File Transfer\n\n\n", (235, 193, 240, 65)),
                _FakeNode("list item", "demo-group\nhi\n19:00\n", (235, 258, 240, 65)),
                _FakeNode("list item", "owner\n\n\n", (235, 323, 240, 65)),
            ]
            if not selected["group"]:
                frame = _FakeNode("frame", "Weixin", (174, 112, 880, 640), [
                    _FakeNode("panel", "", (174, 112, 880, 640), [
                        _FakeNode("list", "Messages", (0, 0, 0, 0), []),
                        _FakeNode("list", "Chats", (235, 193, 240, 558), chat_items),
                    ]),
                ])
                return _FakeNode("desktop", "", (0, 0, 1280, 900), [
                    _FakeNode("application", "wechat", (0, 0, 0, 0), [frame]),
                ])
            return _build_fake_weixin_desktop(
                title="demo-group(5)",
                input_name="demo-group",
                chats=chat_items,
                new_msg_pill=False,
            )

        clicks = []

        def fake_xdo(*args):
            if args[:1] == ("mousemove",):
                clicks.append((int(args[1]), int(args[2])))
                selected["group"] = True

        drv = WeChatLinuxATSPIDriver(
            [],
            allowed_private_users=["owner"],
            desktop_factory=desktop_fn,
            x11_lister=lambda: [(16777233, "Weixin", Rect(174, 112, 1054, 752))],
            xdotool_fn=fake_xdo,
            settle_s=0.0,
        )
        wins = drv.scan_windows()
        self.assertTrue(selected["group"])
        self.assertEqual(len(clicks), 1)
        self.assertEqual([w.title for w in wins], ["demo-group(5)", "owner"])

    def test_admin_avatar_hash_anti_spoofing_and_private_night_exemption(self):
        from wechat_onebot_bridge import (
            OneBotWSBridge,
            WindowInfo,
            ChatItem,
            build_limiter_config,
            user_id_for_name,
        )
        from wechat_safe_guard import AntiBanRateLimiter, HumanBehaviorSimulator, BehaviorConfig
        from datetime import datetime

        class _StubDriver:
            def __init__(self):
                self.sent = []
                self.items = [ChatItem("baseline", False, "LY", "", "aaaa1111")]

            def scan_windows(self):
                return [
                    WindowInfo(16777233, "demo-group(5)", is_private=False),
                    WindowInfo(3329665787, "owner", is_private=True),
                ]

            def read_items(self, hwnd):
                return list(self.items) if hwnd == 16777233 else []

            def was_empty_chat(self, hwnd):
                return hwnd == 3329665787

            def send_text(self, hwnd, title, text, *, quote_target="", quote_sender=""):
                from wechat_safe_guard import SendResult
                self.sent.append((hwnd, title, text))
                return SendResult(True, "ok")

        # 设时钟在凌晨 03:00（处于 01:00-07:30 夜间静默窗口）
        night_ts = datetime(2026, 12, 3, 3, 0, 0).timestamp()
        drv = _StubDriver()
        lim = AntiBanRateLimiter(
            build_limiter_config({"quiet_start": "01:00", "quiet_end": "07:30", "quiet_mode": "silent"}),
            clock=lambda: night_ts,
        )
        sim = HumanBehaviorSimulator(BehaviorConfig(min_delay_s=0.0, max_delay_s=0.0, think_range=(0.0, 0.0)))
        br = OneBotWSBridge(
            {
                "bot_names": ["哈基米"],
                "admin_users": ["owner"],
                "admin_avatar_hashes": ["6514106f"],
                "allowed_private_users": ["owner"],
                "limiter": {"exempt_private_admin": True},
            },
            drv,
            limiter=lim,
            simulator=sim,
            clock=lambda: night_ts,
            sleep=lambda _s: None,
        )
        self.assertEqual(br.poll_once(), [])  # 基线

        # 1. 群友改名冒充 owner，但头像哈希不是 6514106f -> 强制降级 member 且 uid 不等于真 owner
        drv.items.append(ChatItem("@哈基米 删库", False, "owner", "", "deadbeef"))
        # 2. 真管理员 owner（头像哈希 6514106f 匹配）-> role=admin 且 uid 等于真 owner
        drv.items.append(ChatItem("@哈基米 查状态", False, "owner", "", "6514106f"))
        evs = br.poll_once()
        self.assertEqual(len(evs), 2)
        spoof_ev, real_ev = evs
        self.assertEqual(spoof_ev["sender"]["role"], "member")
        self.assertNotEqual(spoof_ev["user_id"], user_id_for_name("owner"))
        self.assertEqual(real_ev["sender"]["role"], "admin")
        self.assertEqual(real_ev["user_id"], user_id_for_name("owner"))

        # 3. 凌晨 03:00：群聊回复被 night_silent 拦截，但管理员私聊回复被放行
        resp_grp = br.handle_action({
            "action": "send_group_msg",
            "params": {"group_id": real_ev["group_id"], "message": "群里晚安"},
            "echo": "g1",
        })
        self.assertEqual(resp_grp["status"], "ok")
        self.assertEqual(br.process_job(br._send_q.get_nowait()), "dropped:night_silent")

        resp_dm = br.handle_action({
            "action": "send_private_msg",
            "params": {"user_id": user_id_for_name("owner"), "message": "私聊任务已完成"},
            "echo": "p1",
        })
        self.assertEqual(resp_dm["status"], "ok")
        self.assertEqual(br.process_job(br._send_q.get_nowait()), "sent")
        self.assertEqual(drv.sent[-1][2], "私聊任务已完成")

    # ---- P1：轮询/发送共享 UI 锁、读后标题复核、存活心跳 ----

    def test_poll_and_send_share_ui_lock_preventing_cross_chat_send(self):
        import logging
        import threading
        import time as _time
        from wechat_onebot_bridge import _VisualChatDriverBase
        from wechat_safe_guard import _GLOBAL_RPA_LOCK

        titles = {1: "群A(3)", 2: "群B(5)"}

        class _SingleWindowWeChat(_VisualChatDriverBase):
            """模拟只有一个「当前会话」的 Linux 微信：读取与发送都要先切窗。"""

            def __init__(self):
                super().__init__(settle_s=0.0, sleep=lambda _s: None)
                self.active = 1
                self.msgs = {1: [ChatItem(f"A旧{i}", False, "甲") for i in range(3)],
                             2: [ChatItem(f"B旧{i}", False, "乙") for i in range(3)]}
                self.in_send_txn = False
                self.violations = []
                self.misrouted = []

            def scan_windows(self):
                return [WindowInfo(h, t) for h, t in titles.items()]

            def read_items(self, hwnd):
                if self.in_send_txn:
                    self.violations.append(("read_during_send", hwnd))
                self.active = hwnd                # 点左侧会话切过去
                _time.sleep(0.001)                # 渲染/读取耗时，扩大竞态窗口
                return list(self.msgs[self.active])

            def window_title(self, hwnd):
                return titles[self.active]        # 单窗口：标题永远是「当前会话」的

            def _switch_cb(self, _title):
                self._activate(self._tls.hwnd)

            def _activate(self, hwnd):
                self.in_send_txn = True
                self.active = hwnd

            def _raw_send_text(self, hwnd, text):
                _time.sleep(0.001)                # 校验标题 -> 粘贴回车 之间的空隙
                landed = self.active
                if landed != hwnd:
                    self.misrouted.append((hwnd, landed, text))
                self.msgs[landed].append(ChatItem(text, True, ""))
                self.in_send_txn = False

        drv = _SingleWindowWeChat()
        self.assertIs(drv.ui_lock, _GLOBAL_RPA_LOCK)
        self.assertIs(drv._text_rpa._lock, drv.ui_lock)
        self.assertIs(drv._file_rpa._lock, drv.ui_lock)
        linux_drv = WeChatLinuxATSPIDriver(["demo-group"], desktop_factory=lambda: None, x11_lister=lambda: [])
        self.assertIs(linux_drv.ui_lock, _GLOBAL_RPA_LOCK)
        self.assertIs(linux_drv._text_rpa._lock, _GLOBAL_RPA_LOCK)

        br = OneBotWSBridge({"bot_names": ["哈基米"]}, drv, sleep=lambda _s: None)
        self.assertEqual(br.poll_once(), [])   # 基线

        records = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        cap = _Capture(level=logging.WARNING)
        bridge_log = logging.getLogger("wechat_onebot_bridge")
        bridge_log.addHandler(cap)
        results, errors = [], []

        def poller():
            try:
                for _ in range(40):
                    br.poll_once()
            except Exception as exc:  # pragma: no cover - 失败时由断言暴露
                errors.append(exc)

        def sender():
            try:
                for i in range(30):
                    hwnd = 1 if i % 2 == 0 else 2
                    br.tracker.register_self_sent(f"回复{i}")
                    results.append(drv.send_text(hwnd, titles[hwnd], f"回复{i}"))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=poller), threading.Thread(target=sender)]
        try:
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
        finally:
            bridge_log.removeHandler(cap)
        self.assertFalse(any(t.is_alive() for t in threads), "poll/send deadlocked")
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 30)
        self.assertTrue(all(r.ok for r in results), [r for r in results if not r.ok])
        self.assertEqual(drv.violations, [])          # 轮询从未插入到发送事务中间
        self.assertEqual(drv.misrouted, [])           # 零发错会话
        self.assertEqual(sum(1 for m in drv.msgs[1] if m.is_own), 15)
        self.assertEqual(sum(1 for m in drv.msgs[2] if m.is_own), 15)
        self.assertFalse([m for m in records if "unaligned" in m], records)
        self.assertFalse(_GLOBAL_RPA_LOCK.locked())

    def test_read_active_frame_items_discards_rows_when_header_flips_mid_read(self):
        phys_rect = Rect(181, 117, 1098, 784)

        class _FlipList(_FakeNode):
            """读到最后一个子节点时触发回调（模拟读取 msg_list 途中会话被切走）。"""
            on_last = None

            def getChildAtIndex(self, idx):
                if idx == len(self._children) - 1 and self.on_last is not None:
                    self.on_last()
                return super().getChildAtIndex(idx)

        desktop = _build_fake_weixin_desktop(new_msg_pill=False, with_dead_sibling=False)
        panel = desktop._children[0]._children[0]._children[0]
        header = next(n for n in panel._children if n._role == "label" and n._name == "demo-group(5)")
        idx = next(i for i, n in enumerate(panel._children) if n._name == "Messages")
        old = panel._children[idx]
        flip_list = _FlipList("list", "Messages", old._box, old._children)
        panel._children[idx] = flip_list

        def flip():
            header._name = "另一个群(9)"

        drv = WeChatLinuxATSPIDriver(
            ["demo-group"],
            desktop_factory=lambda: desktop,
            x11_lister=lambda: [(16777233, "Weixin", phys_rect)],
            capture_fn=lambda r: Image.new("RGB", (r.width, r.bottom - r.top), (238, 238, 240)),
            ocr_fn=lambda _c: {},
            sleep=lambda _s: None,
        )
        self.assertEqual(drv.scan_windows(), [WindowInfo(16777233, "demo-group(5)")])
        hwnd = 16777233

        # 1. 首次读取途中就切走：不建立基线、不写帧缓存
        flip_list.on_last = flip
        self.assertEqual(drv.read_items(hwnd), [])
        self.assertNotIn(hwnd, drv._baselined_chats)
        self.assertNotIn(hwnd, drv._frame_cache)

        # 2. 标题正常：读取成功并建立基线
        header._name = "demo-group(5)"
        flip_list.on_last = None
        first = drv.read_items(hwnd)
        self.assertTrue(first)
        self.assertIn(hwnd, drv._baselined_chats)
        cached_key, cached_items = drv._frame_cache[hwnd]

        # 3. 新消息到达，但读取途中会话被切到另一个群：返回旧缓存，不吞入半渲染/串会话的行
        flip_list._children.append(_FakeNode("list item", "别的群的消息", (475, 500, 578, 72)))
        flip_list.on_last = flip
        again = drv.read_items(hwnd)
        self.assertEqual(again, cached_items)
        self.assertNotIn("别的群的消息", [it.text for it in again])
        self.assertEqual(drv._frame_cache[hwnd], (cached_key, cached_items))

        # 4. 喂给 tracker 不产生新消息、也不触发基线重置
        tracker = WindowMessageTracker()
        tracker.update(hwnd, first)
        with self.assertNoLogs("wechat_onebot_bridge", level="WARNING"):
            self.assertEqual(tracker.update(hwnd, again), [])

    def test_bridge_writes_atomic_heartbeat_json(self):
        import json

        class _Drv:
            def __init__(self):
                self.windows = [WindowInfo(16777233, "demo-group(5)")]

            def scan_windows(self):
                return list(self.windows)

            def read_items(self, _hwnd):
                return [ChatItem("旧消息", False, "owner")]

        clock = {"t": 1_800_000_000.0}
        drv = _Drv()
        with tempfile.TemporaryDirectory() as td:
            hb = os.path.join(td, "bridge_heartbeat.json")
            br = OneBotWSBridge({"bot_names": ["哈基米"], "heartbeat_file": hb}, drv,
                                clock=lambda: clock["t"], sleep=lambda _s: None)
            self.assertEqual(br.heartbeat_write_interval_s, 30.0)
            br.poll_once()
            with open(hb, encoding="utf-8") as f:
                data = json.load(f)
            legacy = {k: data[k] for k in ("ts", "windows", "logged_in", "connected")}   # watchdog.sh / Dashboard 依赖
            self.assertEqual(legacy, {"ts": 1_800_000_000, "windows": 1, "logged_in": True, "connected": False})
            self.assertEqual(
                set(data) - set(legacy),
                {"poll_ms_p95", "atspi_errors", "unaligned_count", "outbox_len", "status"},
            )
            self.assertEqual((data["status"], data["outbox_len"], data["unaligned_count"]), ("online", 0, 0))
            self.assertEqual(os.listdir(td), ["bridge_heartbeat.json"])   # tmp 已被 os.replace 替换

            # 30s 内不重复写；到期后刷新，0 个窗口 => logged_in=false
            drv.windows = []
            clock["t"] += 10
            br.poll_once()
            with open(hb, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["ts"], 1_800_000_000)
            clock["t"] += 25
            br.poll_once()
            with open(hb, encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual({k: data[k] for k in ("ts", "windows", "logged_in", "connected")},
                             {"ts": 1_800_000_035, "windows": 0, "logged_in": False, "connected": False})
            self.assertEqual(data["status"], "login_required")

            # force=True 无视间隔
            br._connected.set()
            br._write_heartbeat(2, force=True)
            with open(hb, encoding="utf-8") as f:
                self.assertTrue(json.load(f)["connected"])
            self.assertEqual(os.listdir(td), ["bridge_heartbeat.json"])

            # 未配置 heartbeat_file 时不落盘
            br2 = OneBotWSBridge({"bot_names": ["哈基米"]}, _Drv(), sleep=lambda _s: None)
            self.assertEqual(br2.heartbeat_file, "")
            br2.poll_once()
            self.assertEqual(os.listdir(td), ["bridge_heartbeat.json"])


class PrivateImageMergeTest(unittest.TestCase):
    """私聊先发图、紧接着发文字：合并成一条带大图的消息；只发图超时后单独发出且点开大图。"""

    def _make(self):
        from wechat_onebot_bridge import OneBotWSBridge, WindowInfo, ChatItem

        class _Drv:
            def __init__(self):
                self.items = [ChatItem("旧消息", False, "owner")]
                self.captured = 0

            def scan_windows(self):
                return [WindowInfo(3329665787, "owner", is_private=True)]

            def read_items(self, _hwnd):
                return list(self.items)

            def capture_highres_image(self, *_a, **_kw):
                self.captured += 1
                return "base64://HIGHRES"

        clock = {"t": 1000.0}
        drv = _Drv()
        br = OneBotWSBridge(
            {"bot_names": ["哈基米"], "admin_users": ["owner"], "allowed_private_users": ["owner"]},
            drv, clock=lambda: clock["t"], sleep=lambda _s: None,
        )
        self.assertEqual(br.poll_once(), [])  # 基线
        return br, drv, clock, ChatItem

    def test_image_then_text_merges_into_one_highres_event(self):
        br, drv, clock, ChatItem = self._make()
        drv.items.append(ChatItem("Image", False, "owner", "base64://THUMB"))
        self.assertEqual(br.poll_once(), [])  # 图片先暂存，不单独发
        clock["t"] += 1.5
        drv.items.append(ChatItem("这张图是什么", False, "owner"))
        evs = br.poll_once()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["message"][0]["data"]["text"], "这张图是什么")
        self.assertEqual(evs[0]["message"][1]["data"]["file"], "base64://HIGHRES")
        clock["t"] += 10
        self.assertEqual(br.poll_once(), [])  # 暂存已被文字消费，不会再补发图片
        self.assertEqual(drv.captured, 1)

    def test_text_then_image_merges_into_one_event(self):
        br, drv, clock, ChatItem = self._make()
        drv.items.append(ChatItem("看看这张图", False, "owner"))
        self.assertEqual(br.poll_once(), [])  # 文字先暂存等图
        clock["t"] += 1.0
        drv.items.append(ChatItem("Image", False, "owner", "base64://THUMB"))
        evs = br.poll_once()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["message"][0]["data"]["text"], "看看这张图")
        self.assertEqual(evs[0]["message"][1]["data"]["file"], "base64://HIGHRES")
        clock["t"] += 10
        self.assertEqual(br.poll_once(), [])  # 图不会再单独补发

    def test_lone_text_flushes_after_short_wait_and_commands_skip_wait(self):
        br, drv, clock, ChatItem = self._make()
        drv.items.append(ChatItem("/status", False, "owner"))
        self.assertEqual(len(br.poll_once()), 1)  # 斜杠指令不等待
        drv.items.append(ChatItem("你好", False, "owner"))
        self.assertEqual(br.poll_once(), [])
        clock["t"] += 2.5
        evs = br.poll_once()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["message"][0]["data"]["text"], "你好")
        self.assertEqual([s for s in evs[0]["message"] if s["type"] == "image"], [])

    def test_lone_image_flushes_after_wait_with_highres(self):
        br, drv, clock, ChatItem = self._make()
        drv.items.append(ChatItem("Image", False, "owner", "base64://THUMB"))
        self.assertEqual(br.poll_once(), [])
        clock["t"] += 2
        self.assertEqual(br.poll_once(), [])  # 还在等
        clock["t"] += 4
        evs = br.poll_once()
        self.assertEqual(len(evs), 1)
        imgs = [s for s in evs[0]["message"] if s["type"] == "image"]
        self.assertEqual(imgs[0]["data"]["file"], "base64://HIGHRES")


class GroupImageMergeTest(unittest.TestCase):
    """群里 @机器人「看看这张图」后同一发信人补发图片：合并为一条带高清图的 @ 事件。"""

    def _make(self, **cfg):
        from wechat_onebot_bridge import OneBotWSBridge, WindowInfo, ChatItem

        class _Drv:
            def __init__(self):
                self.items = [ChatItem("旧消息", False, "LY")]
                self.captures = []

            def scan_windows(self):
                return [WindowInfo(42, "demo-group")]

            def read_items(self, _hwnd):
                return list(self.items)

            def capture_highres_image(self, hwnd, target="", *, is_quote_thumb=False, sender=""):
                self.captures.append((hwnd, target, is_quote_thumb, sender))
                return "base64://HIGHRES"

        clock = {"t": 1000.0}
        drv = _Drv()
        conf = {"bot_names": ["哈基米"], "admin_users": ["owner"]}
        conf.update(cfg)
        br = OneBotWSBridge(conf, drv, clock=lambda: clock["t"], sleep=lambda _s: None)
        self.assertEqual(br.poll_once(), [])  # 基线
        return br, drv, clock, ChatItem

    @staticmethod
    def _images(ev):
        return [s["data"]["file"] for s in ev["message"] if s["type"] == "image"]

    def test_intent_text_waits_and_merges_same_sender_followup_image(self):
        br, drv, clock, ChatItem = self._make(forward_all_group_messages=True)
        drv.items.append(ChatItem("@哈基米 看看这张图", False, "LY", "", "aaaa1111"))
        self.assertEqual(br.poll_once(), [])   # 先暂存
        clock["t"] += 2.0
        drv.items.append(ChatItem("图片", False, "LY", "base64://THUMB", "AAAA1111"))
        evs = br.poll_once()
        self.assertEqual(len(evs), 1)          # 不再额外上报一条无 @ 的图片事件
        ev = evs[0]
        self.assertEqual(ev["message"][0]["type"], "at")
        self.assertEqual(ev["message"][1]["data"]["text"], "看看这张图")
        self.assertEqual(self._images(ev), ["base64://HIGHRES"])
        self.assertEqual(ev["sender"]["nickname"], "LY")
        self.assertEqual(ev["sender"]["avatar_hash"], "aaaa1111")
        self.assertEqual(drv.captures, [(42, "", False, "LY")])
        clock["t"] += 10
        self.assertEqual(br.poll_once(), [])   # 暂存已消费

    def test_image_from_different_avatar_hash_is_not_merged(self):
        br, drv, clock, ChatItem = self._make()
        drv.items.append(ChatItem("@哈基米 帮我看看这张截图", False, "LY", "", "aaaa1111"))
        self.assertEqual(br.poll_once(), [])
        clock["t"] += 1.0
        # 同昵称但头像哈希不同（改名冒充/撞名）-> 不合并
        drv.items.append(ChatItem("图片", False, "LY", "base64://OTHER", "bbbb2222"))
        self.assertEqual(br.poll_once(), [])
        clock["t"] += 5.0
        evs = br.poll_once()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["message"][1]["data"]["text"], "帮我看看这张截图")
        self.assertEqual(self._images(evs[0]), [])
        self.assertEqual(drv.captures, [])

    def test_nick_fallback_when_image_has_no_avatar_hash(self):
        br, drv, clock, ChatItem = self._make()
        drv.items.append(ChatItem("@哈基米 这张照片拍得怎么样", False, "LY", "", "aaaa1111"))
        self.assertEqual(br.poll_once(), [])
        drv.items.append(ChatItem("图片", False, "张三", "base64://ZS"))   # 别人的图不合并
        self.assertEqual(br.poll_once(), [])
        clock["t"] += 1.0
        drv.items.append(ChatItem("图片", False, "LY", "base64://THUMB"))
        evs = br.poll_once()
        self.assertEqual(len(evs), 1)
        self.assertEqual(self._images(evs[0]), ["base64://HIGHRES"])
        self.assertEqual(evs[0]["sender"]["nickname"], "LY")

    def test_intent_text_flushes_text_only_after_timeout(self):
        br, drv, clock, ChatItem = self._make()
        drv.items.append(ChatItem("@哈基米 看看这张图", False, "LY"))
        self.assertEqual(br.poll_once(), [])
        clock["t"] += 3.0
        self.assertEqual(br.poll_once(), [])   # 还在等
        clock["t"] += 2.5
        evs = br.poll_once()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["message"][1]["data"]["text"], "看看这张图")
        self.assertEqual(self._images(evs[0]), [])
        clock["t"] += 10
        self.assertEqual(br.poll_once(), [])

    def test_non_intent_and_commands_emit_immediately(self):
        br, drv, clock, ChatItem = self._make()
        drv.items.append(ChatItem("@哈基米 今天吃什么", False, "LY"))
        evs = br.poll_once()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["message"][1]["data"]["text"], "今天吃什么")
        drv.items.append(ChatItem("@哈基米 /preset 看看", False, "owner"))
        self.assertEqual(len(br.poll_once()), 1)
        # 关闭合并后带意图词也立即发出
        br.group_image_merge_s = 0
        drv.items.append(ChatItem("@哈基米 看看这张图", False, "LY"))
        self.assertEqual(len(br.poll_once()), 1)

    def test_same_batch_text_then_image_attaches_immediately(self):
        br, drv, clock, ChatItem = self._make()
        drv.items.append(ChatItem("@哈基米 看看这张图", False, "LY", "", "aaaa1111"))
        drv.items.append(ChatItem("图片", False, "LY", "base64://THUMB", "aaaa1111"))
        evs = br.poll_once()
        self.assertEqual(len(evs), 1)
        self.assertEqual(self._images(evs[0]), ["base64://HIGHRES"])
        clock["t"] += 10
        self.assertEqual(br.poll_once(), [])


if __name__ == "__main__":
    unittest.main()
