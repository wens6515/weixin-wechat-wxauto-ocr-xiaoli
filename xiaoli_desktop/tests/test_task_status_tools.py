# -*- coding: utf-8 -*-
"""任务桥聊天内查询/取消工具测试：状态摘要口径、取消合法性与幂等边界
（cancelled/ 隔离、归档不可取消、非法 id 拒绝）。"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xiaoli_bot import AgentBot
from xiaoli_app.task_bridge import has_active_tasks, scan_task_status


def make_bot(tasks_dir):
    bot = AgentBot.__new__(AgentBot)
    bot.tasks_dir = tasks_dir
    return bot


def write_task(tasks_dir, name, desc="任务描述", with_result=False):
    d = os.path.join(tasks_dir, name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "task.json"), "w", encoding="utf-8") as f:
        json.dump({"task": desc}, f, ensure_ascii=False)
    if with_result:
        with open(os.path.join(d, "result.json"), "w", encoding="utf-8") as f:
            json.dump({"text": "done"}, f, ensure_ascii=False)
    return d


class TestQueryTaskStatus(unittest.TestCase):
    def test_empty_dir(self):
        with tempfile.TemporaryDirectory() as td:
            text = make_bot(td)._exec_query_task_status()
            self.assertIn("没有任何任务", text)

    def test_counts_and_entries(self):
        with tempfile.TemporaryDirectory() as td:
            write_task(td, "t1", "做一个网站")
            write_task(td, "t2", "整理表格", with_result=True)
            text = make_bot(td)._exec_query_task_status()
            self.assertIn("处理中 1 个", text)
            self.assertIn("已完成待回传 1 个", text)
            self.assertIn("t1", text)
            self.assertIn("做一个网站", text)
            self.assertIn("t2", text)

    def test_capped_at_ten(self):
        with tempfile.TemporaryDirectory() as td:
            for i in range(12):
                write_task(td, f"t{i:02d}")
            text = make_bot(td)._exec_query_task_status()
            self.assertIn("只列最近 10 条", text)


class TestCancelTask(unittest.TestCase):
    def test_cancel_waiting_task(self):
        with tempfile.TemporaryDirectory() as td:
            write_task(td, "t1", "要做的事")
            bot = make_bot(td)
            self.assertTrue(has_active_tasks(td))
            text = bot._exec_cancel_task("t1")
            self.assertIn("已取消", text)
            self.assertFalse(has_active_tasks(td))
            self.assertTrue(os.path.isdir(os.path.join(td, "cancelled", "t1")))
            self.assertFalse(os.path.isdir(os.path.join(td, "t1")))

    def test_cancel_done_task_also_allowed(self):
        """已完成待回传的也能撤（结果不再回传）——回执语义相同。"""
        with tempfile.TemporaryDirectory() as td:
            write_task(td, "t2", with_result=True)
            text = make_bot(td)._exec_cancel_task("t2")
            self.assertIn("已取消", text)

    def test_cancel_missing(self):
        with tempfile.TemporaryDirectory() as td:
            text = make_bot(td)._exec_cancel_task("ghost")
            self.assertIn("不存在", text)

    def test_cancel_invalid_id(self):
        with tempfile.TemporaryDirectory() as td:
            bot = make_bot(td)
            for bad in ("", "../escape", "sent", "a/b", None):
                text = bot._exec_cancel_task(bad)
                self.assertIn("不合法", text)

    def test_cancel_twice_second_fails_clean(self):
        with tempfile.TemporaryDirectory() as td:
            write_task(td, "t3")
            bot = make_bot(td)
            self.assertIn("已取消", bot._exec_cancel_task("t3"))
            self.assertIn("不存在", bot._exec_cancel_task("t3"))

    def test_cancelled_dir_not_counted_as_task(self):
        """cancelled/ 本身无 task.json，不能让监听闸误判「有活跃任务」。"""
        with tempfile.TemporaryDirectory() as td:
            write_task(td, "t4")
            bot = make_bot(td)
            bot._exec_cancel_task("t4")
            entries, waiting, done, _a = scan_task_status(td)
            self.assertEqual((waiting, done, len(entries)), (0, 0, 0))
            self.assertFalse(has_active_tasks(td))


if __name__ == "__main__":
    unittest.main()
