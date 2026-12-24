# -*- coding: utf-8 -*-
"""表情包库（stickers 目录 + manifest.json 描述缓存）：文件扫描/清单/搜索/
视觉打标。

库 = 一个目录下的图片文件（png/jpg/jpeg/gif/webp）+ manifest.json（file →
desc/tags）。描述来源三层：
1. 出厂包自带 manifest（用户提供的默认包）；
2. 文件名播种（零 API）：新增文件没有 manifest 条目时，desc 取文件名主干
   （剥《》书名号与结尾编号——默认包的「生气1」「《呜》」命名本身就是好标签），
   目录即刻可用；
3. 视觉打标（一次 API，可选手动触发或发送时懒补）：AI 看图输出
   {tags, desc}，写回 manifest 缓存。

搜索是纯本地关键词匹配（子串命中计分，零 API）。resolve 只接受真实存在于
库中的裸文件名（防路径逃逸）。"""
import base64
import json
import logging
import os
import re
import sys

logger = logging.getLogger("xiaoli")

STICKER_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

# 视觉打标调用参数：思考模型的思考过程也计入 max_tokens——预算给小了会
# 出现 content 为空或 JSON 被截断（打标丢失/半截 JSON 写进描述）。
_DESCRIBE_MAX_TOKENS = 1200
_DESCRIBE_RETRIES = 1   # 输出为空/不完整时重试次数
_MIME_BY_EXT = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp",
}

# 视觉打标提示词（describe_sticker 用；输出 JSON 单对象）
DESCRIBE_PROMPT = (
    "你在给微信表情包建索引。直接输出一个 JSON 对象本身，不要输出代码块标记、"
    "解释或任何其他文字，JSON 必须完整闭合：\n"
    '{"tags": ["情绪或场景标签，2-5 个，如 生气/委屈/猫咪/干饭"], '
    '"desc": "一句话描述这张图适合在什么时候发"}'
)

# catalog 态清单注入的正文（wechat_bot 与设置页「预览注入清单」共用同一
# 构造——预览看到的必须与请求里逐字一致，否则预览失去校准意义）
CATALOG_HEADER = ("你可以发送表情包（调 send_sticker，file 填下面清单里的文件"
                  "名；可以只发表情包不说话，也可以表情包+文字）：")


def catalog_text(lines):
    """清单行 → 注入正文（无行时返回空串，调用方不注入空消息）。"""
    if not lines:
        return ""
    return CATALOG_HEADER + "\n" + "\n".join(lines)


def default_stickers_dir():
    """表情包库默认位置：应用基目录（或其上一级）下的「表情包」/「stickers」。

    与壁纸库同一发现模式：源码态基目录 = xiaoli_desktop（默认包放仓库根，
    即基目录的上一级）；打包态基目录 = exe 所在目录（包内随发行）。"""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for p in (base, os.path.dirname(base)):
        for name in ("表情包", "stickers"):
            d = os.path.join(p, name)
            if os.path.isdir(d):
                return d
    return os.path.join(base, "表情包")


def _stem_desc(fname):
    """文件名播种描述：剥书名号/括号包裹与结尾编号（生气1→生气、
    《呜》→呜、骄傲2《最肥》→骄傲2《最肥》——只剥外围包裹，内部保留）。"""
    stem = os.path.splitext(fname)[0]
    stem = re.sub(r"^[《【\[]+|[》】\]]+$", "", stem)
    stem = re.sub(r"\d+$", "", stem).strip()
    return stem or os.path.splitext(fname)[0]


def _extract_json_object(text):
    """从模型输出中提取首个括号配平的 JSON 对象；找不到完整对象返回 None。"""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
    return None


def parse_sticker_desc(raw):
    """解析打标模型输出。

    输出含 JSON 结构时必须能解析出完整对象——截断/残缺 JSON 抛 ValueError
    （由调用方重试或记为失败），绝不把半截 JSON 当作 desc 写进 manifest；
    完全不含 JSON 的纯文本输出按描述兜底（tags 空）。
    """
    if not raw:
        return {"tags": [], "desc": ""}
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(raw).strip(),
                  flags=re.S).strip()
    if "{" in text or "}" in text:
        obj_text = _extract_json_object(text)
        if obj_text is None:
            raise ValueError("打标输出 JSON 不完整")
        try:
            data = json.loads(obj_text)
        except ValueError as e:
            raise ValueError(f"打标输出 JSON 解析失败: {e}") from e
        if not isinstance(data, dict):
            raise ValueError("打标输出不是 JSON 对象")
        tags = [str(t).strip() for t in (data.get("tags") or [])
                if str(t).strip()]
        desc = str(data.get("desc") or "").strip()
        return {"tags": tags[:5], "desc": desc}
    return {"tags": [], "desc": text[:40]}


