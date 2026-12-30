# -*- coding: utf-8 -*-
"""DeepSeek 搜索源（web_search_backend=auto）测试：默认 local、判定矩阵
（官方端点 + deepseek-flash 系才启用）、按聊天绑定卡切换、请求 tools 仍只
声明本地函数工具（不声明 deepseek_web_search / deepseek_read_url 服务端
联网工具——实测声明它们会让跨轮前缀缓存失效）、工具执行端路由到 DeepSeek
独立 Search / Fetch API（失败回落本地三源）。不发真实网络请求。"""
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wechat_bot
from wechat_bot import REPLY_MAX_TOKENS, WeChatBot
from xiaoli_app import config_store, web_search as ws
from xiaoli_app.web_search import DeepSeekFetchError, DeepSeekSearchError

OFFICIAL = "https://api.deepseek.com/v1/chat/completions"
SILICON = "https://api.siliconflow.cn/v1/chat/completions"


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
        self.assertFalse(bot._deepseek_server_search_active(None))

    def test_auto_official_flash_keeps_local_function_tools(self):
        """auto 命中 DeepSeek 条件时请求工具面也不变：仍只声明本地函数工具。"""
        bot = make_bot(web_search_backend="auto")
        tools = bot._vision_tools(None)
        self.assertIn("web_search", fn_names(tools))
        self.assertIn("web_fetch", fn_names(tools))
        self.assertNotIn("deepseek_web_search", types_of(tools),
                         "不得在请求 tools 里声明服务端联网工具（会破坏前缀缓存）")
        self.assertNotIn("deepseek_read_url", types_of(tools))
        self.assertTrue(bot._deepseek_server_search_active(None))

    def test_search_source_note(self):
        bot = make_bot(web_search_backend="auto")
        note = bot._search_source_note(None)
        self.assertIn("auto→DeepSeek 搜索 API", note)
        self.assertIn("web_search/web_fetch", note)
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
            self.assertTrue(bot._deepseek_server_search_active(None), model)

    def test_auto_pro_and_other_models_stay_local(self):
        for model in ("deepseek-v4-pro", "deepseek-chat", "glm-5.3"):
            bot = make_bot(web_search_backend="auto", chat_model=model)
            self.assertFalse(bot._deepseek_server_search_active(None), model)

    def test_auto_third_party_and_lookalike_host_stay_local(self):
        for url in (SILICON,
                    "https://api.deepseek.com.evil.example/v1/chat/completions",
                    "https://relay.example.com/api.deepseek.com/chat/completions",
                    "not-a-url"):
            bot = make_bot(web_search_backend="auto", vision_api_url=url, api_url=url)
            self.assertFalse(bot._deepseek_server_search_active(None), url)

    def test_explicit_local_keeps_local_even_on_deepseek(self):
        bot = make_bot(web_search_backend="local")
        self.assertFalse(bot._deepseek_server_search_active(None))
        self.assertIn("web_search", fn_names(bot._vision_tools(None)))

    def test_per_chat_card_override_switches_backend(self):
        params = {"小明": {"ai_api_url": OFFICIAL,
                          "chat_model": "deepseek:deepseek-flash"}}
        bot = make_bot(web_search_backend="auto", vision_api_url=SILICON,
                       api_url=SILICON, chat_model="glm-5.3")
        bot.chat_card_params = params
        # 活跃卡（硅基流动）→ 本地
        self.assertFalse(bot._deepseek_server_search_active("小红"))
        # 绑定卡（官方 deepseek-flash）→ DeepSeek 搜索 API
        self.assertTrue(bot._deepseek_server_search_active("小明"))

    def test_feature_off_declares_nothing(self):
        bot = make_bot(web_search_backend="auto", web_search_enabled=False)
        tools = bot._vision_tools(None)
        self.assertNotIn("web_search", fn_names(tools))
        self.assertNotIn("web_fetch", fn_names(tools))

    def test_forced_override_off_beats_auto(self):
        bot = make_bot(web_search_backend="auto")
        bot.chat_feature_overrides = {"小明": {"web_search": False}}
        tools = bot._vision_tools("小明")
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


