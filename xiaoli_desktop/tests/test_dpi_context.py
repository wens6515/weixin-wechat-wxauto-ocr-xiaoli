# -*- coding: utf-8 -*-
"""DPI 线程上下文回归：per-monitor v2 上下文切换的正确性。

背景：进程若是 system-aware/unaware，运行期改显示缩放后 GetWindowRect /
PrintWindow / SetWindowPos 会按旧系统 DPI 虚拟化（实测：175% 启动改 100%
后物理 960x1080 的微信窗口被读成 1680x1890）。几何与截图调用统一包进
per_monitor_dpi_context（线程级 PMv2）后永远拿真实物理像素。
"""
import ctypes
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wx_backend import visual_win32 as vw


class TestPerMonitorDpiContext(unittest.TestCase):
    def test_with_per_monitor_dpi_does_not_rerun_on_exception(self):
        """fn 抛异常只执行一次（旧实现在 except 里把 fn 再跑一遍）。"""
        calls = []

        def boom():
            calls.append(1)
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            vw._with_per_monitor_dpi(boom)
        self.assertEqual(calls, [1])

    def test_window_rect_queries_inside_pm_context_then_restores(self):
        order = []
        sentinel = ctypes.c_void_p(0x1234)

        def fake_set(ctx):
            order.append("set")
            return sentinel

        def fake_get(hwnd, ptr):
            order.append("get")
            rect = ctypes.cast(ptr, ctypes.POINTER(vw.wt.RECT)).contents
            rect.left, rect.top, rect.right, rect.bottom = 10, 20, 110, 220
            return True

        with mock.patch.object(vw.u32, "SetThreadDpiAwarenessContext",
                               side_effect=fake_set) as _set, \
             mock.patch.object(vw.u32, "GetWindowRect", side_effect=fake_get):
            r = vw.window_rect(0x1234)
        self.assertEqual(r, (10, 20, 100, 200))
        self.assertEqual(order, ["set", "get", "set"])
        self.assertIs(_set.call_args_list[0][0][0], vw._PMV2_CONTEXT)
        self.assertIs(_set.call_args_list[1][0][0], sentinel)

    def test_window_origin_falls_back_to_zero_on_failure(self):
        with mock.patch.object(vw.u32, "GetWindowRect", return_value=0):
            self.assertEqual(vw.window_origin(0x1234), (0, 0))

    def test_window_origin_uses_pm_context(self):
        order = []

        def fake_get(hwnd, ptr):
            order.append("get")
            rect = ctypes.cast(ptr, ctypes.POINTER(vw.wt.RECT)).contents
            rect.left, rect.top, rect.right, rect.bottom = 7, 9, 107, 209
            return True

        with mock.patch.object(vw.u32, "SetThreadDpiAwarenessContext",
                               side_effect=lambda ctx: ctypes.c_void_p(1)) as _set, \
             mock.patch.object(vw.u32, "GetWindowRect", side_effect=fake_get):
            self.assertEqual(vw.window_origin(0x1234), (7, 9))
        self.assertEqual(order, ["get"])
        self.assertEqual(_set.call_count, 2)

    def test_window_rect_works_when_context_api_unavailable(self):
        """SetThreadDpiAwarenessContext 不可用时仍正常查询（fail-open）。"""
        def fake_get(hwnd, ptr):
            rect = ctypes.cast(ptr, ctypes.POINTER(vw.wt.RECT)).contents
            rect.left, rect.top, rect.right, rect.bottom = 1, 2, 11, 22
            return True

        with mock.patch.object(vw.u32, "SetThreadDpiAwarenessContext",
                               side_effect=AttributeError("no api")), \
             mock.patch.object(vw.u32, "GetWindowRect", side_effect=fake_get):
            self.assertEqual(vw.window_rect(0x1234), (1, 2, 10, 20))


if __name__ == "__main__":
    unittest.main()
