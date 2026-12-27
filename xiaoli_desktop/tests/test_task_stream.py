# -*- coding: utf-8 -*-
"""天枢无头执行器 + 任务实况流存储（task_stream）+ 任务桥指令文件（.rivet.md）。"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
