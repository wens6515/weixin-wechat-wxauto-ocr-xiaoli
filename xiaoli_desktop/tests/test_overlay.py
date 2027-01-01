# -*- coding: utf-8 -*-
"""操作区域高亮：渲染/几何纯逻辑 + 后端挂钩 + 配置回显与热写。"""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from xiaoli_app import overlay


class TestOverlayRender(unittest.TestCase):
    def test_normalize_rects_filters_and_rounds(self):
        rs = overlay.normalize_rects([
            (10.4, 20.6, 110.2, 80.4),
            (100, 100, 100, 200),   # 宽 0 非法
            (0, 0, 10, 10, 99),     # 多余值 → 解包失败丢弃
            "bad",
            None,
        ])
        self.assertEqual(rs, [(10, 21, 110, 80)])

    def test_union_bbox(self):
        self.assertIsNone(overlay.union_bbox([]))
        self.assertEqual(
            overlay.union_bbox([(10, 20, 30, 40), (5, 25, 50, 35)]),
            (5, 20, 50, 40))

    def test_render_highlight_draws_glow_outside_bbox(self):
        img, ox, oy = overlay.render_highlight([(100, 100, 300, 200)],
                                               scale=1.0)
        self.assertIsInstance(img, Image.Image)
        self.assertEqual(img.mode, "RGBA")
        self.assertLess(ox, 100)
        self.assertLess(oy, 100)
        self.assertGreater(ox + img.width, 300)
        self.assertGreater(oy + img.height, 200)
        arr = np.asarray(img)
        alpha = arr[..., 3]
        self.assertGreater(int(alpha.max()), 200)   # 描边核心可见
        # 外发光溢出到矩形外侧（紧贴 bbox 上沿外几像素处仍有余辉）
        pad_x, pad_y = 100 - ox, 100 - oy
        self.assertGreater(int(alpha[pad_y - 3, pad_x + 100]), 0)
        ys, xs = np.where(alpha > 200)
        self.assertTrue(len(ys) > 0)
        self.assertEqual(tuple(int(v) for v in arr[ys[0], xs[0], :3]),
                         overlay.ACCENT)

    def test_render_highlight_empty_and_invalid(self):
        self.assertEqual(overlay.render_highlight([]), (None, 0, 0))
        self.assertEqual(overlay.render_highlight([(0, 0, 0, 0)]),
                         (None, 0, 0))
        # 异常大区域不渲染（防爆内存）
        self.assertEqual(
            overlay.render_highlight([(0, 0, 20000, 20000)]), (None, 0, 0))

    def test_premultiply_bgra(self):
        img = Image.new("RGBA", (2, 1), (0, 0, 0, 0))
        img.putpixel((0, 0), (79, 179, 255, 255))
        img.putpixel((1, 0), (79, 179, 255, 0))
        out = overlay.premultiply_bgra(img)
        self.assertEqual(tuple(int(v) for v in out[0, 0]), (255, 179, 79, 255))
        self.assertEqual(tuple(int(v) for v in out[0, 1]), (0, 0, 0, 0))

    def test_select_visible_rects_ttl_and_foreground(self):
        items = [
            {"rects": [(1, 1, 9, 9)], "expire": 10.0,
             "foreground_only": True, "owner": 7, "force": False},
            {"rects": [(2, 2, 8, 8)], "expire": 20.0,
             "foreground_only": False, "owner": 0, "force": False},
            {"rects": [(3, 3, 7, 7)], "expire": 99.0,
             "foreground_only": True, "owner": 8, "force": True},
        ]
        seen = []

        def fg(owner):
            seen.append(owner)
            return owner == 7

        vis = overlay.select_visible_rects(items, now=5.0, foreground_fn=fg)
        self.assertEqual(vis, [(1, 1, 9, 9), (2, 2, 8, 8), (3, 3, 7, 7)])
        self.assertEqual(seen, [7])       # 不要求前台/强制条目不再查前台
        # 过期剔除 + 前台不满足（owner 7）→ 只剩不要求前台与 force 的条目
        vis = overlay.select_visible_rects(items, now=15.0,
                                           foreground_fn=lambda o: False)
        self.assertEqual(vis, [(2, 2, 8, 8), (3, 3, 7, 7)])

    def test_module_api_empty_noops(self):
        overlay.show("t", [])            # 空矩形 → 不启动线程
        overlay.hide("不存在")
        overlay.clear()
        self.assertIsNone(overlay._MANAGER)


