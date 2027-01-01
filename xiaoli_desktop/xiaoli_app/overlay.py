# -*- coding: utf-8 -*-
"""操作区域高亮叠加层：淡蓝光晕圆角描边（点击穿透 / 置顶 / 不抢焦点）。

小漓的后台操作全部不可见——PostMessage 定向点击不经过系统光标，WM_CHAR
输入不触发键盘事件，识别走 PrintWindow 后台截图。本模块给「程序正在操作的
区域」加一层纯视觉高亮：读取消息时框出新消息块与标题带，输入发送时框出
整个输入面板与聚焦框，语音 / 清红圈 / 切会话同理。除了观感，它也是区域
标定的可视化自证——跨缩放、换 DPI 后框歪了，一眼就能看出程序认为的工作
位置与大小是否正确。

设计要点：
- 独立 daemon 线程 + Win32 分层窗口：WS_EX_LAYERED | WS_EX_TRANSPARENT |
  WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST，UpdateLayeredWindow
  逐像素 alpha。点击穿透、不抢焦点、不进 Alt-Tab；不激活任何窗口，后台
  点击/输入/识别链路不受影响。
- 识别链路安全：小漓读微信走 PrintWindow(hwnd)，只渲染微信窗口自身内容，
  叠加层是另一个顶层窗口，不会进截图 → OCR / 红圈 / 气泡判据零污染。
- 坐标全用屏幕物理像素（与 visual_win32.window_rect 同口径）；叠加层线程
  创建窗口前把线程 DPI 上下文切到 per-monitor v2。
- 只在阶段活跃期间渲染（淡入 0.1s / 淡出 0.18s，逐帧把透明度烘进预乘
  像素），空闲零开销；渲染失败只吞异常（视觉提示绝不能影响主流程）。

对外 API：show(key, rects, ttl=None, ...) / hide(key) / clear() / shutdown()
rects 为屏幕物理像素 (l, t, r, b) 列表；同一 key 重复 show 会刷新矩形与
过期时间；ttl=None 表示保持到 hide(key)（HOLD_MAX 兜底防泄漏）。
"""
from __future__ import annotations

import contextlib
import ctypes
import logging
import math
import sys
import threading
import time

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

logger = logging.getLogger("xiaoli")

# ---------- 视觉参数 ----------
ACCENT = (79, 179, 255)   # #4FB3FF —— 与项目主题一致的淡蓝
_LINE_ALPHA = 240         # 描边核心不透明度
_GLOW_ALPHA = 130         # 外发光不透明度
_FILL_ALPHA = 14          # 区域内极淡填充（让范围更易辨认）

# ---------- 时序参数（秒） ----------
MIN_TTL = 0.45      # 最短可见时长：瞬间动作也留得住，不闪一下就没
HOLD_MAX = 120.0    # 无 TTL（保持到 hide）的最长兜底
FADE_IN = 0.10
FADE_OUT = 0.18
_FG_RECHECK = 0.12  # 前台判断 / TTL 到期检查间隔
_LOOP_DT = 0.016    # 动画期循环间隔


# ---------- 纯逻辑（可单测，不依赖窗口） ----------

def normalize_rects(rects):
    """过滤非法矩形并规范成 (l, t, r, b) 整型元组列表（屏幕物理像素）。"""
    out = []
    for r in rects or []:
        try:
            l, t, rr, b = (float(v) for v in r)
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in (l, t, rr, b)):
            continue
        l, t, rr, b = int(round(l)), int(round(t)), int(round(rr)), int(round(b))
        if rr - l < 2 or b - t < 2:
            continue
        out.append((l, t, rr, b))
    return out


def union_bbox(rects):
    """矩形并集外接框；空列表返回 None。"""
    if not rects:
        return None
    return (min(r[0] for r in rects), min(r[1] for r in rects),
            max(r[2] for r in rects), max(r[3] for r in rects))


def _clamp_scale(scale) -> float:
    """渲染缩放系数钳制：下限 0.5（100% 档 k≈0.571 不被抬粗）、上限 3.0。"""
    try:
        s = float(scale)
    except (TypeError, ValueError):
        s = 1.0
    return max(0.5, min(3.0, s))


