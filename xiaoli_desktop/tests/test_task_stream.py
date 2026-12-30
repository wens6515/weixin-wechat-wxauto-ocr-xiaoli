# -*- coding: utf-8 -*-
"""天枢无头执行器 + 任务实况流存储（task_stream）+ 任务桥指令文件（.rivet.md）。"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xiaoli_app import setup, task_stream


class TestTaskStreamStore(unittest.TestCase):
    def test_append_and_recent_order(self):
        with tempfile.TemporaryDirectory() as d:
            st = task_stream.TaskStreamStore(os.path.join(d, "s.jsonl"), max_lines=50)
            st.append({"kind": "run_start", "run": "a"})
            st.append({"kind": "run_end", "run": "a", "ok": True})
            rows = st.recent(10)
            self.assertEqual([r["kind"] for r in rows], ["run_start", "run_end"])

    def test_trim_keeps_recent(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            st = task_stream.TaskStreamStore(p, max_lines=50)
            for i in range(130):
                st.append({"kind": "event", "i": i})
            rows = st.recent(500)
            self.assertLessEqual(len(rows), 100)
            self.assertEqual(rows[-1]["i"], 129)

    def test_recent_missing_file(self):
        st = task_stream.TaskStreamStore(
            os.path.join(tempfile.gettempdir(), "no_such_xl_stream_file.jsonl"))
        self.assertEqual(st.recent(), [])


class TestHelpers(unittest.TestCase):
    def test_build_cmd(self):
        cmd = task_stream.build_headless_cmd("C:/rivet.cmd", "开始处理")
        self.assertEqual(cmd[0], "C:/rivet.cmd")
        self.assertIn("-p", cmd)
        self.assertIn("开始处理", cmd)
        self.assertIn("--stream-json", cmd)
        self.assertIn("--dangerously-skip-permissions", cmd)

    def test_build_env_sets_max_turns_without_override(self):
        env = task_stream.build_headless_env({"PATH": "x"}, 200)
        self.assertEqual(env["RIVET_HEADLESS_MAX_TURNS"], "200")
        env2 = task_stream.build_headless_env(
            {"RIVET_HEADLESS_MAX_TURNS": "50"}, 200)
        self.assertEqual(env2["RIVET_HEADLESS_MAX_TURNS"], "50")

    def test_parse_stream_line(self):
        ev = task_stream.parse_stream_line(
            b'{"type":"tool_use","name":"read_file"}\n')
        self.assertEqual(ev["name"], "read_file")
        self.assertIsNone(task_stream.parse_stream_line("not json"))
        self.assertIsNone(task_stream.parse_stream_line(b"[1,2]"))
        self.assertIsNone(task_stream.parse_stream_line(b"\n"))


class TestJudgeRun(unittest.TestCase):
    """假失败兜底：退出码非 0 时以任务 result.json 的实际成果为准。"""

    @staticmethod
    def _task(d, tid, status, where="top"):
        base = d if where == "top" else os.path.join(d, "sent")
        td = os.path.join(base, tid)
        os.makedirs(td, exist_ok=True)
        with open(os.path.join(td, "result.json"), "w", encoding="utf-8") as f:
            json.dump({"status": status, "reply_text": "ok"}, f)

    def test_exit_zero_is_success(self):
        with tempfile.TemporaryDirectory() as d:
            v = task_stream.judge_run(d, "T1", 0)
        self.assertEqual(v["task_state"], "success")
        self.assertTrue(v["resolved_ok"])

    def test_nonzero_with_success_result_is_resolved(self):
        with tempfile.TemporaryDirectory() as d:
            self._task(d, "T1", "success")
            v = task_stream.judge_run(d, "T1", 1)
        self.assertEqual(v["task_state"], "success_with_tool_error")
        self.assertTrue(v["resolved_ok"])
        self.assertEqual(v["result_path"], os.path.join("T1", "result.json"))

    def test_nonzero_with_archived_success_result(self):
        with tempfile.TemporaryDirectory() as d:
            self._task(d, "T2", "success", where="sent")
            v = task_stream.judge_run(d, "T2", 1)
        self.assertEqual(v["task_state"], "success_with_tool_error")
        self.assertEqual(v["result_path"], os.path.join("sent", "T2", "result.json"))

    def test_nonzero_failed_result(self):
        with tempfile.TemporaryDirectory() as d:
            self._task(d, "T3", "failed")
            v = task_stream.judge_run(d, "T3", 1)
        self.assertEqual(v["task_state"], "failed")
        self.assertFalse(v["resolved_ok"])

    def test_nonzero_no_result_failed(self):
        with tempfile.TemporaryDirectory() as d:
            v = task_stream.judge_run(d, "T4", 1)
        self.assertEqual(v["task_state"], "failed")
        self.assertFalse(v["resolved_ok"])

    def test_exit_zero_but_result_failed(self):
        with tempfile.TemporaryDirectory() as d:
            self._task(d, "T6", "failed")
            v = task_stream.judge_run(d, "T6", 0)
        self.assertEqual(v["task_state"], "failed")
        self.assertFalse(v["resolved_ok"])

    def test_pending_fallback_by_start_time(self):
        with tempfile.TemporaryDirectory() as d:
            self._task(d, "OLD", "success")
            old = os.path.join(d, "OLD", "result.json")
            os.utime(old, (time.time() - 3600, time.time() - 3600))
            self._task(d, "T5", "success")
            v = task_stream.judge_run(d, "pending", 1, started_ts=time.time() - 5)
        self.assertEqual(v["task_state"], "success_with_tool_error")
        self.assertEqual(v["task_id"], "T5")


@unittest.skipUnless(os.name == "nt", "Windows 批处理假 rivet 仅在 Windows 跑")
class TestHeadlessRun(unittest.TestCase):
    def test_start_streams_events_and_finishes(self):
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "fake_rivet.py")
            with open(fake, "w", encoding="utf-8") as f:
                f.write(
                    "import sys, json\n"
                    "print(json.dumps({'type':'system','subtype':'init','model':'m','cwd':'.'}), flush=True)\n"
                    "print(json.dumps({'type':'tool_use','name':'read_file','input':{'path':'a'}}), flush=True)\n"
                    "print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':'done'}), flush=True)\n"
                    "print('stderr-line', file=sys.stderr, flush=True)\n")
            fake_cmd = os.path.join(d, "rivet.cmd")
            # 批处理按 OEM 代码页读取（CREATE_NO_WINDOW 无控制台时是 cp936）——
            # 内容含中文路径（python.exe 在 D:\AI\小漓 下）须按 mbcs 写，否则找不到路径
            with open(fake_cmd, "w", encoding="mbcs") as f:
                f.write('@"%s" "%s" %%*\n' % (sys.executable, fake))
            store = task_stream.TaskStreamStore(os.path.join(d, "stream.jsonl"))
            done = []
            ev = threading.Event()

            def on_done(run_id, code):
                done.append((run_id, code))
                ev.set()

            run = task_stream.HeadlessRun(
                fake_cmd, d, "开始处理", store=store, task_id="T1",
                on_done=on_done).start()
            self.assertTrue(ev.wait(30), "假 rivet 未在超时内退出")
            deadline = time.time() + 15
            rows = []
            while time.time() < deadline:
                rows = store.recent(200)
                evs = [(x.get("ev") or {}).get("type") for x in rows
                       if x.get("kind") == "event"]
                if "run_end" in [x.get("kind") for x in rows] and "result" in evs:
                    break
                time.sleep(0.1)
            kinds = [x.get("kind") for x in rows]
            self.assertIn("run_start", kinds)
            self.assertIn("run_end", kinds)
            evs = [(x.get("ev") or {}).get("type") for x in rows
                   if x.get("kind") == "event"]
            self.assertIn("tool_use", evs)
            self.assertIn("result", evs)
            self.assertTrue(any(x.get("kind") == "stderr" for x in rows))
            end = next(x for x in rows if x.get("kind") == "run_end")
            self.assertEqual(end["exit_code"], 0)
            self.assertTrue(end["ok"])
            self.assertEqual(done[0][1], 0)
            self.assertEqual(done[0][0], run.run_id)
            self.assertEqual(end.get("task_state"), "success")

    def test_nonzero_exit_with_success_result_emits_verdict(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "T9"), exist_ok=True)
            fake = os.path.join(d, "fake_rivet.py")
            with open(fake, "w", encoding="utf-8") as f:
                f.write(
                    "import sys, json\n"
                    "print(json.dumps({'type':'result','subtype':'success','is_error':True,'result':'视觉查询失败：x'}), flush=True)\n"
                    "with open('T9/result.json', 'w', encoding='utf-8') as fp:\n"
                    "    json.dump({'status':'success','reply_text':'done'}, fp)\n"
                    "sys.exit(1)\n")
            fake_cmd = os.path.join(d, "rivet.cmd")
            with open(fake_cmd, "w", encoding="mbcs") as f:
                f.write('@"%s" "%s" %%*\n' % (sys.executable, fake))
            store = task_stream.TaskStreamStore(os.path.join(d, "stream.jsonl"))
            ev = threading.Event()
            done = []

            def on_done(run_id, code):
                done.append((run_id, code))
                ev.set()

            run = task_stream.HeadlessRun(
                fake_cmd, d, "开始处理", store=store, task_id="T9",
                on_done=on_done).start()
            self.assertTrue(ev.wait(30), "假 rivet 未在超时内退出")
            deadline = time.time() + 15
            rows = []
            while time.time() < deadline:
                rows = store.recent(200)
                kinds = [x.get("kind") for x in rows]
                if "run_end" in kinds and "verdict" in kinds:
                    break
                time.sleep(0.1)
            kinds = [x.get("kind") for x in rows]
            self.assertIn("verdict", kinds)
            v = next(x for x in rows if x.get("kind") == "verdict")
            self.assertEqual(v["task_state"], "success_with_tool_error")
            self.assertEqual(v["run"], run.run_id)
            end = next(x for x in rows if x.get("kind") == "run_end")
            self.assertEqual(end["exit_code"], 1)
            self.assertFalse(end["ok"])
            self.assertEqual(end["task_state"], "success_with_tool_error")
            self.assertTrue(end["resolved_ok"])
            self.assertEqual(run.verdict["task_state"], "success_with_tool_error")
            self.assertLess(kinds.index("verdict"), kinds.index("run_end"))
            self.assertEqual(done[0][1], 1)


class TestBridgeInstructions(unittest.TestCase):
    def test_writes_and_skips_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = {"tasks_dir": d, "tianshu_trigger_command": "开始处理"}
            self.assertTrue(setup.ensure_bridge_instructions(d, cfg))
            p = os.path.join(d, ".rivet.md")
            self.assertTrue(os.path.isfile(p))
            with open(p, encoding="utf-8") as f:
                body = f.read()
            self.assertIn("开始处理", body)
            self.assertIn("result.json", body)
            self.assertFalse(setup.ensure_bridge_instructions(d, cfg))
            self.assertTrue(setup.ensure_bridge_instructions(d, cfg, text="自定义指令"))
            with open(p, encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "自定义指令")


class TestTaskUsage(unittest.TestCase):
    """天枢累计 usage 归一化：turn_complete / result 的 usage → 用量库口径。"""

    def test_turn_complete_usage_normalized(self):
        ev = {"type": "turn_complete", "turn": 2, "is_final": False,
              "usage": {"input_tokens": 344417, "output_tokens": 1940,
                        "cache_read_input_tokens": 335485,
                        "cache_creation_input_tokens": 8932,
                        "reasoning_tokens": 570}}
        u = task_stream.extract_usage(ev)
        self.assertEqual(u["prompt_tokens"], 344417)
        self.assertEqual(u["completion_tokens"], 1940)
        self.assertEqual(u["cache_hit"], 335485)
        self.assertEqual(u["cache_miss"], 8932)
        self.assertEqual(u["reasoning"], 570)
        self.assertEqual(u["total_tokens"], 344417 + 1940)

    def test_result_usage_also_accepted(self):
        ev = {"type": "result", "is_error": False,
              "usage": {"input_tokens": 645257, "output_tokens": 5244,
                        "cache_read_input_tokens": 629373,
                        "cache_creation_input_tokens": 15884,
                        "reasoning_tokens": 1671}}
        u = task_stream.extract_usage(ev)
        self.assertEqual(u["prompt_tokens"], 645257)
        self.assertEqual(u["cache_hit"], 629373)
        self.assertEqual(u["cache_miss"], 15884)
        self.assertEqual(u["total_tokens"], 645257 + 5244)

    def test_events_without_usage_return_none(self):
        self.assertIsNone(task_stream.extract_usage({"type": "text_delta", "text": "x"}))
        self.assertIsNone(task_stream.extract_usage({"type": "turn_complete"}))
        self.assertIsNone(task_stream.extract_usage({"type": "result", "usage": {}}))
        self.assertIsNone(task_stream.extract_usage({"type": "result", "usage": "x"}))
        self.assertIsNone(task_stream.extract_usage(None))


@unittest.skipUnless(os.name == "nt", "Windows 批处理假 rivet 仅在 Windows 跑")
class TestHeadlessRunUsage(unittest.TestCase):
    """HeadlessRun 从事件流抓模型名与最终累计 usage（供用量入库）。"""

    def test_captures_model_and_final_usage(self):
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "fake_rivet.py")
            with open(fake, "w", encoding="utf-8") as f:
                f.write(
                    "import sys, json\n"
                    "print(json.dumps({'type':'system','subtype':'init','model':'deepseek-flash','cwd':'.'}), flush=True)\n"
                    "print(json.dumps({'type':'turn_complete','turn':1,'is_final':False,'usage':{'input_tokens':100,'output_tokens':10,'cache_read_input_tokens':64,'cache_creation_input_tokens':36,'reasoning_tokens':5}}), flush=True)\n"
                    "print(json.dumps({'type':'turn_complete','turn':2,'is_final':True,'usage':{'input_tokens':300,'output_tokens':20,'cache_read_input_tokens':280,'cache_creation_input_tokens':20,'reasoning_tokens':7}}), flush=True)\n"
                    "print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':'done','usage':{'input_tokens':300,'output_tokens':20,'cache_read_input_tokens':280,'cache_creation_input_tokens':20,'reasoning_tokens':7}}), flush=True)\n")
            fake_cmd = os.path.join(d, "rivet.cmd")
            with open(fake_cmd, "w", encoding="mbcs") as f:
                f.write('@"%s" "%s" %%*\n' % (sys.executable, fake))
            store = task_stream.TaskStreamStore(os.path.join(d, "stream.jsonl"))
            ev_done = threading.Event()
            run = task_stream.HeadlessRun(
                fake_cmd, d, "开始处理", store=store, task_id="U1",
                on_done=lambda rid, code: ev_done.set()).start()
            self.assertTrue(ev_done.wait(30), "假 rivet 未在超时内退出")
            self.assertEqual(run.model, "deepseek-flash")
            self.assertEqual(run.final_usage["prompt_tokens"], 300)
            self.assertEqual(run.final_usage["cache_hit"], 280)
            self.assertEqual(run.final_usage["cache_miss"], 20)
            self.assertEqual(run.final_usage["completion_tokens"], 20)
            self.assertEqual(run.final_usage["reasoning"], 7)


class TestTaskUsageRecord(unittest.TestCase):
    """天枢累计 usage → 用量库（kind=task），并进入 summary 汇总。"""

    def test_record_task_usage_into_store(self):
        from xiaoli_app.usage_store import UsageStore, hit_ratio
        from xiaoli_bot import AgentBot
        with tempfile.TemporaryDirectory() as d:
            store = UsageStore(os.path.join(d, "usage.db"))
            bot = AgentBot.__new__(AgentBot)
            bot.usage_store = store
            u = {"prompt_tokens": 645257, "completion_tokens": 5244,
                 "cache_hit": 629373, "cache_miss": 15884,
                 "reasoning": 1671, "total_tokens": 650501}
            self.assertTrue(bot._record_tianshu_usage(u, "deepseek-flash"))
            recs = store.load_records()
            self.assertEqual(len(recs), 1)
            r = recs[0]
            self.assertEqual(r["kind"], "task")
            self.assertEqual(r["model"], "deepseek-flash")
            self.assertTrue(r["ok"])
            self.assertEqual(r["prompt_tokens"], 645257)
            self.assertEqual(r["cache_hit"], 629373)
            self.assertEqual(r["cache_miss"], 15884)
            self.assertEqual(r["reasoning"], 1671)
            s = store.summary(days=1)
            self.assertEqual(s["total"]["prompt"], 645257)
            self.assertEqual(s["today"]["calls"], 1)
            self.assertAlmostEqual(hit_ratio(s["total"]),
                                   629373 / 645257, places=3)

    def test_record_task_usage_guards(self):
        from xiaoli_bot import AgentBot
        bot = AgentBot.__new__(AgentBot)
        self.assertFalse(bot._record_tianshu_usage({"prompt_tokens": 1}))
        bot.usage_store = None
        self.assertFalse(bot._record_tianshu_usage({"prompt_tokens": 1}))


@unittest.skipUnless(os.name == "nt", "Windows 批处理假 rivet 仅在 Windows 跑")
class TestHeadlessLaunchRecordsUsage(unittest.TestCase):
    """_launch_tianshu_headless 收尾回调把天枢用量写进 usage_store。"""

    def test_launch_records_task_usage(self):
        from xiaoli_app.usage_store import UsageStore
        from xiaoli_bot import AgentBot
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "fake_rivet.py")
            with open(fake, "w", encoding="utf-8") as f:
                f.write(
                    "import sys, json, time\n"
                    "time.sleep(0.5)\n"
                    "print(json.dumps({'type':'system','subtype':'init','model':'deepseek-flash','cwd':'.'}), flush=True)\n"
                    "print(json.dumps({'type':'turn_complete','turn':1,'is_final':True,'usage':{'input_tokens':1200,'output_tokens':80,'cache_read_input_tokens':1152,'cache_creation_input_tokens':48,'reasoning_tokens':20}}), flush=True)\n"
                    "print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':'done','usage':{'input_tokens':1200,'output_tokens':80,'cache_read_input_tokens':1152,'cache_creation_input_tokens':48,'reasoning_tokens':20}}), flush=True)\n")
            fake_cmd = os.path.join(d, "rivet.cmd")
            with open(fake_cmd, "w", encoding="mbcs") as f:
                f.write('@"%s" "%s" %%*\n' % (sys.executable, fake))
            store = UsageStore(os.path.join(d, "usage.db"))
            bot = AgentBot.__new__(AgentBot)
            bot.tasks_dir = d
            bot.tianshu_trigger_command = "开始处理"
            bot.tianshu_headless_max_turns = 200
            bot.usage_store = store
            bot._tianshu_proc = None
            bot._tianshu_run = None
            bot._tianshu_respawn = False
            bot._activity = lambda *a, **k: None
            with mock.patch("xiaoli_app.tianshu_cli.find_rivet",
                            return_value=fake_cmd):
                ok, detail = bot._launch_tianshu_headless("T1")
            self.assertTrue(ok, detail)
            deadline = time.time() + 20
            recs = []
            while time.time() < deadline:
                recs = store.load_records()
                if recs:
                    break
                time.sleep(0.1)
            self.assertEqual(len(recs), 1)
            r = recs[0]
            self.assertEqual(r["kind"], "task")
            self.assertEqual(r["model"], "deepseek-flash")
            self.assertEqual(r["prompt_tokens"], 1200)
            self.assertEqual(r["completion_tokens"], 80)
            self.assertEqual(r["cache_hit"], 1152)
            self.assertEqual(r["cache_miss"], 48)
            self.assertEqual(r["reasoning"], 20)
            self.assertEqual(r["total_tokens"], 1280)


if __name__ == "__main__":
    unittest.main(verbosity=2)