class TestBackendOverlayHelpers(unittest.TestCase):
    def _stub(self):
        from wx_backend.visual_backend import VisualBackend
        b = VisualBackend.__new__(VisualBackend)
        b._hwnd = 0x1234
        b._message_region = (0.4, 0.1, 0.99, 0.83)
        b._title_region = (0.4, 0.04, 0.8, 0.08)
        b._session_region = (0.09, 0.09, 0.42, 0.99)
        return b

    def test_region_panel_row_and_capsule_rects(self):
        from wx_backend import visual_backend as vb
        b = self._stub()
        with mock.patch("wx_backend.visual_backend.window_rect",
                        return_value=(1000, 500, 1300, 1610)):
            title = b._region_screen_rect(b._title_region)
            self.assertEqual(title, (1000 + int(1300 * 0.4),
                                     500 + int(1610 * 0.04),
                                     1000 + int(1300 * 0.8),
                                     500 + int(1610 * 0.08)))
            panel = b._input_panel_rect()
            self.assertEqual(panel, (1000 + int(1300 * 0.4),
                                     500 + 1610 - vb._pxr(267),
                                     1000 + int(1300 * 0.99),
                                     500 + 1610 - vb._pxr(39)))
            row = b._session_row_rect(700)
            self.assertEqual(row, (1000 + int(1300 * 0.09),
                                   700 - vb._pxr(40),
                                   1000 + int(1300 * 0.42),
                                   700 + vb._pxr(73)))
            cap = b._voice_capsule_rect()
            self.assertEqual(cap, (1000 + int(1300 * 0.5),
                                   500 + int(1610 * 0.86),
                                   1000 + int(1300 * 0.95),
                                   500 + int(1610 * 0.99)))

    def test_helpers_fail_silent_without_regions(self):
        from wx_backend.visual_backend import VisualBackend
        b = VisualBackend.__new__(VisualBackend)
        b._hwnd = 0x1234
        with mock.patch("wx_backend.visual_backend.window_rect",
                        return_value=(1000, 500, 1300, 1610)):
            self.assertIsNone(b._input_panel_rect())
            self.assertIsNone(b._session_row_rect(700))
            self.assertTrue(b._region_screen_rect((0.1, 0.1, 0.5, 0.5)))
        self.assertIsNone(b._input_focus_rect())

    def test_blocks_read_rects_uses_panel_or_media(self):
        b = self._stub()
        blocks = [
            {"kind": "text", "panel": (10, 60, 20, 200), "media": None},
            {"kind": "image", "panel": None, "media": (100, 160, 30, 300)},
        ]
        with mock.patch("wx_backend.visual_backend.window_origin",
                        return_value=(1000, 500)), \
                mock.patch("wx_backend.visual_backend.window_rect",
                           return_value=(1000, 500, 1300, 1610)):
            rects = b._blocks_read_rects(blocks, 1300, 1610)
        ml = 1000 + int(1300 * 0.4)
        mt = 500 + int(1610 * 0.1)
        self.assertEqual(len(rects), 3)
        self.assertEqual(rects[0], (1000 + int(1300 * 0.4),
                                    500 + int(1610 * 0.04),
                                    1000 + int(1300 * 0.8),
                                    500 + int(1610 * 0.08)))
        self.assertEqual(rects[1], (ml + 20, mt + 10, ml + 200, mt + 60))
        self.assertEqual(rects[2], (ml + 30, mt + 100, ml + 300, mt + 160))

    def test_ov_show_respects_switch_and_forwards(self):
        b = self._stub()
        b.overlay_enabled = False
        with mock.patch("xiaoli_app.overlay.show") as show_fn:
            b._ov_show("read", [(1, 2, 30, 40)])
            show_fn.assert_not_called()
            b.overlay_enabled = True
            b.overlay_foreground_only = True
            b._ov_show("read", [(1, 2, 30, 40)], ttl=1.5)
            show_fn.assert_called_once()
            args, kwargs = show_fn.call_args
            self.assertEqual(args[0], "read")
            self.assertEqual(args[1], [(1, 2, 30, 40)])
            self.assertEqual(kwargs["ttl"], 1.5)
            self.assertEqual(kwargs["owner_hwnd"], b._hwnd)
            self.assertTrue(kwargs["foreground_only"])

    def test_ov_show_stub_defaults_off(self):
        from wx_backend.visual_backend import VisualBackend
        b = VisualBackend.__new__(VisualBackend)
        with mock.patch("xiaoli_app.overlay.show") as show_fn:
            b._ov_show("input", [(1, 2, 30, 40)], ttl=1.0)
            show_fn.assert_not_called()

    def test_calibration_overlay(self):
        b = self._stub()
        b._hwnd = None
        r = b.show_calibration_overlay()
        self.assertFalse(r["ok"])
        b._hwnd = 0x1234
        with mock.patch("wx_backend.visual_backend.window_rect",
                        return_value=(1000, 500, 1300, 1610)), \
                mock.patch("xiaoli_app.overlay.show") as show_fn:
            r = b.show_calibration_overlay()
        self.assertTrue(r["ok"])
        self.assertEqual(r["count"], 6)
        args, kwargs = show_fn.call_args
        self.assertEqual(args[0], "calibrate")
        self.assertEqual(len(args[1]), 6)
        self.assertTrue(kwargs["force"])
        self.assertFalse(kwargs["foreground_only"])
        self.assertEqual(kwargs["ttl"], 3.0)