def describe_sticker(post_fn, base_url, api_key, model, image_path,
                     retries=_DESCRIBE_RETRIES):
    """视觉打标一次调用（post_fn = LlmClient.post / bot._post_chat_completions
    同签名）。

    思考模型的思考 token 也计入 max_tokens：预算给小了会内容为空/JSON 截断，
    所以给足 _DESCRIBE_MAX_TOKENS，并在输出为空/不完整时重试。最终失败抛
    异常由调用方决定（懒补时吞掉、手动打标时上报）。
    """
    ext = os.path.splitext(image_path)[1].lower()
    mime = _MIME_BY_EXT.get(ext, "image/png")
    with open(image_path, "rb") as f:
        url = f"data:{mime};base64," + base64.b64encode(f.read()).decode()
    headers = {"Authorization": f"Bearer {api_key}",
               "Content-Type": "application/json"}
    messages = [
        {"role": "system", "content": DESCRIBE_PROMPT},
        {"role": "user", "content": [
            {"type": "text", "text": "给这个表情包打标签。"},
            {"type": "image_url", "image_url": {"url": url}},
        ]},
    ]
    payload = {"model": model, "messages": messages,
               "max_tokens": _DESCRIBE_MAX_TOKENS, "temperature": 0.2}
    last_err = None
    for attempt in range(max(1, int(retries) + 1)):
        data = post_fn(base_url, headers, payload, 60, label="vision",
                       meta={"kind": "vision", "model": model,
                             "messages": messages})
        raw = (data.get("choices") or [{}])[0].get("message", {}) \
            .get("content", "")
        try:
            d = parse_sticker_desc(raw)
        except ValueError as e:
            last_err = str(e)
            logger.warning(f"[表情包] 打标输出无效（"
                           f"{os.path.basename(image_path)}，"
                           f"第 {attempt + 1} 次）: {e}")
            continue
        if not d.get("desc") or not d.get("tags"):
            last_err = "打标结果缺少描述或标签"
            logger.warning(f"[表情包] 打标结果为空/缺字段（"
                           f"{os.path.basename(image_path)}，"
                           f"第 {attempt + 1} 次）")
            continue
        return d
    raise ValueError(f"打标失败: {last_err or '输出为空'}")


