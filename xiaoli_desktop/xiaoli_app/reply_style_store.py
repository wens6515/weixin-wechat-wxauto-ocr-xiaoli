# -*- coding: utf-8 -*-
"""回复风格纪律库：角色卡可按卡绑定一套「回复风格纪律」（3.6.0）。

- 内置默认风格 id="default"（名称「默认回复风格」），正文出厂值 =
  config_store.REPLY_STYLE_RULES。默认正文允许直接修改：修改后的正文作为
  覆盖写进 reply_styles.json，可「恢复出厂默认」清掉覆盖。
- 自定义风格 {id, name, content}：id 自动生成（rs_<hex>），改名不变；
  「基于默认新建」由前端预填默认正文。
- 卡级特殊选项 id="none"：不注入这段纪律（不产生风格记录）。
- 未知 id（如导入的卡引用了本机不存在的风格）回落默认。

存储 reply_styles.json 与 cards/ 同级（取 cards_dir 的父目录）。结构：
{"default": {"content": "..."}（可选，覆盖正文）,
 "styles": [{"id", "name", "content"}, ...]}
"""
from __future__ import annotations

import json
import logging
import os
import re

from xiaoli_app.config_store import REPLY_STYLE_RULES

logger = logging.getLogger("xiaoli")

DEFAULT_ID = "default"
NONE_ID = "none"
DEFAULT_NAME = "默认回复风格"
MAX_NAME = 24
MAX_CONTENT = 8000
_ID_RE = re.compile(r"^rs_[0-9a-f]{8}$")


def styles_path(cards_dir):
    """reply_styles.json 路径：cards/ 的父目录（应用数据目录）。"""
    base = os.path.dirname(os.path.abspath(cards_dir or "cards"))
    return os.path.join(base, "reply_styles.json")


def _norm_name(name):
    return re.sub(r"\s+", " ", str(name or "").strip())


def _load(path):
    """读盘 → {"default": {"content": ...} | None, "styles": [...]}，坏数据按空。"""
    data = {"default": None, "styles": []}
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return data
    except Exception as e:
        logger.warning(f"[回复风格] 读取失败（按出厂默认起步）: {e}")
        return data
    if not isinstance(raw, dict):
        return data
    d = raw.get("default")
    if isinstance(d, dict) and isinstance(d.get("content"), str):
        data["default"] = d["content"][:MAX_CONTENT]
    seen = set()
    for it in raw.get("styles") or []:
        if not isinstance(it, dict):
            continue
        sid = str(it.get("id") or "").strip()
        name = _norm_name(it.get("name"))
        content = it.get("content")
        if not _ID_RE.match(sid) or sid in seen or not name \
                or len(name) > MAX_NAME or not isinstance(content, str):
            continue
        seen.add(sid)
        data["styles"].append({"id": sid, "name": name,
                               "content": content[:MAX_CONTENT]})
    return data