def render_highlight(rects, scale: float = 1.0):
    """把屏幕矩形列表渲染成带光晕的 RGBA 位图。

    返回 (image, ox, oy)：image 左上角对应屏幕坐标 (ox, oy)。
    无有效矩形 / 区域异常过大时返回 (None, 0, 0)。
    """
    rs = normalize_rects(rects)
    box = union_bbox(rs)
    if box is None:
        return None, 0, 0
    l, t, r, b = box
    k = _clamp_scale(scale)
    line = max(2, int(round(2 * k)))
    blur = max(2.0, 5.0 * k)
    pad = int(math.ceil(blur * 3 + line + 2))
    w = (r - l) + pad * 2
    h = (b - t) + pad * 2
    if w <= 0 or h <= 0 or w > 12000 or h > 12000:
        return None, 0, 0
    rad_max = int(round(10 * k))
    stroke = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(stroke)
    for (rl, rt, rr, rb) in rs:
        x1, y1 = rl - l + pad, rt - t + pad
        x2, y2 = rr - l + pad - 1, rb - t + pad - 1
        rad = max(1, min(rad_max, (x2 - x1) // 2, (y2 - y1) // 2))
        d.rounded_rectangle((x1, y1, x2, y2), radius=rad,
                            outline=255, width=line)
    halo = stroke.filter(ImageFilter.GaussianBlur(radius=blur))
    fill = None
    if _FILL_ALPHA > 0:
        fill = Image.new("L", (w, h), 0)
        fd = ImageDraw.Draw(fill)
        for (rl, rt, rr, rb) in rs:
            x1, y1 = rl - l + pad, rt - t + pad
            x2, y2 = rr - l + pad - 1, rb - t + pad - 1
            rad = max(1, min(rad_max, (x2 - x1) // 2, (y2 - y1) // 2))
            fd.rounded_rectangle((x1, y1, x2, y2), radius=rad, fill=255)
    sa = np.asarray(stroke, dtype=np.uint16)
    ha = np.asarray(halo, dtype=np.uint16)
    alpha = sa * _LINE_ALPHA // 255 + ha * _GLOW_ALPHA // 255
    if fill is not None:
        alpha = alpha + np.asarray(fill, dtype=np.uint16) * _FILL_ALPHA // 255
    alpha = np.clip(alpha, 0, 255).astype(np.uint8)
    rgba = np.empty((h, w, 4), dtype=np.uint8)
    rgba[..., 0] = ACCENT[0]
    rgba[..., 1] = ACCENT[1]
    rgba[..., 2] = ACCENT[2]
    rgba[..., 3] = alpha
    return Image.fromarray(rgba, "RGBA"), l - pad, t - pad


def premultiply_bgra(image) -> np.ndarray:
    """RGBA 图 → 预乘 alpha 的 BGRA uint8 数组（UpdateLayeredWindow 口径）。"""
    arr = np.asarray(image.convert("RGBA"), dtype=np.uint16)
    a = arr[..., 3].astype(np.uint32)
    out = np.empty(arr.shape, dtype=np.uint8)
    out[..., 0] = ((arr[..., 2].astype(np.uint32) * a + 127) // 255).astype(np.uint8)
    out[..., 1] = ((arr[..., 1].astype(np.uint32) * a + 127) // 255).astype(np.uint8)
    out[..., 2] = ((arr[..., 0].astype(np.uint32) * a + 127) // 255).astype(np.uint8)
    out[..., 3] = arr[..., 3].astype(np.uint8)
    return out


def select_visible_rects(items, now, foreground_fn):
    """纯逻辑：从活跃阶段里选出当前该显示的矩形。

    items：{rects, expire, foreground_only, owner, force} 的可迭代集合；
    foreground_fn(owner) → bool；force 或不要求前台的条目恒可见。
    """
    out = []
    for it in items or []:
        try:
            exp = it.get("expire")
            if exp is not None and exp <= now:
                continue
            if it.get("force") or not it.get("foreground_only"):
                out.extend(it.get("rects") or [])
            elif foreground_fn(int(it.get("owner") or 0)):
                out.extend(it.get("rects") or [])
        except Exception:
            continue
    return out


def _dpi_ctx():
    """每次 Win32 窗口调用用的 per-monitor v2 线程 DPI 上下文。

    叠加层线程启动时已切过一次（_set_thread_dpi）；运行期用户改缩放或把
    微信挪到另一块不同 DPI 的屏后，建窗/更新/显示仍必须按物理像素口径
    调用（与 visual_win32 的窗口定位/截图同一契约）。非 Windows 或导入
    失败退化为空上下文。
    """
    if not _WIN:
        return contextlib.nullcontext()
    try:
        from wx_backend.visual_win32 import per_monitor_dpi_context
        return per_monitor_dpi_context()
    except Exception:
        return contextlib.nullcontext()


# ---------- Win32 分层窗口 ----------

_WIN = sys.platform == "win32"

if _WIN:
    import ctypes.wintypes as wt

    try:
        _u32 = ctypes.windll.user32
        _gdi32 = ctypes.windll.gdi32
        _k32 = ctypes.windll.kernel32
    except Exception:  # pragma: no cover
        _WIN = False

if _WIN:
    WS_POPUP = 0x80000000
    WS_EX_TOPMOST = 0x00000008
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_LAYERED = 0x00080000
    WS_EX_NOACTIVATE = 0x08000000
    SW_HIDE = 0
    SW_SHOWNOACTIVATE = 4
    ULW_ALPHA = 2
    AC_SRC_OVER = 0
    AC_SRC_ALPHA = 1
    PM_REMOVE = 0x0001
    GA_ROOT = 2
    DIB_RGB_COLORS = 0
    _PMV2 = ctypes.c_void_p(-4)

    class _BLENDFUNCTION(ctypes.Structure):
        _fields_ = [("BlendOp", ctypes.c_ubyte),
                    ("BlendFlags", ctypes.c_ubyte),
                    ("SourceConstantAlpha", ctypes.c_ubyte),
                    ("AlphaFormat", ctypes.c_ubyte)]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_int32),
                    ("biHeight", ctypes.c_int32), ("biPlanes", ctypes.c_uint16),
                    ("biBitCount", ctypes.c_uint16),
                    ("biCompression", ctypes.c_uint32),
                    ("biSizeImage", ctypes.c_uint32),
                    ("biXPelsPerMeter", ctypes.c_int32),
                    ("biYPelsPerMeter", ctypes.c_int32),
                    ("biClrUsed", ctypes.c_uint32),
                    ("biClrImportant", ctypes.c_uint32)]

    _WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p,
                                  ctypes.c_uint, ctypes.c_size_t,
                                  ctypes.c_ssize_t)

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("style", ctypes.c_uint),
                    ("lpfnWndProc", _WNDPROC),
                    ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                    ("hInstance", ctypes.c_void_p), ("hIcon", ctypes.c_void_p),
                    ("hCursor", ctypes.c_void_p),
                    ("hbrBackground", ctypes.c_void_p),
                    ("lpszMenuName", ctypes.c_wchar_p),
                    ("lpszClassName", ctypes.c_wchar_p),
                    ("hIconSm", ctypes.c_void_p)]

    class _MSG(ctypes.Structure):
        _fields_ = [("hwnd", ctypes.c_void_p), ("message", ctypes.c_uint),
                    ("wParam", ctypes.c_size_t), ("lParam", ctypes.c_ssize_t),
                    ("time", ctypes.c_uint32), ("pt_x", ctypes.c_long),
                    ("pt_y", ctypes.c_long)]

    _u32.CreateWindowExW.restype = ctypes.c_void_p
    _u32.CreateWindowExW.argtypes = [
        ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    _u32.DefWindowProcW.restype = ctypes.c_ssize_t
    _u32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                    ctypes.c_size_t, ctypes.c_ssize_t]
    _u32.DestroyWindow.restype = ctypes.c_int
    _u32.DestroyWindow.argtypes = [ctypes.c_void_p]
    _u32.ShowWindow.restype = ctypes.c_int
    _u32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _u32.UpdateLayeredWindow.restype = ctypes.c_int
    _u32.UpdateLayeredWindow.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wt.POINT),
        ctypes.POINTER(wt.SIZE), ctypes.c_void_p, ctypes.POINTER(wt.POINT),
        ctypes.c_uint32, ctypes.POINTER(_BLENDFUNCTION), ctypes.c_uint32]
    _u32.GetForegroundWindow.restype = ctypes.c_void_p
    _u32.GetForegroundWindow.argtypes = []
    _u32.GetAncestor.restype = ctypes.c_void_p
    _u32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    _u32.PeekMessageW.restype = ctypes.c_int
    _u32.PeekMessageW.argtypes = [ctypes.POINTER(_MSG), ctypes.c_void_p,
                                  ctypes.c_uint, ctypes.c_uint, ctypes.c_uint]
    _u32.TranslateMessage.restype = ctypes.c_int
    _u32.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
    _u32.DispatchMessageW.restype = ctypes.c_ssize_t
    _u32.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
    _u32.RegisterClassExW.restype = ctypes.c_ushort
    _u32.RegisterClassExW.argtypes = [ctypes.c_void_p]
    _u32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    _u32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    _k32.GetModuleHandleW.restype = ctypes.c_void_p
    _k32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    _gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    _gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    _gdi32.CreateDIBSection.restype = ctypes.c_void_p
    _gdi32.CreateDIBSection.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.c_uint32]
    _gdi32.SelectObject.restype = ctypes.c_void_p
    _gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _gdi32.DeleteObject.restype = ctypes.c_int
    _gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    _gdi32.DeleteDC.restype = ctypes.c_int
    _gdi32.DeleteDC.argtypes = [ctypes.c_void_p]

    def _set_thread_dpi():
        """把叠加层线程切到 per-monitor v2（坐标口径 = 物理像素）。"""
        try:
            _u32.SetThreadDpiAwarenessContext(_PMV2)
        except Exception:
            pass

    def _wnd_proc(hwnd, msg, wparam, lparam):
        return _u32.DefWindowProcW(hwnd, msg, wparam, lparam)

    _WND_PROC_REF = _WNDPROC(_wnd_proc)
    _CLASS_REGISTERED = False

    class _OverlayWindow:
        """一个分层叠加窗：位置/尺寸随位图更新（UpdateLayeredWindow）。"""

        def __init__(self):
            self.hwnd = None
            self._hdc = None
            self._hbmp = None
            self._bits = None
            self._size = (0, 0)
            self._shown = False

        def create(self):
            global _CLASS_REGISTERED
            with _dpi_ctx():
                hinst = _k32.GetModuleHandleW(None)
                if not _CLASS_REGISTERED:
                    wc = _WNDCLASSEXW()
                    wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
                    wc.style = 0
                    wc.lpfnWndProc = _WND_PROC_REF
                    wc.hInstance = hinst
                    wc.lpszClassName = "XiaoliRegionOverlay"
                    # 已注册（异常重试/多实例）不算失败
                    _u32.RegisterClassExW(ctypes.byref(wc))
                    _CLASS_REGISTERED = True
                ex = (WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
                      | WS_EX_TOOLWINDOW | WS_EX_TOPMOST)
                hwnd = _u32.CreateWindowExW(ex, "XiaoliRegionOverlay",
                                            "xiaoli-overlay", WS_POPUP,
                                            -32000, -32000, 1, 1,
                                            None, None, hinst, None)
                if not hwnd:
                    raise OSError("CreateWindowExW failed")
                self.hwnd = hwnd

        def _destroy_dib(self):
            try:
                if self._hdc and self._hbmp:
                    _gdi32.SelectObject(self._hdc, None)
                if self._hbmp:
                    _gdi32.DeleteObject(self._hbmp)
                if self._hdc:
                    _gdi32.DeleteDC(self._hdc)
            except Exception:
                pass
            self._hdc = self._hbmp = self._bits = None
            self._size = (0, 0)

        def _ensure_dib(self, w, h):
            if self._size == (w, h) and self._hdc and self._hbmp:
                return
            self._destroy_dib()
            hdc = _gdi32.CreateCompatibleDC(None)
            if not hdc:
                raise OSError("CreateCompatibleDC failed")
            bmi = _BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.biWidth = int(w)
            bmi.biHeight = -int(h)     # 负值 = top-down，行序与 PIL/numpy 一致
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = 0      # BI_RGB
            bits = ctypes.c_void_p()
            hbmp = _gdi32.CreateDIBSection(hdc, ctypes.byref(bmi),
                                           DIB_RGB_COLORS,
                                           ctypes.byref(bits), None, 0)
            if not hbmp or not bits.value:
                _gdi32.DeleteDC(hdc)
                raise OSError("CreateDIBSection failed")
            _gdi32.SelectObject(hdc, hbmp)
            self._hdc, self._hbmp, self._bits = hdc, hbmp, bits
            self._size = (w, h)

        def update(self, data, x, y, w, h):
            with _dpi_ctx():
                self._ensure_dib(w, h)
                ctypes.memmove(self._bits, data, min(len(data), w * h * 4))
                pt_dst = wt.POINT(int(x), int(y))
                pt_src = wt.POINT(0, 0)
                size = wt.SIZE(int(w), int(h))
                blend = _BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
                ok = _u32.UpdateLayeredWindow(
                    self.hwnd, None, ctypes.byref(pt_dst), ctypes.byref(size),
                    self._hdc, ctypes.byref(pt_src), 0, ctypes.byref(blend),
                    ULW_ALPHA)
                if not ok:
                    raise OSError("UpdateLayeredWindow failed")
                if not self._shown:
                    _u32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
                    self._shown = True

        def hide(self):
            if self.hwnd and self._shown:
                with _dpi_ctx():
                    _u32.ShowWindow(self.hwnd, SW_HIDE)
                self._shown = False

        def destroy(self):
            self.hide()
            if self.hwnd:
                try:
                    with _dpi_ctx():
                        _u32.DestroyWindow(self.hwnd)
                except Exception:
                    pass
                self.hwnd = None
            self._destroy_dib()


