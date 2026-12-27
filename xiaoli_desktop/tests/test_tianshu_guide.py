# -*- coding: utf-8 -*-
"""天枢配置引导（任务桥首次开启）：setup 公开入口 + webbridge 三个引导方法
+ 首启引导默认关任务桥。"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xiaoli_app import setup


class TestSetupHelpers(unittest.TestCase):
    def test_detect_rivet_prefers_rivet_then_cmd(self):
        with mock.patch("shutil.which", side_effect=lambda n: {
                "rivet": r"C:\npm\rivet", "rivet.cmd": r"C:\npm\rivet.cmd"}.get(n)):
            self.assertEqual(setup.detect_rivet(), r"C:\npm\rivet")
        with mock.patch("shutil.which", side_effect=lambda n: {
                "rivet.cmd": r"C:\npm\rivet.cmd"}.get(n)):
            self.assertEqual(setup.detect_rivet(), r"C:\npm\rivet.cmd")

    def test_detect_rivet_absent(self):
        with mock.patch("shutil.which", return_value=None):
            self.assertIsNone(setup.detect_rivet())

    def test_find_cli_window_delegates(self):
        with mock.patch.object(setup, "_find_npm_prefix_window",
                               return_value="npm prefix") as f:
            self.assertEqual(setup.find_cli_window(), "npm prefix")
        f.assert_called_once_with()

    def test_guide_prompt_text_public_alias(self):
        self.assertEqual(setup.GUIDE_PROMPT_TEXT, setup._GUIDE_PROMPT_TEXT)


class _BridgeBase(unittest.TestCase):
    def setUp(self):
        from xiaoli_app.webbridge import BridgeApi

        class _Ctx:
            cfg = {}
            cfg_path = "unused.json"
            cards_dir = "unused"
            engine = None

        self.bridge = BridgeApi(_Ctx())
        p = mock.patch("xiaoli_app.webbridge.config_store.save_config")
        self.save = p.start()
        self.addCleanup(p.stop)


class TestGuideInfo(_BridgeBase):
    def test_reports_installed_window_and_guided(self):
        with mock.patch.object(setup, "detect_rivet", return_value=r"C:\npm\rivet"):
            with mock.patch.object(setup, "find_cli_window", return_value="npm prefix"):
                self.bridge.ctx.cfg["tianshu_guided"] = True
                r = self.bridge.tianshu_guide_info()
        self.assertTrue(r["ok"])
        self.assertTrue(r["installed"])
        self.assertEqual(r["window"], "npm prefix")
        self.assertTrue(r["guided"])
        self.assertIn("API key", r["prompt_text"])

    def test_reports_missing_cli(self):
        with mock.patch.object(setup, "detect_rivet", return_value=None):
            with mock.patch.object(setup, "find_cli_window", return_value=None):
                r = self.bridge.tianshu_guide_info()
        self.assertTrue(r["ok"])
        self.assertFalse(r["installed"])
        self.assertIn("tianshu-tui", r["detail"])
        self.assertFalse(r["guided"])


class TestGuideOpen(_BridgeBase):
    def test_open_ok(self):
        with mock.patch.object(setup, "launch_tianshu",
                               return_value=(True, "已启动")) as lt:
            r = self.bridge.tianshu_guide_open()
        self.assertTrue(r["ok"])
        self.assertEqual(r["detail"], "已启动")
        lt.assert_called_once_with(self.bridge.ctx.cfg)

    def test_open_failure_passthrough(self):
        with mock.patch.object(setup, "launch_tianshu",
                               return_value=(False, "未找到 rivet 命令")):
            r = self.bridge.tianshu_guide_open()
        self.assertFalse(r["ok"])
        self.assertIn("rivet", r["detail"])


class TestGuideFinish(_BridgeBase):
    """「我已配置完成」= 后台 CLI 设全自动审批档（无头模式不再向窗口发 /yes）。"""

    def test_finish_sets_approval_and_marks_guided(self):
        with mock.patch("xiaoli_app.tianshu_cli.set_approval",
                        return_value=(True, "dangerously-skip-permissions")) as sa:
            with mock.patch.object(setup, "find_cli_window", return_value="npm prefix"):
                with mock.patch.object(setup, "close_window_by_title") as cw:
                    r = self.bridge.tianshu_guide_finish()
        self.assertTrue(r["ok"])
        sa.assert_called_once_with("dangerously-skip-permissions")
        self.assertTrue(self.bridge.ctx.cfg["tianshu_guided"])
        self.save.assert_called_once()
        cw.assert_called_once_with("npm prefix")

    def test_finish_without_window_still_ok(self):
        with mock.patch("xiaoli_app.tianshu_cli.set_approval",
                        return_value=(True, "dangerously-skip-permissions")):
            with mock.patch.object(setup, "find_cli_window", return_value=None):
                with mock.patch.object(setup, "close_window_by_title") as cw:
                    r = self.bridge.tianshu_guide_finish()
        self.assertTrue(r["ok"])
        cw.assert_not_called()
        self.assertTrue(self.bridge.ctx.cfg["tianshu_guided"])

    def test_finish_failure_not_marked(self):
        with mock.patch("xiaoli_app.tianshu_cli.set_approval",
                        return_value=(False, "未找到 rivet 命令")):
            with mock.patch.object(setup, "find_cli_window", return_value=None):
                r = self.bridge.tianshu_guide_finish()
        self.assertFalse(r["ok"])
        self.assertIn("全自动", r["error"])
        self.assertNotIn("tianshu_guided", self.bridge.ctx.cfg)
        self.save.assert_not_called()


class TestTaskBridgeApis(_BridgeBase):
    """任务页后端：无头模式的状态/配置/更新接口 + 指令文件刷新。"""

    def test_status_without_cli(self):
        with mock.patch("xiaoli_app.tianshu_cli.find_rivet", return_value=None), \
             mock.patch("xiaoli_app.task_stream.TaskStreamStore.recent",
                        return_value=[]):
            r = self.bridge.taskbridge_status()
        self.assertTrue(r["ok"])
        self.assertFalse(r["installed"])
        self.assertEqual(r["providers"], [])
        self.assertFalse(r["running"])
        self.assertEqual(r["events"], [])

    def test_status_with_cli_summarizes(self):
        show = {"provider": {"default": "deepseek", "providers": {
                    "deepseek": {"baseUrl": "https://api.deepseek.com/v1",
                                 "models": [{"id": "deepseek-v4-flash"}],
                                 "apiKey": "***3df2"}}},
                "agent": {"defaultModel": "deepseek:deepseek-v4-flash",
                          "approval": "dangerously-skip-permissions"}}
        with mock.patch("xiaoli_app.tianshu_cli.find_rivet", return_value=r"C:\npm\rivet.cmd"), \
             mock.patch("xiaoli_app.tianshu_cli.get_version", return_value="3.22.0"), \
             mock.patch("xiaoli_app.tianshu_cli.config_show", return_value=show), \
             mock.patch("xiaoli_app.task_stream.TaskStreamStore.recent", return_value=[]):
            r = self.bridge.taskbridge_status()
        self.assertTrue(r["installed"])
        self.assertEqual(r["version"], "3.22.0")
        self.assertEqual(r["default_model"], "deepseek:deepseek-v4-flash")
        self.assertEqual(r["approval"], "dangerously-skip-permissions")
        self.assertTrue(r["providers"][0]["key_set"])
        self.assertEqual(r["providers"][0]["models"],
                         [{"id": "deepseek-v4-flash", "supportsVision": False}])

    def test_status_prefers_runtime_keys_models(self):
        show = {"provider": {"default": "deepseek", "providers": {
                    "deepseek": {"baseUrl": "https://api.deepseek.com/v1",
                                 "models": [{"id": "a"},
                                            {"id": "b", "supportsVision": True}],
                                 "keys": [{"id": "default", "models": [
                                     {"id": "a", "supportsVision": True}]}],
                                 "apiKey": "***3df2"}}},
                "agent": {"defaultModel": "deepseek:a",
                          "approval": "dangerously-skip-permissions"}}
        with mock.patch("xiaoli_app.tianshu_cli.find_rivet", return_value=r"C:\npm\rivet.cmd"), \
             mock.patch("xiaoli_app.tianshu_cli.get_version", return_value="3.22.0"), \
             mock.patch("xiaoli_app.tianshu_cli.config_show", return_value=show), \
             mock.patch("xiaoli_app.task_stream.TaskStreamStore.recent", return_value=[]):
            r = self.bridge.taskbridge_status()
        self.assertEqual(r["providers"][0]["models"],
                         [{"id": "a", "supportsVision": True}])

    def test_save_provider_ok(self):
        with mock.patch("xiaoli_app.tianshu_cli.apply_provider_config",
                        return_value=(True, "deepseek · deepseek-v4-flash")) as ap, \
             mock.patch("xiaoli_app.tianshu_cli.set_approval",
                        return_value=(True, "dangerously-skip-permissions")):
            r = self.bridge.taskbridge_save_provider(
                "deepseek", api_key="sk-x", model="deepseek-v4-flash")
        self.assertTrue(r["ok"])
        self.assertTrue(self.bridge.ctx.cfg["tianshu_guided"])
        self.save.assert_called_once()
        self.assertEqual(ap.call_args.kwargs["api_key"], "sk-x")
        self.assertEqual(ap.call_args.kwargs["model"], "deepseek-v4-flash")

    def test_save_provider_with_vision_flag(self):
        with mock.patch("xiaoli_app.tianshu_cli.apply_provider_config",
                        return_value=(True, "ok")), \
             mock.patch("xiaoli_app.tianshu_cli.set_approval",
                        return_value=(True, "dangerously-skip-permissions")), \
             mock.patch("xiaoli_app.tianshu_cli.set_model_vision",
                        return_value=(True, "已写入")) as smv:
            r = self.bridge.taskbridge_save_provider(
                "deepseek", api_key="", model="deepseek-v4-flash", vision=True)
        self.assertTrue(r["ok"])
        self.assertIn("支持看图", r["message"])
        smv.assert_called_once_with("deepseek", "deepseek-v4-flash", True)

    def test_save_provider_vision_failure_reported(self):
        with mock.patch("xiaoli_app.tianshu_cli.apply_provider_config",
                        return_value=(True, "ok")), \
             mock.patch("xiaoli_app.tianshu_cli.set_approval",
                        return_value=(True, "dangerously-skip-permissions")), \
             mock.patch("xiaoli_app.tianshu_cli.set_model_vision",
                        return_value=(False, "没找到")):
            r = self.bridge.taskbridge_save_provider(
                "deepseek", api_key="", model="m", vision=False)
        self.assertTrue(r["ok"])
        self.assertIn("识图标记未写入", r["message"])

    def test_save_provider_validation(self):
        self.assertFalse(self.bridge.taskbridge_save_provider("", "k", "m")["ok"])
        self.assertFalse(self.bridge.taskbridge_save_provider("deepseek", "k", "")["ok"])

    def test_save_provider_cli_failure(self):
        with mock.patch("xiaoli_app.tianshu_cli.apply_provider_config",
                        return_value=(False, "配置供应商失败")):
            r = self.bridge.taskbridge_save_provider("deepseek", "k", "m")
        self.assertFalse(r["ok"])
        self.assertIn("配置供应商失败", r["error"])
        self.assertNotIn("tianshu_guided", self.bridge.ctx.cfg)

    def test_use_chat_config_ok(self):
        with mock.patch("xiaoli_app.tianshu_cli.configure_from_chat",
                        return_value=(True, "已使用小漓聊天配置：deepseek · deepseek-flash")), \
             mock.patch("xiaoli_app.tianshu_cli.set_approval",
                        return_value=(True, "dangerously-skip-permissions")):
            r = self.bridge.taskbridge_use_chat_config()
        self.assertTrue(r["ok"])
        self.assertIn("deepseek", r["message"])
        self.assertTrue(self.bridge.ctx.cfg["tianshu_guided"])

    def test_use_chat_config_failure(self):
        with mock.patch("xiaoli_app.tianshu_cli.configure_from_chat",
                        return_value=(False, "小漓的聊天模型还没配置 API Key")):
            r = self.bridge.taskbridge_use_chat_config()
        self.assertFalse(r["ok"])
        self.assertIn("API Key", r["error"])

    def test_send_first_prompt_updates_instructions_file(self):
        self.bridge.ctx.cfg["task_enabled"] = True
        self.bridge.ctx.cfg["tasks_dir"] = "D:\\tasks"
        with mock.patch.object(setup, "ensure_bridge_instructions",
                               return_value=True) as ebi:
            r = self.bridge.send_first_prompt()
        self.assertTrue(r["ok"])
        self.assertTrue(r["updated"])
        ebi.assert_called_once()
        self.assertEqual(ebi.call_args[0][0], "D:\\tasks")

    def test_send_first_prompt_skipped_when_disabled(self):
        self.bridge.ctx.cfg["task_enabled"] = False
        with mock.patch.object(setup, "ensure_bridge_instructions") as ebi:
            r = self.bridge.send_first_prompt()
        self.assertTrue(r.get("skipped"))
        ebi.assert_not_called()


class TestFirstRunDefaultsTaskBridge(_BridgeBase):
    """新装默认关任务桥：天枢未配置前开着，模型会投递注定失败的任务。"""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(setup, "ensure_bridge_readme")
        p.start()
        self.addCleanup(p.stop)

    def test_first_run_writes_task_bridge_off(self):
        r = self.bridge.save_first_run("D:\\tasks", "D:\\files",
                                       "memory.json", "小漓")
        self.assertTrue(r["ok"])
        self.assertFalse(self.bridge.ctx.cfg["task_enabled"])

    def test_existing_explicit_value_kept(self):
        self.bridge.ctx.cfg["task_enabled"] = True
        self.bridge.save_first_run("D:\\tasks", "D:\\files",
                                   "memory.json", "小漓")
        self.assertTrue(self.bridge.ctx.cfg["task_enabled"])


if __name__ == "__main__":
    unittest.main()
