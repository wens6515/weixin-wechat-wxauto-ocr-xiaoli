/* 小漓 Web 前端 · 桥封装层。
   pywebview 的 js_api 在页面加载完成后才异步注入——启动时等待桥就绪
   （bridgeReady），等待失败才降级 mock（浏览器开发预览）。
   mock 模式必须挂醒目横幅：假数据混进真窗口 = 严重误导（历史事故）。
   远程面板模式（REMOTE）：页面经 http(s):// 打开（远程面板服务），方法
   调用走 POST /api/<名>，推送事件走 SSE /events → window.__push——与
   pywebview 通道进同一个处理面，页面零分叉。 */
"use strict";

let IS_REAL = false;   // 由 app.js 启动流程在 bridgeReady 后赋值

/* ---------- 远程面板模式（由远程服务在页面里注入标记） ----------
   不能用 location.protocol 判断：pywebview 加载本地文件时也会自建随机端口
   的 HTTP 服务，本地窗口同样是 http:，只看协议会把本地窗口误判成远程
   （API 全打去 /api/* 拿到 index.html → JSON 解析失败）。只有 remote_server
   发出的页面带 window.__XL_REMOTE__。 */
const REMOTE = !!window.__XL_REMOTE__;
let REMOTE_TOKEN = new URLSearchParams(location.search).get("t")
  || localStorage.getItem("xl_remote_token") || "";
let remoteES = null;

function connectRemoteEvents() {
  /* SSE 订阅（token 变更后重连：旧 EventSource 关掉换新 URL）。断线由
     浏览器自动重连，无需手动兜底。 */
  if (remoteES) remoteES.close();
  remoteES = new EventSource("/events?t=" + encodeURIComponent(REMOTE_TOKEN));
  remoteES.addEventListener("push", (e) => {
    try {
      const m = JSON.parse(e.data);
      window.__push(m.evt, m.payload || {});
    } catch (err) { console.error(err); }
  });
}

async function remoteCall(name, args) {
  const resp = await fetch("/api/" + encodeURIComponent(name), {
    method: "POST",
    headers: { "Content-Type": "application/json",
               "X-Auth-Token": REMOTE_TOKEN },
    body: JSON.stringify({ args }),
  });
  if (resp.status === 401) {
    const t = prompt("请输入远程访问令牌（小漓设置页「远程面板」可查看/重置）");
    if (t && t.trim()) {
      REMOTE_TOKEN = t.trim();
      localStorage.setItem("xl_remote_token", REMOTE_TOKEN);
      connectRemoteEvents();
      return remoteCall(name, args);
    }
    return { ok: false, error: "未授权：需要访问令牌" };
  }
  return resp.json();
}

/* ---------- 等待 pywebview 桥注入（官方 pywebviewready 事件 + 轮询兜底） ---------- */
const bridgeReady = REMOTE
  ? Promise.resolve(true)   // 远程模式无 pywebview，直连即就绪
  : new Promise((resolve) => {
      let settled = false;
      const check = () => {
        if (settled) return true;
        if (window.pywebview && window.pywebview.api &&
            typeof window.pywebview.api.get_status === "function") {
          settled = true;
          IS_REAL = true;
          resolve(true);
          return true;
        }
        return false;
      };
      window.addEventListener("pywebviewready", () => { if (check()) return true; });
      const t0 = Date.now();
      const timer = setInterval(() => {
        if (check() || Date.now() - t0 > 5000) {
          clearInterval(timer);
          if (!settled) { settled = true; IS_REAL = false; resolve(false); }
        }
      }, 60);
    });

if (REMOTE) {
  IS_REAL = true;   // 远程是真后端（不是 mock），横幅逻辑不触发
  connectRemoteEvents();
}

function call(name, ...args) {
  if (REMOTE) {
    return remoteCall(name, args)
      .catch((e) => ({ ok: false, error: String(e) }));
  }
  if (IS_REAL) {
    return Promise.resolve()
      .then(() => window.pywebview.api[name](...args))
      .then((r) => (typeof r === "string" ? JSON.parse(r) : r));
  }
  return Promise.resolve().then(() => {
    const fn = MOCK[name];
    if (!fn) return { ok: false, error: "mock 未实现: " + name };
    return fn(...args);
  });
}

const API = new Proxy({}, {
  get: (_t, name) => (...args) => call(String(name), ...args),
});

/* ---------- 推送事件统一入口（后端 evaluate_js 注入） ---------- */
const PUSH_LISTENERS = [];
window.__push = function (evt, payload) {
  PUSH_LISTENERS.forEach((fn) => {
    try { fn(evt, payload || {}); } catch (e) { console.error(e); }
  });
};
function onPush(fn) { PUSH_LISTENERS.push(fn); }