class TestSearchApiClient(unittest.TestCase):
    """DeepSeek 独立 Search / Fetch API 封装（mock requests.post）。"""

    def _resp(self, status=200, body=None):
        r = mock.Mock()
        r.status_code = status
        r.text = "" if body is None else str(body)
        r.json = mock.Mock(return_value=body)
        return r

    def test_deepseek_search_parses_results(self):
        body = {"type": "text", "results": [
            {"title": "标题甲", "url": "https://a.example/1",
             "snippet": "短摘要", "summary": "长摘要" * 30, "rerank_score": 2.1},
            {"title": "", "url": "", "snippet": "无链接跳过"},
            {"title": "标题乙", "url": "https://b.example/2",
             "snippet": "只有短摘要"},
        ]}
        with mock.patch("xiaoli_app.web_search.requests.post",
                        return_value=self._resp(200, body)) as post:
            out = ws.deepseek_search("天气", "sk-test", count=5)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["title"], "标题甲")
        self.assertEqual(out[0]["url"], "https://a.example/1")
        self.assertEqual(out[0]["source"], "DeepSeek")
        self.assertTrue(out[0]["snippet"].startswith("长摘要"),
                        "优先用长摘要 summary")
        self.assertLessEqual(len(out[0]["snippet"]), ws.DS_SNIPPET_MAX)
        self.assertEqual(out[1]["snippet"], "只有短摘要")
        args, kwargs = post.call_args
        self.assertEqual(args[0], ws.DEEPSEEK_API_BASE + "/v1/tools/search")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer sk-test")
        self.assertEqual(kwargs["json"], {"query": "天气", "count": 5})

    def test_deepseek_search_empty_and_errors(self):
        with mock.patch("xiaoli_app.web_search.requests.post",
                        return_value=self._resp(200, {"type": "text", "results": []})):
            self.assertEqual(ws.deepseek_search("q", "k"), [])
        with mock.patch("xiaoli_app.web_search.requests.post",
                        return_value=self._resp(402, "insufficient balance")):
            with self.assertRaises(DeepSeekSearchError):
                ws.deepseek_search("q", "k")
        with self.assertRaises(DeepSeekSearchError):
            ws.deepseek_search("q", "")
        with self.assertRaises(DeepSeekSearchError):
            ws.deepseek_search("  ", "k")

    def test_deepseek_fetch_returns_title_and_content(self):
        body = {"title": "页面标题", "content": "# 正文\n内容"}
        with mock.patch("xiaoli_app.web_search.requests.post",
                        return_value=self._resp(200, body)) as post:
            out = ws.deepseek_fetch("https://a.example/page", "sk-test")
        self.assertIn("页面标题", out)
        self.assertIn("# 正文", out)
        args, kwargs = post.call_args
        self.assertEqual(args[0], ws.DEEPSEEK_API_BASE + "/v1/tools/fetch")
        self.assertEqual(kwargs["json"], {"url": "https://a.example/page"})
        # 已经以标题开头的不重复加
        body2 = {"title": "标题", "content": "标题\n正文内容"}
        with mock.patch("xiaoli_app.web_search.requests.post",
                        return_value=self._resp(200, body2)):
            out2 = ws.deepseek_fetch("https://a.example/page", "k")
        self.assertEqual(out2.count("标题"), 1)

    def test_deepseek_fetch_errors(self):
        with self.assertRaises(DeepSeekFetchError):
            ws.deepseek_fetch("ftp://x", "k")
        with mock.patch("xiaoli_app.web_search.requests.post",
                        return_value=self._resp(200, {"title": "t", "content": ""})):
            with self.assertRaises(DeepSeekFetchError):
                ws.deepseek_fetch("https://a.example/x", "k")
        with mock.patch("xiaoli_app.web_search.requests.post",
                        return_value=self._resp(500, "oops")):
            with self.assertRaises(DeepSeekFetchError):
                ws.deepseek_fetch("https://a.example/x", "k")


