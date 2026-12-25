# -*- coding: utf-8 -*-
"""定向点击（防误点）单测：PostMessage 直达微信主窗口；兜底系统点击前做遮挡校验。"""
import ctypes
import os
import sys
import unittest
from ctypes import wintypes as wt
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wx_backend import win_input
from wx_backend.visual_backend import VisualBackend


class _FakeU32:
    """可控的 user32 桩：ScreenToClient/GetClientRect 写回结构体，PostMessage 可配返回值。"""

    def __init__(self, client_xy=(288, 197), client_wh=(1257, 1587),
                 post_ok=True, wfp_hwnd=0, root_hwnd=0, is_window=True):
        self.client_xy = client_xy
        self.client_wh = client_wh
        self.post_ok = post_ok
        self.wfp_hwnd = wfp_hwnd
        self.root_hwnd = root_hwnd
        self.is_window = is_window
        self.post_calls = []
        self.wfp_calls = []
        self.s2c_calls = []

    def make(self):
        u = mock.MagicMock()

        def is_window(hwnd):
            return 1 if self.is_window else 0

        def s2c(hwnd, ptr):
            self.s2c_calls.append((hwnd,))
            pt = ctypes.cast(ptr, ctypes.POINTER(wt.POINT)).contents
            pt.x, pt.y = self.client_xy
            return 1

        def gcr(hwnd, ptr):
            rc = ctypes.cast(ptr, ctypes.POINTER(wt.RECT)).contents
            rc.right, rc.bottom = self.client_wh
            return 1

        def post(hwnd, msg, wp, lp):
            self.post_calls.append((hwnd, msg, wp, lp))
            return 1 if self.post_ok else 0

        def wfp(pt):
            self.wfp_calls.append((pt.x, pt.y))
            return self.wfp_hwnd

        def ancestor(h, flag):
            return self.root_hwnd

        u.IsWindow.side_effect = is_window
        u.ScreenToClient.side_effect = s2c
        u.GetClientRect.side_effect = gcr
        u.PostMessageW.side_effect = post
        u.WindowFromPoint.side_effect = wfp
        u.GetAncestor.side_effect = ancestor
        return u


HWND = 0x2A0C72
X, Y = 1576, 202


class TestDirectedClick(unittest.TestCase):
    def _run(self, fake, x=X, y=Y):
        with mock.patch.object(win_input, "_u32", fake.make()), \
                mock.patch("time.sleep"), \
                mock.patch("pyautogui.click") as pg:
            ok = win_input.click_wechat(HWND, x, y)
        return ok, pg

    def test_direct_post_message_no_system_click(self):
        fake = _FakeU32(client_xy=(288, 197), post_ok=True)
        ok, pg = self._run(fake)
        self.assertTrue(ok)
        self.assertEqual(len(fake.post_calls), 3)
        lp = ((197 & 0xFFFF) << 16) | 288
        self.assertEqual(fake.post_calls[0], (HWND, win_input.WM_MOUSEMOVE, 0, lp))
        self.assertEqual(fake.post_calls[1], (HWND, win_input.WM_LBUTTONDOWN, 1, lp))
        self.assertEqual(fake.post_calls[2], (HWND, win_input.WM_LBUTTONUP, 0, lp))
        pg.assert_not_called()
        self.assertEqual(fake.wfp_calls, [], "定向投递成功时不进入遮挡校验/系统点击路径")

    def test_point_outside_client_refused(self):
        fake = _FakeU32(client_xy=(-5, 10), post_ok=True)
        ok, pg = self._run(fake)
        self.assertFalse(ok)
        self.assertEqual(fake.post_calls, [])
        self.assertEqual(fake.wfp_calls, [])
        pg.assert_not_called()

    def test_invalid_window_refused(self):
        fake = _FakeU32(is_window=False)
        ok, pg = self._run(fake)
        self.assertFalse(ok)
        self.assertEqual(fake.post_calls, [])
        pg.assert_not_called()

    def test_post_failure_covered_refuses_system_click(self):
        fake = _FakeU32(post_ok=False, wfp_hwnd=0x999, root_hwnd=0x999)
        ok, pg = self._run(fake)
        self.assertFalse(ok)
        self.assertEqual(fake.wfp_calls, [(X, Y)])
        pg.assert_not_called()
        self.assertEqual(fake.post_calls[0][1], win_input.WM_MOUSEMOVE)

    def test_post_failure_uncovered_falls_back_with_guard(self):
        fake = _FakeU32(post_ok=False, wfp_hwnd=0x555, root_hwnd=HWND)
        ok, pg = self._run(fake)
        self.assertTrue(ok)
        pg.assert_called_once_with(X, Y)

    def test_point_owned_by_requires_root_match(self):
        fake = _FakeU32(wfp_hwnd=0x555, root_hwnd=0x777)
        with mock.patch.object(win_input, "_u32", fake.make()):
            self.assertFalse(win_input.point_owned_by(HWND, X, Y))
        fake2 = _FakeU32(wfp_hwnd=0x555, root_hwnd=HWND)
        with mock.patch.object(win_input, "_u32", fake2.make()):
            self.assertTrue(win_input.point_owned_by(HWND, X, Y))


