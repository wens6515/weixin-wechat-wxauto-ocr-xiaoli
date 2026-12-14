# -*- coding: utf-8 -*-
"""关系状态层（3.6.0，默认关）：小漓对每个聊天对象的关系演化。

persona_state 管「小漓此刻的状态」，本层管「她对这个人熟到什么程度」：
- 熟悉度：本地累计（每条用户消息 +1 分，按不活跃天数缓慢衰减），零 API 成本；
  分数过阈升档：陌生 → 认识 → 熟悉 → 老友
- 话题偏好 / 相处基调：搭乘 persona_state 回复后的定量调用顺带产出（同一次
  调用、不新增成本；定量调用关闭时这两项缺省，档位照常演化）

注入纪律（缓存红线，用户定案）：
- 注入位置在尾区（历史之后、与重要记忆/全局记忆同区），绝不进「人设+历史」
  稳定前缀
- 关系变化极慢：签名（档位/话题/基调）没变时只注一行短标记，变了才换长文案
  ——长文案几天才出现一次，前缀缓存基本不掉

存储：relationship.json（与 persona_state.json 同目录，按 bot.memory_file
定位），结构 {"chats": {聊天键: record}}。record 缺字段一律现算补齐（旧
文件兼容）。"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time

from xiaoli_app.memory_store import memory_key

logger = logging.getLogger("xiaoli")

LEVELS = ("陌生", "认识", "熟悉", "老友")
# 档位阈值（score 低于 20 陌生、80 认识、200 熟悉、以上老友）：
# 每条用户消息 +1，普通朋友一两周密集聊天升「认识」，一两个月升「熟悉」
LEVEL_THRESHOLDS = (20, 80, 200)
# 不活跃衰减：每满一天 -1 分（最低 0）——冷战不降档太快，但长期不理会慢慢回退
DECAY_PER_DAY = 1
_MAX_TOPICS = 5
_TOPIC_LEN = 24
_TONE_LEN = 60


def level_of(score):
    score = max(0, int(score or 0))
    lv = 0
    for i, th in enumerate(LEVEL_THRESHOLDS):
        if score >= th:
            lv = i + 1
    return lv


def level_label(level):
    return LEVELS[max(0, min(len(LEVELS) - 1, int(level or 0)))]


def _clean_topics(topics):
    out = []
    for t in (topics or [])[:_MAX_TOPICS]:
        t = re.sub(r"\s+", "", str(t or ""))[:_TOPIC_LEN]
        if t:
            out.append(t)
    return out


class RelationshipStore:
    """relationship.json 读写 + 关系演化。锁粒度与 persona_state 一致
    （实例级 RLock；定量 worker 与主循环都会进来）。"""

    def __init__(self, path):
        self.path = path
        self._lock = threading.RLock()
        self._data = {"chats": {}}
        self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("chats"), dict):
                self._data = data
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning(f"[关系层] 读取失败（按空库起步）: {e}")

    def _save_unlocked(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def _raw(self, chat_key):
        rec = self._data["chats"].get(chat_key)
        if not isinstance(rec, dict):
            rec = {}
        return rec

    def get(self, chat_key):
        """取规整后的关系记录（含惰性衰减；文件不落盘——衰减在下一次写时
        顺带固化）。无记录返回 None（注入侧按「还没开始聊」处理）。"""
        with self._lock:
            rec = self._raw(chat_key)
            if not rec:
                return None
            score = int(rec.get("score") or 0)
            last = float(rec.get("last_user_at") or 0)
            if last:
                idle_days = max(0.0, (time.time() - last) / 86400)
                score = max(0, score - int(idle_days) * DECAY_PER_DAY)
            return {
                "score": score,
                "level": level_of(score),
                "topics": _clean_topics(rec.get("topics")),
                "tone": str(rec.get("tone") or "")[:_TONE_LEN],
                "msg_count": int(rec.get("msg_count") or 0),
                "last_user_at": last,
                "updated_at": float(rec.get("updated_at") or 0),
            }

    def bump(self, chat_key, delta=1):
        """主循环记历史时调用：用户每来一条消息 +1 分（衰减在 get 里算）。"""
        with self._lock:
            rec = self._raw(chat_key)
            now = time.time()
            score = int(rec.get("score") or 0)
            last = float(rec.get("last_user_at") or 0)
            if last:
                idle_days = max(0.0, (now - last) / 86400)
                score = max(0, score - int(idle_days) * DECAY_PER_DAY)
            rec["score"] = score + max(0, int(delta))
            rec["msg_count"] = int(rec.get("msg_count") or 0) + 1
            rec["last_user_at"] = now
            old_lv = level_of(score)
            new_lv = level_of(rec["score"])
            rec["updated_at"] = now
            self._data["chats"][chat_key] = rec
            self._save_unlocked()
            if new_lv > old_lv:
                logger.info(f"[关系层] {chat_key!r} 升档："
                            f"{level_label(old_lv)} → {level_label(new_lv)}"
                            f"（score={rec['score']}）")
            return new_lv

    def apply_eval(self, chat_key, topics, tone):
        """定量调用产出的话题偏好/基调落盘（None/空 = 保持原值）。"""
        topics = _clean_topics(topics)
        tone = str(tone or "").strip()[:_TONE_LEN]
        with self._lock:
            rec = self._raw(chat_key)
            changed = False
            if topics and topics != _clean_topics(rec.get("topics")):
                rec["topics"] = topics
                changed = True
            if tone and tone != str(rec.get("tone") or ""):
                rec["tone"] = tone
                changed = True
            if changed:
                rec["updated_at"] = time.time()
                self._data["chats"][chat_key] = rec
                self._save_unlocked()
            return changed


def _store(bot):
    """按 bot.memory_file 现值取/建 store（与 persona_state 同目录）。"""
    base = os.path.dirname(os.path.abspath(bot.memory_file)) or "."
    path = os.path.join(base, "relationship.json")
    inst = getattr(bot, "_relationship_store_inst", None)
    if inst is None or inst.path != path:
        inst = RelationshipStore(path)
        bot._relationship_store_inst = inst
    return inst


def bump_for(bot, chat_id):
    """_add_history 钩子：关系层开启时给用户消息 +1 分。失败静默。
    会话键与 memory 同一归一化口径（memory_key）——OCR 引号/空格差异
    不会把同一会话的关系记成两份。"""
    if not getattr(bot, "relationship_enabled", False) or not chat_id:
        return
    try:
        _store(bot).bump(memory_key(chat_id))
    except Exception as e:
        logger.debug(f"[关系层] 记分失败: {e}")


def apply_eval_for(bot, chat_id, topics, tone):
    """定量调用产出的话题/基调落盘（schedule_eval 搭乘入口）。失败静默。"""
    if not getattr(bot, "relationship_enabled", False) or not chat_id:
        return
    try:
        _store(bot).apply_eval(memory_key(chat_id), topics, tone)
    except Exception as e:
        logger.debug(f"[关系层] 定量产出落盘失败: {e}")


def record_sig(view):
    """注入签名：档位/话题/基调任一变化 = 长文案要换。分数不变签名（分数
    只驱动档位）。"""
    return "|".join((
        str(view["level"]),
        "、".join(view["topics"]),
        view["tone"],
    ))


def block_text(view):
    """注入正文（尾区长文案）。签名没变时调用方只注 short_marker。"""
    lines = []
    lv = view["level"]
    if lv == 0:
        lines.append("关系背景：你们认识不久，语气保持友好客气、慢热试探，"
                     "玩笑点到为止，不主动套近乎。")
    elif lv == 1:
        lines.append("关系背景：你们认识有一段时间了，可以自然闲聊、偶尔"
                     "开玩笑，但还算不上深交。")
    elif lv == 2:
        lines.append("关系背景：你们已经很熟了，是常聊的朋友，语气放松"
                     "随意，可以互相打趣。")
    else:
        lines.append("关系背景：你们是无话不谈的老朋友，语气随意亲昵、"
                     "可以互损开玩笑，像老友一样自然。")
    if view["topics"]:
        lines.append(f"你们最近常聊：{'、'.join(view['topics'])}。"
                     "接话时可以自然带起，但别每句都绕回去。")
    if view["tone"]:
        lines.append(f"近期相处基调：{view['tone']}。")
    return "\n".join(lines)


def short_marker(view):
    """签名未变时的短标记（一行，缓存友好）。"""
    return f"[关系：{level_label(view['level'])}]"


def build_block(bot, chat_id):
    """call_vision_api 尾区注入入口。返回 (sig, long_text, short_text)——
    long/short 都为空串表示没有可注入内容（无记录且还没聊起来）。调用方
    按签名决定注长文案还是短标记。"""
    if not getattr(bot, "relationship_enabled", False) or not chat_id:
        return "", "", ""
    try:
        view = _store(bot).get(memory_key(chat_id))
    except Exception as e:
        logger.debug(f"[关系层] 读取失败: {e}")
        return "", "", ""
    if view is None:
        return "", "", ""
    return record_sig(view), block_text(view), short_marker(view)


# 定量调用搭乘段（persona_state.schedule_eval 拼在 PERSONA_EVAL_PROMPT 后，
# 同一次调用顺带产出话题/基调，不新增 API 成本——用户定案的成本口径）
REL_EVAL_SUFFIX = (
    "另外，在同一个 JSON 对象里多给两个字段："
    '"rel_topics": ["话题一", "话题二"], '
    '"rel_tone": "一句话概括你们近期的相处基调（如「互相吐槽」「聊得很投入」），'
    '没有明显基调就给空字符串"。'
)


def parse_rel_json(raw):
    """从定量输出 JSON 里取 rel_topics / rel_tone。返回 (topics, tone)，
    任何异常返回 ([], "")。"""
    if not raw:
        return [], ""
    try:
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "",
                      str(raw).strip(), flags=re.S)
        m = re.search(r"\{.*\}", text, flags=re.S)
        if not m:
            return [], ""
        data = json.loads(m.group(0))
    except (ValueError, TypeError):
        return [], ""
    if not isinstance(data, dict):
        return [], ""
    topics = data.get("rel_topics")
    topics = [str(t).strip() for t in (topics or []) if str(t).strip()] \
        if isinstance(topics, list) else []
    tone = str(data.get("rel_tone") or "").strip()
    return topics, tone
