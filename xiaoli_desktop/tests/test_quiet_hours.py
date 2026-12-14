# -*- coding: utf-8 -*-
"""全局安静时段测试：窗口判定（含跨午夜/非法值）+ 主循环闸门
（安静 = 不扫红圈/不追尾/不主动，触发器照常 drain）。"""
import datetime
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xiaoli_app.bot_daemons import in_quiet_window
from xiaoli_bot import AgentBot


def hm(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%H:%M")


class TestInQuietWindow(unittest.TestCase):
    def test_disabled_always_false(self):
        self.assertFalse(in_quiet_window(False, "00:00", "23:59"))

    def test_inside_window(self):
        # 取「现在」前后各一分钟构造必中窗口
        now = time.time()
        self.assertTrue(in_quiet_window(
            True, hm(now - 60), hm(now + 60), now=now))

    def test_outside_window(self):
        now = time.time()
        self.assertFalse(in_quiet_window(
            True, hm(now + 3600), hm(now + 7200), now=now))

    def test_cross_midnight(self):
        # 23:00~08:00：23:30 与 07:30 在窗口内，12:00 不在
        base = datetime.datetime.now().replace(hour=0, minute=0, second=0,
                                               microsecond=0).timestamp()
        day = lambda hh, mm: base + hh * 3600 + mm * 60
        self.assertTrue(in_quiet_window(True, "23:00", "08:00",
                                        now=day(23, 30)))
        self.assertTrue(in_quiet_window(True, "23:00", "08:00",
                                        now=day(7, 30)))
        self.assertFalse(in_quiet_window(True, "23:00", "08:00",
                                         now=day(12, 0)))

    def test_invalid_values(self):
        now = time.time()
        self.assertFalse(in_quiet_window(True, "abc", "08:00", now=now))
        self.assertFalse(in_quiet_window(True, "25:00", "08:00", now=now))
        self.assertFalse(in_quiet_window(True, "08:00", "08:00", now=now))
        self.assertFalse(in_quiet_window(True, "", "", now=now))


class _Queue:
    """占位队列：getattr 非 None 即可触发对应 drain 节点。"""
    pass


class _NoScanWx:
    """红圈扫描哨兵：被扫到就记录。"""
    def __init__(self, log):
        self._log = log

    def iter_unread_sessions(self):
        self._log.append("scan")
        return []


def make_bot(**over):
    bot = AgentBot.__new__(AgentBot)
    bot.paused = False
    bot._sending_lock = False
    bot.tasks_dir = tempfile.mkdtemp(prefix="quiet_")
    bot.task_enabled = False
    bot._progress_state = {}
    bot._last_progress_poll = 0
    bot._task_was_active = False
    bot._task_end_time = None
    bot._listen_hold_seconds = 2
    bot._pending_files = {}
    bot._last_poll_time = 0
    bot.tianshu_poll_interval = 5
    bot.last_reply_time = 0
    bot.cooldown = 3
    bot.file_storage_path = ""
    bot.quiet_hours_enabled = False
    bot.quiet_hours_start = "00:00"
    bot.quiet_hours_end = "07:00"
    bot._reminder_queue = _Queue()   # 占位非 None → 触发器 drain 照常走
    bot._condition_queue = _Queue()
    for k, v in over.items():
        setattr(bot, k, v)
    return bot


class TestProcessGate(unittest.TestCase):
    def test_quiet_skips_scan_and_proactive(self):
        scanned = []
        drained = []
        bot = make_bot(wx=_NoScanWx(scanned))
        bot._drain_reminders = lambda: drained.append("reminders")
        bot._drain_conditions = lambda: drained.append("conditions")
        bot._drain_followups = lambda: drained.append("followups")
        bot._drain_proactive = lambda: drained.append("proactive")
        bot._tick_poll_outbox = lambda: drained.append("outbox")
        # 构造覆盖「此刻」的窗口
        now = time.time()
        bot.quiet_hours_enabled = True
        bot.quiet_hours_start = hm(now - 60)
        bot.quiet_hours_end = hm(now + 60)
        bot.process_new_messages()
        self.assertNotIn("scan", drained)
        self.assertNotIn("followups", drained)
        self.assertNotIn("proactive", drained)
        self.assertNotIn("outbox", drained)  # 任务回传也静默到点后
        self.assertIn("reminders", drained)  # 触发器照常
        self.assertIn("conditions", drained)

    def test_quiet_exit_logs_once(self):
        scanned = []
        bot = make_bot(wx=_NoScanWx(scanned))
        bot._drain_reminders = lambda: None
        bot._drain_conditions = lambda: None
        now = time.time()
        bot.quiet_hours_enabled = True
        bot.quiet_hours_start = hm(now - 60)
        bot.quiet_hours_end = hm(now + 60)
        bot.process_new_messages()
        self.assertTrue(bot._quiet_logged)
        # 关掉开关（= 到点）→ 恢复正常路径（扫红圈），日志位复位
        bot.quiet_hours_enabled = False
        bot.process_new_messages()
        self.assertFalse(bot._quiet_logged)
        self.assertEqual(scanned, ["scan"])

    def test_disabled_normal_flow(self):
        scanned = []
        bot = make_bot(wx=_NoScanWx(scanned))
        bot._drain_reminders = lambda: None
        bot._drain_conditions = lambda: None
        bot.process_new_messages()
        self.assertEqual(scanned, ["scan"])


if __name__ == "__main__":
    unittest.main()
