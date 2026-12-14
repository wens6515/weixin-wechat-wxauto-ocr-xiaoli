# -*- coding: utf-8 -*-
"""扩展工具框架：让小漓「能干什么」可插拔（3.6.0）。

ext_tools/ 目录下一个工具一个 JSON manifest：

{
  "name": "query_grade",           # 小写字母/数字/下划线；实际工具名自动加 ext_ 前缀
  "description": "查询教务系统成绩",  # 模型看到的能力描述（写得越准调用越准）
  "kind": "query",                 # query=结果回填给模型继续答 / action=执行后回执
  "params": {                      # 简化参数表：参数名 → {type, description, required}
    "student_id": {"type": "string", "description": "学号", "required": true}
  },
  "exec": {                        # 二选一
    "type": "http",
    "url": "https://example.com/api/grade/{{student_id}}",
    "method": "GET",               # GET / POST（默认 GET）
    "headers": {"Authorization": "Bearer ${secrets.grade_key}"},
    "query": {"year": "{{year}}"}, # 追加 URL query，值可 {{param}} / ${secrets.x}
    "body": {"id": "{{student_id}}"}  # POST 时的 JSON 体，占位符同上
  }
}
或
  "exec": {"type": "script", "script": "grade.py"}
  # ext_tools 目录内的 .py：参数 JSON 从 stdin 进，stdout 即工具结果
  # （UTF-8 文本；超长按 output_cap 截断）

安全边界（fail-closed）：
- 工具名强制 ext_ 前缀（永不与内置工具撞名），声明集里重名去重
- script 只允许 ext_tools 目录内的 .py（resolve 校验防路径逃逸），subprocess
  不走 shell、参数经 stdin JSON 传递（不进命令行，无注入面）
- ${secrets.*} 引用 config ext_secrets（DPAPI 加密落盘，webbridge 写入侧加密）
  运行时才解密，解密失败按缺参处理；密钥值永不进日志
- timeout / output_cap 硬上限；HTTP 非 2xx、超时、脚本非零退出 → 结构化错误
  文本回给模型（如实转告），本模块绝不抛异常打断回复链路
- 占位符引用了不存在的参数/密钥 → 该工具加载后执行时报错文本，不静默吞
"""
from __future__ import annotations

import json
import locale
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request

logger = logging.getLogger("xiaoli")

# 工具实际名 = "ext_" + manifest.name；前缀让模型侧命名空间与内置工具隔离
TOOL_PREFIX = "ext_"
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,31}$")
_KINDS = ("query", "action")
_PARAM_TYPES = ("string", "number", "boolean")
# 硬上限：单工具执行超时 / 输出字符上限（manifest 可调小，不可调大）
_MAX_TIMEOUT_S = 60
_MAX_OUTPUT_CAP = 8000
_DEFAULT_TIMEOUT_S = 15
_DEFAULT_OUTPUT_CAP = 2000
_MAX_PARAMS = 10
_MAX_DESC = 300


def default_ext_tools_dir():
    """扩展工具目录默认位置：应用基目录下 ext_tools/（与表情包库同一发现
    模式；打包态基目录 = exe 所在目录，源码态 = xiaoli_desktop）。"""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "ext_tools")


class ExtToolSpec:
    """一个通过校验的扩展工具定义（manifest 的规整形态）。"""

    __slots__ = ("name", "description", "kind", "params", "exec",
                 "timeout_s", "output_cap", "enabled", "source")

    def __init__(self, name, description, kind, params, exec_,
                 timeout_s, output_cap, enabled=True, source=""):
        self.name = name              # manifest 里的裸名（不含前缀）
        self.description = description
        self.kind = kind              # query / action
        self.params = params          # {参数名: {type, description, required}}
        self.exec = exec_
        self.timeout_s = timeout_s
        self.output_cap = output_cap
        self.enabled = enabled        # manifest enabled 位（管理页启停）
        self.source = source          # manifest 文件路径（管理页展示/编辑定位）

    @property
    def tool_name(self):
        """模型侧工具名（带 ext_ 前缀）。"""
        return TOOL_PREFIX + self.name