class TestOverlayConfigAndBridge(unittest.TestCase):
    def test_config_defaults_and_whitelist(self):
        from xiaoli_app import config_store, webbridge
        self.assertIs(config_store.AI_DEFAULTS["overlay_enabled"], True)
        self.assertIs(config_store.AI_DEFAULTS["overlay_foreground_only"], True)
        for k in ("overlay_enabled", "overlay_foreground_only"):
            self.assertIn(k, webbridge._ALLOWED_KEYS)
            self.assertIn(k, webbridge._BOT_HOT_KEYS)

    def test_get_config_echoes_overlay(self):
        from xiaoli_app.webbridge import BridgeApi
        ctx = SimpleNamespace(cfg={}, cfg_path="unused.json",
                              cards_dir=tempfile.mkdtemp(prefix="ov_"),
                              engine=None)
        misc = BridgeApi(ctx).get_config()["misc"]
        self.assertIs(misc["overlay_enabled"], True)
        self.assertIs(misc["overlay_foreground_only"], True)

    def test_save_config_hot_writes_overlay_to_bot_and_wx(self):
        from xiaoli_app.webbridge import BridgeApi
        tmp = tempfile.mkdtemp(prefix="bri_ov_")
        cfg = {}
        wx = SimpleNamespace(overlay_enabled=True,
                             overlay_foreground_only=True)
        bot = SimpleNamespace(wx=wx)
        ctx = SimpleNamespace(cfg=cfg,
                              cfg_path=os.path.join(tmp, "config.json"),
                              cards_dir=tempfile.mkdtemp(prefix="bri_ovc_"),
                              engine=SimpleNamespace(bot=bot))
        r = BridgeApi(ctx).save_config({"overlay_enabled": False,
                                        "overlay_foreground_only": False})
        self.assertTrue(r.get("ok"))
        self.assertIs(cfg["overlay_enabled"], False)
        self.assertIs(cfg["overlay_foreground_only"], False)
        self.assertIs(bot.overlay_enabled, False)
        self.assertIs(wx.overlay_enabled, False)
        self.assertIs(wx.overlay_foreground_only, False)

    def test_overlay_calibrate_bridge_runs_without_engine(self):
        """桥入口统一走区域自检函数，不依赖引擎已初始化。"""
        from xiaoli_app.webbridge import BridgeApi
        ctx = SimpleNamespace(cfg={}, cfg_path="unused.json",
                              cards_dir=tempfile.mkdtemp(prefix="ov2_"),
                              engine=None)
        with mock.patch("wx_backend.visual_backend."
                        "show_selfcheck_calibration",
                        return_value={"ok": True, "count": 6,
                                      "scale": 175,
                                      "window": [1280, 1600]}) as fn:
            r = BridgeApi(ctx).overlay_calibrate()
        self.assertTrue(r["ok"])
        self.assertEqual(r["count"], 6)
        self.assertEqual(r["scale"], 175)
        fn.assert_called_once_with()
        with mock.patch("wx_backend.visual_backend."
                        "show_selfcheck_calibration",
                        return_value={"ok": False,
                                      "error": "未找到微信主窗口"}):
            r = BridgeApi(ctx).overlay_calibrate()
        self.assertFalse(r["ok"])
        self.assertIn("微信", r["error"])

    def test_connect_wx_pushes_overlay_flags_to_backend(self):
        """_connect_wx 把 overlay 开关透传给后端（默认开）；关闭值同样透传。"""
        from wechat_bot import WeChatBot
        with mock.patch("wechat_bot.create_backend") as cb:
            wx = SimpleNamespace(name="visual", wechat_minimize_yield=True,
                                 send_mode="background",
                                 overlay_enabled=True,
                                 overlay_foreground_only=True)
            cb.return_value = wx
            bot = WeChatBot.__new__(WeChatBot)
            bot._stop_event = None
            bot._max_connect_retries = 1
            bot._connect_retry_interval = 0.01
            bot.wechat_minimize_yield = True
            bot.send_mode = "background"
            bot._connect_wx()
            self.assertIs(wx.overlay_enabled, True)
            self.assertIs(wx.overlay_foreground_only, True)
            bot.overlay_enabled = False
            bot.overlay_foreground_only = False
            bot._connect_wx()
            self.assertIs(wx.overlay_enabled, False)
            self.assertIs(wx.overlay_foreground_only, False)


