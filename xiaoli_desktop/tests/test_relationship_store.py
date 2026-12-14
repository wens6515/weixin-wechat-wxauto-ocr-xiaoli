# -*- coding: utf-8 -*-
"""关系状态层测试：记分/升档/衰减、定量产出落盘、注入文本与签名、
缓存纪律（关 = 不注入）。"""
import json
import os
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xiaoli_app.relationship_store import (
    RelationshipStore, block_text, build_block, bump_for, level_label,
    level_of, parse_rel_json, record_sig, short_marker, LEVEL_THRESHOLDS)


def make_store():
    path = os.path.join(tempfile.mkdtemp(prefix="rel_"), "relationship.json")
    return RelationshipStore(path), path


class TestLevels(unittest.TestCase):
    def test_thresholds(self):
        self.assertEqual(level_of(0), 0)
        self.assertEqual(level_of(LEVEL_THRESHOLDS[0] - 1), 0)
        self.assertEqual(level_of(LEVEL_THRESHOLDS[0]), 1)
        self.assertEqual(level_of(LEVEL_THRESHOLDS[1]), 2)
        self.assertEqual(level_of(LEVEL_THRESHOLDS[2]), 3)
        self.assertEqual(level_of(-5), 0)

    def test_labels(self):
        self.assertEqual(level_label(0), "陌生")
        self.assertEqual(level_label(3), "老友")
        self.assertEqual(level_label(99), "老友")  # 越界收敛


class TestStore(unittest.TestCase):
    def test_bump_and_levelup(self):
        store, path = make_store()
        lv = store.bump("聊天甲")
        self.assertEqual(lv, 0)
        store.bump("聊天甲", delta=LEVEL_THRESHOLDS[0])
        view = store.get("聊天甲")
        self.assertEqual(view["level"], 1)
        self.assertEqual(view["msg_count"], 2)
        # 持久化：新实例读到同一份
        store2 = RelationshipStore(path)
        self.assertEqual(store2.get("聊天甲")["level"], 1)

    def test_decay_one_point_per_idle_day(self):
        store, _ = make_store()
        store.bump("聊天乙", delta=10)
        # 手动把 last_user_at 拨回 3 天前
        with store._lock:
            store._data["chats"]["聊天乙"]["last_user_at"] -= 3 * 86400
        view = store.get("聊天乙")
        self.assertEqual(view["score"], 7)  # 10 - 3

    def test_apply_eval_topics_tone(self):
        store, _ = make_store()
        store.bump("聊天丙")
        changed = store.apply_eval("聊天丙", ["游戏", "项目"], "互相吐槽")
        self.assertTrue(changed)
        view = store.get("聊天丙")
        self.assertEqual(view["topics"], ["游戏", "项目"])
        self.assertEqual(view["tone"], "互相吐槽")
        # 相同内容不再算变化
        self.assertFalse(store.apply_eval("聊天丙", ["游戏", "项目"], "互相吐槽"))
        # 空值保持原值
        self.assertFalse(store.apply_eval("聊天丙", None, ""))
        self.assertEqual(store.get("聊天丙")["topics"], ["游戏", "项目"])

    def test_topic_cleaning(self):
        store, _ = make_store()
        store.bump("聊天丁")
        store.apply_eval("聊天丁", ["  考 试  ", "x" * 100, "", "游戏"],
                         " 基调 " * 30)
        view = store.get("聊天丁")
        self.assertEqual(view["topics"], ["考试", "x" * 24, "游戏"])
        self.assertLessEqual(len(view["tone"]), 60)

    def test_get_missing_none(self):
        store, _ = make_store()
        self.assertIsNone(store.get("没聊过"))


class TestBlocks(unittest.TestCase):
    def _view(self, store, chat):
        return store.get(chat)

    def test_block_text_by_level(self):
        store, _ = make_store()
        store.bump("聊天A")
        self.assertIn("客气", block_text(store.get("聊天A")))
        store.bump("聊天A", delta=LEVEL_THRESHOLDS[2])
        self.assertIn("老朋友", block_text(store.get("聊天A")))

    def test_sig_changes_with_content(self):
        store, _ = make_store()
        store.bump("聊天B")
        v1 = store.get("聊天B")
        s1 = record_sig(v1)
        store.apply_eval("聊天B", ["游戏"], "")
        v2 = store.get("聊天B")
        self.assertNotEqual(s1, record_sig(v2))
        # 分数变化不换签名（档位/话题/基调没变）
        store.bump("聊天B", delta=1)
        self.assertEqual(record_sig(v2), record_sig(store.get("聊天B")))

    def test_short_marker(self):
        store, _ = make_store()
        store.bump("聊天C", delta=LEVEL_THRESHOLDS[1])
        self.assertEqual(short_marker(store.get("聊天C")), "[关系：熟悉]")


class TestBotWiring(unittest.TestCase):
    """bot 挂钩：开关关闭 / 开启时的记分与注入（轻量假 bot）。"""

    def _bot(self, enabled, tmp):
        bot = unittest.mock.MagicMock()
        bot.memory_file = os.path.join(tmp, "memory.json")
        bot.relationship_enabled = enabled
        bot._relationship_store_inst = None
        return bot

    def test_bump_gated_by_switch(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            bot = self._bot(False, tmp)
            bump_for(bot, "聊天E")
            self.assertIsNone(bot._relationship_store_inst)
            bot2 = self._bot(True, tmp)
            bump_for(bot2, "聊天E")
            self.assertIsNotNone(bot2._relationship_store_inst)
            self.assertEqual(bot2._relationship_store_inst.get("聊天E")["score"], 1)

    def test_build_block_gated(self):
        import unittest.mock as mock
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            bot = self._bot(False, tmp)
            self.assertEqual(build_block(bot, "聊天F"), ("", "", ""))
            bot2 = self._bot(True, tmp)
            self.assertEqual(build_block(bot2, "聊天F"), ("", "", ""))  # 还没聊过
            bump_for(bot2, "聊天F")
            sig, long, short = build_block(bot2, "聊天F")
            self.assertTrue(sig)
            self.assertIn("客气", long)
            self.assertEqual(short, "[关系：陌生]")


class TestParseRelJson(unittest.TestCase):
    def test_parse(self):
        topics, tone = parse_rel_json(
            '{"mood": "开心", "energy": 70, "trigger": "x", '
            '"rel_topics": ["游戏", "考试"], "rel_tone": "互相吐槽"}')
        self.assertEqual(topics, ["游戏", "考试"])
        self.assertEqual(tone, "互相吐槽")

    def test_garbage(self):
        self.assertEqual(parse_rel_json("不是json"), ([], ""))
        self.assertEqual(parse_rel_json(""), ([], ""))
        self.assertEqual(parse_rel_json('{"rel_topics": "notalist"}'), ([], ""))


if __name__ == "__main__":
    unittest.main()
