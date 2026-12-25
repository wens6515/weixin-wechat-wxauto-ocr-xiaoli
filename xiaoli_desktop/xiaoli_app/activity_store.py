# -*- coding: utf-8 -*-
"""运行回执存储：结构化处理事件（JSONL，最近 N 条），供「运行回执」视图展示。

与 bot.log 的区别：这里只记「结果型」事件（谁/为什么/结果/耗时），不记
轮询与调试噪声；每条一行 JSON，超上限时原子裁剪成最近 max_items 条。
bot 线程写、WebBridge 推送循环 tail 读，模块级锁串行化写操作；读容忍坏行。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import uuid

MAX_ITEMS = 500
_LOCK = threading.RLock()


def default_activity_path() -> str:
    """与 memory.json 同目录的 activity.jsonl（打包态 = exe 所在目录）。"""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.environ.get("XIAOLI_HOME") or os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "activity.jsonl")


class ActivityStore:
    def __init__(self, path=None, max_items=MAX_ITEMS):
        self.path = path or default_activity_path()
        try:
            self.max_items = max(10, int(max_items))
        except (TypeError, ValueError):
            self.max_items = MAX_ITEMS

    def add(self, *, status="info", title="", chat="", summary="",
            reason="", duration_ms=None, tokens=None, cost=None) -> dict:
        rec = {
            "rid": uuid.uuid4().hex[:12],
            "ts": round(time.time(), 3),
            "status": str(status or "info")[:12],
            "title": str(title or "")[:80],
            "chat": str(chat or "")[:80],
            "summary": str(summary or "")[:240],
            "reason": str(reason or "")[:60],
        }
        if duration_ms is not None:
            try:
                rec["duration_ms"] = int(round(float(duration_ms)))
            except (TypeError, ValueError):
                pass
        for key, val in (("tokens", tokens), ("cost", cost)):
            if val is not None:
                try:
                    rec[key] = round(float(val), 6) if key == "cost" else int(val)
                except (TypeError, ValueError):
                    pass
        line = json.dumps(rec, ensure_ascii=False)
        with _LOCK:
            try:
                parent = os.path.dirname(os.path.abspath(self.path))
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                self._trim_if_needed()
            except OSError:
                pass
        return rec

    def _trim_if_needed(self):
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            if len(lines) <= self.max_items * 2:
                return
            keep = lines[-self.max_items:]
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(keep)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def recent(self, limit=200, issue_only=False) -> list:
        """最近事件（最新在前，最多 limit 条）；坏行跳过。"""
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError:
            return []
        rows = []
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            if issue_only and rec.get("status") != "issue":
                continue
            rows.append(rec)
            if len(rows) >= int(limit or 200):
                break
        return rows

    def clear(self):
        with _LOCK:
            try:
                with open(self.path, "w", encoding="utf-8"):
                    pass
            except OSError:
                pass