def _save(path, data):
    """落盘：内存形态（default 为字符串或 None）→ 磁盘形态（default 为
    {"content": ...} 对象或省略）。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    out = {"styles": data.get("styles") or []}
    if data.get("default") is not None:
        out["default"] = {"content": data["default"]}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _default_content(data):
    if data.get("default") is not None:
        return data["default"]
    return REPLY_STYLE_RULES


def list_styles(cards_dir):
    """全部风格：[默认条（builtin=True, modified=是否有覆盖）] + 自定义（按名称）。"""
    data = _load(styles_path(cards_dir))
    out = [{
        "id": DEFAULT_ID, "name": DEFAULT_NAME,
        "content": _default_content(data),
        "builtin": True, "modified": data.get("default") is not None,
    }]
    for it in sorted(data["styles"], key=lambda x: x["name"].casefold()):
        out.append(dict(it))
    return out


def get_style(cards_dir, style_id):
    sid = str(style_id or "").strip() or DEFAULT_ID
    for it in list_styles(cards_dir):
        if it["id"] == sid:
            return it
    return None


def resolve(cards_dir, style_id):
    """风格 id → 注入正文。none → ""；default/未知 → 默认正文；自定义 → content。"""
    sid = str(style_id or "").strip() or DEFAULT_ID
    if sid == NONE_ID:
        return ""
    path = styles_path(cards_dir) if cards_dir else None
    data = _load(path) if path else {"default": None, "styles": []}
    if sid == DEFAULT_ID:
        return _default_content(data)
    for it in data["styles"]:
        if it["id"] == sid:
            return it["content"]
    return _default_content(data)


def resolve_card(cards_dir, card):
    """角色卡 → 该卡绑定的风格正文。"""
    if not isinstance(card, dict):
        return resolve(cards_dir, DEFAULT_ID)
    return resolve(cards_dir, card.get("reply_style_id") or DEFAULT_ID)


def _check_content(content):
    if content is None:
        content = ""
    if not isinstance(content, str):
        return None, "风格正文必须是文本"
    if len(content) > MAX_CONTENT:
        return None, f"风格正文超过 {MAX_CONTENT} 字上限（当前 {len(content)} 字）"
    return content, None


def _check_name(data, name, exclude_id=""):
    nm = _norm_name(name)
    if not nm:
        return None, "风格名称必填"
    if len(nm) > MAX_NAME:
        return None, f"风格名称最多 {MAX_NAME} 个字"
    if nm.casefold() == DEFAULT_NAME.casefold():
        return None, f"「{DEFAULT_NAME}」是内置默认风格的名称，请换一个"
    for it in data["styles"]:
        if it["id"] != exclude_id and it["name"].casefold() == nm.casefold():
            return None, f"已有同名风格「{nm}」"
    return nm, None


def create_style(cards_dir, name, content=""):
    """新建自定义风格。命名/正文校验失败返回 (None, 错误文本)。"""
    path = styles_path(cards_dir)
    data = _load(path)
    nm, err = _check_name(data, name)
    if err:
        return None, err
    text, err = _check_content(content)
    if err:
        return None, err
    used = {it["id"] for it in data["styles"]}
    for _ in range(16):
        sid = "rs_" + os.urandom(4).hex()
        if sid not in used:
            break
    else:
        return None, "生成风格 id 失败，请重试"
    entry = {"id": sid, "name": nm, "content": text}
    data["styles"].append(entry)
    _save(path, data)
    return dict(entry), None


def update_style(cards_dir, style_id, name=None, content=None):
    """改默认正文（name 忽略）/ 改自定义风格名称与正文。返回 (entry, err)。"""
    sid = str(style_id or "").strip()
    if sid == NONE_ID:
        return None, "「不注入」不是可编辑的风格"
    path = styles_path(cards_dir)
    data = _load(path)
    if sid == DEFAULT_ID:
        if content is not None:
            text, err = _check_content(content)
            if err:
                return None, err
            if text == REPLY_STYLE_RULES:
                data["default"] = None     # 改回出厂原文 = 去掉覆盖
            else:
                data["default"] = text
            _save(path, data)
        return {"id": DEFAULT_ID, "name": DEFAULT_NAME,
                "content": _default_content(data), "builtin": True,
                "modified": data.get("default") is not None}, None
    target = next((it for it in data["styles"] if it["id"] == sid), None)
    if target is None:
        return None, "风格不存在"
    if name is not None:
        nm, err = _check_name(data, name, exclude_id=sid)
        if err:
            return None, err
        target["name"] = nm
    if content is not None:
        text, err = _check_content(content)
        if err:
            return None, err
        target["content"] = text
    _save(path, data)
    return dict(target), None


def reset_default(cards_dir):
    """恢复出厂默认正文（去掉覆盖）。"""
    path = styles_path(cards_dir)
    data = _load(path)
    data["default"] = None
    _save(path, data)
    return {"id": DEFAULT_ID, "name": DEFAULT_NAME,
            "content": REPLY_STYLE_RULES, "builtin": True, "modified": False}


def delete_style(cards_dir, style_id):
    """删除自定义风格（调用方应先做引用检查）。返回 (ok, err)。"""
    sid = str(style_id or "").strip()
    if sid in (DEFAULT_ID, NONE_ID):
        return False, "内置默认风格不可删除（可编辑正文或基于它新建）" if sid == DEFAULT_ID \
            else "「不注入」不是风格记录"
    path = styles_path(cards_dir)
    data = _load(path)
    rest = [it for it in data["styles"] if it["id"] != sid]
    if len(rest) == len(data["styles"]):
        return False, "风格不存在"
    data["styles"] = rest
    _save(path, data)
    return True, None


def style_usage(cards_dir, style_id):
    """引用该风格的角色卡清单：[{id, name, emoji}]（用于删除前改绑弹窗）。"""
    sid = str(style_id or "").strip()
    from xiaoli_app.card_store import list_cards
    out = []
    for card in list_cards(cards_dir):
        used = str(card.get("reply_style_id") or DEFAULT_ID).strip() or DEFAULT_ID
        if used == sid:
            out.append({"id": card.get("id", ""),
                        "name": card.get("name", ""),
                        "emoji": card.get("emoji", "")})
    return out


def card_style_id(card):
    """卡的有效风格 id（缺省/空 = default）。"""
    if not isinstance(card, dict):
        return DEFAULT_ID
    return str(card.get("reply_style_id") or DEFAULT_ID).strip() or DEFAULT_ID