class TestSearchToolRouting(unittest.TestCase):
    """工具执行端路由：auto 命中走 DeepSeek API（失败回落本地），否则本地。"""

    def test_run_web_search_uses_deepseek_api_in_auto(self):
        bot = make_bot(web_search_backend="auto")
        fake = [{"title": "t", "url": "https://x", "snippet": "s",
                 "source": "DeepSeek"}]
        with mock.patch.object(wechat_bot, "deepseek_search",
                               return_value=fake) as ds, \
                mock.patch.object(wechat_bot, "web_search") as loc:
            out = bot._run_web_search("天气", None)
        self.assertEqual(out, fake)
        ds.assert_called_once_with("天气", "k")
        loc.assert_not_called()

    def test_run_web_search_falls_back_to_local_on_api_error(self):
        bot = make_bot(web_search_backend="auto")
        local = [{"title": "本地", "url": "https://l", "snippet": "s",
                  "source": "sogou"}]
        with mock.patch.object(wechat_bot, "deepseek_search",
                               side_effect=DeepSeekSearchError("boom")), \
                mock.patch.object(wechat_bot, "web_search",
                                  return_value=local) as loc:
            out = bot._run_web_search("天气", None)
        self.assertEqual(out, local)
        loc.assert_called_once()

    def test_run_web_search_uses_local_when_not_auto(self):
        bot = make_bot(web_search_backend="local")
        local = [{"title": "本地", "url": "https://l", "snippet": "s",
                  "source": "sogou"}]
        with mock.patch.object(wechat_bot, "deepseek_search") as ds, \
                mock.patch.object(wechat_bot, "web_search",
                                  return_value=local):
            self.assertEqual(bot._run_web_search("天气", None), local)
        ds.assert_not_called()

    def test_run_web_fetch_routing_and_fallback(self):
        bot = make_bot(web_search_backend="auto")
        with mock.patch.object(wechat_bot, "deepseek_fetch",
                               return_value="正文") as df:
            self.assertEqual(bot._run_web_fetch("https://x", None), "正文")
        df.assert_called_once_with("https://x", "k")
        with mock.patch.object(wechat_bot, "deepseek_fetch",
                               side_effect=DeepSeekFetchError("boom")), \
                mock.patch.object(wechat_bot, "web_fetch",
                                  return_value="本地正文") as wf:
            self.assertEqual(bot._run_web_fetch("https://x", None), "本地正文")
        wf.assert_called_once()
        bot2 = make_bot(web_search_backend="local")
        with mock.patch.object(wechat_bot, "deepseek_fetch") as df2, \
                mock.patch.object(wechat_bot, "web_fetch",
                                  return_value="本地正文"):
            self.assertEqual(bot2._run_web_fetch("https://x", None), "本地正文")
        df2.assert_not_called()


