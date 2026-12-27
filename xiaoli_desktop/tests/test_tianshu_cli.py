# -*- coding: utf-8 -*-
"""天枢 CLI 非交互封装（tianshu_cli）：版本解析 / 配置摘要 / 供应商映射 / 更新检查。"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xiaoli_app import tianshu_cli


class TestVersionAndShow(unittest.TestCase):
    def test_parse_version(self):
        self.assertEqual(tianshu_cli.parse_version("tianshu-tui v3.22.0\n"), "3.22.0")
        self.assertIsNone(tianshu_cli.parse_version("no version here"))

    def test_get_version_runs_cli(self):
        with mock.patch.object(tianshu_cli, "run_rivet",
                               return_value={"ok": True, "out": "tianshu-tui v3.22.0\n",
                                             "err": ""}) as rr:
            self.assertEqual(tianshu_cli.get_version("C:/rivet.cmd"), "3.22.0")
        self.assertEqual(rr.call_args[0][0], ["--version"])

    def test_config_show_parses_json_after_prefix(self):
        out = 'notice\n{"provider": {"default": "deepseek", "providers": {}}}'
        with mock.patch.object(tianshu_cli, "run_rivet",
                               return_value={"ok": True, "out": out, "err": ""}):
            cfg = tianshu_cli.config_show("r")
        self.assertEqual(cfg["provider"]["default"], "deepseek")

    def test_config_show_bad_json(self):
        with mock.patch.object(tianshu_cli, "run_rivet",
                               return_value={"ok": True, "out": "not json", "err": ""}):
            self.assertIsNone(tianshu_cli.config_show("r"))


class TestSummarize(unittest.TestCase):
    def test_summarize_sorts_default_and_marks_key(self):
        raw = {
            "provider": {"default": "deepseek", "providers": {
                "kimi": {"baseUrl": "https://api.kimi.com",
                         "models": [{"id": "k3"}],
                         "apiKeyEnv": "XL_TEST_NOT_SET_KEY"},
                "deepseek": {"baseUrl": "https://api.deepseek.com/v1",
                             "models": [{"id": "deepseek-v4-flash"},
                                        {"id": "deepseek-v4-pro"}],
                             "apiKey": "***3df2", "keyRef": "deepseek"},
            }},
            "agent": {"defaultModel": "deepseek:deepseek-v4-flash",
                      "approval": "dangerously-skip-permissions"},
        }
        s = tianshu_cli.summarize_config(raw)
        self.assertEqual(s["default_provider"], "deepseek")
        self.assertEqual(s["default_model"], "deepseek:deepseek-v4-flash")
        self.assertEqual(s["approval"], "dangerously-skip-permissions")
        first = s["providers"][0]
        self.assertEqual(first["id"], "deepseek")
        self.assertTrue(first["is_default"])
        self.assertTrue(first["key_set"])
        self.assertEqual(first["key_hint"], "***3df2")
        self.assertEqual(first["models"], [
            {"id": "deepseek-v4-flash", "supportsVision": False},
            {"id": "deepseek-v4-pro", "supportsVision": False},
        ])
        kimi = next(p for p in s["providers"] if p["id"] == "kimi")
        self.assertFalse(kimi["key_set"])

    def test_summarize_prefers_runtime_keys_pool(self):
        # 运行时池（keys[].models）优先于 config.json 副本（models）
        raw = {"provider": {"default": "deepseek", "providers": {
            "deepseek": {
                "models": [{"id": "deepseek-v4-flash"},
                           {"id": "deepseek-v4-pro"},
                           {"id": "deepseek-flash", "supportsVision": True}],
                "keys": [{"id": "default", "models": [
                    {"id": "deepseek-v4-flash", "supportsVision": True}]}],
                "apiKey": "***3df2"}}},
            "agent": {"defaultModel": "deepseek:deepseek-v4-flash"}}
        s = tianshu_cli.summarize_config(raw)
        self.assertEqual(s["providers"][0]["models"],
                         [{"id": "deepseek-v4-flash", "supportsVision": True}])

    def test_summarize_merges_multi_key_pools(self):
        raw = {"provider": {"default": "p", "providers": {
            "p": {"models": [{"id": "m1"}],
                  "keys": [{"id": "k1", "models": [{"id": "m1"}]},
                           {"id": "k2", "models": [{"id": "m1", "supportsVision": True},
                                                   {"id": "m2"}]}],
                  "apiKey": "***abcd"}}}}
        s = tianshu_cli.summarize_config(raw)
        self.assertEqual(s["providers"][0]["models"], [
            {"id": "m1", "supportsVision": True},
            {"id": "m2", "supportsVision": False},
        ])

    def test_summarize_bad_input(self):
        self.assertEqual(tianshu_cli.summarize_config(None), {})


class TestRuntimePaths(unittest.TestCase):
    def test_rivet_home_env(self):
        env = dict(os.environ)
        env["RIVET_HOME"] = r"D:\X\Tianshu-cli"
        env.pop("RIVET_CONFIG_PATH", None)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(tianshu_cli.rivet_home_dir(),
                             os.path.abspath(r"D:\X\Tianshu-cli"))
            self.assertEqual(
                tianshu_cli.provider_keys_path(),
                os.path.join(os.path.abspath(r"D:\X\Tianshu-cli"),
                             "provider-keys.json"))

    def test_config_path_env_wins(self):
        env = dict(os.environ)
        env["RIVET_HOME"] = r"D:\X\Tianshu-cli"
        env["RIVET_CONFIG_PATH"] = r"D:\Y\cfg\config.json"
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(tianshu_cli.rivet_home_dir(),
                             os.path.abspath(r"D:\Y\cfg"))
            self.assertEqual(tianshu_cli.rivet_config_path(), r"D:\Y\cfg\config.json")
            self.assertEqual(
                tianshu_cli.provider_keys_path(),
                os.path.join(os.path.abspath(r"D:\Y\cfg"), "provider-keys.json"))

    def test_defaults_when_env_missing(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("RIVET_HOME", "RIVET_CONFIG_PATH", "LOCALAPPDATA")}
        with mock.patch.dict(os.environ, env, clear=True):
            p = tianshu_cli.provider_keys_path()
        self.assertTrue(p.endswith("provider-keys.json"))
        self.assertIn(".rivet", p)


class TestSetModelVision(unittest.TestCase):
    def _mk(self, d):
        cfg = {"provider": {"providers": {"deepseek": {"models": [
            {"id": "deepseek-v4-flash"}, {"id": "deepseek-v4-pro"}]}}},
            "agent": {"defaultModel": "deepseek:deepseek-v4-flash"}}
        pk = {"version": 1, "providers": {"deepseek": [
            {"id": "default", "models": [
                {"id": "deepseek-v4-flash", "supportsVision": False}]}]}}
        cfg_p = os.path.join(d, "config.json")
        pk_p = os.path.join(d, "provider-keys.json")
        with open(cfg_p, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        with open(pk_p, "w", encoding="utf-8") as f:
            json.dump(pk, f)
        return cfg_p, pk_p

    def test_writes_both_files(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_p, pk_p = self._mk(d)
            ok, detail = tianshu_cli.set_model_vision(
                "deepseek", "deepseek-v4-flash", True,
                config_path=cfg_p, keys_path=pk_p)
            self.assertTrue(ok)
            self.assertIn("config.json", detail)
            self.assertIn("provider-keys.json", detail)
            with open(cfg_p, encoding="utf-8") as f:
                cfg = json.load(f)
            models = cfg["provider"]["providers"]["deepseek"]["models"]
            self.assertTrue(models[0]["supportsVision"])
            self.assertNotIn("supportsVision", models[1])
            with open(pk_p, encoding="utf-8") as f:
                pk = json.load(f)
            self.assertTrue(pk["providers"]["deepseek"][0]["models"][0]["supportsVision"])

    def test_multi_key_all_updated(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_p, pk_p = self._mk(d)
            with open(pk_p, encoding="utf-8") as f:
                pk = json.load(f)
            pk["providers"]["deepseek"].append(
                {"id": "k2", "models": [{"id": "deepseek-v4-flash"}]})
            with open(pk_p, "w", encoding="utf-8") as f:
                json.dump(pk, f)
            ok, _ = tianshu_cli.set_model_vision(
                "deepseek", "deepseek-v4-flash", True,
                config_path=cfg_p, keys_path=pk_p)
            self.assertTrue(ok)
            with open(pk_p, encoding="utf-8") as f:
                pk = json.load(f)
            for entry in pk["providers"]["deepseek"]:
                self.assertTrue(entry["models"][0]["supportsVision"])

    def test_turn_off(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_p, pk_p = self._mk(d)
            tianshu_cli.set_model_vision("deepseek", "deepseek-v4-flash", True,
                                         config_path=cfg_p, keys_path=pk_p)
            ok, _ = tianshu_cli.set_model_vision("deepseek", "deepseek-v4-flash", False,
                                                config_path=cfg_p, keys_path=pk_p)
            self.assertTrue(ok)
            with open(pk_p, encoding="utf-8") as f:
                pk = json.load(f)
            self.assertFalse(pk["providers"]["deepseek"][0]["models"][0]["supportsVision"])

    def test_keys_only_still_ok(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_p, pk_p = self._mk(d)
            os.remove(cfg_p)
            ok, detail = tianshu_cli.set_model_vision(
                "deepseek", "deepseek-v4-flash", True,
                config_path=cfg_p, keys_path=pk_p)
            self.assertTrue(ok)
            self.assertIn("provider-keys.json", detail)

    def test_missing_model_reports_error(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_p, pk_p = self._mk(d)
            ok, detail = tianshu_cli.set_model_vision(
                "deepseek", "no-such-model", True,
                config_path=cfg_p, keys_path=pk_p)
            self.assertFalse(ok)
            self.assertIn("no-such-model", detail)


class TestChatMapping(unittest.TestCase):
    CFG = {
        "providers": [
            {"id": "deepseek", "name": "DeepSeek",
             "base_url": "https://api.deepseek.com/v1/chat/completions",
             "api_key": "sk-test"},
            {"id": "doubao", "name": "豆包",
             "base_url": "https://ark.cn-beijing.volces.com/api/v3/chat/completions",
             "api_key": "sk-ark"},
        ],
        "ai_api_url": "https://api.deepseek.com/v1/chat/completions",
        "ai_api_key": "sk-test",
        "chat_model": "deepseek:deepseek-flash",
    }

    def test_hint_maps_builtin_and_hides_key(self):
        h = tianshu_cli.chat_config_hint(self.CFG)
        self.assertTrue(h["available"])
        self.assertEqual(h["provider"], "deepseek")
        self.assertEqual(h["base_url"], "https://api.deepseek.com/v1")
        self.assertEqual(h["model"], "deepseek-flash")
        self.assertNotIn("api_key", h)
        self.assertTrue(h["has_key"])

    def test_custom_provider_gets_xiaoli_prefix(self):
        cfg = dict(self.CFG,
                   ai_api_url=self.CFG["providers"][1]["base_url"],
                   ai_api_key="sk-ark", chat_model="doubao:doubao-seed-2.1-pro")
        h = tianshu_cli.chat_config_hint(cfg)
        self.assertEqual(h["provider"], "xiaoli-doubao")
        self.assertTrue(h["custom"])
        self.assertEqual(h["model"], "doubao-seed-2.1-pro")

    def test_configure_from_chat_calls_apply(self):
        with mock.patch.object(tianshu_cli, "apply_provider_config",
                               return_value=(True, "ok")) as ap:
            ok, detail = tianshu_cli.configure_from_chat(self.CFG)
        self.assertTrue(ok)
        self.assertIn("deepseek", detail)
        self.assertEqual(ap.call_args[0][0], "deepseek")
        kw = ap.call_args.kwargs
        self.assertEqual(kw["api_key"], "sk-test")
        self.assertEqual(kw["model"], "deepseek-flash")
        self.assertEqual(kw["base_url"], "https://api.deepseek.com/v1")
        self.assertFalse(kw["custom"])

    def test_configure_from_chat_missing_key(self):
        cfg = {"providers": [], "ai_api_url": "", "ai_api_key": "", "chat_model": ""}
        ok, _detail = tianshu_cli.configure_from_chat(cfg)
        self.assertFalse(ok)


class TestApplyProvider(unittest.TestCase):
    def test_builtin_uses_config_setup(self):
        show = {"provider": {"default": "deepseek", "providers": {"deepseek": {}}}}
        calls = []

        def fake_run(args, **kw):
            calls.append(args)
            return {"ok": True, "out": "", "err": ""}

        with mock.patch.object(tianshu_cli, "config_show", return_value=show), \
             mock.patch.object(tianshu_cli, "run_rivet", side_effect=fake_run):
            ok, _detail = tianshu_cli.apply_provider_config(
                "deepseek", api_key="sk-x", model="deepseek-v4-flash")
        self.assertTrue(ok)
        self.assertEqual(calls[0][:3], ["config", "setup", "deepseek"])
        self.assertIn("--key", calls[0])
        self.assertIn("--default", calls[0])
        self.assertEqual(calls[1][:3], ["config", "set-default-model",
                                        "deepseek:deepseek-v4-flash"])

    def test_custom_uses_provider_add(self):
        calls = []

        def fake_run(args, **kw):
            calls.append(args)
            return {"ok": True, "out": "", "err": ""}

        with mock.patch.object(tianshu_cli, "config_show",
                               return_value={"provider": {"providers": {}}}), \
             mock.patch.object(tianshu_cli, "run_rivet", side_effect=fake_run):
            ok, _detail = tianshu_cli.apply_provider_config(
                "xiaoli-doubao", api_key="sk-ark", model="doubao-x",
                base_url="https://ark.example.com/api/v3/chat/completions/",
                custom=True)
        self.assertTrue(ok)
        self.assertEqual(calls[0][:3], ["provider", "add", "xiaoli-doubao"])
        self.assertIn("--no-probe", calls[0])
        self.assertIn("https://ark.example.com/api/v3", calls[0])
        self.assertEqual(calls[1][:4], ["config", "set-model", "xiaoli-doubao", "doubao-x"])
        self.assertEqual(calls[2][:2], ["config", "set-default-model"])

    def test_existing_custom_updates_in_place(self):
        calls = []

        def fake_run(args, **kw):
            calls.append(args)
            return {"ok": True, "out": "", "err": ""}

        show = {"provider": {"providers": {"xiaoli-doubao": {}}}}
        with mock.patch.object(tianshu_cli, "config_show", return_value=show), \
             mock.patch.object(tianshu_cli, "run_rivet", side_effect=fake_run):
            ok, _detail = tianshu_cli.apply_provider_config(
                "xiaoli-doubao", api_key="sk-new", model="m2",
                base_url="https://ark.example.com/api/v3/", custom=True)
        self.assertTrue(ok)
        self.assertEqual(calls[0][:4], ["config", "set-key", "xiaoli-doubao", "sk-new"])
        self.assertEqual(calls[1][:4], ["config", "set-url", "xiaoli-doubao",
                                        "https://ark.example.com/api/v3"])
        self.assertEqual(calls[2][:4], ["config", "set-model", "xiaoli-doubao", "m2"])
        self.assertEqual(calls[3][:2], ["config", "set-default-model"])
        self.assertFalse(any(c[:2] == ["provider", "add"] for c in calls))

    def test_existing_custom_no_key_keeps_key(self):
        calls = []

        def fake_run(args, **kw):
            calls.append(args)
            return {"ok": True, "out": "", "err": ""}

        show = {"provider": {"providers": {"xiaoli-doubao": {}}}}
        with mock.patch.object(tianshu_cli, "config_show", return_value=show), \
             mock.patch.object(tianshu_cli, "run_rivet", side_effect=fake_run):
            ok, _detail = tianshu_cli.apply_provider_config(
                "xiaoli-doubao", api_key=None, model="m2",
                base_url="", custom=True)
        self.assertTrue(ok)
        self.assertFalse(any(c[:2] in (["config", "set-key"], ["config", "set-url"],
                                       ["provider", "add"]) for c in calls))
        self.assertEqual(calls[0][:4], ["config", "set-model", "xiaoli-doubao", "m2"])

    def test_custom_requires_base_url(self):
        with mock.patch.object(tianshu_cli, "config_show",
                               return_value={"provider": {"providers": {}}}):
            ok, detail = tianshu_cli.apply_provider_config(
                "xiaoli-x", api_key="k", model="m", custom=True)
        self.assertFalse(ok)
        self.assertIn("端点", detail)

    def test_set_approval(self):
        with mock.patch.object(tianshu_cli, "run_rivet",
                               return_value={"ok": True, "out": "", "err": ""}) as rr:
            ok, _detail = tianshu_cli.set_approval()
        self.assertTrue(ok)
        self.assertEqual(rr.call_args[0][0],
                         ["config", "set-approval", "dangerously-skip-permissions"])


class TestCheckUpdate(unittest.TestCase):
    def test_newer_detected(self):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"version": "3.23.0"}
        with mock.patch.object(tianshu_cli, "get_version", return_value="3.22.0"), \
             mock.patch.object(tianshu_cli.requests, "get", return_value=resp):
            r = tianshu_cli.check_update()
        self.assertTrue(r["ok"])
        self.assertTrue(r["newer"])
        self.assertEqual(r["latest"], "3.23.0")

    def test_same_version_not_newer(self):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"version": "3.22.0"}
        with mock.patch.object(tianshu_cli, "get_version", return_value="3.22.0"), \
             mock.patch.object(tianshu_cli.requests, "get", return_value=resp):
            r = tianshu_cli.check_update()
        self.assertFalse(r["newer"])

    def test_network_error_reported(self):
        with mock.patch.object(tianshu_cli, "get_version", return_value="3.22.0"), \
             mock.patch.object(tianshu_cli.requests, "get", side_effect=OSError("boom")):
            r = tianshu_cli.check_update()
        self.assertIn("boom", r["error"])
        self.assertFalse(r["newer"])

    def test_not_installed(self):
        with mock.patch.object(tianshu_cli, "get_version", return_value=None):
            r = tianshu_cli.check_update()
        self.assertFalse(r["ok"])
        self.assertIn("未检测到", r["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
