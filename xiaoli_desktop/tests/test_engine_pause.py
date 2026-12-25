# -*- coding: utf-8 -*-
"""EngineThread 定时暂停单测：paused_until / 到期自动恢复 / 手动恢复作废定时。"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xiaoli_app.engine import EngineThread


class _Bot:
    paused = False


class TestTimedPause(unittest.TestCase):
    def _eng(self):
        bot = _Bot()
        eng = EngineThread(bot_factory=lambda **k: bot)
        eng.bot = bot
        return eng, bot

    def test_pause_indefinite_has_no_deadline(self):
        eng, bot = self._eng()
        eng.pause()
        self.assertEqual(eng.state, "paused")
        self.assertTrue(bot.paused)
        self.assertIsNone(eng.paused_until)

    def test_pause_minutes_sets_until_and_resume_clears(self):
        eng, bot = self._eng()
        before = time.time()
        eng.pause(15)
        self.assertEqual(eng.state, "paused")
        self.assertTrue(bot.paused)
        self.assertIsNotNone(eng.paused_until)
        self.assertAlmostEqual(eng.paused_until - before, 900, delta=5)
        eng.resume()
        self.assertEqual(eng.state, "running")
        self.assertFalse(bot.paused)
        self.assertIsNone(eng.paused_until)

    def test_pause_minutes_auto_resumes(self):
        eng, bot = self._eng()
        eng.pause(0.004)   # 0.24s 后自动恢复
        deadline = time.time() + 3.0
        while time.time() < deadline and eng.state != "running":
            time.sleep(0.02)
        self.assertEqual(eng.state, "running")
        self.assertFalse(bot.paused)
        self.assertIsNone(eng.paused_until)

    def test_manual_resume_cancels_timer(self):
        eng, bot = self._eng()
        eng.pause(0.004)
        eng.resume()
        time.sleep(0.4)
        self.assertEqual(eng.state, "running")
        self.assertFalse(bot.paused)
        self.assertIsNone(eng.paused_until)


if __name__ == "__main__":
    unittest.main()