/* ============================================================
   Mock 数据源（桥等待失败的降级演示，数据全部虚构）
   ============================================================ */
const MOCK = (() => {
  const now = () => Date.now() / 1000;
  const state = {
    engine: "running", paused: false,
    cfgUI: { theme: "abyss", follow_system: false, wallpaper_path: "assets/wallpaper.jpg",
             card_opacity: null, panel_opacity: null, wall_opacity: null, blur_level: null,
             font_scale: "medium" },
    misc: { memory_deep_enabled: true, memory_compress_enabled: false,
            memory_keep_recent: 30, memory_compress_batch: 30, memory_important_max: 20,
            memory_compress_model: "", file_storage_path: "C:\\演示\\Documents\\xwechat_files",
            tasks_dir: "D:\\演示\\wxauto", tianshu_workdir: "D:\\演示",
            web_proxy: "", first_prompt_path: "", bot_nickname: "小漓", start_paused: true,
            overlay_enabled: true, overlay_foreground_only: true,
            web_search_backend: "local",
            web_search_enabled: true, task_enabled: false, state_watch_enabled: false,
            model_trigger_manage: "off", sticker_mode: "off",
            tool_reply_mode: "compat", tool_reply_retry: true,
            segment_wait_enabled: true, segment_wait_seconds: 2,
            segment_jitter_enabled: false, segment_jitter_min: 1.5, segment_jitter_max: 3,
            tianshu_guided: false,
            persona_state_enabled: false,
            relationship_enabled: false,
            quiet_hours_enabled: false, quiet_hours_start: "00:00",
            quiet_hours_end: "07:00",
            ext_tools_enabled: false,
            media_wait_mode: "fixed", media_wait_seconds: 10,
            media_wait_quiet_seconds: 5,
            followup_enabled: false, followup_delay_min: 45,
            followup_delay_max: 90, followup_cooldown_minutes: 120,
            followup_daily_max: 10, followup_private_only: true,
            daily_cost_limit_enabled: false, daily_cost_limit: 10 },
    voice: { voice_mode: "off", tts_endpoint: "http://演示:9880/tts",
             tts_timeout_seconds: 120, voice_max_seconds: 55,
             voice_profiles: [{ id: "p-demo", name: "演示音色",
                                refs: { "通用": { ref_audio_path: "演示/base.wav", prompt_text: "你好呀" } } }],
             active_voice_profile_id: "p-demo" },
    overrides: {},
    providers: [
      { id: "deepseek", name: "DeepSeek（演示）", base_url: "https://api.deepseek.com/v1",
        api_key: "", models: ["deepseek:deepseek-chat", "deepseek:deepseek-reasoner"] },
    ],
    active_card_id: "xiaoli",
    cards: [
      { id: "xiaoli", name: "小漓（演示卡）", emoji: "🐟", nickname: "小漓",
        system_prompt: "这是演示数据，不是你的真实角色卡。", chat_provider: "deepseek",
        chat_model: "deepseek:deepseek-chat", temperature: 0.7, top_p: 0.9, max_history: 1000 },
    ],
    wallpapers: ["示例壁纸.jpg"],
    memory: {
      "示例会话 · 阿白": { recent: 8, deep: 12, important: 2, index: 3 },
      "示例群聊 · 冒险岛": { recent: 5, deep: 6, important: 1, index: 2 },
    },
    triggers: [
      { id: "t1", kind: "time", chat: "示例会话 · 阿白", content: "（演示）提醒取快递",
        fire_at: now() + 2400, repeat: "once", enabled: true, last_fired: null, missed: false },
    ],
    usage: {
      cards: { today_calls: 0, today_tokens: 0, today_cache: null,
               today_cost: 0, tokens_30d: 0, fail_30d: 0, cost_30d: 0 },
      by_model: [],
      days: ["D-6", "D-5", "D-4", "D-3", "D-2", "D-1", "今天"],
      day_model: {},
    },
    envReport: {
      wechat: { ok: true, detail: "（演示）检测到微信窗口「微信」" },
      scale: { ok: true, detail: "（演示）100% 缩放" },
      tianshu: { ok: true, detail: "（演示）CLI(rivet) ✓" },
      first_prompt: { ok: true, detail: "（演示）内置模板" },
    },
  };

  const LOG_POOL = [
    "（演示日志）真窗口不会看到这行——看到说明后端桥未接通",
    "（演示日志）示例：🤖 → [示例会话]: 收到～",
  ];

  const M = {
    get_status: () => ({ ok: true, state: state.engine, error: null,
      bot_ready: state.engine !== "idle", paused: state.paused,
      version: "演示", trigger_active: 0 }),
    engine_action: (a) => {
      if (a === "initialize") state.engine = "initialized";
      else if (a === "start") { state.engine = "running"; state.paused = false; }
      else if (a === "pause") { state.engine = "paused"; state.paused = true; }
      else if (a === "resume") { state.engine = "running"; state.paused = false; }
      return { ok: true, state: state.engine };
    },
    engine_error_detail: () => ({ ok: true, error: "（演示）未找到微信主窗口（请确认微信已登录并打开）",
      scale: 175, wechat_found: false,
      hints: ["（演示）打开电脑版微信并完成登录，然后点「重试初始化」"] }),
    tail_log: () => ({ ok: true, lines: LOG_POOL }),
    voice_ready: () => ({ ok: true, ready: true, missing: [] }),
    voice_selftest: () => ({ ok: true, started: true }),
    sticker_info: () => ({ ok: true, dir: "D:\\演示\\表情包", count: 2,
      items: [{ file: "生气1.png", desc: "气到冒烟", tags: ["生气"], thumb: "" },
              { file: "开心.gif", desc: "开心到飞起", tags: ["开心"], thumb: "" }] }),
    sticker_set_desc: () => ({ ok: true }),
    sticker_add_files: () => ({ ok: true, added: 0, skipped: 0, canceled: true }),
    sticker_add_folder: () => ({ ok: true, added: 0, skipped: 0, canceled: true }),
    sticker_open_dir: () => ({ ok: true }),
    sticker_preview: () => ({ ok: true, count: 2, tokens: 86,
      text: "（演示）你可以发送表情包（调 send_sticker……）：\n生气1.png｜气到冒烟｜生气\n开心.gif｜开心到飞起｜开心" }),
    sticker_retag: () => {
      setTimeout(() => window.__push("sticker_retag",
        { ok: true, done: 2, total: 2, indexed: 2, message: "打标完成：2/2" }), 500);
      return { ok: true, started: true };
    },
    set_nickname: (v) => ({ ok: true, nickname: (v || "小漓").trim(),
                            card_written: true }),
    tianshu_guide_info: () => ({ ok: true, installed: true,
      detail: "（演示）C:\\npm\\rivet.cmd", window: null, guided: false,
      prompt_text: "（演示）已为您打开天枢 CLI（命令行窗口）。\n\n请在弹出的窗口中完成配置：\n  ① 选择模型\n  ② 输入 API key\n  ③ 按回车确认" }),
    tianshu_guide_open: () => ({ ok: true, detail: "（演示）已启动" }),
    tianshu_guide_finish: () => ({ ok: true }),
    list_tasks: () => ({ ok: true, rows: [], waiting: 0, done: 0, archived: 0,
                         tasks_dir: "D:\\演示\\wxauto" }),
    delete_task: () => ({ ok: true }),
    get_config: () => ({ ok: true, ui: { ...state.cfgUI }, misc: { ...state.misc },
      voice: JSON.parse(JSON.stringify(state.voice)), overrides: JSON.parse(JSON.stringify(state.overrides)),
      active_card_id: state.active_card_id, first_run_needed: false,
      onboarding_done: true,
      docs_url: "https://github.com/wens6515/weixin-wechat-wxauto-ocr-xiaoli/blob/main/docs/使用文档/README.md",
      cfg_path: "C:\\演示\\config.json" }),
    save_config: (patch) => ({ ok: true, applied: Object.keys(patch || {}), bot_hot: [] }),
    ext_tool_list: () => ({ ok: true, dir: "D:\\演示\\ext_tools", tools: [], errors: [],
                            global_enabled: !!state.misc.ext_tools_enabled }),
    ext_tool_save: () => ({ ok: true, file: "demo.json" }),
    ext_tool_toggle: () => ({ ok: true }),
    ext_tool_delete: () => ({ ok: true }),
    ext_tool_test: () => ({ ok: true, output: "（演示模式不真实执行）" }),
    ext_secret_list: () => ({ ok: true, names: [] }),
    ext_secret_set: () => ({ ok: true }),
    list_reply_styles: () => ({ ok: true, styles: [
      { id: "default", name: "默认回复风格", content: "（演示）默认回复风格纪律正文", builtin: true, modified: false },
      { id: "rs_demo0001", name: "演示风格", content: "（演示）自定义回复风格正文" },
    ] }),
    save_reply_style: (s) => ({ ok: true, style: {
      id: (s && s.id) || "rs_demo0001",
      name: (s && s.name) || "演示风格",
      content: (s && s.content) || "" } }),
    reset_default_reply_style: () => ({ ok: true, style: {
      id: "default", name: "默认回复风格",
      content: "（演示）默认回复风格纪律正文", builtin: true, modified: false } }),
    reply_style_usage: () => ({ ok: true, cards: [] }),
    delete_reply_style: () => ({ ok: true }),
    set_theme: (key) => ({ ok: true, theme: key, wallpaper_applied: "" }),
    list_wallpapers: () => ({
      ok: true,
      items: state.wallpapers.map((n) => ({ name: n.replace(/\.[a-z]+$/i, ""), path: n, thumb: "assets/wallpaper.jpg" })),
      custom: null, current: state.cfgUI.wallpaper_path,
      current_resolved: state.cfgUI.wallpaper_path,
      current_data: state.cfgUI.wallpaper_path ? "assets/wallpaper.jpg" : null }),
    set_wallpaper: (p) => { state.cfgUI.wallpaper_path = p; return { ok: true }; },
    wallpaper_data: () => ({ ok: true, path: "assets/wallpaper.jpg", data: "assets/wallpaper.jpg" }),
    import_wallpaper: () => ({ ok: false, error: "演示模式不支持文件对话框" }),
    list_triggers: () => ({
      ok: true,
      rows: (() => {
        const n = Date.now() / 1000;
        const terminalStates = ["已触发", "已错过", "已达成", "已到期", "已失效"];
        return JSON.parse(JSON.stringify(state.triggers)).map((r) => {
          if (r.kind === "condition") {
            r.state_text = r.done ? { met: "已达成", expired: "已到期", dead: "已失效" }[r.done]
              : (r.enabled ? "监视中" : "已暂停");
          } else {
            r.state_text = !r.enabled ? (r.missed ? "已错过" : (r.last_fired ? "已触发" : "已暂停"))
              : ((r.fire_at || 0) <= n ? "触发中" : "待触发");
          }
          r.terminal = terminalStates.includes(r.state_text);
          return r;
        });
      })(),
      active: 0,
    }),
    add_trigger: () => ({ ok: true }), add_condition: () => ({ ok: true }),
    set_trigger_enabled: () => ({ ok: true }), delete_trigger: () => ({ ok: true }),
    list_cards: () => ({ ok: true, cards: JSON.parse(JSON.stringify(state.cards)),
      active_id: state.active_card_id }),
    get_card: (id) => ({ ok: true, card: JSON.parse(JSON.stringify(state.cards.find((c) => c.id === id))) }),
    save_card: (card) => ({ ok: true, card, active_card_id: state.active_card_id }),
    delete_card: () => ({ ok: true }), duplicate_card: () => ({ ok: true }),
    activate_card: () => ({ ok: true, hot_applied: true }),
    export_card: (id) => ({ ok: true, card: state.cards.find((c) => c.id === id) }),
    import_card: () => ({ ok: false, error: "演示模式不支持" }),
    get_providers: () => ({ ok: true, providers: JSON.parse(JSON.stringify(state.providers)) }),
    save_providers: (providers) => ({ ok: true, providers }),
    test_provider: () => ({ ok: true, models: ["demo-model-a"], total: 1 }),
    memory_overview: () => ({
      ok: true,
      rows: Object.entries(state.memory).map(([chat, c]) => ({ chat, ...c, card_name: null })),
    }),
    memory_detail: (chat) => ({ ok: true, chat,
      recent: [...Array(4)].map((_, i) => ({ role: i % 2 ? "assistant" : "user",
        content: `（演示）第 ${4 - i} 条消息`, time: "10-05 12:0" + i })),
      important: [{ content: "（演示）重要记忆示例" }],
      index: [{ kw: ["演示"], mem: "（演示）索引示例" }],
      deep_total: 6, deep: [...Array(3)].map((_, i) => ({ line_no: 10 + i,
        role: i % 2 ? "assistant" : "user", content: `（演示）深层存档第 ${i + 1} 条`, time: "09-2" + i + " 14:00" })),
      deep_matched: 3 }),
    memory_delete: () => ({ ok: true }), memory_clear_chat: () => ({ ok: true }),
    memory_clear_all: () => ({ ok: true }),
    memory_export: (chat, mode) => ({ ok: true, filename: chat + "-记忆." + mode, content: "演示数据" }),
    memory_bind_card: () => ({ ok: true }),
    persona_state_overview: () => {
      const now = Math.floor(Date.now() / 1000);
      return { ok: true, enabled: true, period: "晚上", rows: [
        { chat: "联系人丁", mood: "聊得起劲", energy: 72, energy_raw: 85,
          trigger: "对方刚夸了她", today: 36, ts: now - 110,
          history: [{ energy: 58 }, { energy: 66 }, { energy: 74 }, { energy: 72 }] },
        { chat: "“闲聊”集团", mood: "有点累", energy: 34, energy_raw: 46,
          trigger: "群里刷了一下午", today: 58, ts: now - 900,
          history: [{ energy: 62 }, { energy: 51 }, { energy: 42 }, { energy: 34 }] },
        { chat: "联系人乙", mood: "平静", energy: 63, energy_raw: 68,
          trigger: "", today: 12, ts: now - 3600,
          history: [{ energy: 66 }, { energy: 65 }, { energy: 63 }] },
      ] };
    },
    get_usage: () => ({ ok: true, ...JSON.parse(JSON.stringify(state.usage)),
      budget: { enabled: false, limit: 0, today: 0 } }),
    refresh_balances: () => {
      setTimeout(() => window.__push("balances", { rows: [
        { name: "DeepSeek（演示）", supported: true, ok: false, error: "演示数据，无真实余额" }] }), 500);
      return { ok: true, started: true };
    },
    clear_usage: () => ({ ok: true }),
    overlay_calibrate: () => ({ ok: true, count: 6, scale: 175, window: [1280, 1600] }),
    check_env: () => ({ ok: true, report: JSON.parse(JSON.stringify(state.envReport)) }),
    check_update: () => ({ ok: true, current: "演示", latest: "演示", newer: false, url: "" }),
    install_tianshu: () => ({ ok: true, started: true }),
    send_first_prompt: () => {
      setTimeout(() => window.__push("prompt", { ok: true, message: "（演示）已发送" }), 500);
      return { ok: true, started: true };
    },
    first_run_defaults: () => ({ ok: true, tasks_dir: "", file_storage_path: "",
      memory_file: "memory.json", bot_nickname: "小漓" }),
    save_first_run: () => ({ ok: true }),
    onboarding_status: () => ({ ok: true, onboarding_done: true,
      docs_url: "https://github.com/wens6515/weixin-wechat-wxauto-ocr-xiaoli/blob/main/docs/使用文档/README.md",
      wechat: { ok: true, detail: "（演示）检测到微信窗口「微信」", minimized: false,
                window_found: true },
      scale: { ok: true, detail: "175% ✓" },
      overlay: { enabled: true, foreground_only: true },
      api: { ok: true, detail: "DeepSeek（演示） · deepseek:deepseek-chat" },
      card: { ok: true, id: "xiaoli", name: "小漓（演示卡）", nickname: "小漓" },
      files_dir: { ok: true, detail: "C:\\演示\\xwechat_files" },
      engine: { state: "running", paused: false } }),
    onboarding_complete: () => ({ ok: true }),
    onboarding_reset: () => ({ ok: true }),
    set_tasks_dir: () => ({ ok: true }),
    pick_folder: () => ({ ok: false, error: "演示模式不支持" }),
    pick_file: () => ({ ok: false, error: "演示模式不支持" }),
    open_external: () => ({ ok: true }),
    win_min: () => ({ ok: true }), win_max_toggle: () => ({ ok: true }),
    win_hide: () => ({ ok: true }), quit_app: () => ({ ok: true }),
  };
  // 便于外部填充 day_model（原写法在 IIFE 内自引用 MOCK，TDZ 让整个
  // mock 对象初始化失败——浏览器开发预览全挂，真窗口 IS_REAL 通道不受影响）
  M.usage = state.usage;
  state.usage.day_model = {};
  return M;
})();

/* ---------- mock 降级：醒目横幅 + 模拟日志流（仅在桥等待失败时启用） ---------- */
function enableMock() {
  const banner = document.createElement("div");
  banner.id = "mockBanner";
  banner.innerHTML = "<b>演示模式</b> — 当前界面未连接到小漓后端，所有数据均为<b>虚构示例</b>" +
    "（不是你的真实配置 / 聊天记录 / API Key）。此模式仅供浏览器开发预览。";
  document.body.prepend(banner);
  let li = 0;
  setInterval(() => {
    const pool = MOCK.tail_log().lines;
    window.__push("tick", { state: "running", error: null, paused: false,
      log: [pool[li++ % pool.length]] });
  }, 3400);
}
