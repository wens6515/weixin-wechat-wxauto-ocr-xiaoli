# -*- coding: utf-8 -*-
"""回复风格纪律库测试：默认条编辑/恢复、自定义 CRUD 与命名校验、none 不注入、
引用清单、卡投影（活跃卡 + 按聊天绑定卡）与两条链路运行时注入。"""
import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xiaoli_app import card_store, config_store, reply_style_store as rs
from wechat_bot import REPLY_MAX_TOKENS, WeChatBot


def make_env():
    tmp = tempfile.mkdtemp(prefix="rs_")
    cards_dir = os.path.join(tmp, "cards")
    os.makedirs(cards_dir, exist_ok=True)
    return tmp, cards_dir


class TestReplyStyleStore(unittest.TestCase):
    def test_fresh_default(self):
        _tmp, cards = make_env()
        styles = rs.list_styles(cards)
        self.assertEqual(len(styles), 1)
        self.assertEqual(styles[0]["id"], "default")
        self.assertTrue(styles[0]["builtin"])
        self.assertFalse(styles[0]["modified"])
        self.assertEqual(styles[0]["content"], config_store.REPLY_STYLE_RULES)
        self.assertEqual(rs.resolve(cards, "default"), config_store.REPLY_STYLE_RULES)
        self.assertEqual(rs.resolve(cards, None), config_store.REPLY_STYLE_RULES)
        self.assertEqual(rs.resolve(cards, "none"), "")
        self.assertEqual(rs.resolve(cards, "rs_not_exist"), config_store.REPLY_STYLE_RULES)

    def test_default_editable_and_resettable(self):
        _tmp, cards = make_env()
        entry, err = rs.update_style(cards, "default", content="改过的默认正文")
        self.assertIsNone(err)
        self.assertEqual(entry["content"], "改过的默认正文")
        self.assertTrue(entry["modified"])
        self.assertEqual(rs.resolve(cards, "default"), "改过的默认正文")
        # 未知 id 回落的是当前默认（含覆盖）
        self.assertEqual(rs.resolve(cards, "rs_unknown"), "改过的默认正文")
        # 改回出厂原文 = 自动去掉覆盖
        entry, err = rs.update_style(cards, "default",
                                     content=config_store.REPLY_STYLE_RULES)
        self.assertIsNone(err)
        self.assertFalse(entry["modified"])
        # 再改一次后走恢复接口
        rs.update_style(cards, "default", content="第二次修改")
        entry = rs.reset_default(cards)
        self.assertEqual(entry["content"], config_store.REPLY_STYLE_RULES)
        self.assertFalse(entry["modified"])
        self.assertFalse(rs.list_styles(cards)[0]["modified"])

    def test_create_naming_and_duplicate_rules(self):
        _tmp, cards = make_env()
        for bad in ("", "   ", "默认回复风格", "x" * 25):
            entry, err = rs.create_style(cards, bad, "正文")
            self.assertIsNone(entry, f"名称 {bad!r} 应被拒绝")
            self.assertTrue(err)
        a, err = rs.create_style(cards, "  简洁风  ", "正文A")
        self.assertIsNone(err)
        self.assertRegex(a["id"], r"^rs_[0-9a-f]{8}$")
        self.assertEqual(a["name"], "简洁风")
        # 大小写不敏感重名
        _b, err = rs.create_style(cards, "简洁风", "x")
        self.assertIsNotNone(err)
        _c, err = rs.create_style(cards, "English Style", "x")
        self.assertIsNone(err)
        _d, err = rs.create_style(cards, "english style", "x")
        self.assertIsNotNone(err)
        # 超长正文
        _e, err = rs.create_style(cards, "超长", "x" * (rs.MAX_CONTENT + 1))
        self.assertIn("上限", err)
        # 空正文允许（等同不注入）
        f, err = rs.create_style(cards, "空正文", "")
        self.assertIsNone(err)
        self.assertEqual(rs.resolve(cards, f["id"]), "")

    def test_update_rename_keeps_id_and_content(self):
        _tmp, cards = make_env()
        a, _ = rs.create_style(cards, "旧名", "旧正文")
        b, err = rs.update_style(cards, a["id"], name="新名")
        self.assertIsNone(err)
        self.assertEqual((b["id"], b["name"], b["content"]), (a["id"], "新名", "旧正文"))
        c, err = rs.update_style(cards, a["id"], content="新正文")
        self.assertEqual((c["name"], c["content"]), ("新名", "新正文"))
        other, _ = rs.create_style(cards, "另一条", "x")
        _d, err = rs.update_style(cards, other["id"], name="新名")
        self.assertIsNotNone(err)

    def test_delete_rules(self):
        _tmp, cards = make_env()
        ok, err = rs.delete_style(cards, "default")
        self.assertFalse(ok)
        self.assertIn("不可删除", err)
        ok, err = rs.delete_style(cards, "none")
        self.assertFalse(ok)
        a, _ = rs.create_style(cards, "临时", "x")
        ok, err = rs.delete_style(cards, a["id"])
        self.assertTrue(ok)
        self.assertIsNone(err)
        ok, err = rs.delete_style(cards, a["id"])
        self.assertFalse(ok)

    def test_style_usage_lists_referencing_cards(self):
        _tmp, cards = make_env()
        a, _ = rs.create_style(cards, "风格甲", "x")
        b, _ = rs.create_style(cards, "风格乙", "y")
        card_store.save_card(cards, {"id": "c1", "name": "卡一", "emoji": "🐳",
                                     "system_prompt": "p", "reply_style_id": a["id"]})
        card_store.save_card(cards, {"id": "c2", "name": "卡二", "system_prompt": "p",
                                     "reply_style_id": a["id"]})
        card_store.save_card(cards, {"id": "c3", "name": "卡三", "system_prompt": "p"})
        used_a = rs.style_usage(cards, a["id"])
        self.assertEqual({c["id"] for c in used_a}, {"c1", "c2"})
        self.assertEqual(rs.style_usage(cards, b["id"]), [])
        self.assertEqual({c["id"] for c in rs.style_usage(cards, "default")}, {"c3"})
        # 改卡引用 → 清单实时变化
        card_store.save_card(cards, {"id": "c1", "name": "卡一", "system_prompt": "p",
                                     "reply_style_id": "none"})
        self.assertEqual({c["id"] for c in rs.style_usage(cards, a["id"])}, {"c2"})