def parse_manifest(data, source=""):
    """manifest dict → ExtToolSpec；不合法返回 (None, 错误说明)。

    校验从严：宁可拒载单个工具（管理页可见错误），不让坏 manifest 打进
    每轮请求的工具声明里。"""
    if not isinstance(data, dict):
        return None, "manifest 不是 JSON 对象"
    name = str(data.get("name") or "").strip()
    if not _NAME_RE.match(name):
        return None, (f"name {name!r} 不合法（小写字母开头，3~32 位"
                      "小写字母/数字/下划线）")
    desc = str(data.get("description") or "").strip()
    if not desc:
        return None, "description 不能为空（模型靠它决定何时调用）"
    if len(desc) > _MAX_DESC:
        return None, f"description 超过 {_MAX_DESC} 字（会吃每轮 token，请精简）"
    kind = str(data.get("kind") or "query").strip().lower()
    if kind not in _KINDS:
        return None, f"kind 只能是 {_KINDS}"
    raw_params = data.get("params") or {}
    if not isinstance(raw_params, dict):
        return None, "params 必须是对象"
    if len(raw_params) > _MAX_PARAMS:
        return None, f"params 超过 {_MAX_PARAMS} 个"
    params = {}
    for pname, pdef in raw_params.items():
        if not isinstance(pname, str) or not pname.strip():
            return None, "params 的键必须是参数名"
        pdef = pdef if isinstance(pdef, dict) else {}
        ptype = str(pdef.get("type") or "string").lower()
        if ptype not in _PARAM_TYPES:
            ptype = "string"
        params[pname.strip()] = {
            "type": ptype,
            "description": str(pdef.get("description") or "").strip(),
            "required": bool(pdef.get("required", False)),
        }
    exec_ = data.get("exec")
    if not isinstance(exec_, dict):
        return None, "exec 必须是对象（http 或 script 执行器）"
    etype = str(exec_.get("type") or "").strip().lower()
    if etype not in ("http", "script"):
        return None, "exec.type 只能是 http 或 script"
    if etype == "http":
        if not str(exec_.get("url") or "").strip():
            return None, "http 执行器缺 url"
    else:
        if not str(exec_.get("script") or "").strip():
            return None, "script 执行器缺 script（目录内 .py 文件名）"
    try:
        timeout_s = float(exec_.get("timeout_s", _DEFAULT_TIMEOUT_S))
    except (TypeError, ValueError):
        timeout_s = _DEFAULT_TIMEOUT_S
    timeout_s = max(1.0, min(_MAX_TIMEOUT_S, timeout_s))
    try:
        output_cap = int(exec_.get("output_cap", _DEFAULT_OUTPUT_CAP))
    except (TypeError, ValueError):
        output_cap = _DEFAULT_OUTPUT_CAP
    output_cap = max(200, min(_MAX_OUTPUT_CAP, output_cap))
    enabled = data.get("enabled", True)
    enabled = True if enabled is None else bool(enabled)
    return ExtToolSpec(name, desc, kind, params, exec_, timeout_s,
                       output_cap, enabled=enabled, source=source), None


def load_ext_tools(directory):
    """扫描目录载入全部 manifest。返回 (specs, errors)——单个文件坏了不影响
    其它工具；errors 是给管理页看的「文件: 原因」行。"""
    specs, errors = [], []
    if not os.path.isdir(directory):
        return specs, errors
    seen = set()
    for fname in sorted(os.listdir(directory)):
        if not fname.lower().endswith(".json"):
            continue
        path = os.path.join(directory, fname)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            errors.append(f"{fname}: 读取/解析失败（{e}）")
            continue
        spec, err = parse_manifest(data, source=path)
        if err:
            errors.append(f"{fname}: {err}")
            continue
        if spec.tool_name in seen:
            errors.append(f"{fname}: 工具名 {spec.tool_name} 重复，跳过")
            continue
        seen.add(spec.tool_name)
        specs.append(spec)
    return specs, errors


def tool_schema(spec):
    """ExtToolSpec → OpenAI function 工具声明（与 _vision_tools 同构）。"""
    props = {}
    for pname, pdef in spec.params.items():
        props[pname] = {"type": pdef["type"]}
        if pdef["description"]:
            props[pname]["description"] = pdef["description"]
    required = [p for p, d in spec.params.items() if d["required"]]
    return {
        "type": "function",
        "function": {
            "name": spec.tool_name,
            "description": spec.description,
            "parameters": {
                "type": "object",
                "properties": props,
                "required": required,
            },
        },
    }


_SECRET_RE = re.compile(r"\$\{secrets\.([A-Za-z0-9_]+)\}")
_PARAM_RE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")


def _coerce(value, ptype):
    """按参数表把 JSON 传来的值规整成模板替换用的标量。

    整串占位符替换用（保型）：number/boolean 保持原始类型，string 转字符串。
    字符串内插值场景由调用方再 str() 一层。"""
    if value is None:
        return ""
    if ptype == "number":
        try:
            f = float(value)
            return int(f) if f == int(f) else f
        except (TypeError, ValueError):
            return str(value)
    if ptype == "boolean":
        return value in (True, "true", "True", 1, "1")
    return str(value)