class TestVisualBackendClickSeam(unittest.TestCase):
    def test_click_delegates_to_win_input_with_hwnd(self):
        b = VisualBackend.__new__(VisualBackend)
        b._hwnd = HWND
        with mock.patch.object(win_input, "click_wechat", return_value=True) as cw:
            self.assertTrue(b._click(30, 50))
        cw.assert_called_once_with(HWND, 30, 50)


class TestBackgroundTextInput(unittest.TestCase):
    def test_post_text_skips_non_bmp_and_posts_bmp_in_order(self):
        fake = _FakeU32(post_ok=True)
        u = fake.make()
        with mock.patch.object(win_input, "_u32", u), \
                mock.patch("time.sleep"):
            self.assertTrue(win_input.post_text(HWND, "你好😀a"))
        chars = [call[2] for call in fake.post_calls
                 if call[1] == win_input.WM_CHAR]
        self.assertEqual(chars, [ord("你"), ord("好"), ord("a")])
        self.assertEqual(win_input.has_non_bmp("你好😀a"), 1)
        self.assertEqual(win_input.has_non_bmp("普通颜文字(｡･ω･｡)"), 0)

    def test_post_text_invalid_window_false(self):
        fake = _FakeU32(is_window=False)
        with mock.patch.object(win_input, "_u32", fake.make()), \
                mock.patch("time.sleep"):
            self.assertFalse(win_input.post_text(HWND, "hi"))
        self.assertEqual(fake.post_calls, [])

    def test_post_text_post_failure_false(self):
        fake = _FakeU32(post_ok=False)
        with mock.patch.object(win_input, "_u32", fake.make()), \
                mock.patch("time.sleep"):
            self.assertFalse(win_input.post_text(HWND, "a"))
        self.assertEqual(len(fake.post_calls), 1)

    def test_post_enter_posts_keydown_keyup(self):
        fake = _FakeU32(post_ok=True)
        with mock.patch.object(win_input, "_u32", fake.make()), \
                mock.patch("time.sleep"):
            self.assertTrue(win_input.post_enter(HWND))
        self.assertEqual([(c[1], c[2]) for c in fake.post_calls],
                         [(win_input.WM_KEYDOWN, win_input.VK_RETURN),
                          (win_input.WM_KEYUP, win_input.VK_RETURN)])
        self.assertTrue(fake.post_calls[0][3] & 0xFFFF)
        self.assertTrue(fake.post_calls[1][3] & 0xC0000000)


class TestBackgroundPaste(unittest.TestCase):
    def test_post_paste_key_sequence_and_ctrl_release(self):
        fake = _FakeU32(post_ok=True)
        u = fake.make()
        with mock.patch.object(win_input, "_u32", u), \
                mock.patch("time.sleep"):
            self.assertTrue(win_input.post_paste(HWND))
        self.assertEqual([(c[1], c[2]) for c in fake.post_calls],
                         [(win_input.WM_KEYDOWN, win_input.VK_V),
                          (win_input.WM_KEYUP, win_input.VK_V)])
        self.assertEqual(u.keybd_event.call_count, 2)
        first = u.keybd_event.call_args_list[0][0]
        second = u.keybd_event.call_args_list[1][0]
        self.assertEqual(first[0], win_input.VK_CONTROL)
        self.assertEqual(first[2], 0)
        self.assertEqual(second[0], win_input.VK_CONTROL)
        self.assertEqual(second[2], win_input._KEYEVENTF_KEYUP)

    def test_post_paste_invalid_window_false(self):
        fake = _FakeU32(is_window=False)
        u = fake.make()
        with mock.patch.object(win_input, "_u32", u), \
                mock.patch("time.sleep"):
            self.assertFalse(win_input.post_paste(HWND))
        u.keybd_event.assert_not_called()

    def test_post_paste_releases_ctrl_even_if_post_fails(self):
        fake = _FakeU32(post_ok=False)
        u = fake.make()
        with mock.patch.object(win_input, "_u32", u), \
                mock.patch("time.sleep"):
            self.assertFalse(win_input.post_paste(HWND))
        self.assertEqual(u.keybd_event.call_count, 2)
        self.assertEqual(u.keybd_event.call_args_list[1][0][2],
                         win_input._KEYEVENTF_KEYUP)

if __name__ == "__main__":
    unittest.main()
