# -*- coding: utf-8 -*-
"""天枢无头执行 + 任务实况流。

无头模式：任务投递后以 cwd=tasks_dir 后台启动
`rivet -p <指令> --stream-json --dangerously-skip-permissions`
（CREATE_NO_WINDOW，不弹窗、不抢焦点、不碰剪贴板）。stdout 的 NDJSON 事件
逐行解析后追加进 task_stream.jsonl（TaskStreamStore），webbridge 推送循环
tail 增量推给前端任务页「执行实况」；微信侧进度仍来自任务目录里的
progress.json / result.json（协议不变）。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid

logger = logging.getLogger("xiaoli")

MAX_LINES = 800
_LOCK = threading.RLock()


def default_stream_path() -> str:
    """与 activity.jsonl 同目录的 task_stream.jsonl（打包态 = exe 所在目录）。"""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.environ.get("XIAOLI_HOME") or os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "task_stream.jsonl")


class TaskStreamStore:
    """任务实况流存储：每条一行 JSON（run_start / event / stderr / run_end），超上限裁剪。"""

    def __init__(self, path=None, max_lines=MAX_LINES):
        self.path = path or default_stream_path()
        try:
            self.max_lines = max(50, int(max_lines))
        except (TypeError, ValueError):
            self.max_lines = MAX_LINES

    def append(self, rec):
        line = json.dumps(rec, ensure_ascii=False)
        with _LOCK:
            try:
                parent = os.path.dirname(os.path.abspath(self.path))
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                self._trim_locked()
            except OSError:
                pass
        return rec

    def _trim_locked(self):
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            if len(lines) <= self.max_lines * 2:
                return
            keep = lines[-self.max_lines:]
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(keep)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def recent(self, limit=300):
        """最近 limit 条（按写入顺序，旧→新）；坏行跳过。"""
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError:
            return []
        try:
            lim = max(1, int(limit))
        except (TypeError, ValueError):
            lim = 300
        out = []
        for line in lines[-lim:]:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
        return out

    def clear(self):
        with _LOCK:
            try:
                with open(self.path, "w", encoding="utf-8"):
                    pass
            except OSError:
                pass


def build_headless_cmd(rivet, prompt):
    """无头执行命令：-p 单次提示 + --stream-json 事件流 + 免审批全自动档。"""
    return [str(rivet), "-p", str(prompt or "开始处理"),
            "--stream-json", "--dangerously-skip-permissions"]


def build_headless_env(base=None, max_turns=200):
    """子进程环境：设 RIVET_HEADLESS_MAX_TURNS（-p 默认仅 15 轮，长任务不够用）。"""
    env = dict(os.environ if base is None else base)
    if not env.get("RIVET_HEADLESS_MAX_TURNS"):
        try:
            env["RIVET_HEADLESS_MAX_TURNS"] = str(max(1, int(max_turns)))
        except (TypeError, ValueError):
            env["RIVET_HEADLESS_MAX_TURNS"] = "200"
    return env


def _safe_task_id(task_id):
    """可当目录名用的任务 id；空/占位（pending）/带路径分隔的返回空串。"""
    tid = str(task_id or "").strip()
    if not tid or tid in (".", "..", "sent", "pending") or os.path.basename(tid) != tid:
        return ""
    return tid


def _read_result_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def find_task_result(tasks_dir, task_id="", started_ts=None):
    """定位任务 result.json → (task_id, result_dict, 相对路径) 或 None。

    先按 task_id 在顶层任务目录与 sent/ 归档目录找（主循环每 5s 轮询会把
    完成的任务很快移进 sent/，两处都要看）；task_id 缺失或没找到时（如并发
    续跑传入的占位 pending），按 run 启动时间兜底找这段时间内新写出的
    result.json（取 mtime 最新的一份）。
    """
    if not tasks_dir:
        return None
    tid = _safe_task_id(task_id)
    if tid:
        for d, rel in ((os.path.join(tasks_dir, tid), tid),
                       (os.path.join(tasks_dir, "sent", tid),
                        os.path.join("sent", tid))):
            rp = os.path.join(d, "result.json")
            if os.path.isfile(rp):
                res = _read_result_json(rp)
                if res is not None:
                    return tid, res, os.path.join(rel, "result.json")
    if not started_ts:
        return None
    try:
        min_mtime = float(started_ts) - 1.0
    except (TypeError, ValueError):
        return None
    sent_dir = os.path.join(tasks_dir, "sent")
    scan = []
    try:
        scan += [(os.path.join(tasks_dir, n), n) for n in os.listdir(tasks_dir)
                 if n != "sent" and not n.startswith(".")]
    except OSError:
        pass
    try:
        scan += [(os.path.join(sent_dir, n), os.path.join("sent", n))
                 for n in os.listdir(sent_dir) if not n.startswith(".")]
    except OSError:
        pass
    candidates = []
    for d, rel in scan:
        if not os.path.isdir(d):
            continue
        rp = os.path.join(d, "result.json")
        try:
            mt = os.path.getmtime(rp)
        except OSError:
            continue
        if mt >= min_mtime:
            candidates.append((mt, rel, rp))
    candidates.sort(reverse=True)
    for _mt, rel, rp in candidates:
        res = _read_result_json(rp)
        if res is not None:
            return os.path.basename(rel), res, os.path.join(rel, "result.json")
    return None


def judge_run(tasks_dir, task_id, exit_code, started_ts=None):
    """按「任务实际成果优先」判定一次无头执行的最终状态。

    天枢 headless 有个一错全错行为：本轮任何一次工具 isError（哪怕天枢
    自己绕过、任务已成功）都会让整轮 result=error、退出码非 0。所以退出码
    非 0 时再看任务目录里的 result.json：status=success →
    success_with_tool_error（任务已完成，过程中有工具报错）；否则才判 failed。
    """
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        code = -1
    found = find_task_result(tasks_dir, task_id, started_ts=started_ts)
    status = ""
    resolved_id = _safe_task_id(task_id)
    rel_path = ""
    if found:
        resolved_id, res, rel_path = found
        status = str(res.get("status") or "").strip().lower()
    if status == "failed":
        state = "failed"
    elif code == 0:
        state = "success"
    elif status == "success":
        state = "success_with_tool_error"
    else:
        state = "failed"
    return {
        "task_state": state,
        "resolved_ok": state in ("success", "success_with_tool_error"),
        "exit_code": code,
        "task_id": resolved_id or str(task_id or ""),
        "result_status": status,
        "result_path": rel_path,
    }


def parse_stream_line(line):
    """一行 stdout → 事件 dict；空行 / 非 JSON / 非对象返回 None。"""
    if isinstance(line, (bytes, bytearray)):
        text = line.decode("utf-8", errors="replace")
    else:
        text = str(line or "")
    text = text.strip()
    if not text or not text.startswith("{"):
        return None
    try:
        ev = json.loads(text)
    except ValueError:
        return None
    return ev if isinstance(ev, dict) else None


def extract_usage(ev):
    """天枢 stream-json 事件 → 归一化用量 dict（无 usage 返回 None）。

    天枢 `--stream-json` 的 `turn_complete` / `result` 事件带整任务累计
    usage，字段沿用 Anthropic 风格：input_tokens = cache_read_input_tokens
    + cache_creation_input_tokens（实测两份任务逐笔吻合）。这里换算成小漓
    usage.db 的口径：prompt_tokens / completion_tokens / cache_hit /
    cache_miss / reasoning / total_tokens。
    """
    if not isinstance(ev, dict):
        return None
    if ev.get("type") not in ("turn_complete", "result"):
        return None
    u = ev.get("usage")
    if not isinstance(u, dict):
        return None

    def _i(key):
        try:
            return max(0, int(u.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    prompt = _i("input_tokens")
    completion = _i("output_tokens")
    if prompt <= 0 and completion <= 0:
        return None
    hit = min(prompt, _i("cache_read_input_tokens"))
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cache_hit": hit,
        "cache_miss": max(0, prompt - hit),
        "reasoning": _i("reasoning_tokens"),
        "total_tokens": prompt + completion,
    }


class HeadlessRun:
    """一次无头执行的句柄：启动进程 + 读 stdout/stderr 线程 + 等待退出。"""

    def __init__(self, rivet, tasks_dir, prompt, store=None, task_id=None,
                 max_turns=200, env=None, on_done=None):
        self.rivet = rivet
        self.tasks_dir = tasks_dir
        self.prompt = prompt
        self.store = store or TaskStreamStore()
        self.task_id = task_id or ""
        self.max_turns = max_turns
        self.env = build_headless_env(env, max_turns)
        self.on_done = on_done
        self.run_id = uuid.uuid4().hex[:12]
        self.proc = None
        self.started_ts = 0.0
        self.verdict = None
        self.final_usage = None   # 最后一个带 usage 的事件（任务级累计，见 extract_usage）
        self.model = ""           # system init 事件的模型 id（用量入库用）
        self._t_out = None
        self._t_err = None

    def start(self):
        self.started_ts = time.time()
        cmd = build_headless_cmd(self.rivet, self.prompt)
        self.proc = subprocess.Popen(
            cmd, cwd=self.tasks_dir, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=self.env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.store.append({
            "kind": "run_start", "run": self.run_id,
            "ts": round(time.time(), 3), "task_id": self.task_id,
            "cwd": self.tasks_dir, "prompt": str(self.prompt)[:120],
        })
        self._t_out = threading.Thread(target=self._read_stdout, daemon=True,
                                       name=f"xl-run-out-{self.run_id[:6]}")
        self._t_err = threading.Thread(target=self._read_stderr, daemon=True,
                                       name=f"xl-run-err-{self.run_id[:6]}")
        self._t_out.start()
        self._t_err.start()
        threading.Thread(target=self._wait, daemon=True,
                         name=f"xl-run-wait-{self.run_id[:6]}").start()
        logger.info(f"[天枢无头] 已启动 run={self.run_id} cwd={self.tasks_dir} "
                    f"task={self.task_id or '-'}")
        return self

    def _read_stdout(self):
        try:
            for raw in iter(self.proc.stdout.readline, b""):
                ev = parse_stream_line(raw)
                if not ev:
                    continue
                self._note_event(ev)
                self.store.append({
                    "kind": "event", "run": self.run_id,
                    "ts": round(time.time(), 3), "ev": ev,
                })
                self._log_event(ev)
        except Exception as e:
            logger.debug(f"[天枢无头] stdout 读取结束: {e}")
        finally:
            try:
                self.proc.stdout.close()
            except Exception:
                pass

    def _note_event(self, ev):
        """从事件流里摘任务级信息：模型名（system init）与累计 usage。

        天枢每个 turn 的 turn_complete 带的是整任务累计值（不是增量），
        直接保留最后一次即可；result 事件重复同一份最终值。
        """
        if ev.get("type") == "system" and ev.get("subtype") == "init":
            m = str(ev.get("model") or "").strip()
            if m:
                self.model = m
        u = extract_usage(ev)
        if u:
            self.final_usage = u

    @staticmethod
    def _log_event(ev):
        t = ev.get("type")
        if t == "tool_use":
            logger.info(f"[天枢无头] 工具: {ev.get('name')}")
        elif t == "phase":
            logger.info(f"[天枢无头] 阶段: {ev.get('phase')}")
        elif t == "error":
            logger.warning(f"[天枢无头] 错误: {str(ev.get('error') or '')[:200]}")
        elif t == "result":
            logger.info(f"[天枢无头] 结束: subtype={ev.get('subtype')} "
                        f"is_error={ev.get('is_error')}")

    def _read_stderr(self):
        try:
            for raw in iter(self.proc.stderr.readline, b""):
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                logger.debug(f"[天枢无头] stderr: {line[:400]}")
                self.store.append({
                    "kind": "stderr", "run": self.run_id,
                    "ts": round(time.time(), 3), "text": line[:600],
                })
        except Exception:
            pass
        finally:
            try:
                self.proc.stderr.close()
            except Exception:
                pass

    def _wait(self):
        try:
            code = self.proc.wait()
        except Exception:
            code = -1
        try:
            code = int(code)
        except (TypeError, ValueError):
            code = -1
        # 先等 stdout/stderr 读线程收尾：保证 result 事件记录先落盘，
        # 再写 verdict/run_end（前端按顺序回放时才能把失败行翻成已完成）
        for t in (self._t_out, self._t_err):
            if t is not None and t is not threading.current_thread():
                try:
                    t.join(timeout=3)
                except Exception:
                    pass
        ok = code == 0
        try:
            self.verdict = judge_run(self.tasks_dir, self.task_id, code,
                                     started_ts=self.started_ts)
        except Exception as e:
            logger.debug(f"[天枢无头] 结果判定异常: {e}")
            self.verdict = None
        # 退出码非 0 但任务实际成功：先落一条 verdict 记录，前端据此把
        # 前面红色的「执行失败」翻成「任务已完成（过程中有工具报错）」
        if isinstance(self.verdict, dict) and \
                self.verdict.get("task_state") == "success_with_tool_error":
            self.store.append({
                "kind": "verdict", "run": self.run_id,
                "ts": round(time.time(), 3), **self.verdict,
            })
        end_rec = {
            "kind": "run_end", "run": self.run_id,
            "ts": round(time.time(), 3), "exit_code": code, "ok": ok,
        }
        if isinstance(self.verdict, dict):
            end_rec["task_state"] = self.verdict.get("task_state")
            end_rec["resolved_ok"] = bool(self.verdict.get("resolved_ok"))
        self.store.append(end_rec)
        logger.info(f"[天枢无头] 进程结束 run={self.run_id} exit={code} "
                    f"task_state={(self.verdict or {}).get('task_state') or '-'}")
        cb = self.on_done
        if callable(cb):
            try:
                cb(self.run_id, code)
            except Exception as e:
                logger.debug(f"[天枢无头] on_done 回调异常: {e}")

    def wait(self, timeout=None):
        return self.proc.wait(timeout) if self.proc is not None else None
