# -*- coding: utf-8 -*-
"""完整备份/恢复单测：导出 → 校验 → 还原往返；坏包/路径穿越/坏 JSON 拒绝。"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xiaoli_app import backup_store as bs


def _w(path, text="x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class TestBackupStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        self.app = os.path.join(base, "app")
        self.user = os.path.join(base, "user")
        os.makedirs(self.app); os.makedirs(self.user)
        _w(os.path.join(self.app, "config.json"), '{"memory_file": "memory.json"}')
        _w(os.path.join(self.app, "cards", "c1.json"), '{"id": "c1"}')
        _w(os.path.join(self.app, "reply_styles.json"), "{}")
        _w(os.path.join(self.app, "memory.json"), '{"chat": {}}')
        _w(os.path.join(self.app, "memory_global.json"), "{}")
        _w(os.path.join(self.app, "memory_deep", "c.jsonl"), '{"role":"user"}\n')
        _w(os.path.join(self.app, "persona_state.json"), "{}")
        _w(os.path.join(self.app, "relationship.json"), "{}")
        _w(os.path.join(self.app, "chat_meta.json"), "{}")
        _w(os.path.join(self.app, "ext_tools", "t.json"), '{"name": "t"}')
        _w(os.path.join(self.app, "表情包", "manifest.json"), "{}")
        _w(os.path.join(self.app, "cards", "c2.json.bak"), "old")   # 应被跳过
        _w(os.path.join(self.app, "logs", "bot.log"), "noise")     # 不在清单内
        _w(os.path.join(self.user, "reminders.json"), "[]")
        conn = sqlite3.connect(os.path.join(self.user, "usage.db"))
        conn.execute("CREATE TABLE usage (id INTEGER PRIMARY KEY, kind TEXT)")
        conn.execute("INSERT INTO usage (kind) VALUES ('chat')")
        conn.commit(); conn.close()
        self.zip_path = os.path.join(base, "bak.zip")

    def tearDown(self):
        self.tmp.cleanup()

    def test_export_inspect_restore_roundtrip(self):
        r = bs.export_backup(self.app, self.user, self.zip_path,
                             app_version="9.9.9", now=12345.0)
        self.assertTrue(r["ok"])
        self.assertGreaterEqual(r["count"], 13)
        with zipfile.ZipFile(self.zip_path) as zf:
            names = zf.namelist()
        self.assertNotIn("app/cards/c2.json.bak", names)
        self.assertFalse(any("bot.log" in n for n in names))
        info = bs.inspect_backup(self.zip_path)
        self.assertTrue(info["ok"])
        self.assertEqual(info["app_version"], "9.9.9")
        self.assertEqual(info["created_at"], 12345.0)
        # 还原到全新目录
        app2 = os.path.join(self.tmp.name, "app2")
        user2 = os.path.join(self.tmp.name, "user2")
        os.makedirs(app2); os.makedirs(user2)
        rr = bs.restore_backup(self.zip_path, app2, user2, app_version="9.9.9")
        self.assertTrue(rr["ok"])
        self.assertTrue(rr["need_restart"])
        self.assertTrue(os.path.isfile(rr["auto_backup"]))
        self.assertEqual(rr["restored"], info["files"])
        with open(os.path.join(app2, "cards", "c1.json"), encoding="utf-8") as f:
            self.assertEqual(f.read(), '{"id": "c1"}')
        self.assertTrue(os.path.isfile(os.path.join(app2, "表情包", "manifest.json")))
        conn = sqlite3.connect(os.path.join(user2, "usage.db"))
        try:
            rows = conn.execute("SELECT kind FROM usage").fetchall()
        finally:
            conn.close()
        self.assertEqual(rows, [("chat",)])

    def test_export_skips_missing_and_does_not_delete_extras(self):
        os.remove(os.path.join(self.app, "relationship.json"))
        r = bs.export_backup(self.app, self.user, self.zip_path)
        self.assertTrue(r["ok"])
        # restore 不删除备份外现有文件
        app2 = os.path.join(self.tmp.name, "app3")
        _w(os.path.join(app2, "memory.json"), "OLD")
        _w(os.path.join(app2, "extra.txt"), "keep")
        rr = bs.restore_backup(self.zip_path, app2, self.user)
        self.assertTrue(rr["ok"])
        self.assertTrue(os.path.isfile(os.path.join(app2, "extra.txt")))
        with open(os.path.join(app2, "memory.json"), encoding="utf-8") as f:
            self.assertEqual(f.read(), '{"chat": {}}')

    def test_inspect_rejects_not_zip_and_wrong_magic(self):
        with open(self.zip_path, "wb") as f:
            f.write(b"not a zip")
        self.assertFalse(bs.inspect_backup(self.zip_path)["ok"])
        with zipfile.ZipFile(self.zip_path, "w") as zf:
            zf.writestr("xiaoli_backup.json", '{"magic": "other"}')
        self.assertFalse(bs.inspect_backup(self.zip_path)["ok"])

    def test_inspect_rejects_path_traversal(self):
        with zipfile.ZipFile(self.zip_path, "w") as zf:
            zf.writestr("xiaoli_backup.json",
                        json.dumps({"magic": "xiaoli-backup", "schema": 1, "items": []}))
            zf.writestr("../evil.txt", "x")
        info = bs.inspect_backup(self.zip_path)
        self.assertFalse(info["ok"])
        self.assertIn("非法路径", info["error"])

    def test_restore_bad_json_aborts_without_overwrite(self):
        bad = os.path.join(self.tmp.name, "bad.zip")
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("xiaoli_backup.json",
                        json.dumps({"magic": "xiaoli-backup", "schema": 1, "items": []}))
            zf.writestr("app/memory.json", "{broken json")
        app2 = os.path.join(self.tmp.name, "app4")
        _w(os.path.join(app2, "memory.json"), "KEEP")
        rr = bs.restore_backup(bad, app2, self.user)
        self.assertFalse(rr["ok"])
        self.assertIn("JSON", rr["error"])
        with open(os.path.join(app2, "memory.json"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "KEEP")


if __name__ == "__main__":
    unittest.main()
