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
"""
from __future__ import annotations

import ctypes
import logging
import time
from ctypes import wintypes as wt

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
_u32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
_u32.GetAncestor.restype = wt.HWND

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
MK_LBUTTON = 0x0001
GA_ROOT = 2

_CLICK_GAP_DOWN = 0.04   # 按下前等窗口处理移动消息
_CLICK_GAP_UP = 0.05     # 按下到抬起（与原 pyautogui 单击节拍同级）


def client_point(hwnd, x, y):
    """屏幕坐标 → 微信窗口客户区坐标；窗口无效或落点不在客户区内返回 None。"""
    try:
        hwnd_i = int(hwnd or 0)
        if hwnd_i <= 0 or not _u32.IsWindow(hwnd_i):
            return None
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
        pyautogui.click(x, y)
        return True
    except Exception as e:
        logger.warning(f"[点击] 系统点击兜底失败: {e}")
        return False