# ---------- 管理器（单例，懒启动 daemon 线程） ----------

class _OverlayManager:
    def __init__(self):
        self._cv = threading.Condition()
        self._items: dict[str, dict] = {}
        self._thread: threading.Thread | None = None
        self._stop = False
        # 以下仅叠加层线程读写
        self._win = None
        self._premul = None
        self._origin = (0, 0)
        self._alpha = 0.0
        self._last_key = ()
        self._last_create_try = 0.0

    # ---- 对外 ----

    def show(self, key, rects, ttl=None, force=False, owner_hwnd=None,
             foreground_only=True):
        rs = normalize_rects(rects)
        now = time.monotonic()
        with self._cv:
            if self._stop:
                return
            if not rs:
                self._items.pop(key, None)
                self._cv.notify_all()
                return
            expire = now + (HOLD_MAX if ttl is None
                            else max(MIN_TTL, float(ttl)))
            self._items[key] = {
                "rects": rs, "expire": expire, "force": bool(force),
                "owner": int(owner_hwnd or 0),
                "foreground_only": bool(foreground_only),
            }
            self._cv.notify_all()
        self._ensure_thread()

    def hide(self, key):
        with self._cv:
            if self._items.pop(key, None) is not None:
                self._cv.notify_all()

    def clear(self):
        with self._cv:
            if self._items:
                self._items.clear()
                self._cv.notify_all()

    def shutdown(self):
        with self._cv:
            self._stop = True
            self._items.clear()
            self._cv.notify_all()
        t = self._thread
        if t is not None and t.is_alive()                 and t is not threading.current_thread():
            t.join(timeout=1.5)

    # ---- 内部 ----

    def _ensure_thread(self):
        with self._cv:
            if self._stop:
                return
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run,
                                            name="xiaoli-overlay",
                                            daemon=True)
            self._thread.start()

    @staticmethod
    def _foreground_ok(owner) -> bool:
        if not owner or not _WIN:
            return True
        try:
            with _dpi_ctx():
                fg = _u32.GetForegroundWindow()
                if not fg:
                    return True
                root = _u32.GetAncestor(fg, GA_ROOT) or fg
                return int(root) == int(owner)
        except Exception:
            return True

    @staticmethod
    def _pump():
        if not _WIN:
            return
        msg = _MSG()
        try:
            with _dpi_ctx():
                n = 0
                while n < 32 and _u32.PeekMessageW(ctypes.byref(msg), None,
                                                   0, 0, PM_REMOVE):
                    _u32.TranslateMessage(ctypes.byref(msg))
                    _u32.DispatchMessageW(ctypes.byref(msg))
                    n += 1
        except Exception:
            pass

    def _render(self, rects):
        scale = 1.0
        try:
            from wx_backend.visual_scale import k as _vk
            scale = _clamp_scale(_vk())
        except Exception:
            pass
        img, ox, oy = render_highlight(rects, scale=scale)
        if img is None:
            self._premul = None
            return False
        self._premul = premultiply_bgra(img)
        self._origin = (ox, oy)
        return True

    def _present(self, alpha):
        if self._premul is None or self._win is None:
            return
        h, w = self._premul.shape[0], self._premul.shape[1]
        if alpha >= 0.999:
            data = self._premul.tobytes()
        else:
            a = max(0, min(256, int(round(alpha * 256))))
            frame = np.minimum(
                (self._premul.astype(np.uint16) * a) >> 8, 255
            ).astype(np.uint8)
            data = frame.tobytes()
        self._win.update(data, self._origin[0], self._origin[1], w, h)

    def _run(self):
        if _WIN:
            _set_thread_dpi()
        last_ts = time.monotonic()
        while True:
            with self._cv:
                if self._stop:
                    break
                now = time.monotonic()
                for kk in [k for k, v in self._items.items()
                           if v["expire"] <= now]:
                    self._items.pop(kk, None)
                items = list(self._items.values())
                next_expire = min((v["expire"] for v in self._items.values()),
                                  default=None)
            if not _WIN:
                with self._cv:
                    self._cv.wait(0.5)
                continue
            visible = select_visible_rects(items, now, self._foreground_ok)
            target = 1.0 if visible else 0.0
            now = time.monotonic()
            dt = max(0.0, min(0.1, now - last_ts))
            last_ts = now
            prev = self._alpha
            if target > self._alpha:
                self._alpha = min(target, self._alpha + dt / FADE_IN)
            elif target < self._alpha:
                self._alpha = max(target, self._alpha - dt / FADE_OUT)
            rect_key = tuple(sorted(set(visible))) if visible else ()
            rects_changed = bool(visible) and rect_key != self._last_key
            if visible and self._win is None                     and now - self._last_create_try > 5.0:
                self._last_create_try = now
                try:
                    win = _OverlayWindow()
                    win.create()
                    self._win = win
                except Exception as e:
                    self._win = None
                    logger.debug(f"[高亮] 叠加层创建失败：{e}")
            try:
                if self._win is not None:
                    if rects_changed:
                        if self._render(visible):
                            self._last_key = rect_key
                    if self._alpha > 0 and self._premul is not None:
                        if (rects_changed or self._alpha != prev
                                or not self._win._shown):
                            self._present(self._alpha)
                    elif self._win._shown:
                        self._win.hide()
            except Exception as e:
                logger.debug(f"[高亮] 绘制失败：{e}")
                try:
                    if self._win is not None:
                        self._win.destroy()
                except Exception:
                    pass
                self._win = None
                self._premul = None
                self._last_key = ()
            self._pump()
            if target != self._alpha:
                timeout = _LOOP_DT
            elif items:
                timeout = _FG_RECHECK
                if next_expire is not None:
                    timeout = max(0.01, min(timeout,
                                            next_expire - now + 0.005))
            else:
                timeout = None
            with self._cv:
                if self._stop:
                    break
                self._cv.wait(timeout)
        try:
            if self._win is not None:
                self._win.destroy()
        except Exception:
            pass


