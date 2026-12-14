# -*- coding: utf-8 -*-
"""DeepSeek 服务端联网（web_search_backend=auto）测试：默认 local、判定矩阵
（官方端点 + deepseek-flash 系才启用）、按聊天绑定卡切换、payload 声明、
server_tool_calls 回传保留、400 回落本地三源。不发真实网络请求。"""
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wechat_bot
from wechat_bot import REPLY_MAX_TOKENS, WeChatBot
from xiaoli_app import config_store
from xiaoli_app.llm_client import ApiCallError

OFFICIAL = "https://api.deepseek.com/v1/chat/completions"
SILICON = "https://api.siliconflow.cn/v1/chat/completions"
SRV = ("deepseek_web_search", "deepseek_read_url")


def make_bot(**over):
    tmp = tempfile.mkdtemp(prefix="ds_")
    bot = WeChatBot.__new__(WeChatBot)
    bot.memory_file = os.path.join(tmp, "memory.json")
    bot.system_prompt = "人设"
    bot.nickname = "小漓"
    bot.api_url = OFFICIAL
    bot.api_key = "k"
    bot.vision_api_url = OFFICIAL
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
    bot.chat_card_params = {}
    bot.chat_card_bindings = {}
    bot.chat_feature_overrides = {}
    bot.tool_reply_mode = "compat"
    bot.task_enabled = False
    bot.state_watch_enabled = False
    bot.no_reply_enabled = False
    bot.global_memory_enabled = False
    bot.persona_state_enabled = False
    bot.media_send_enabled = False
    bot.ext_tools_enabled = False
    bot.sticker_mode = "off"
    bot.voice_mode = "off"
    bot.tts_endpoint = ""
    bot.voice_profiles = []
    bot.active_voice_profile_id = ""
    bot.web_search_enabled = True
    bot.web_search_backend = "local"
    for k, v in over.items():
        setattr(bot, k, v)
    return bot


def types_of(tools):
    return [t.get("type") for t in tools if isinstance(t, dict)]


def fn_names(tools):
    return [str(((t or {}).get("function") or {}).get("name") or "")
            for t in tools if isinstance(t, dict) and t.get("type") == "function"]


class TestSearchBackendMatrix(unittest.TestCase):
    def test_default_is_local(self):
        self.assertEqual(config_store.AI_DEFAULTS["web_search_backend"], "local")
        bot = make_bot()
        tools = bot._vision_tools(None)
        self.assertIn("web_search", fn_names(tools))
        self.assertIn("web_fetch", fn_names(tools))
        self.assertNotIn("deepseek_web_search", types_of(tools))

    def test_auto_official_flash_uses_server_tools(self):
        bot = make_bot(web_search_backend="auto")
        tools = bot._vision_tools(None)
        self.assertEqual(types_of(tools).count("deepseek_web_search"), 1)
        self.assertEqual(types_of(tools).count("deepseek_read_url"), 1)
        self.assertNotIn("web_search", fn_names(tools), "本地 web_search 不再声明")
        self.assertNotIn("web_fetch", fn_names(tools),
                         "auto 命中时本地 web_fetch 也不声明（防模型绕开服务端联网）")

    def test_search_source_note(self):
        bot = make_bot(web_search_backend="auto")
        self.assertIn("auto→DeepSeek 服务端联网", bot._search_source_note(None))
        bot2 = make_bot(web_search_backend="local")
        self.assertIn("local 本地三源", bot2._search_source_note(None))
        bot3 = make_bot(web_search_backend="auto", vision_api_url=SILICON,
                        api_url=SILICON)
        self.assertIn("回落本地三源", bot3._search_source_note(None))
        bot4 = make_bot(web_search_backend="auto", web_search_enabled=False)
        self.assertIn("联网搜索关闭", bot4._search_source_note(None))

    def test_auto_alias_flash_model(self):
        for model in ("deepseek-v4-flash", "deepseek:deepseek-v4-flash",
                      "deepseek-v4-flash-vision-exp"):
            bot = make_bot(web_search_backend="auto", chat_model=model)
            self.assertIn("deepseek_web_search", types_of(bot._vision_tools(None)), model)

    def test_auto_pro_and_other_models_stay_local(self):
        for model in ("deepseek-v4-pro", "deepseek-chat", "glm-5.3"):
            bot = make_bot(web_search_backend="auto", chat_model=model)
            tools = bot._vision_tools(None)
            self.assertNotIn("deepseek_web_search", types_of(tools), model)
            self.assertIn("web_search", fn_names(tools), model)

    def test_auto_third_party_and_lookalike_host_stay_local(self):
        for url in (SILICON,
                    "https://api.deepseek.com.evil.example/v1/chat/completions",
                    "https://relay.example.com/api.deepseek.com/chat/completions",
                    "not-a-url"):
            bot = make_bot(web_search_backend="auto", vision_api_url=url, api_url=url)
            tools = bot._vision_tools(None)
            self.assertNotIn("deepseek_web_search", types_of(tools), url)
            self.assertIn("web_search", fn_names(tools), url)

    def test_explicit_local_keeps_local_even_on_deepseek(self):
        bot = make_bot(web_search_backend="local")
        self.assertIn("web_search", fn_names(bot._vision_tools(None)))

    def test_per_chat_card_override_switches_backend(self):
        params = {"小明": {"ai_api_url": OFFICIAL,
                          "chat_model": "deepseek:deepseek-flash"}}
        bot = make_bot(web_search_backend="auto", vision_api_url=SILICON,
                       api_url=SILICON, chat_model="glm-5.3")
        bot.chat_card_params = params
        # 活跃卡（硅基流动）→ 本地
        self.assertNotIn("deepseek_web_search", types_of(bot._vision_tools("小红")))
        self.assertIn("web_search", fn_names(bot._vision_tools("小红")))
        # 绑定卡（官方 deepseek-flash）→ 服务端
        tools = bot._vision_tools("小明")
        self.assertIn("deepseek_web_search", types_of(tools))
        self.assertNotIn("web_search", fn_names(tools))

    def test_feature_off_declares_nothing(self):
        bot = make_bot(web_search_backend="auto", web_search_enabled=False)
        tools = bot._vision_tools(None)
        self.assertNotIn("deepseek_web_search", types_of(tools))
        self.assertNotIn("web_search", fn_names(tools))
        self.assertNotIn("web_fetch", fn_names(tools))

    def test_forced_override_off_beats_auto(self):
        bot = make_bot(web_search_backend="auto")
        bot.chat_feature_overrides = {"小明": {"web_search": False}}
        tools = bot._vision_tools("小明")
        self.assertNotIn("deepseek_web_search", types_of(tools))
        self.assertNotIn("web_search", fn_names(tools))

    def test_dirty_backend_value_normalized_in_load(self):
        tmp = tempfile.mkdtemp(prefix="ds_cfg_")
        cards = os.path.join(tmp, "cards")
        os.makedirs(cards, exist_ok=True)
        cfg_path = os.path.join(tmp, "config.json")
        import json
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump({"web_search_backend": "deepseek",
                       "providers": [{"id": "deepseek", "name": "DeepSeek",
                                      "base_url": OFFICIAL, "api_key": "k",
                                      "models": ["deepseek:deepseek-flash"]}],
                       "active_card_id": "xiaoli"}, f)
        cfg = config_store.load_config_store(cfg_path, cards)
        self.assertEqual(cfg["web_search_backend"], "local")