def substitute(node, params, secrets):
    """深遍历替换占位符：{{param}} ← 参数值，${secrets.x} ← 密钥。

    整串就是一个占位符时保留参数原始类型（JSON 体里数字/布尔不再变字符串）；
    混在文本里则按字符串拼接。返回 (替换后的节点, 缺失项列表)。"""
    missing = []

    def _scalar(text):
        # ${secrets.x} 先换（密钥值不再参与 {{}} 替换）
        def _sec(m):
            key = m.group(1)
            if key in secrets and str(secrets.get(key) or ""):
                return str(secrets[key])
            missing.append(f"secrets.{key}")
            return ""
        text = _SECRET_RE.sub(_sec, text)
        whole = _PARAM_RE.fullmatch(text.strip())
        if whole:
            pname = whole.group(1)
            if pname not in params:
                missing.append(pname)
                return ""
            return _coerce(params[pname],
                           (params.get("_types") or {}).get(pname, "string"))
        return _PARAM_RE.sub(
            lambda m: str(_coerce(params.get(m.group(1)), "string"))
            if m.group(1) in params else (missing.append(m.group(1)) or ""),
            text)

    if isinstance(node, str):
        return _scalar(node), missing
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            out[k], m2 = substitute(v, params, secrets)
            missing.extend(m2)
        return out, missing
    if isinstance(node, list):
        out = []
        for v in node:
            nv, m2 = substitute(v, params, secrets)
            out.append(nv)
            missing.extend(m2)
        return out, missing
    return node, missing


def _apply_param_types(params, spec):
    """给 substitute 附带类型表（整串占位符保型用）。"""
    return dict(params, _types={k: v["type"] for k, v in spec.params.items()})


def _cap(text, cap):
    text = str(text or "")
    if len(text) <= cap:
        return text
    return text[:cap] + f"\n…（输出超过 {cap} 字已截断）"


def run_http(spec, params, secrets, proxy=""):
    """HTTP 执行器：非 2xx / 超时 / 占位符缺失都返回错误文本（不抛）。"""
    exec_ = spec.exec
    typed = _apply_param_types(params, spec)
    url, m1 = substitute(str(exec_.get("url") or ""), typed, secrets)
    headers, m2 = substitute(dict(exec_.get("headers") or {}), typed, secrets)
    query, m3 = substitute(dict(exec_.get("query") or {}), typed, secrets)
    body, m4 = substitute(exec_.get("body"), typed, secrets)
    miss = [x for x in (m1 + m2 + m3 + m4) if x]
    if miss:
        return f"执行失败：缺少参数/密钥 {sorted(set(miss))}"
    scheme = urllib.parse.urlparse(url).scheme.lower()
    if query and scheme in ("http", "https"):
        sep = "&" if urllib.parse.urlparse(url).query else "?"
        url = url + sep + urllib.parse.urlencode(
            {k: v for k, v in query.items() if v != ""})
    method = str(exec_.get("method") or "GET").upper()
    data = None
    if method == "POST":
        data = json.dumps(body if body is not None else {},
                          ensure_ascii=False).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={str(k): str(v)
                                          for k, v in headers.items()})
    try:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler(
                {"http": proxy, "https": proxy} if proxy else {}))
        with opener.open(req, timeout=spec.timeout_s) as resp:
            raw = resp.read(spec.output_cap * 4 + 1)
            status = getattr(resp, "status", 200) or 200
    except Exception as e:
        return f"执行失败：{type(e).__name__}: {e}"
    text = raw.decode("utf-8", "replace")
    if status >= 400:
        return f"执行失败：HTTP {status}\n{_cap(text, spec.output_cap)}"
    return _cap(text, spec.output_cap)


def resolve_script_path(spec, tools_dir):
    """script 执行器白名单解析：只允许 ext_tools 目录内的 .py（防路径逃逸）。"""
    rel = str((spec.exec or {}).get("script") or "").strip()
    base = os.path.abspath(tools_dir or default_ext_tools_dir())
    path = os.path.abspath(os.path.join(base, rel))
    if not path.startswith(base + os.sep):
        return None
    if not rel.lower().endswith(".py") or not os.path.isfile(path):
        return None
    return path