class _ScaleCase(unittest.TestCase):
    """缩放档位相关的用例基类：保存/恢复生效档位。"""

    def setUp(self):
        from wx_backend import visual_scale as vs
        self._vs = vs
        self._orig_scale = vs.active_scale()

    def tearDown(self):
        self._vs.set_active_scale(self._orig_scale)


class TestSelectedRowBboxAndAnchor(_ScaleCase):
    """切换高亮：按选中色实测行 bbox + 过渡帧按来源锚点。"""

    def _backend(self):
        from wx_backend import visual_backend as vb
        b = vb.VisualBackend.__new__(vb.VisualBackend)
        b._hwnd = 0x1234
        b._theme = "dark"
        b._selected_row_color = vb._SELECTED_ROW_COLOR["dark"]
        b._session_region = (0.09, 0.0878, 0.418, 0.9895)
        b._message_region = (0.4165, 0.1288, 0.9913, 0.8337)
        b._title_region = (0.4151, 0.0386, 0.8128, 0.082)
        return b

    def _shot_with_green_rows(self):
        from PIL import ImageDraw
        img = Image.new("RGB", (1300, 1610), (30, 30, 30))
        d = ImageDraw.Draw(img)
        green = (13, 168, 105)
        # 选中行：圆角绿条 + 内部头像/文字"挖空"（不应影响外接 bbox）
        d.rounded_rectangle((130, 300, 530, 412), radius=10, fill=green)
        d.rectangle((140, 310, 178, 348), fill=(30, 30, 30))      # 头像
        d.rectangle((200, 320, 330, 332), fill=(255, 255, 255))   # 名字
        d.rectangle((200, 350, 460, 362), fill=(210, 210, 210))   # 预览
        # 远处另一条绿行：不该被选到（锚点在上一行）
        d.rounded_rectangle((130, 700, 530, 812), radius=10, fill=green)
        return img

    def test_selected_row_bbox_matches_green_pixels(self):
        b = self._backend()
        img = self._shot_with_green_rows()
        with mock.patch("wx_backend.visual_backend.window_origin",
                        return_value=(100, 50)):
            # 红圈锚点（行顶+22）
            bbox = b._selected_row_bbox(50 + 300 + 22, shot=img)
            # OCR 名字行中心（行顶+40）同样命中同一行
            bbox2 = b._selected_row_bbox(50 + 300 + 40, shot=img)
        expect = (100 + 130, 50 + 300, 100 + 531, 50 + 413)
        self.assertEqual(bbox, expect)
        self.assertEqual(bbox2, expect)

    def test_selected_row_bbox_none_without_green(self):
        b = self._backend()
        img = Image.new("RGB", (1300, 1610), (30, 30, 30))
        with mock.patch("wx_backend.visual_backend.window_origin",
                        return_value=(100, 50)):
            self.assertIsNone(b._selected_row_bbox(50 + 320, shot=img))

    def test_ov_switch_refine_shows_bbox_then_title(self):
        b = self._backend()
        b.overlay_enabled = True
        b.overlay_foreground_only = True
        img = self._shot_with_green_rows()
        with mock.patch("wx_backend.visual_backend.window_rect",
                        return_value=(100, 50, 1300, 1610)), \
                mock.patch("wx_backend.visual_backend.window_origin",
                           return_value=(100, 50)), \
                mock.patch("xiaoli_app.overlay.show") as show_fn:
            bbox = b._ov_switch_refine(50 + 300 + 22, shot=img,
                                       source="badge")
            self.assertEqual(bbox, (230, 350, 631, 463))
            show_fn.assert_called_once()
            args, kwargs = show_fn.call_args
            self.assertEqual(args[0], "switch")
            self.assertEqual(args[1][0], bbox)
            title = b._region_screen_rect(b._title_region)
            self.assertEqual(args[1][1], title)
            # 无绿条时不刷新（保持过渡帧几何，不弹新框）
            show_fn.reset_mock()
            blank = Image.new("RGB", (1300, 1610), (30, 30, 30))
            self.assertIsNone(b._ov_switch_refine(
                50 + 300 + 22, shot=blank, source="badge"))
            show_fn.assert_not_called()

    def test_session_row_rect_source_anchors_across_scales(self):
        from wx_backend import visual_backend as vb
        b = self._backend()
        with mock.patch("wx_backend.visual_backend.window_rect",
                        return_value=(1000, 500, 1300, 1610)):
            for scale in (100, 125, 150, 175, 200, 225):
                self._vs.set_active_scale(scale)
                kk = scale / 175.0
                y = 5000
                badge = b._session_row_rect(y, source="badge")
                name = b._session_row_rect(y)
                self.assertLessEqual(abs((y - badge[1]) / kk - 22), 1.0)
                self.assertLessEqual(
                    abs((badge[3] - badge[1]) / kk - 113), 1.0)
                self.assertLessEqual(abs((y - name[1]) / kk - 40), 1.0)
                self.assertLessEqual(abs((name[3] - y) / kk - 73), 1.0)
                self.assertEqual(badge[0], 1000 + int(1300 * 0.09))
                self.assertEqual(badge[2], 1000 + int(1300 * 0.418))

    def test_ov_switch_uses_row_bbox_when_given(self):
        b = self._backend()
        b.overlay_enabled = True
        b.overlay_foreground_only = True
        with mock.patch("wx_backend.visual_backend.window_rect",
                        return_value=(1000, 500, 1300, 1610)), \
                mock.patch("xiaoli_app.overlay.show") as show_fn:
            b._ov_switch(700, row_bbox=(1100, 660, 1520, 773))
        args, _kwargs = show_fn.call_args
        self.assertEqual(args[0], "switch")
        self.assertEqual(args[1][0], (1100, 660, 1520, 773))
        self.assertEqual(len(args[1]), 2)


