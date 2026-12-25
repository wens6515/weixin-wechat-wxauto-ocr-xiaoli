# -*- coding: utf-8 -*-
"""回传文件发送分支行为锚定：按 send_mode 分派后台发送 / 旧剪贴板方案。

- background（默认，新方案）：_send_file → _send_file_background（后台
  剪贴板定向粘贴，不置前微信、结束恢复剪贴板）
- clipboard（旧方案）：_send_file → _send_file_clipboard（置前微信 +
  剪贴板 CF_HDROP 粘贴）
本测试锚定分派语义，防止后续改动破坏默认新方案或误删旧方案。
（成果登记/快照刷新随显示名锚定找文件重构删除，不再有发送后登记动作。）
"""
import os
import sys
import json
import shutil
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xiaoli_bot import AgentBot


class TestSendMethodModes(unittest.TestCase):

    def _make_bot(self, tasks_dir):
        """绕过 __init__ 构造 AgentBot（避免真连微信），只暴露回传所需属性。"""
        bot = AgentBot.__new__(AgentBot)
        bot.task_enabled = True
        bot.tasks_dir = tasks_dir
        bot._sending_lock = False
        bot._switch_to_chat = mock.Mock()
        bot._send_text = mock.Mock()
        bot._send_file_background = mock.Mock(return_value=True)
        bot._send_file_clipboard = mock.Mock(return_value=True)
        bot.wx = mock.Mock()
        bot.wx.send_file = mock.Mock(return_value=True)
        bot._remember_task_result = mock.Mock()
        return bot

    def _make_task(self, tasks_dir, name="task001", files=("report.pdf",)):
        task_dir = os.path.join(tasks_dir, name)
        os.makedirs(task_dir)
        with open(os.path.join(task_dir, "task.json"), "w", encoding="utf-8") as f:
            json.dump({"chat_name": "小明"}, f)
        with open(os.path.join(task_dir, "result.json"), "w", encoding="utf-8") as f:
            json.dump({"reply_text": "完成", "files": list(files)}, f)
        for fn in files:
            with open(os.path.join(task_dir, fn), "w", encoding="utf-8") as f:
                f.write("dummy")
        return task_dir

    def _poll(self, bot):
        bot._poll_outbox()

    def test_default_background_success_skips_clipboard_and_send_file(self):
        """默认新方案成功 → 走后台对话框；不碰旧剪贴板、不尝试 send_file。"""
        tasks = tempfile.mkdtemp(prefix="send_method_")
        try:
            self._make_task(tasks)
            bot = self._make_bot(tasks)
            self._poll(bot)
            bot._send_file_background.assert_called_once()
            bot._send_file_clipboard.assert_not_called()
            bot.wx.send_file.assert_not_called()
            bot._remember_task_result.assert_called_once()
        finally:
            shutil.rmtree(tasks, ignore_errors=True)

    def test_background_fail_keeps_file_but_records_memory(self):
        """后台方案失败 → 文件保留；记忆仍记录任务产出（不回落旧剪贴板）。"""
        tasks = tempfile.mkdtemp(prefix="send_method_")
        try:
            self._make_task(tasks)
            bot = self._make_bot(tasks)
            bot._send_file_background.return_value = False
            self._poll(bot)
            bot._send_file_clipboard.assert_not_called()
            bot.wx.send_file.assert_not_called()
            bot._remember_task_result.assert_called_once()
        finally:
            shutil.rmtree(tasks, ignore_errors=True)

    def test_clipboard_mode_uses_old_clipboard_method(self):
        """send_mode=clipboard → 走旧剪贴板方案（置前 + CF_HDROP 粘贴）。"""
        tasks = tempfile.mkdtemp(prefix="send_method_")
        try:
            self._make_task(tasks)
            bot = self._make_bot(tasks)
            bot.send_mode = "clipboard"
            self._poll(bot)
            bot._send_file_clipboard.assert_called_once()
            bot._send_file_background.assert_not_called()
            bot.wx.send_file.assert_not_called()
            bot._remember_task_result.assert_called_once()
        finally:
            shutil.rmtree(tasks, ignore_errors=True)


