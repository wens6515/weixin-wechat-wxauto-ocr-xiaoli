# -*- coding: utf-8 -*-
"""3.6.0 在途代码 bug 修复回归：按聊天 ext_tools 白名单、关系层计分口径、
安静时段陈旧追尾/主动队列丢弃、cancel_task 目录校验、关系定量提示词示例。"""
import os
import queue
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xiaoli_app import config_store, relationship_store
from xiaoli_app.memory_store import memory_key
from xiaoli_bot import (FOLLOWUP_STALE_SECONDS, PROACTIVE_STALE_SECONDS,
                        AgentBot)
from wechat_bot import WeChatBot


class TestFeatureWhitelist(unittest.TestCase):
    def test_ext_tools_survives_sanitize(self):
        self.assertIn("ext_tools", config_store.FEATURE_KEYS)
        cfg = {"chat_feature_overrides": {
            "聊天甲": {"ext_tools": True, "web_search": False, "bogus": True},
            "聊天乙": {"ext_tools": "yes"},
        }}
        config_store.sanitize_feature_overrides(cfg)
        self.assertEqual(cfg["chat_feature_overrides"]["聊天甲"],
                         {"ext_tools": True, "web_search": False})
        self.assertNotIn("聊天乙", cfg["chat_feature_overrides"])


def make_rel_bot(tmp):
    bot = AgentBot.__new__(AgentBot)
    bot.memory_file = os.path.join(tmp, "memory.json")
    bot.relationship_enabled = True
    bot._relationship_store_inst = None
    bot._msg_today = {}
    bot._get_history = lambda chat_id: []
    bot.memory_deep_enabled = False
    bot.memory_compress_enabled = False
    bot.tool_reply_mode = "compat"
    bot._pending_placeholders = {}
    bot._deep_count = {}
    bot._deep_dir = ""
    bot.memory_db = {}
    return bot


class TestRelationshipScoring(unittest.TestCase):
    def _score(self, bot, chat="聊天甲"):
        store = relationship_store._store(bot)
        view = store.get(memory_key(chat))
        return 0 if view is None else view["score"]

    def test_trigger_event_does_not_bump(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_rel_bot(tmp)
            bot.call_vision_api = lambda *a, **k: {"kind": "text",
                                                   "content": "该查成绩啦"}
            bot._send_trigger_reply = lambda text, chat: True
            res = bot._trigger_generate_reply("聊天甲", "[定时提醒] 查成绩")
            self.assertEqual(res[0], "reply")
            self.assertEqual(self._score(bot), 0, "触发器回递事件不得给关系层加分")

    def test_trigger_strict_silent_path_does_not_bump(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_rel_bot(tmp)
            bot.tool_reply_mode = "strict"
            bot._tool_reply_strict()  # 方法在 __new__ 构造下可用
            bot.call_vision_api = lambda *a, **k: {"kind": "text", "content": "x"}
            bot._send_trigger_reply = lambda text, chat: True
            bot._trigger_generate_reply("聊天甲", "[定时提醒] 查成绩")
            self.assertEqual(self._score(bot), 0)

    def test_real_user_history_bumps_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_rel_bot(tmp)
            bot._add_history("聊天甲", "user", "你好")
            self.assertEqual(self._score(bot), 1)
            bot._add_history("聊天甲", "assistant", "嗨")
            self.assertEqual(self._score(bot), 1, "assistant 不加分")
            bot._add_history("聊天甲", "user", "事件", count_user=False)
            self.assertEqual(self._score(bot), 1, "count_user=False 不加分")

    def test_pure_image_reply_bumps(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_rel_bot(tmp)
            bot._deliver_reply = lambda chat, text, trigger=False: None
            handled = bot._route_vision_result(
                "聊天甲", "聊天甲", {"kind": "text", "content": "图不错"})
            self.assertTrue(handled)
            self.assertEqual(self._score(bot), 1, "纯图/表情消息也要 +1")


class _DummyQueue(queue.Queue):
    pass


class TestStaleQueues(unittest.TestCase):
    def _bot(self):
        bot = AgentBot.__new__(AgentBot)
        bot.paused = False
        bot._sending_lock = False
        bot._budget_exhausted = lambda: False
        bot._followup_pending = []
        bot._followup_last = {}
        bot._followup_day = {"date": "", "count": 0}
        bot.followup_cooldown_minutes = 120
        bot.followup_daily_max = 10
        bot._get_history = lambda chat: []
        bot._chat_last_user_at = lambda chat: 0.0
        bot.tasks_dir = tempfile.mkdtemp(prefix="stale_")
        bot.proactive_enabled = True
        bot._proactive_queue = _DummyQueue()
        bot._chat_msg_time = lambda m: float(m.get("ts") or 0.0)
        return bot

    def test_stale_followup_discarded(self):
        bot = self._bot()
        now = time.time()
        fired = []
        bot._followup_generate = lambda chat: fired.append(chat) or True
        bot._followup_pending = [{
            "chat": "聊天甲", "due_at": now - FOLLOWUP_STALE_SECONDS - 60,
            "scheduled_at": now - FOLLOWUP_STALE_SECONDS - 100}]
        bot._drain_followups()
        self.assertEqual(fired, [], "安静时段/暂停后过期的追尾不得补发")
        self.assertEqual(bot._followup_pending, [])

    def test_fresh_followup_still_fires(self):
        bot = self._bot()
        now = time.time()
        fired = []
        bot._followup_generate = lambda chat: fired.append(chat) or True
        bot._followup_pending = [{
            "chat": "聊天甲", "due_at": now - 5.0, "scheduled_at": now - 60.0}]
        bot._drain_followups()
        self.assertEqual(fired, ["聊天甲"])
        self.assertEqual(bot._followup_pending, [])

    def test_stale_proactive_queue_item_discarded(self):
        bot = self._bot()
        now = time.time()
        bot._proactive_queue.put({
            "chat": "聊天甲", "due_at": now - PROACTIVE_STALE_SECONDS - 30,
            "scheduled_at": now - PROACTIVE_STALE_SECONDS - 30})
        bot._drain_proactive()
        self.assertTrue(bot._proactive_queue.empty())
        # 过期项在进入模型判定之前就被丢弃（不会触碰 _chat_is_group / 网络）


class TestCancelTaskValidation(unittest.TestCase):
    def test_non_task_directory_not_moved(self):
        with tempfile.TemporaryDirectory() as td:
            junk = os.path.join(td, "我的资料")
            os.makedirs(junk)
            bot = AgentBot.__new__(AgentBot)
            bot.tasks_dir = td
            text = bot._exec_cancel_task("我的资料")
            self.assertIn("不是可取消的任务", text)
            self.assertTrue(os.path.isdir(junk))
            self.assertFalse(os.path.isdir(os.path.join(td, "cancelled")))

    def test_cancelled_name_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            bot = AgentBot.__new__(AgentBot)
            bot.tasks_dir = td
            self.assertIn("不合法", bot._exec_cancel_task("cancelled"))


class TestRelationPromptSuffix(unittest.TestCase):
    def test_suffix_example_is_placeholder_not_instruction(self):
        s = relationship_store.REL_EVAL_SUFFIX
        self.assertIn('"rel_topics": ["话题一", "话题二"]', s)
        self.assertNotIn("你们最近常聊的话题", s)
        self.assertIn("「互相吐槽」「聊得很投入」", s)


if __name__ == "__main__":
    unittest.main()