class StickerStore:
    """表情包库读写与搜索。manifest.json 是描述缓存（可删——删了回退文件名
    播种）；文件本身是事实源。"""

    def __init__(self, stickers_dir):
        self.dir = stickers_dir
        self.manifest_path = os.path.join(stickers_dir, "manifest.json")
        self.last_retag_failed = []   # 最近一次 reindex 失败的文件名

    # ---------- 基础读写 ----------

    def _load(self):
        try:
            with open(self.manifest_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, items):
        os.makedirs(self.dir, exist_ok=True)
        tmp = self.manifest_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.manifest_path)

    def list_files(self):
        """库内图片文件名（排序）。目录不存在返回空（库整体不激活）。"""
        try:
            names = sorted(os.listdir(self.dir))
        except OSError:
            return []
        return [n for n in names
                if n.lower().endswith(STICKER_EXTS)
                and os.path.isfile(os.path.join(self.dir, n))]

    def entries(self):
        """全部条目：manifest 已描述的照抄；新文件播种 desc（零 API 即刻
        可用）。文件是事实源——manifest 里的已删文件不出现在结果里。"""
        known = {}
        for it in (self._load().get("items") or []):
            if isinstance(it, dict) and str(it.get("file") or "").strip():
                known[str(it["file"])] = {
                    "file": str(it["file"]),
                    "desc": str(it.get("desc") or "").strip(),
                    "tags": [str(t).strip() for t in (it.get("tags") or [])
                             if str(t).strip()],
                }
        out = []
        for f in self.list_files():
            if f in known:
                out.append(known[f])
            else:
                out.append({"file": f, "desc": _stem_desc(f), "tags": []})
        return out

    def catalog_lines(self):
        """清单注入行：file｜desc｜tags（tags 可空）。"""
        out = []
        for it in self.entries():
            tags = " ".join(it["tags"])
            out.append(f"{it['file']}｜{it['desc']}"
                       + (f"｜{tags}" if tags else ""))
        return out

    def search(self, query, limit=5):
        """关键词搜索：file+desc+tags 拼串后逐关键词子串命中计分，命中数
        降序、文件名升序稳定排序，取前 limit。零命中返回空。"""
        kws = [k for k in re.split(r"[\s,，、]+", str(query or "").strip()) if k]
        if not kws:
            return []
        scored = []
        for it in self.entries():
            hay = (it["file"] + " " + it["desc"] + " " + " ".join(it["tags"])).lower()
            score = sum(1 for k in kws if k.lower() in hay)
            if score:
                scored.append((score, it))
        scored.sort(key=lambda x: (-x[0], x[1]["file"]))
        return [it for _, it in scored[:limit]]

    def resolve(self, fname):
        """文件名 → 绝对路径。安全边界：只接受裸文件名（basename 相等、
        非 manifest.json、扩展名合法），且必须真实存在于库中——模型给的
        任何带路径成分的名字一律拒绝（防路径逃逸）。"""
        name = str(fname or "").strip()
        if not name or os.path.basename(name) != name \
                or name == "manifest.json" \
                or not name.lower().endswith(STICKER_EXTS):
            return None
        path = os.path.join(self.dir, name)
        return path if os.path.isfile(path) else None

    def set_entry(self, fname, desc, tags=None):
        """手动编辑单条描述与标签（设置页表情包管理用）。文件必须真实存在
        于库中；tags 接受 list 或逗号/空白分隔的字符串；desc 留空回退文件名
        播种。返回是否写回。"""
        name = str(fname or "").strip()
        if not name or os.path.basename(name) != name \
                or name not in self.list_files():
            return False
        if isinstance(tags, str):
            tags = re.split(r"[,，、\s]+", tags)
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
        m = self._load()
        items = [dict(x) for x in (m.get("items") or []) if isinstance(x, dict)]
        items = [x for x in items if x.get("file") != name]
        items.append({"file": name,
                      "desc": str(desc or "").strip() or _stem_desc(name),
                      "tags": clean_tags})
        self._save(sorted(items, key=lambda x: str(x.get("file"))))
        return True

    def reindex(self, describe_fn, progress_cb=None):
        """全库视觉打标（设置页「AI 优化标签」按钮）：逐文件调 describe_fn
        （path → {tags, desc}）写回 manifest。

        单文件失败不中断：保留该文件原有的 manifest 条目（没有则回退文件名
        播种），不把失败/残缺输出写进 manifest；失败名单记在
        self.last_retag_failed。progress_cb(done, total) 供前端进度。
        返回 (成功数, 总数)。"""
        files = self.list_files()
        prev = {}
        for it in (self._load().get("items") or []):
            if isinstance(it, dict) and str(it.get("file") or "").strip():
                fname = str(it["file"])
                prev[fname] = {
                    "file": fname,
                    "desc": str(it.get("desc") or "").strip(),
                    "tags": [str(t).strip() for t in (it.get("tags") or [])
                             if str(t).strip()],
                }
        items = []
        ok = 0
        failed = []
        for i, f in enumerate(files, 1):
            try:
                d = describe_fn(os.path.join(self.dir, f))
                if not isinstance(d, dict):
                    raise ValueError("打标返回格式错误")
                desc = str(d.get("desc") or "").strip()
                tags = [str(t).strip() for t in (d.get("tags") or [])
                        if str(t).strip()][:5]
                if not desc or not tags:
                    raise ValueError("打标结果缺少描述或标签")
                it = {"file": f, "desc": desc, "tags": tags}
                ok += 1
            except Exception as e:
                logger.warning(f"[表情包] {f} 打标失败跳过: {e}")
                failed.append(f)
                it = prev.get(f) or {"file": f, "desc": _stem_desc(f),
                                     "tags": []}
            items.append(it)
            if progress_cb is not None:
                try:
                    progress_cb(i, len(files))
                except Exception:
                    pass
        self._save(sorted(items, key=lambda x: str(x.get("file"))))
        self.last_retag_failed = failed
        return ok, len(files)