class TestStickerSendModeDispatch(unittest.TestCase):

    def _bot(self, mode=None):
        bot = AgentBot.__new__(AgentBot)
        if mode is not None:
            bot.send_mode = mode
        bot.wx = mock.Mock()
        bot._send_sticker_file_background = mock.Mock(return_value=True)
        bot._send_sticker_file_clipboard = mock.Mock(return_value=True)
        return bot

    def test_default_sticker_uses_background(self):
        bot = self._bot()
        self.assertTrue(bot._send_sticker_file("C:/x.png"))
        bot._send_sticker_file_background.assert_called_once_with("C:/x.png")
        bot._send_sticker_file_clipboard.assert_not_called()

    def test_clipboard_mode_sticker_uses_old_path(self):
        bot = self._bot("clipboard")
        self.assertTrue(bot._send_sticker_file("C:/x.png"))
        bot._send_sticker_file_clipboard.assert_called_once_with("C:/x.png")
        bot._send_sticker_file_background.assert_not_called()


class TestBackgroundMediaClipboard(unittest.TestCase):
    """新方案媒体发送：剪贴板放文件 + 定向 Ctrl+V（不置前）+ 后回车，结束恢复剪贴板。"""

    def _bot(self, tmp_path):
        bot = AgentBot.__new__(AgentBot)
        bot.wx = mock.Mock()
        bot.wx._hwnd = 0x1234
        bot.wx._input_box_rect = mock.Mock(return_value=(100, 160, 80, 30))
        bot.wx._click = mock.Mock()
        return bot

    def test_success_no_foreground_and_restores_clipboard(self):
        fd, path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            bot = self._bot(path)
            snap = [(1, b"orig")]
            with mock.patch("xiaoli_bot.snapshot_clipboard", return_value=snap) as _snap, \
                 mock.patch("xiaoli_bot.restore_clipboard") as _restore, \
                 mock.patch("xiaoli_bot.set_clipboard_files", return_value=True) as _setf, \
                 mock.patch("wx_backend.win_input.post_paste", return_value=True) as _paste, \
                 mock.patch("wx_backend.win_input.post_enter", return_value=True) as _enter, \
                 mock.patch("time.sleep"):
                self.assertTrue(bot._send_media_clipboard_background(path))
            bot.wx._click.assert_called_once_with(140, 175)
            _setf.assert_called_once_with([path])
            _paste.assert_called_once_with(0x1234)
            _enter.assert_called_once_with(0x1234)
            _restore.assert_called_once_with(snap)
            bot.wx._foreground.assert_not_called()
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def test_failure_restores_clipboard_and_fail_closed(self):
        fd, path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            bot = self._bot(path)
            snap = [(13, b"orig")]
            with mock.patch("xiaoli_bot.snapshot_clipboard", return_value=snap), \
                 mock.patch("xiaoli_bot.restore_clipboard") as _restore, \
                 mock.patch("xiaoli_bot.set_clipboard_files", return_value=True), \
                 mock.patch("wx_backend.win_input.post_paste", return_value=False), \
                 mock.patch("wx_backend.win_input.post_enter") as _enter, \
                 mock.patch("time.sleep"):
                self.assertFalse(bot._send_media_clipboard_background(path))
            _enter.assert_not_called()
            self.assertEqual(_restore.call_count, 1)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def test_missing_file_does_not_touch_clipboard(self):
        bot = self._bot("C:/x/missing.png")
        with mock.patch("xiaoli_bot.snapshot_clipboard") as _snap, \
             mock.patch("xiaoli_bot.set_clipboard_files") as _setf:
            self.assertFalse(bot._send_media_clipboard_background("C:/x/missing.png"))
        _snap.assert_not_called()
        _setf.assert_not_called()


if __name__ == "__main__":
    unittest.main()