class TestReplyStyleProjection(unittest.TestCase):
    def _providers(self):
        return [{"id": "deepseek", "name": "DeepSeek",
                 "base_url": "https://api.deepseek.com/v1/chat/completions",
                 "api_key": "k", "models": ["deepseek:deepseek-flash"]}]

    def test_project_config_resolves_card_style(self):
        _tmp, cards = make_env()
        a, _ = rs.create_style(cards, "风格甲", "自定义正文")
        base_cfg = {"providers": self._providers()}
        card = {"id": "c1", "name": "卡", "system_prompt": "p",
                "chat_provider": "deepseek", "chat_model": "deepseek:deepseek-flash",
                "reply_style_id": a["id"]}
        out = config_store.project_config(base_cfg, card, cards)
        self.assertEqual(out["reply_style_rules"], "自定义正文")
        # none → 空串保留（区分「不注入」与「未设置」）
        card2 = dict(card, reply_style_id="none")
        out2 = config_store.project_config(base_cfg, card2, cards)
        self.assertIn("reply_style_rules", out2)
        self.assertEqual(out2["reply_style_rules"], "")
        # 旧卡缺字段 → 默认原文
        card3 = {k: v for k, v in card.items() if k != "reply_style_id"}
        out3 = config_store.project_config(base_cfg, card3, cards)
        self.assertEqual(out3["reply_style_rules"], config_store.REPLY_STYLE_RULES)

    def test_load_config_store_projects_active_and_bound_chat_style(self):
        tmp, cards = make_env()
        a, _ = rs.create_style(cards, "风格甲", "甲正文")
        card_store.save_card(cards, {"id": "c1", "name": "卡一", "system_prompt": "p1",
                                     "chat_provider": "deepseek",
                                     "chat_model": "deepseek:deepseek-flash",
                                     "reply_style_id": a["id"]})
        card_store.save_card(cards, {"id": "c2", "name": "卡二", "system_prompt": "p2",
                                     "chat_provider": "deepseek",
                                     "chat_model": "deepseek:deepseek-flash",
                                     "reply_style_id": "none"})
        cfg_path = os.path.join(tmp, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump({"providers": self._providers(), "active_card_id": "c1",
                       "chat_card_bindings": {"聊天乙": "c2"},
                       "memory_file": os.path.join(tmp, "memory.json")}, f)
        cfg = config_store.load_config_store(cfg_path, cards)
        self.assertEqual(cfg["reply_style_rules"], "甲正文")
        self.assertEqual(cfg["chat_card_params"]["聊天乙"]["reply_style_rules"], "")
        self.assertEqual(cfg["chat_card_params"]["聊天乙"]["system_prompt"], "p2")


class _BotMaker:
    @staticmethod
    def make(style_attr=None, chat_params=None):
        tmp = tempfile.mkdtemp(prefix="rs_bot_")
        bot = WeChatBot.__new__(WeChatBot)
        bot.memory_file = os.path.join(tmp, "memory.json")
        bot.system_prompt = "人设文本"
        bot.nickname = "小漓"
        bot.api_url = "https://api.deepseek.com/v1/chat/completions"
        bot.api_key = "k"
        bot.vision_api_url = bot.api_url
        bot.vision_api_key = "k"
        bot.chat_model = "deepseek-flash"
        bot.chat_temperature = 0.7
        bot.chat_top_p = 0.9
        bot.reply_max_tokens = REPLY_MAX_TOKENS
        bot.api_timeout = 60
        bot.api_retry = 0
        bot.api_wall_budget = 5
        bot._model_lock = threading.RLock()
        bot._memory_lock = threading.RLock()
        bot._deep_count = {}
        bot.memory_deep_enabled = False
        bot.memory_compress_enabled = False
        bot._deep_dir = ""
        bot.memory_db = {}
        bot._important_block = lambda chat_id: None
        bot._get_history = lambda chat_id: []
        bot._pending_placeholders = {}
        bot.chat_card_params = chat_params or {}
        bot.chat_card_bindings = {}
        bot.tool_reply_mode = "compat"
        bot.voice_mode = "off"
        bot.sticker_mode = "off"
        bot.web_search_enabled = True
        bot.web_search_backend = "local"
        if style_attr is not None:
            bot.reply_style_rules = style_attr
        captured = []

        def fake_post(url, headers, payload, timeout, label="api", meta=None):
            captured.append(payload)
            return {"choices": [{"message": {"content": "嗨"}}]}

        bot._post_chat_completions = fake_post
        return bot, captured


class TestReplyStyleInjection(unittest.TestCase):
    def test_active_card_style_in_both_paths(self):
        bot, captured = _BotMaker.make(style_attr="活跃卡自定义风格")
        bot.call_vision_api([{"type": "text", "text": "你好"}])
        bot.call_chat_ai("小明", "在吗")
        for payload in captured:
            msgs = payload["messages"]
            self.assertEqual(msgs[0]["content"], "人设文本")
            self.assertEqual(msgs[1], {"role": "system", "content": "活跃卡自定义风格"})

    def test_bound_card_style_overrides_active_for_both_paths(self):
        params = {"小明": {"reply_style_rules": "小明绑定卡风格"}}
        bot, captured = _BotMaker.make(style_attr="活跃卡风格", chat_params=params)
        bot.call_vision_api([{"type": "text", "text": "你好"}], chat_id="小明")
        bot.call_chat_ai("小明", "在吗")
        for payload in captured:
            self.assertEqual(payload["messages"][1]["content"], "小明绑定卡风格")

    def test_none_means_no_style_message(self):
        params = {"小明": {"reply_style_rules": ""}}
        bot, captured = _BotMaker.make(style_attr="活跃卡风格", chat_params=params)
        bot.call_vision_api([{"type": "text", "text": "你好"}], chat_id="小明")
        bot.call_chat_ai("小明", "在吗")
        for payload in captured:
            msgs = payload["messages"]
            self.assertEqual(msgs[0]["content"], "人设文本")
            self.assertTrue(msgs[1]["content"].startswith("当前时间："),
                            "不注入时人设之后直接接尾区（不出现空 system / 风格块）")
            self.assertNotIn("活跃卡风格", [m.get("content") for m in msgs])

    def test_empty_active_style_no_injection(self):
        bot, captured = _BotMaker.make(style_attr="")
        bot.call_vision_api([{"type": "text", "text": "你好"}])
        msgs = captured[0]["messages"]
        self.assertTrue(msgs[1]["content"].startswith("当前时间："))
        self.assertTrue(all(str(m.get("content") or "").strip() for m in msgs))

    def test_default_attr_falls_back_to_constant(self):
        bot, captured = _BotMaker.make(style_attr=None)
        bot.call_vision_api([{"type": "text", "text": "你好"}])
        self.assertEqual(captured[0]["messages"][1]["content"],
                         config_store.REPLY_STYLE_RULES)


if __name__ == "__main__":
    unittest.main()