class TestCrossScaleGeometry(_ScaleCase):
    """跨分辨率 / 缩放档位：三区域与高亮几何按逻辑像素保持不变。"""

    def _stub(self):
        from wx_backend.visual_backend import VisualBackend
        b = VisualBackend.__new__(VisualBackend)
        b._hwnd = 0x1234
        b._boundary_x = None
        return b

    def test_regions_and_overlay_geometry_logically_invariant(self):
        combos = []
        for (rw, rh) in ((1366, 768), (1920, 1080), (2560, 1600),
                         (3840, 2160)):
            for scale in (100, 125, 150, 175, 200, 225):
                w, h = max(400, rw // 2), rh
                if w * 100.0 / scale < 540:
                    continue  # 窄栏布局（程序另有守卫，不属正常工作档位）
                combos.append((rw, rh, scale, w, h))
        self.assertGreaterEqual(len(combos), 15)
        for rw, rh, scale, w, h in combos:
            self._vs.set_active_scale(scale)
            kk = scale / 175.0
            b = self._stub()
            ox, oy = 100, 200
            with mock.patch("wx_backend.visual_backend.window_rect",
                            return_value=(ox, oy, w, h)), \
                    mock.patch("wx_backend.visual_backend.window_origin",
                               return_value=(ox, oy)), \
                    mock.patch.object(b, "_load_input_box_calibration",
                                      return_value=None):
                b._apply_regions((w, h))
                s = b._region_screen_rect(b._session_region)
                m = b._region_screen_rect(b._message_region)
                t = b._region_screen_rect(b._title_region)
                msg = f"{rw}x{rh}@{scale}% 窗口 {w}x{h} k={kk:.3f}"
                self.assertAlmostEqual(s[0] - ox, 117.0 * kk, delta=1.5, msg=msg)
                self.assertAlmostEqual(s[1] - oy, 141.4 * kk, delta=1.5, msg=msg)
                self.assertAlmostEqual(s[2] - ox, 543.4 * kk, delta=1.5, msg=msg)
                self.assertAlmostEqual(oy + h - s[3], 16.9 * kk, delta=1.5, msg=msg)
                self.assertAlmostEqual(m[0] - ox, 541.45 * kk, delta=1.5, msg=msg)
                self.assertAlmostEqual(m[1] - oy, 207.4 * kk, delta=1.5, msg=msg)
                self.assertAlmostEqual(ox + w - m[2], 11.31 * kk, delta=1.5, msg=msg)
                self.assertAlmostEqual(oy + h - m[3], 267.7 * kk, delta=1.5, msg=msg)
                self.assertAlmostEqual(t[0] - ox, 539.63 * kk, delta=1.5, msg=msg)
                self.assertAlmostEqual(t[1] - oy, 62.1 * kk, delta=1.5, msg=msg)
                self.assertAlmostEqual(ox + w - t[2], 243.36 * kk, delta=1.5, msg=msg)
                self.assertAlmostEqual(t[3] - oy, 132.0 * kk, delta=1.5, msg=msg)
                panel = b._input_panel_rect()
                self.assertEqual(panel[0], m[0], msg)
                self.assertEqual(panel[2], m[2], msg)
                self.assertAlmostEqual(oy + h - panel[1], 267 * kk, delta=1.5, msg=msg)
                self.assertAlmostEqual(oy + h - panel[3], 39 * kk, delta=1.5, msg=msg)
                focus = b._input_focus_rect()
                self.assertAlmostEqual(
                    oy + h - (focus[1] + focus[3]) / 2.0,
                    149 * kk, delta=1.5, msg=msg)
                self.assertAlmostEqual(focus[3] - focus[1],
                                       40 * kk, delta=1.0, msg=msg)
                cap = b._voice_capsule_rect()
                self.assertEqual(cap, (ox + int(w * 0.5), oy + int(h * 0.86),
                                       ox + int(w * 0.95),
                                       oy + int(h * 0.99)), msg)

    def test_measure_boundary_recomputes_regions_even_when_scan_none(self):
        b = self._stub()
        b._hwnd = None
        b._boundary_key = None
        self._vs.set_active_scale(175)
        shot_a = Image.new("RGB", (1000, 1200), (30, 30, 30))
        with mock.patch("wx_backend.visual_backend.detect_boundary_x",
                        return_value=None):
            b._measure_boundary(shot_a)
            self.assertIsNone(b._boundary_x)
            self.assertAlmostEqual(b._session_region[0] * 1000, 117.0,
                                   delta=1)
            # 同尺寸只改缩放、扫描仍失败（None == None）：旧实现提前 return，
            # 三区域停留在旧档位比例——必须按新档位重算
            self._vs.set_active_scale(150)
            b._measure_boundary(shot_a)
            self.assertAlmostEqual(b._session_region[0] * 1000,
                                   117.0 * 150 / 175.0, delta=1)
            # 换窗口尺寸 → 按新尺寸 × 新档位重算
            self._vs.set_active_scale(100)
            shot_b = Image.new("RGB", (800, 900), (30, 30, 30))
            b._measure_boundary(shot_b)
            self.assertAlmostEqual(b._session_region[0] * 800,
                                   117.0 * 100 / 175.0, delta=1)
            # 分界命中后下一键扫描失败：_boundary_x 清空并回退静态锚
            self._vs.set_active_scale(125)
            with mock.patch("wx_backend.visual_backend.detect_boundary_x",
                            return_value=360):
                b._measure_boundary(shot_b)
            self.assertEqual(b._boundary_x, 360)
            self.assertAlmostEqual(b._message_region[0] * 800, 360, delta=1)
            self._vs.set_active_scale(150)
            b._measure_boundary(shot_b)
            self.assertIsNone(b._boundary_x)
            self.assertAlmostEqual(b._message_region[0] * 800,
                                   541.45 * 150 / 175.0, delta=1)


class TestSelfCheckCalibration(_ScaleCase):
    """统一区域自检：找窗 / 恢复最小化 / 钉尺寸 / 置前 / 读缩放 / 画标定。"""

    def _patch_env(self, hwnd=0x1234, rect=(100, 50, 1280, 1600),
                   area=(0, 0, 2560, 1600), scale=175):
        from wx_backend.visual_backend import VisualBackend
        specs = {
            "find": mock.patch(
                "wx_backend.visual_backend.find_wechat_window",
                return_value=hwnd),
            "vis": mock.patch(
                "wx_backend.visual_backend.ensure_window_visible",
                return_value=True),
            "rect": mock.patch(
                "wx_backend.visual_backend.window_rect",
                return_value=rect),
            "scale": mock.patch(
                "wx_backend.visual_backend.monitor_dpi_scale",
                return_value=scale),
            "area": mock.patch(
                "wx_backend.visual_backend.monitor_work_area",
                return_value=area),
            "pos": mock.patch(
                "wx_backend.visual_backend.position_window",
                return_value=True),
            "pull": mock.patch(
                "wx_backend.visual_backend.pull_window_into_view",
                return_value=(rect[0], rect[1])),
            "cap": mock.patch(
                "wx_backend.visual_backend.capture_window",
                return_value=Image.new("RGB", (rect[2], rect[3]),
                                       (30, 30, 30))),
            "det": mock.patch(
                "wx_backend.visual_backend.detect_boundary_x",
                return_value=None),
            "fg": mock.patch.object(VisualBackend, "_foreground",
                                    return_value=True),
            "show": mock.patch("xiaoli_app.overlay.show"),
            "sleep": mock.patch("wx_backend.visual_backend.time.sleep"),
        }
        mocks = {}
        for k, p in specs.items():
            mocks[k] = p.start()
            self.addCleanup(p.stop)
        return mocks

    def test_selfcheck_no_window_returns_error(self):
        from wx_backend import visual_backend as vb
        with mock.patch("wx_backend.visual_backend.find_wechat_window",
                        return_value=None), \
                mock.patch("xiaoli_app.overlay.show") as show_fn:
            r = vb.show_selfcheck_calibration()
        self.assertFalse(r["ok"])
        self.assertIn("微信", r["error"])
        show_fn.assert_not_called()

    def test_selfcheck_forces_size_foreground_scale_and_highlights(self):
        from wx_backend import visual_backend as vb
        self._vs.set_active_scale(175)
        m = self._patch_env(rect=(100, 50, 1280, 1600), scale=125)
        r = vb.show_selfcheck_calibration()
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["count"], 6)
        self.assertEqual(r["scale"], 125)
        self.assertEqual(r["window"], [1280, 1600])
        self.assertEqual(self._vs.active_scale(), 125)
        m["find"].assert_called_once()
        m["vis"].assert_called_once_with(0x1234)
        m["fg"].assert_called_once()
        m["cap"].assert_called_once_with(0x1234)
        # 高亮 6 框：强制显示、不要求前台、3 秒（不受总开关/配置影响）
        m["show"].assert_called_once()
        args, kwargs = m["show"].call_args
        self.assertEqual(args[0], "calibrate")
        self.assertEqual(len(args[1]), 6)
        self.assertTrue(kwargs["force"])
        self.assertFalse(kwargs["foreground_only"])
        self.assertEqual(kwargs["ttl"], 3.0)
        self.assertEqual(kwargs["owner_hwnd"], 0x1234)

    def test_selfcheck_pins_window_size_when_wrong(self):
        from wx_backend import visual_backend as vb
        self._vs.set_active_scale(175)
        m = self._patch_env(rect=(100, 50, 800, 900), scale=175)
        r = vb.show_selfcheck_calibration()
        self.assertTrue(r["ok"], r)
        # 工作区 2560×1600 → 目标尺寸 = 工作区右半屏 1280×1600；位置不动
        m["pos"].assert_called_once_with(0x1234, 100, 50, 1280, 1600)


