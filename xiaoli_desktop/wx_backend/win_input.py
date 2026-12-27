# -*- coding: utf-8 -*-
"""微信窗口定向点击（防误点）：点击消息直接投递到微信主窗口 HWND。

背景：系统级鼠标事件（SetCursorPos + mouse_event / SendInput）要经过桌面
命中测试——点击坐标上若压着通知弹窗/其他窗口，事件会落到那层窗口上（误点）。
PostMessage 把 WM_MOUSEMOVE / WM_LBUTTONDOWN / WM_LBUTTONUP 按客户区坐标
直接发进微信主窗口的消息队列，盖在上面的窗口收不到，点击只作用于微信。
真机实测：会话列表行在微信被全屏窗口覆盖、非前台时仍可点中；目标点上方
有置顶窗口遮挡时同样点中下面的微信。

兜底：仅当 PostMessage 投递失败（API 返回 0）时才考虑系统点击；系统点击前
用 WindowFromPoint 校验落点最上层窗口是否属于微信，不是就放弃（宁可不点，
也不误点通知弹窗）。坐标沿用调用方传入的屏幕坐标口径不变。

另提供后台文本/剪贴板输入原语（均不置前微信）：
- post_text / post_enter：WM_CHAR 逐字写入 + WM_KEYDOWN/UP 回车；
- post_paste：短暂按 Ctrl（全局键状态）+ PostMessage V 键触发粘贴。
"""
from __future__ import annotations

import ctypes
import logging
import time
from ctypes import wintypes as wt

from .visual_win32 import per_monitor_dpi_context

logger = logging.getLogger("xiaoli")

_u32 = ctypes.windll.user32
_u32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
_u32.PostMessageW.restype = wt.BOOL
_u32.ScreenToClient.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
_u32.ScreenToClient.restype = wt.BOOL
_u32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
_u32.GetClientRect.restype = wt.BOOL
_u32.IsWindow.argtypes = [wt.HWND]
_u32.IsWindow.restype = wt.BOOL
_u32.WindowFromPoint.argtypes = [wt.POINT]
_u32.WindowFromPoint.restype = wt.HWND
# 第二参用 c_int（不是 wt.UINT/c_ulong）：ctypes.windll.user32 全进程共享原型表，
# uiautomation 的 GetAncestor(handle, c_int(flag)) 传 c_int 实例，argtypes 为 c_ulong
# 时会被拒（ctypes.ArgumentError: 'c_long' object ...）→ 任务桥窗口激活失败。
_u32.GetAncestor.argtypes = [wt.HWND, ctypes.c_int]
_u32.GetAncestor.restype = wt.HWND

_u32.keybd_event.argtypes = [wt.BYTE, wt.BYTE, wt.DWORD, ctypes.c_void_p]
_u32.keybd_event.restype = None

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
MK_LBUTTON = 0x0001
GA_ROOT = 2

# 后台文本输入 / 回车（替代剪贴板粘贴）
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
VK_RETURN = 0x0D
_RETURN_SCAN = 0x1C
_CHAR_DELAY = 0.01

# 后台剪贴板定向粘贴（Ctrl+V）：不置前微信
VK_CONTROL = 0x11
VK_V = 0x56
_V_SCAN = 0x2F
_KEYEVENTF_KEYUP = 0x0002

_CLICK_GAP_DOWN = 0.04   # 按下前等窗口处理移动消息
_CLICK_GAP_UP = 0.05     # 按下到抬起（与原 pyautogui 单击节拍同级）


def client_point(hwnd, x, y):
    """屏幕坐标 → 微信窗口客户区坐标；窗口无效或落点不在客户区内返回 None。

    ScreenToClient/GetClientRect 在 per-monitor v2 线程上下文里查询：调用方
    传入的是真实物理屏幕坐标（window_rect 同口径），上下文若被进程默认的
    旧 DPI 虚拟化会换算错位（运行期改缩放后点到别处）。
    """
    try:
        hwnd_i = int(hwnd or 0)
        if hwnd_i <= 0 or not _u32.IsWindow(hwnd_i):
            return None
        with per_monitor_dpi_context():
            pt = wt.POINT(int(round(x)), int(round(y)))
            if not _u32.ScreenToClient(hwnd_i, ctypes.byref(pt)):
                return None
            rc = wt.RECT()
            if not _u32.GetClientRect(hwnd_i, ctypes.byref(rc)):
                return None
        if not (0 <= pt.x < rc.right and 0 <= pt.y < rc.bottom):
            return None
        return pt.x, pt.y
    except Exception:
        return None


def point_owned_by(hwnd, x, y) -> bool:
    """落点最上层窗口的根窗口是否就是微信主窗口（系统点击前的遮挡校验）。"""
    try:
        hwnd_i = int(hwnd or 0)
        if hwnd_i <= 0 or not _u32.IsWindow(hwnd_i):
            return False
        with per_monitor_dpi_context():
            h = _u32.WindowFromPoint(wt.POINT(int(round(x)), int(round(y))))
        if not h:
            return False
        root = _u32.GetAncestor(h, GA_ROOT) or h
        return int(root) == hwnd_i
    except Exception:
        return False


def _lparam(cx: int, cy: int) -> int:
    return ((int(cy) & 0xFFFF) << 16) | (int(cx) & 0xFFFF)


