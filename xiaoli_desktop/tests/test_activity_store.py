# -*- coding: utf-8 -*-
"""运行回执存储单测：追加/倒序读取/筛选/裁剪/坏行容错/清空。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xiaoli_app.activity_store import ActivityStore


class TestActivityStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "activity.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_and_recent_newest_first(self):
        s = ActivityStore(self.path, max_items=10)
        for i in range(3):
            s.add(status="ok" if i != 1 else "issue", title=f"t{i}",
                  chat="会话", summary=f"s{i}", reason="r")
        rows = s.recent(10)
        self.assertEqual([r["title"] for r in rows], ["t2", "t1", "t0"])
        self.assertIn("rid", rows[0])
        self.assertIn("ts", rows[0])
        self.assertEqual(rows[1]["status"], "issue")

    def test_issue_filter_and_limit(self):
        s = ActivityStore(self.path, max_items=10)
        s.add(status="ok", title="a")
        s.add(status="issue", title="b")
        s.add(status="skip", title="c")
        self.assertEqual([r["title"] for r in s.recent(10, issue_only=True)], ["b"])
        self.assertEqual(len(s.recent(2)), 2)

    def test_corrupt_lines_skipped(self):
        s = ActivityStore(self.path)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('{"rid":"x","title":"ok"}\nnot json\n\n{"rid":"y","title":"ok2"}\n')
        rows = s.recent(10)
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["title"] for r in rows], ["ok2", "ok"])

    def test_trim_keeps_recent(self):
        s = ActivityStore(self.path, max_items=10)
        for i in range(45):
            s.add(title=str(i))
        with open(self.path, encoding="utf-8") as f:
            lines = [ln for ln in f if ln.strip()]
        self.assertLessEqual(len(lines), 20)
        self.assertEqual(s.recent(1)[0]["title"], "44")

    def test_clear(self):
        s = ActivityStore(self.path)
        s.add(title="x")
        s.clear()
        self.assertEqual(s.recent(10), [])

    def test_missing_file_empty(self):
        self.assertEqual(ActivityStore(os.path.join(self.tmp.name, "none.jsonl")).recent(), [])


if __name__ == "__main__":
    unittest.main()