class TestOverlayScaleAndDpi(unittest.TestCase):
    def test_clamp_scale_lower_bound_allows_100pct(self):
        self.assertAlmostEqual(overlay._clamp_scale(100 / 175.0), 100 / 175.0)
        self.assertEqual(overlay._clamp_scale(0.1), 0.5)
        self.assertEqual(overlay._clamp_scale(9.0), 3.0)
        self.assertEqual(overlay._clamp_scale("bad"), 1.0)

    def test_render_highlight_glow_scales_with_k(self):
        rect = [(200, 200, 600, 400)]
        img_low, ox_low, oy_low = overlay.render_highlight(rect, scale=0.571)
        img_high, ox_high, oy_high = overlay.render_highlight(rect, scale=2.0)
        self.assertIsNotNone(img_low)
        self.assertIsNotNone(img_high)
        # 光晕外扩量随 k 增大（低档位不至于显得过粗）
        self.assertLess(200 - ox_low, 200 - ox_high)
        self.assertLess(200 - oy_low, 200 - oy_high)

    def test_dpi_ctx_enters_per_monitor_v2(self):
        with overlay._dpi_ctx():
            pass
        if sys.platform != "win32":
            return
        import ctypes
        u32 = ctypes.windll.user32
        u32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        u32.AreDpiAwarenessContextsEqual.argtypes = [ctypes.c_void_p,
                                                     ctypes.c_void_p]
        u32.AreDpiAwarenessContextsEqual.restype = ctypes.c_int
        with overlay._dpi_ctx():
            cur = u32.GetThreadDpiAwarenessContext()
            self.assertEqual(
                u32.AreDpiAwarenessContextsEqual(cur, ctypes.c_void_p(-4)), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
