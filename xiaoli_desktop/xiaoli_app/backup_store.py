# -*- coding: utf-8 -*-
"""完整数据备份 / 恢复：一键导出 zip + 校验清单 + 自动备份后覆盖恢复。

备份范围（只收核心运行时数据；不含日志、诊断包、壁纸/fonts、任务目录 wxauto）：
- 程序基目录（app_base）：config.json、cards/、reply_styles.json、memory.json、
  memory_global.json、memory_deep/、persona_state.json、relationship.json、
  chat_meta.json、ext_tools/、表情包/
- 用户数据目录（data_dir，默认 %USERPROFILE%\\小漓）：reminders.json、usage.db
zip 结构：根 xiaoli_backup.json（magic/schema/版本/时间/条目清单）+ app/<相对
路径> 与 user/<相对路径>。恢复只覆盖/补充备份里存在的文件，不删除备份外现有
文件；覆盖前自动把当前数据导出一份自动备份。
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import zipfile

MAGIC = "xiaoli-backup"
SCHEMA = 1
MANIFEST_NAME = "xiaoli_backup.json"

APP_ITEMS = (
    "config.json", "cards", "reply_styles.json", "memory.json",
    "memory_global.json", "memory_deep", "persona_state.json",
    "relationship.json", "chat_meta.json", "ext_tools", "表情包",
)
USER_ITEMS = ("reminders.json", "usage.db")


def _walk_dir(root, rel):
    out = []
    base = os.path.join(root, rel)
    if not os.path.isdir(base):
        return out
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames.sort()
        filenames.sort()
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            if not os.path.isfile(full) or fn.endswith((".tmp", ".bak")):
                continue
            arc = os.path.relpath(full, root).replace(os.sep, "/")
            out.append((arc, full))
    return out


def _collect_items(app_base, data_dir):
    """[(archive_name, src_path, is_sqlite_snapshot)]；缺失项跳过。"""
    items = []
    for name in APP_ITEMS:
        full = os.path.join(app_base, name)
        if os.path.isfile(full):
            items.append((f"app/{name}", full, False))
        elif os.path.isdir(full):
            for arc, fullp in _walk_dir(app_base, name):
                items.append((f"app/{arc}", fullp, False))
    for name in USER_ITEMS:
        full = os.path.join(data_dir, name)
        if os.path.isfile(full):
            items.append((f"user/{name}", full, name == "usage.db"))
    return items


def _sqlite_snapshot(src, tmpdir):
    """SQLite 在线备份 API 导出一致快照（不直接拷运行中的库文件）。"""
    dest = os.path.join(tmpdir, "usage_snapshot.db")
    src_conn = sqlite3.connect(src)
    try:
        dst_conn = sqlite3.connect(dest)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    return dest


def export_backup(app_base, data_dir, dest_path, *, app_version="", now=None):
    app_base = os.path.abspath(app_base)
    data_dir = os.path.abspath(data_dir)
    dest_path = os.path.abspath(dest_path)
    os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
    created_at = time.time() if now is None else now
    manifest_items = []
    with tempfile.TemporaryDirectory(prefix="xiaoli_bak_") as tmpdir:
        with zipfile.ZipFile(dest_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for arc, src, snap in _collect_items(app_base, data_dir):
                real_src = src
                if snap:
                    try:
                        real_src = _sqlite_snapshot(src, tmpdir)
                    except Exception:
                        continue  # usage.db 被占用/损坏 → 跳过，其余照常备份
                try:
                    size = int(os.stat(real_src).st_size)
                    zf.write(real_src, arc)
                    manifest_items.append({"name": arc, "size": size})
                except OSError:
                    continue
            manifest = {
                "magic": MAGIC, "schema": SCHEMA,
                "app_version": str(app_version or ""),
                "created_at": created_at, "items": manifest_items,
            }
            zf.writestr(MANIFEST_NAME,
                        json.dumps(manifest, ensure_ascii=False, indent=2))
    return {"ok": True, "path": dest_path, "count": len(manifest_items),
            "size": os.path.getsize(dest_path)}


def _safe_arc(arc):
    if not isinstance(arc, str) or not arc:
        return None
    norm = arc.replace("\\", "/")
    if norm.startswith("/") or ":" in norm.split("/")[0]:
        return None
    parts = norm.split("/")
    if len(parts) < 2 or parts[0] not in ("app", "user"):
        return None
    if any(p in ("", ".", "..") for p in parts):
        return None
    return norm


def inspect_backup(path):
    try:
        with zipfile.ZipFile(path, "r") as zf:
            try:
                mf = json.loads(zf.read(MANIFEST_NAME).decode("utf-8"))
            except (KeyError, ValueError, UnicodeDecodeError):
                return {"ok": False, "error": "不是小漓备份文件（缺少清单）"}
            if not isinstance(mf, dict) or mf.get("magic") != MAGIC:
                return {"ok": False, "error": "不是小漓备份文件（清单标识不符）"}
            try:
                schema = int(mf.get("schema") or 0)
            except (TypeError, ValueError):
                schema = 0
            if schema != SCHEMA:
                return {"ok": False, "error": f"不支持的备份格式版本: {mf.get('schema')!r}"}
            files = []
            total = 0
            for info in zf.infolist():
                if info.is_dir() or info.filename == MANIFEST_NAME:
                    continue
                norm = _safe_arc(info.filename)
                if norm is None:
                    return {"ok": False, "error": f"备份包含非法路径: {info.filename!r}"}
                files.append(norm)
                total += int(info.file_size or 0)
            return {
                "ok": True, "path": os.path.abspath(path),
                "app_version": str(mf.get("app_version") or ""),
                "created_at": mf.get("created_at"),
                "files": len(files), "total_size": total, "items": files[:200],
            }
    except (OSError, zipfile.BadZipFile):
        return {"ok": False, "error": "无法读取备份文件（不是有效 zip 或已损坏）"}


def restore_backup(path, app_base, data_dir, *, app_version="", auto_backup=True):
    info = inspect_backup(path)
    if not info.get("ok"):
        return info
    app_base = os.path.abspath(app_base)
    data_dir = os.path.abspath(data_dir)
    # 1) 先自动备份当前数据（失败则中止，不动任何文件）
    auto_path = None
    if auto_backup:
        bdir = os.path.join(app_base, "backups")
        os.makedirs(bdir, exist_ok=True)
        auto_path = os.path.join(
            bdir, "auto_before_restore_" + time.strftime("%Y%m%d_%H%M%S") + ".zip")
        try:
            res = export_backup(app_base, data_dir, auto_path,
                                app_version=app_version)
            if not res.get("ok"):
                return {"ok": False, "error": "自动备份当前数据失败，已中止恢复"}
        except Exception as e:
            return {"ok": False, "error": f"自动备份当前数据失败，已中止恢复: {e}"}
    # 2) 读取并校验全部 JSON（先校验，全通过才落盘）
    try:
        with zipfile.ZipFile(path, "r") as zf:
            payload = []
            for info_z in zf.infolist():
                if info_z.is_dir() or info_z.filename == MANIFEST_NAME:
                    continue
                norm = _safe_arc(info_z.filename)
                if norm is None:
                    return {"ok": False, "error": f"备份包含非法路径: {info_z.filename!r}"}
                data = zf.read(info_z)
                if norm.lower().endswith(".json"):
                    try:
                        json.loads(data.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        return {"ok": False, "error": f"备份内 JSON 已损坏: {norm}"}
                payload.append((norm, data))
    except (OSError, zipfile.BadZipFile) as e:
        return {"ok": False, "error": f"读取备份失败: {e}"}
    # 3) 覆盖/补充写入（临时文件 + 原子替换）
    restored = 0
    failed = []
    for norm, data in payload:
        head, rel = norm.split("/", 1)
        root = app_base if head == "app" else data_dir
        root_norm = os.path.normpath(root)
        target = os.path.normpath(os.path.join(root_norm, rel))
        if not (target.startswith(root_norm + os.sep)):
            return {"ok": False, "error": f"目标路径逃逸: {norm}"}
        try:
            os.makedirs(os.path.dirname(target) or root_norm, exist_ok=True)
            tmp = target + ".restore.tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, target)
            restored += 1
        except OSError as e:
            failed.append(f"{norm}: {e}")
    if failed and restored == 0:
        return {"ok": False, "error": "恢复失败：" + "; ".join(failed[:3])}
    return {"ok": True, "restored": restored, "failed": failed[:10],
            "auto_backup": auto_path, "need_restart": True}
