# -*- coding: utf-8 -*-
"""最小化让权单测：让权模式不拉回窗口，旧模式保持自动恢复。"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wx_backend.visual_backend import VisualBackend


class TestMinimizeYield(unittest.TestCase):
    def _backend(self, yield_on):
        b = VisualBackend.__new__(VisualBackend)
        b._hwnd = 0x1234
        b.wechat_minimize_yield = yield_on
        b._yield_reason = None
        b._activity_path = None
        return b

    @mock.patch("xiaoli_app.activity_store.ActivityStore")
    @mock.patch("wx_backend.visual_backend.time.sleep")
    def test_yield_mode_does_not_restore(self, _sleep, _MockStore):
        b = self._backend(True)
        with mock.patch("wx_backend.visual_backend.u32") as u:
            u.IsIconic.return_value = 1
            self.assertTrue(b._ensure_not_iconic())
            u.ShowWindow.assert_not_called()
            self.assertEqual(b._yield_reason, "minimized")
            u.IsIconic.return_value = 0
            self.assertFalse(b._ensure_not_iconic())
            self.assertIsNone(b._yield_reason)
            u.ShowWindow.assert_not_called()

    @mock.patch("wx_backend.visual_backend.time.sleep")
    def test_legacy_mode_restores_window(self, _sleep):
        b = self._backend(False)
        with mock.patch("wx_backend.visual_backend.u32") as u:
            u.IsIconic.return_value = 1
            self.assertTrue(b._ensure_not_iconic())
            u.ShowWindow.assert_called_once_with(0x1234, 9)
            self.assertIsNone(b._yield_reason)

    @mock.patch("wx_backend.visual_backend.time.sleep")
    def test_force_restore_in_yield_mode(self, _sleep):
        b = self._backend(True)
        with mock.patch("wx_backend.visual_backend.u32") as u:
            u.IsIconic.return_value = 1
            self.assertTrue(b._ensure_not_iconic(force_restore=True))
            u.ShowWindow.assert_called_once_with(0x1234, 9)
            self.assertIsNone(b._yield_reason)


if __name__ == "__main__":
    unittest.main()
