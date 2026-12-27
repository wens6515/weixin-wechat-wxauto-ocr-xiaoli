# -*- coding: utf-8 -*-
"""天枢 CLI（rivet / tianshu-tui）非交互封装。

任务桥改为无头执行后不再依赖 CLI 窗口：小漓用 `rivet -p ... --stream-json`
在后台跑任务，并在任务页直接读写天枢的全局配置（RIVET_HOME 下的
config.json + secrets.json）——一律通过 rivet 自己的 CLI 子命令完成，
不手工改它的秘密文件格式：

- 读：`rivet --version` / `rivet config show`（输出已脱敏，key 显示 ***xxxx）
- 写：`rivet config setup / set-key / set-default-model / set-approval`
      `rivet provider add`（自定义 OpenAI 兼容端点）+ `config set-model`
- 更新检查：registry.npmjs.org 最新版对比本机版本
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

import requests

# rivet 内置供应商预设名（provider add 会拒绝这些名字，只能用 config setup）
KNOWN_PRESETS = (
    "deepseek", "kimi", "glm", "claude", "mimo", "mimo-api", "minimax",
    "codex", "ccswitch", "siliconflow", "dashscope", "openrouter", "relay",
)

# 小漓聊天供应商预设 id → 天枢内置供应商名（同厂商不同叫法）；其余走自定义端点
XL_TO_RIVET = {
    "deepseek": "deepseek",
    "zhipu": "glm",
    "qwen": "dashscope",
    "kimi": "kimi",
    "siliconflow": "siliconflow",
    "minimax": "minimax",
    "mimo": "mimo",
}

NPM_LATEST_URL = "https://registry.npmjs.org/tianshu-tui/latest"


def find_rivet():
    """rivet 命令路径（npm 全局安装 tianshu-tui 后可见）；无则 None。"""
    if getattr(sys, "frozen", False):
        # 打包态 PATH 可能不含 npm 全局 bin（用户级安装/Explorer 启动）——
        # 补查 npm 全局前缀（%APPDATA%\\npm）与常见位置
        candidates = []
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            candidates.append(os.path.join(appdata, "npm", "rivet.cmd"))
        for p in candidates:
            if os.path.isfile(p):
                return p
    return shutil.which("rivet") or shutil.which("rivet.cmd")


def _decode(raw):
    """子进程输出解码：utf-8 → gbk → cp936 → replace（中文 Windows 输出多为 GBK）。"""
    raw = raw or b""
    for enc in ("utf-8", "gbk", "cp936"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def run_rivet(args, timeout=25, cwd=None, env=None, rivet=None):
    """跑一条 rivet 子命令（后台无窗口）。返回 {ok, code, out, err}。"""
    exe = rivet or find_rivet()
    if not exe:
        return {"ok": False, "code": None, "out": "", "err": "未找到 rivet 命令（npm install -g tianshu-tui）"}
    try:
        r = subprocess.run(
            [exe] + [str(a) for a in args],
            capture_output=True, timeout=timeout, cwd=cwd, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": None, "out": "", "err": f"命令超时（{timeout}s）：rivet {' '.join(str(a) for a in args[:2])}"}
    except OSError as e:
        return {"ok": False, "code": None, "out": "", "err": f"启动 rivet 失败：{e}"}
    out = _decode(r.stdout)
    err = _decode(r.stderr)
    return {"ok": r.returncode == 0, "code": r.returncode, "out": out, "err": err}


def _short_err(res):
    err = (res.get("err") or "").strip() or (res.get("out") or "").strip()
    return err.splitlines()[-1][:240] if err else f"退出码 {res.get('code')}"


def parse_version(text):
    """从 `tianshu-tui v3.22.0` 之类的输出里取语义化版本号。"""
    m = re.search(r"(\d+(?:\.\d+)+)", str(text or ""))
    return m.group(1) if m else None


def get_version(rivet=None):
    """本机 tianshu-tui 版本号字符串；失败返回 None。"""
    res = run_rivet(["--version"], timeout=20, rivet=rivet)
    if not res.get("ok"):
        return None
    return parse_version(res.get("out") or "")


def config_show(rivet=None):
    """`rivet config show` 的 JSON（密钥已打码）；失败返回 None。"""
    res = run_rivet(["config", "show"], timeout=25, rivet=rivet)
    if not res.get("ok"):
        return None
    text = res.get("out") or ""
    i = text.find("{")
    if i < 0:
        return None
    try:
        import json as _json
        data = _json.loads(text[i:])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _model_rows_from_config(p):
    """从一个 provider 配置取模型清单 → [{"id", "supportsVision"}]。

    运行时真正生效的模型池是 provider.keys[].models（provider-keys.json 由
    天枢 injectProviderKeys 注入，契约模型读 keys 池）；config.json 的
    provider.models 只是副本，可能和运行时对不上（历史 bug：
    `rivet config set-model-vision` 只改副本、运行时无效）。所以优先按
    keys 池合并（同 id 跨 key 去重，任一 key 标了识图即算支持），没有
    keys 时才回退 provider.models。
    """
    pools = []
    keys = p.get("keys")
    if isinstance(keys, list):
        for k in keys:
            if isinstance(k, dict) and isinstance(k.get("models"), list):
                pools.append(k["models"])
    if not pools and isinstance(p.get("models"), list):
        pools.append(p["models"])
    seen = {}
    rows = []
    for pool in pools:
        for m in pool:
            if isinstance(m, dict):
                mid = str(m.get("id") or "").strip()
                vis = bool(m.get("supportsVision"))
            else:
                mid = str(m or "").strip()
                vis = False
            if not mid:
                continue
            if mid in seen:
                if vis:
                    seen[mid]["supportsVision"] = True
                continue
            row = {"id": mid, "supportsVision": vis}
            seen[mid] = row
            rows.append(row)
    return rows


def summarize_config(cfg):
    """config show 原始字典 → 任务页需要的摘要（供应商/模型/Key 状态/默认值/审批档）。

    模型清单取运行时模型池（keys[].models，附 supportsVision 识图能力标记）。
    """
    if not isinstance(cfg, dict):
        return {}
    prov_wrap = cfg.get("provider") or {}
    providers = prov_wrap.get("providers") or {}
    default = str(prov_wrap.get("default") or "")
    rows = []
    if isinstance(providers, dict):
        for name, p in providers.items():
            if not isinstance(p, dict):
                continue
            models = _model_rows_from_config(p)
            api_key = p.get("apiKey")
            key_hint = str(api_key) if isinstance(api_key, str) and api_key else ""
            env_name = str(p.get("apiKeyEnv") or "")
            key_set = bool(key_hint) or bool(env_name and os.environ.get(env_name))
            rows.append({
                "id": str(name),
                "base_url": str(p.get("baseUrl") or ""),
                "models": models,
                "key_set": bool(key_set),
                "key_hint": key_hint,
                "key_env": env_name,
                "is_default": str(name) == default,
            })
    rows.sort(key=lambda r: (not r["is_default"], not r["key_set"], r["id"]))
    agent = cfg.get("agent") or {}
    return {
        "default_provider": default,
        "default_model": str(agent.get("defaultModel") or ""),
        "approval": str(agent.get("approval") or ""),
        "providers": rows,
    }


def _norm_base(url):
    """base URL 归一化：去掉末尾斜杠与 /chat/completions（小漓存的是完整 chat 端点）。"""
    u = str(url or "").strip().rstrip("/")
    low = u.lower()
    for suf in ("/chat/completions",):
        if low.endswith(suf):
            u = u[: -len(suf)].rstrip("/")
            break
    return u


def _resolve_chat_provider(cfg):
    """从小漓配置里解析当前聊天用的供应商：返回 dict 或 None。"""
    cfg = cfg or {}
    providers = cfg.get("providers") or []
    chat_url = _norm_base(cfg.get("ai_api_url") or "")
    chat_key = str(cfg.get("ai_api_key") or "").strip()
    chat_model_full = str(cfg.get("chat_model") or "").strip()
    model_id = chat_model_full.split(":", 1)[1] if ":" in chat_model_full else chat_model_full
    picked = None
    for p in providers:
        if isinstance(p, dict) and chat_url and _norm_base(p.get("base_url")) == chat_url:
            picked = p
            break
    if picked is None and ":" in chat_model_full:
        pid = chat_model_full.split(":", 1)[0]
        picked = next((p for p in providers
                       if isinstance(p, dict) and str(p.get("id") or "") == pid), None)
    if picked is None:
        picked = next((p for p in providers if isinstance(p, dict)
                       and str(p.get("api_key") or "").strip()), None)
    if not picked:
        return {"provider": "", "xiaoli_id": "", "name": "", "base_url": chat_url,
                "api_key": chat_key, "model": model_id, "custom": False}
    pid = str(picked.get("id") or "").strip()
    key = str(picked.get("api_key") or "").strip() or chat_key
    base = _norm_base(picked.get("base_url")) or chat_url
    rivet_name = XL_TO_RIVET.get(pid)
    custom = rivet_name is None
    if custom:
        safe = re.sub(r"[^a-z0-9_-]+", "-", pid.lower()).strip("-") or "xiaoli"
        rivet_name = "xiaoli-" + safe
    return {"provider": rivet_name, "xiaoli_id": pid,
            "name": str(picked.get("name") or pid), "base_url": base,
            "api_key": key, "model": model_id, "custom": bool(custom)}


def chat_config_hint(cfg):
    """给任务页展示的「小漓聊天模型配置」摘要（不含密钥明文）。"""
    info = _resolve_chat_provider(cfg)
    info = dict(info)
    info["available"] = bool(info.get("provider") and info.get("api_key") and info.get("model"))
    info["has_key"] = bool(info.get("api_key"))
    info.pop("api_key", None)
    return info


def apply_provider_config(provider, api_key=None, model=None, base_url=None,
                          custom=False, make_default=True, rivet=None):
    """把「供应商 + Key + 模型」写进天枢全局配置。返回 (ok, detail)。"""
    provider = str(provider or "").strip()
    model = str(model or "").strip()
    base_url = _norm_base(base_url) if base_url else ""
    if not provider:
        return False, "缺少供应商名称"
    show = config_show(rivet=rivet)
    existing = set()
    if show:
        try:
            existing = set(((show.get("provider") or {}).get("providers") or {}).keys())
        except AttributeError:
            existing = set()
    builtin = provider in KNOWN_PRESETS or provider in existing
    if builtin and not custom:
        args = ["config", "setup", provider]
        if api_key:
            args += ["--key", api_key]
        if base_url:
            args += ["--url", base_url]
        if model:
            args += ["--model", model]
        if make_default:
            args.append("--default")
        res = run_rivet(args, timeout=40, rivet=rivet)
        if not res.get("ok"):
            return False, f"配置供应商失败：{_short_err(res)}"
    else:
        if provider in existing:
            # 已存在的自定义供应商：增量更新（不重建，保住已存 Key 与模型）——
            # `provider add` 遇已存在会直接报错
            if api_key:
                res = run_rivet(["config", "set-key", provider, api_key],
                                timeout=30, rivet=rivet)
                if not res.get("ok"):
                    return False, f"设置 API Key 失败：{_short_err(res)}"
            if base_url:
                res = run_rivet(["config", "set-url", provider, base_url],
                                timeout=30, rivet=rivet)
                if not res.get("ok"):
                    return False, f"设置端点地址失败：{_short_err(res)}"
        else:
            if not base_url:
                return False, "自定义供应商需要填写端点地址（OpenAI 兼容，如 https://.../v1）"
            args = ["provider", "add", provider, "--base-url", base_url, "--no-probe"]
            if api_key:
                args += ["--api-key", api_key]
            if make_default:
                args.append("--default")
            res = run_rivet(args, timeout=40, rivet=rivet)
            if not res.get("ok"):
                return False, f"添加自定义供应商失败：{_short_err(res)}"
    if model:
        # 自定义/非预设模型：set-model 显式给上下文与输出上限（set-model 是插入或更新）
        if not builtin or custom:
            res = run_rivet(["config", "set-model", provider, model, "128000", "64000"],
                            timeout=30, rivet=rivet)
            if not res.get("ok"):
                return False, f"设置模型失败：{_short_err(res)}"
        if make_default:
            res = run_rivet(["config", "set-default-model", f"{provider}:{model}"],
                            timeout=30, rivet=rivet)
            if not res.get("ok"):
                return False, f"设置默认模型失败：{_short_err(res)}"
    return True, f"{provider} · {model}" if model else provider


def configure_from_chat(cfg, rivet=None):
    """一键使用小漓当前聊天供应商/Key/模型配置天枢。返回 (ok, detail)。"""
    info = _resolve_chat_provider(cfg)
    if not info.get("provider") or not info.get("api_key"):
        return False, "小漓的聊天模型还没配置 API Key（请先到「模型」页填写）"
    if not info.get("model"):
        return False, "小漓的聊天模型还没选择模型（请先到「模型」页选择）"
    ok, detail = apply_provider_config(
        info["provider"], api_key=info["api_key"], model=info["model"],
        base_url=info.get("base_url"), custom=bool(info.get("custom")), rivet=rivet)
    if not ok:
        return False, detail
    return True, (f"已使用小漓聊天配置：{info['provider']} · {info['model']}"
                  f"（来自「{info.get('name') or info.get('xiaoli_id')}」）")


def set_approval(mode="dangerously-skip-permissions", rivet=None):
    """设置天枢审批档位（全自动 = 免审批无人值守，沙箱边界仍在）。返回 (ok, detail)。"""
    res = run_rivet(["config", "set-approval", str(mode)], timeout=25, rivet=rivet)
    if res.get("ok"):
        return True, str(mode)
    return False, _short_err(res)


def rivet_home_dir():
    """天枢配置目录（对齐天枢 rivetHome()/userConfigPath()/providerKeysPath()）：
    RIVET_CONFIG_PATH 指向的目录优先，其次 RIVET_HOME；都没设时 Windows 为
    %LOCALAPPDATA%\\.rivet，其它平台 ~/.rivet。"""
    cfg_env = os.environ.get("RIVET_CONFIG_PATH", "").strip()
    if cfg_env:
        return os.path.dirname(os.path.abspath(cfg_env))
    home = os.environ.get("RIVET_HOME", "").strip()
    if home:
        return os.path.abspath(home)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "").strip() or os.path.join(
            os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(base, ".rivet")
    return os.path.join(os.path.expanduser("~"), ".rivet")


def rivet_config_path():
    """天枢 config.json 路径（RIVET_CONFIG_PATH 优先）。"""
    cfg_env = os.environ.get("RIVET_CONFIG_PATH", "").strip()
    if cfg_env:
        return cfg_env
    return os.path.join(rivet_home_dir(), "config.json")


def provider_keys_path():
    """运行时模型/Key 池 provider-keys.json 的路径。"""
    return os.path.join(rivet_home_dir(), "provider-keys.json")


def _read_json_dict(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json_dict(path, data):
    tmp = path + ".xl.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _set_vision_in_models(models, model_id, value):
    """在模型列表里把 id 命中项的 supportsVision 设为 value。返回 (found, changed)。"""
    found = False
    changed = False
    if not isinstance(models, list):
        return found, changed
    for m in models:
        if not isinstance(m, dict) or str(m.get("id") or "") != model_id:
            continue
        found = True
        if m.get("supportsVision") is not value:
            m["supportsVision"] = value
            changed = True
    return found, changed


def set_model_vision(provider, model, supports_vision=True, keys_path=None,
                     config_path=None):
    """把模型的识图能力标记（supportsVision）同步写进天枢两处配置。

    为什么直接写文件而不是跑 `rivet config set-model-vision`：天枢 3.22.0
    的该命令只改 config.json 的 provider.models 副本，运行时真正读的是
    provider-keys.json 里 provider.keys[].models —— saveConfig 会把旧 keys
    写回覆盖，CLI 命令运行时无效。这里同时改：
    - config.json：provider.providers[provider].models[] 对应模型
    - provider-keys.json：providers[provider][].models[] 对应模型（多 key 都改）
    哪一侧文件/条目不存在就跳过该侧（config 侧写入后，下次 loadConfig 的
    migrateProviderToKeys 会把 models 带进 keys）。返回 (ok, detail)。
    """
    provider = str(provider or "").strip()
    model = str(model or "").strip()
    value = bool(supports_vision)
    if not provider or not model:
        return False, "缺少供应商或模型"
    cfg_path = config_path or rivet_config_path()
    pk_path = keys_path or provider_keys_path()
    touched = []
    cfg = _read_json_dict(cfg_path)
    if cfg is not None:
        provs = (cfg.get("provider") or {}).get("providers") or {}
        p = provs.get(provider) if isinstance(provs, dict) else None
        if isinstance(p, dict):
            found, changed = _set_vision_in_models(p.get("models"), model, value)
            if found:
                if changed:
                    try:
                        _write_json_dict(cfg_path, cfg)
                    except OSError as e:
                        return False, f"写 config.json 失败：{e}"
                touched.append("config.json")
    pk = _read_json_dict(pk_path)
    if pk is not None:
        raw = pk.get("providers")
        entries = raw.get(provider) if isinstance(raw, dict) else None
        if isinstance(entries, list):
            found = changed = False
            for entry in entries:
                if isinstance(entry, dict):
                    f, c = _set_vision_in_models(entry.get("models"), model, value)
                    found = found or f
                    changed = changed or c
            if found:
                if changed:
                    try:
                        _write_json_dict(pk_path, pk)
                    except OSError as e:
                        return False, f"写 provider-keys.json 失败：{e}"
                touched.append("provider-keys.json")
    if not touched:
        return False, f"没找到 {provider} · {model} 的配置记录（先保存一次模型配置再试）"
    return True, "已写入 " + " 与 ".join(touched)


def _version_tuple(v):
    try:
        return tuple(int(x) for x in str(v or "").split(".")[:4])
    except ValueError:
        return ()


def check_update(proxy=None, rivet=None, timeout=8):
    """检查天枢 CLI 更新：本机版本 vs npm 最新版。返回 dict（ok/current/latest/newer/error）。"""
    current = get_version(rivet=rivet)
    out = {"ok": True, "installed": bool(current), "current": current or "",
           "latest": "", "newer": False, "error": ""}
    if not current:
        out.update(ok=False, error="未检测到天枢 CLI（rivet）")
        return out
    proxies = None
    if proxy:
        proxies = {"http": proxy, "https": proxy}
    try:
        resp = requests.get(NPM_LATEST_URL, timeout=timeout, proxies=proxies,
                            headers={"Accept": "application/json"})
        if resp.status_code != 200:
            out.update(error=f"npm registry 返回 {resp.status_code}")
            return out
        data = resp.json()
        latest = str(data.get("version") or "").strip()
        if not latest:
            out.update(error="npm registry 未返回版本号")
            return out
        out["latest"] = latest
        out["newer"] = _version_tuple(latest) > _version_tuple(current)
    except Exception as e:
        out.update(error=f"{type(e).__name__}: {e}")
    return out