class TestPayloadTools(unittest.TestCase):
    def _capture_bot(self, **over):
        bot = make_bot(**{"web_search_backend": "auto", **over})
        captured = []

        def fake_post(url, headers, payload, timeout, label="api", meta=None):
            captured.append(payload)
            return {"choices": [{"message": {"content": "搜到了"}}]}

        bot._post_chat_completions = fake_post
        return bot, captured

    def test_payload_declares_local_function_tools_in_auto(self):
        bot, captured = self._capture_bot()
        out = bot.call_vision_api([{"type": "text", "text": "今天天气"}])
        self.assertEqual(out["kind"], "text")
        self.assertEqual(out["content"], "搜到了")
        tools = captured[0]["tools"]
        self.assertIn("web_search", fn_names(tools))
        self.assertIn("web_fetch", fn_names(tools))
        self.assertNotIn("deepseek_web_search", types_of(tools))
        self.assertNotIn("deepseek_read_url", types_of(tools))
        self.assertEqual(captured[0]["tool_choice"], "auto")

    def test_local_mode_payload_has_local_function_tools(self):
        bot, captured = self._capture_bot(web_search_backend="local")
        bot.call_vision_api([{"type": "text", "text": "今天天气"}])
        self.assertIn("web_search", fn_names(captured[0]["tools"]))
        self.assertNotIn("deepseek_web_search", types_of(captured[0]["tools"]))

    def test_tool_loop_web_search_uses_deepseek_api(self):
        bot = make_bot(web_search_backend="auto")
        calls = []

        def fake_post(url, headers, payload, timeout, label="api", meta=None):
            calls.append(payload)
            if len(calls) == 1:
                return {"choices": [{"message": {
                    "content": "",
                    "tool_calls": [{"id": "tc_1", "type": "function",
                                    "function": {"name": "web_search",
                                                 "arguments": '{"query":"今天天气"}'}}],
                }}]}
            return {"choices": [{"message": {"content": "最终回答"}}]}

        bot._post_chat_completions = fake_post
        fake_results = [{"title": "天气标题", "url": "https://w.example",
                         "snippet": "晴 25 度", "source": "DeepSeek"}]
        with mock.patch.object(wechat_bot, "deepseek_search",
                               return_value=fake_results) as ds:
            out = bot.call_vision_api([{"type": "text", "text": "今天天气"}])
        self.assertEqual(out["content"], "最终回答")
        self.assertEqual(len(calls), 2)
        ds.assert_called_once_with("今天天气", "k")
        tool_msgs = [m for m in calls[1]["messages"] if m.get("role") == "tool"]
        self.assertIn("天气标题", tool_msgs[0]["content"])
        self.assertIn("DeepSeek", tool_msgs[0]["content"])

    def test_tool_loop_web_fetch_uses_deepseek_api(self):
        bot = make_bot(web_search_backend="auto")
        calls = []

        def fake_post(url, headers, payload, timeout, label="api", meta=None):
            calls.append(payload)
            if len(calls) == 1:
                return {"choices": [{"message": {
                    "content": "",
                    "tool_calls": [{"id": "tc_1", "type": "function",
                                    "function": {"name": "web_fetch",
                                                 "arguments": '{"url":"https://a.example/a"}'}}],
                }}]}
            return {"choices": [{"message": {"content": "读到了"}}]}

        bot._post_chat_completions = fake_post
        with mock.patch.object(wechat_bot, "deepseek_fetch",
                               return_value="页面正文") as df:
            out = bot.call_vision_api([{"type": "text", "text": "看看这个链接"}])
        self.assertEqual(out["content"], "读到了")
        df.assert_called_once_with("https://a.example/a", "k")
        tool_msgs = [m for m in calls[1]["messages"] if m.get("role") == "tool"]
        self.assertEqual(tool_msgs[0]["content"], "页面正文")

    def test_leading_assistant_history_kept_in_auto(self):
        """auto 模式不再裁剪历史（服务端工具声明已去掉，无顺序校验问题）。"""
        bot, captured = self._capture_bot()
        hist = [
            {"role": "assistant", "content": "早上好呀", "time": "2026-12-14 07:01:19"},
            {"role": "assistant", "content": "早上好，还在忙嘛"},
            {"role": "user", "content": "在吗"},
            {"role": "assistant", "content": "在的"},
        ]
        bot._get_history = lambda chat_id: list(hist)
        bot.call_vision_api([{"type": "text", "text": "在吗"}], chat_id="联系人甲")
        non_sys = [m for m in captured[0]["messages"] if m.get("role") != "system"]
        self.assertEqual(non_sys[0]["role"], "assistant")
        self.assertEqual(non_sys[0]["content"], "[2026-12-14 07:01:19] 早上好呀")
        self.assertEqual(len(non_sys), 5)


if __name__ == "__main__":
    unittest.main()