class TestServerToolPayload(unittest.TestCase):
    def _capture_bot(self, **over):
        bot = make_bot(**{"web_search_backend": "auto", **over})
        captured = []

        def fake_post(url, headers, payload, timeout, label="api", meta=None):
            captured.append(payload)
            return {"choices": [{"message": {"content": "搜到了"}}]}

        bot._post_chat_completions = fake_post
        return bot, captured

    def test_payload_declares_server_tools_and_reads_content(self):
        bot, captured = self._capture_bot()
        out = bot.call_vision_api([{"type": "text", "text": "今天天气"}])
        self.assertEqual(out["kind"], "text")
        self.assertEqual(out["content"], "搜到了")
        tools = captured[0]["tools"]
        self.assertIn("deepseek_web_search", types_of(tools))
        self.assertIn("deepseek_read_url", types_of(tools))
        self.assertNotIn("web_search", fn_names(tools))
        self.assertNotIn("web_fetch", fn_names(tools))
        self.assertEqual(captured[0]["tool_choice"], "auto")

    def test_local_mode_payload_has_local_function_tools(self):
        bot, captured = self._capture_bot(web_search_backend="local")
        bot.call_vision_api([{"type": "text", "text": "今天天气"}])
        self.assertIn("web_search", fn_names(captured[0]["tools"]))
        self.assertNotIn("deepseek_web_search", types_of(captured[0]["tools"]))

    def test_server_tool_calls_preserved_in_tool_loop(self):
        bot = make_bot(web_search_backend="auto")
        calls = []

        def fake_post(url, headers, payload, timeout, label="api", meta=None):
            calls.append(payload)
            if len(calls) == 1:
                return {"choices": [{"message": {
                    "content": "",
                    "server_tool_calls": [{"index": 0, "calls": [
                        {"type": "deepseek_web_search", "kind": "search"}]}],
                    "annotations": [{"type": "url_citation"}],
                    "tool_calls": [{"id": "tc_1", "type": "function",
                                    "function": {"name": "web_fetch",
                                                 "arguments": '{"url":"https://example.com/a"}'}}],
                }}]}
            return {"choices": [{"message": {"content": "最终回答"}}]}

        bot._post_chat_completions = fake_post
        with mock.patch.object(wechat_bot, "web_fetch", return_value="页面正文"):
            out = bot.call_vision_api([{"type": "text", "text": "查一下"}])
        self.assertEqual(out["content"], "最终回答")
        self.assertEqual(len(calls), 2)
        asst = next(m for m in calls[1]["messages"]
                    if m.get("role") == "assistant" and m.get("tool_calls"))
        self.assertIn("server_tool_calls", asst, "服务端工具轨迹必须原样回传保留上下文")
        self.assertEqual(asst["server_tool_calls"][0]["calls"][0]["type"],
                         "deepseek_web_search")

    def _history_case(self, **over):
        bot, captured = self._capture_bot(**over)
        hist = [
            {"role": "assistant", "content": "早上好呀", "time": "2026-12-14 07:01:19"},
            {"role": "assistant", "content": "早上好，还在忙嘛"},
            {"role": "user", "content": "在吗"},
            {"role": "assistant", "content": "在的"},
            {"role": "user", "content": "昨天睡得还行"},
            {"role": "assistant", "content": "那就好"},
        ]
        bot._get_history = lambda chat_id: list(hist)
        out = bot.call_vision_api([{"type": "text", "text": "那后天会冷嘛"}],
                                  chat_id="联系人甲")
        return out, captured, hist

    def test_leading_assistant_history_trimmed_for_server_tools(self):
        out, captured, hist = self._history_case()
        self.assertEqual(out["content"], "搜到了")
        msgs = captured[0]["messages"]
        non_sys = [m for m in msgs if m.get("role") != "system"]
        self.assertEqual(non_sys[0]["role"], "user", "首条非 system 必须是 user")
        self.assertEqual(non_sys[0]["content"], "在吗", "第一条 user 前的 assistant 全部剔除")
        self.assertEqual([m["content"] for m in non_sys[:4]],
                         ["在吗", "在的", "昨天睡得还行", "那就好"])
        self.assertEqual(non_sys[4]["content"][0]["text"], "那后天会冷嘛")
        self.assertEqual(len(hist), 6, "存储的历史保持原样")
        # 第一条 user 之后的 assistant 前必有 user；首条之后顺序原样保留
        self.assertEqual(non_sys[-1]["role"], "user")

    def test_leading_assistant_kept_in_local_mode(self):
        out, captured, hist = self._history_case(web_search_backend="local")
        msgs = captured[0]["messages"]
        non_sys = [m for m in msgs if m.get("role") != "system"]
        self.assertEqual(non_sys[0]["role"], "assistant", "local 模式不动历史")
        self.assertEqual(non_sys[1]["content"], "早上好，还在忙嘛")
        self.assertEqual(len(non_sys), 7)

    def test_history_all_assistant_serves_only_current_user(self):
        bot, captured = self._capture_bot()
        bot._get_history = lambda chat_id: [
            {"role": "assistant", "content": "早安"},
            {"role": "assistant", "content": "午饭吃了吗"},
        ]
        out = bot.call_vision_api([{"type": "text", "text": "在吗"}], chat_id="联系人甲")
        self.assertEqual(out["content"], "搜到了")
        non_sys = [m for m in captured[0]["messages"] if m.get("role") != "system"]
        self.assertEqual([m["role"] for m in non_sys], ["user"])
        self.assertEqual(non_sys[0]["content"][0]["text"], "在吗")

    def test_message_order_400_log_not_blamed_on_tool_declaration(self):
        bot = make_bot(web_search_backend="auto")
        calls = []

        def fake_post(url, headers, payload, timeout, label="api", meta=None):
            calls.append(payload)
            if len(calls) == 1:
                raise ApiCallError(
                    "HTTP 400: an assistant message must follow a user message",
                    status=400)
            return {"choices": [{"message": {"content": "ok"}}]}

        bot._post_chat_completions = fake_post
        with self.assertLogs("xiaoli", level="WARNING") as cm:
            out = bot.call_vision_api([{"type": "text", "text": "查一下"}])
        self.assertEqual(out["content"], "ok")
        joined = "\n".join(cm.output)
        self.assertIn("请求消息顺序非法", joined)
        self.assertNotIn("服务端工具声明被拒", joined)

    def test_400_on_server_tools_falls_back_to_local_once(self):
        bot = make_bot(web_search_backend="auto")
        calls = []

        def fake_post(url, headers, payload, timeout, label="api", meta=None):
            calls.append(payload)
            if len(calls) == 1:
                self.assertIn("deepseek_web_search", types_of(payload.get("tools") or []))
                raise ApiCallError("HTTP 400: tools not supported", status=400)
            return {"choices": [{"message": {"content": "本地搜索兜底回答"}}]}

        bot._post_chat_completions = fake_post
        out = bot.call_vision_api([{"type": "text", "text": "查一下"}])
        self.assertEqual(out["content"], "本地搜索兜底回答")
        self.assertEqual(len(calls), 2)
        tools2 = calls[1]["tools"]
        self.assertNotIn("deepseek_web_search", types_of(tools2))
        self.assertNotIn("deepseek_read_url", types_of(tools2))
        self.assertIn("web_search", fn_names(tools2))
        self.assertIn("web_fetch", fn_names(tools2))


if __name__ == "__main__":
    unittest.main()