_MANAGER: "_OverlayManager | None" = None
_MANAGER_LOCK = threading.Lock()


def _manager() -> _OverlayManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = _OverlayManager()
        return _MANAGER


def show(key, rects, ttl=None, force=False, owner_hwnd=None,
         foreground_only=True):
    """显示 / 刷新一个高亮阶段（同 key 覆盖）。异常只记 DEBUG 不向上抛。"""
    try:
        if not rects:
            hide(key)
            return
        _manager().show(key, rects, ttl=ttl, force=force,
                        owner_hwnd=owner_hwnd,
                        foreground_only=foreground_only)
    except Exception as e:
        logger.debug(f"[高亮] show 失败：{e}")


def hide(key):
    """结束一个高亮阶段（不存在则无操作）。"""
    try:
        m = _MANAGER
        if m is not None:
            m.hide(key)
    except Exception:
        pass


def clear():
    """清空全部高亮阶段。"""
    try:
        m = _MANAGER
        if m is not None:
            m.clear()
    except Exception:
        pass


def shutdown():
    """停掉叠加层线程并销毁窗口（测试 / 退出收尾用）。"""
    global _MANAGER
    with _MANAGER_LOCK:
        m = _MANAGER
        _MANAGER = None
    if m is not None:
        try:
            m.shutdown()
        except Exception:
            pass