def script_interpreter():
    """返回运行扩展脚本的解释器命令前缀（list）；找不到返回 None。

    源码态直接用当前解释器（venv python）。打包态 sys.executable 是小漓.exe
    本身——不能拿它跑脚本（会二次拉起应用而不是执行脚本），按优先级找真正的
    Python：
      1. 环境变量 XIAOLI_EXT_PYTHON 指定的解释器路径
      2. exe 同级 / runtime/ / _internal/ 下随包分发的 python.exe
      3. PATH 里的 py 启动器（py -3）或 python.exe（跳过 WindowsApps 商店桩）
    """
    if not getattr(sys, "frozen", False):
        return [sys.executable]
    env_py = str(os.environ.get("XIAOLI_EXT_PYTHON") or "").strip().strip('"')
    if env_py and os.path.isfile(env_py):
        return [env_py]
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    for cand in (os.path.join(exe_dir, "python.exe"),
                 os.path.join(exe_dir, "runtime", "python.exe"),
                 os.path.join(exe_dir, "_internal", "python.exe")):
        if os.path.isfile(cand):
            return [cand]
    for name, prefix in (("py", ["-3"]), ("python", [])):
        found = shutil.which(name)
        if found and "windowsapps" not in found.lower():
            return [found] + prefix
    return None


def _decode_child(data):
    """子进程输出解码：UTF-8 优先（run_script 用 PYTHONUTF8 强制），坏字节按
    系统默认编码兜底。"""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode(locale.getpreferredencoding(False) or "utf-8",
                           "replace")


def run_script(spec, params, tools_dir):
    """脚本执行器：stdin JSON 进 / stdout 文本出，不走 shell、不带超时豁免。

    子进程强制 UTF-8 模式（PYTHONUTF8=1 + PYTHONIOENCODING=utf-8）：否则
    Windows 管道默认走系统 ANSI 代码页（GBK），父进程按 UTF-8 解码时中文全成
    乱码（现有单测 test_nonzero_exit_reports_stderr 就栽在这）。"""
    path = resolve_script_path(spec, tools_dir)
    if path is None:
        return "执行失败：script 必须是 ext_tools 目录内存在的 .py 文件"
    interp = script_interpreter()
    if not interp:
        return ("执行失败：当前打包环境未找到可用的 Python 解释器"
                "（请随包分发 python.exe，或设置环境变量 XIAOLI_EXT_PYTHON）")
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            interp + [path],
            input=json.dumps(params, ensure_ascii=False).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, timeout=spec.timeout_s,
            cwd=os.path.dirname(path), shell=False)
    except subprocess.TimeoutExpired:
        return f"执行失败：脚本超过 {spec.timeout_s:.0f}s 被终止"
    except Exception as e:
        return f"执行失败：{type(e).__name__}: {e}"
    if proc.returncode != 0:
        err = _decode_child(proc.stderr).strip()
        return f"执行失败：脚本退出码 {proc.returncode}\n{_cap(err, 500)}"
    return _cap(_decode_child(proc.stdout).rstrip(), spec.output_cap)


def execute(spec, params, secrets, tools_dir=None, proxy=""):
    """工具执行总入口（call_vision_api 工具循环内调用）。任何异常都折叠成
    错误文本——扩展工具坏了不能打断回复链路。"""
    t0 = time.time()
    try:
        params = params if isinstance(params, dict) else {}
        if spec.exec.get("type") == "http":
            text = run_http(spec, params, secrets or {}, proxy=proxy)
        else:
            text = run_script(spec, params, tools_dir or default_ext_tools_dir())
    except Exception as e:  # 兜底：执行器本身的意外异常
        text = f"执行失败：{type(e).__name__}: {e}"
    logger.info(f"[扩展工具] {spec.tool_name}({params and list(params)}) "
                f"-> {str(text)[:60]} ({time.time() - t0:.1f}s)")
    return text


def validate_params(spec, raw_args):
    """按 manifest 参数表校验模型传参。返回 (params|None, 错误文本|None)
    （口径与 parse_manifest 一致：成功时错误为 None）。"""
    if not isinstance(raw_args, dict):
        return None, "参数必须是对象"
    params = {}
    for pname, pdef in spec.params.items():
        val = raw_args.get(pname)
        if val is None or val == "":
            if pdef["required"]:
                return None, f"缺少必填参数 {pname}"
            continue
        if pdef["type"] == "number":
            try:
                val = float(val) if "." in str(val) else int(val)
            except (TypeError, ValueError):
                return None, f"参数 {pname} 应为数字"
        elif pdef["type"] == "boolean":
            if not isinstance(val, (bool, int, str)):
                return None, f"参数 {pname} 应为布尔"
        else:
            val = str(val)
        params[pname] = val
    return params, None