def post_click(hwnd, cx: int, cy: int) -> bool:
    """向微信主窗口客户区 (cx,cy) 定向投递一次左键点击。"""
    try:
        lp = _lparam(cx, cy)
        if not _u32.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lp):
            return False
        time.sleep(_CLICK_GAP_DOWN)
        if not _u32.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lp):
            return False
        time.sleep(_CLICK_GAP_UP)
        if not _u32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lp):
            return False
        return True
    except Exception:
        return False


def click_wechat(hwnd, x, y) -> bool:
    """统一点击入口（屏幕坐标口径与旧 pyautogui.click 一致）。

    1) 首选：PostMessage 定向点击微信主窗口（不经过桌面命中测试 → 不会
       点到覆盖在微信上的通知/弹窗）。
    2) 兜底：仅当定向投递失败且落点最上层窗口就是微信（未被遮挡）时，才用
       系统点击；被遮挡就放弃（返回 False，不误点）。
    """
    try:
        hwnd_i = int(hwnd or 0)
    except Exception:
        hwnd_i = 0
    pt = client_point(hwnd_i, x, y)
    if pt is None:
        logger.warning(f"[点击] 无效窗口或落点不在微信客户区内，放弃点击: hwnd={hwnd} ({x},{y})")
        return False
    if post_click(hwnd_i, pt[0], pt[1]):
        return True
    if not point_owned_by(hwnd_i, x, y):
        logger.warning(f"[点击] 定向点击失败且落点被其他窗口遮挡，放弃本次点击（防误点）: ({x},{y})")
        return False
    try:
        import pyautogui
        logger.warning(f"[点击] 定向点击失败，回落系统点击（落点已确认属于微信）: ({x},{y})")
        # 系统点击同样要在线程 per-monitor v2 上下文里做（物理屏幕坐标口径）
        with per_monitor_dpi_context():
            pyautogui.click(x, y)
        return True
    except Exception as e:
        logger.warning(f"[点击] 系统点击兜底失败: {e}")
        return False


# ---------- 后台文本输入（WM_CHAR）/ 回车：不置前微信、不碰剪贴板 ----------

def has_non_bmp(text) -> int:
    """文本里 WM_CHAR 投不进去的字符数（非 BMP 码点 / 代理项，如 emoji）。"""
    n = 0
    for ch in str(text or ""):
        cp = ord(ch)
        if cp > 0xFFFF or 0xD800 <= cp <= 0xDFFF:
            n += 1
    return n


def post_text(hwnd, text, char_delay: float = _CHAR_DELAY) -> bool:
    """向微信主窗口投递 WM_CHAR，逐码元写入当前聚焦的输入框。

    只走窗口消息：不经过系统键盘/前台窗口，不碰剪贴板（微信位于后台、
    被全屏窗口遮挡时真机实测可用）。WM_CHAR 只能带 UTF-16 单码元，非 BMP
    字符（emoji 代理对）会被跳过——调用方可用 has_non_bmp 提示。
    """
    try:
        hwnd_i = int(hwnd or 0)
        if hwnd_i <= 0 or not _u32.IsWindow(hwnd_i):
            return False
        for ch in str(text or ""):
            cp = ord(ch)
            if cp > 0xFFFF or 0xD800 <= cp <= 0xDFFF:
                continue
            if not _u32.PostMessageW(hwnd_i, WM_CHAR, cp, 1):
                return False
            if char_delay and char_delay > 0:
                time.sleep(char_delay)
        return True
    except Exception:
        return False


def post_enter(hwnd) -> bool:
    """向微信主窗口投递回车（WM_KEYDOWN + WM_KEYUP VK_RETURN）发送输入框。"""
    try:
        hwnd_i = int(hwnd or 0)
        if hwnd_i <= 0 or not _u32.IsWindow(hwnd_i):
            return False
        down = 1 | (_RETURN_SCAN << 16)
        up = down | 0xC0000000
        if not _u32.PostMessageW(hwnd_i, WM_KEYDOWN, VK_RETURN, down):
            return False
        time.sleep(0.02)
        return bool(_u32.PostMessageW(hwnd_i, WM_KEYUP, VK_RETURN, up))
    except Exception:
        return False


# ---------- 后台剪贴板定向粘贴（Ctrl+V）：不置前微信 ----------

def post_paste(hwnd) -> bool:
    """后台触发微信输入框粘贴（Ctrl+V）：不置前微信、不调用 SendInput。

    微信 Qt 输入框在窗口非前台时仍处理 PostMessage 消息；Ctrl 修饰键
    状态取自全局键盘状态，所以短暂 keybd_event 按下 Ctrl（约 20ms）再向
    微信主窗口投递 V 键（WM_KEYDOWN/UP），输入框即执行粘贴（文本 /
    CF_HDROP 文件列表均可；真机实测微信保持后台、前台窗口不变）。
    finally 必松开 Ctrl，避免修饰键残留。
    """
    try:
        hwnd_i = int(hwnd or 0)
        if hwnd_i <= 0 or not _u32.IsWindow(hwnd_i):
            return False
        try:
            _u32.keybd_event(VK_CONTROL, 0, 0, 0)
            time.sleep(0.02)
            down = 1 | (_V_SCAN << 16)
            up = down | 0xC0000000
            ok = bool(_u32.PostMessageW(hwnd_i, WM_KEYDOWN, VK_V, down))
            time.sleep(0.02)
            ok = bool(_u32.PostMessageW(hwnd_i, WM_KEYUP, VK_V, up)) and ok
            return ok
        finally:
            try:
                _u32.keybd_event(VK_CONTROL, 0, _KEYEVENTF_KEYUP, 0)
            except Exception:
                pass
    except Exception:
        return False
