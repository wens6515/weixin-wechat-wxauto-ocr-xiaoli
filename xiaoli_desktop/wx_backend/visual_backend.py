# -*- coding: utf-8 -*-
"""visual_backend：基于 PrintWindow 截图 + 本地 OCR 的微信视觉后端。

通道背景（见 docs\\微信通道验证结论.md，2026-08 实测）：
- 新版微信 4.1.12.51 的 UIA 控件树 / CDP / 窗口消息 / 本地数据通道全部关闭
- PrintWindow + PW_RENDERFULLCONTENT 截图是唯一已验证可行的读取通道
- 文本识别用本地 RapidOCR（PP-OCRv5 mobile 模型，onnxruntime 后端，零多模态 API）
- 变化检测先行：无像素变化直接跳过，避免每轮 OCR 成本

效率设计（用户诉求"像 wxauto4 那样高效"）：
- 读取：截图（~5ms）→ 区域像素 diff（毫秒级）→ 有变化才 OCR（~50ms）
- 文本消息走本地 OCR；仅图片消息才由上层调多模态 API 描述
- 发送：定位输入框坐标 → 点击聚焦 → 键盘输入 → Enter

本实现是 wx_backend 注册表中的唯一后端（visual），auto 模式直接选中。

拆分布局（纯移动，零逻辑改动）：
- visual_win32.py   Win32 通道层（DPI 感知 / 窗口查找定位 / PrintWindow 截图）
- visual_vision.py  视觉原语层（气泡色 / 连通域 / 媒体框 / 头像 / 文件卡片图标）
- visual_badge.py   未读红圈角标检测
- visual_regions.py OCR 三区域标定 + parse_title
- voice_channel.py  VB-CABLE 语音发送通道
- 本文件（门面）    OCR 引擎 + analyze_blocks + VisualBackend。被 mock.patch
                    的名字（ocr_image / capture_window / detect_* / find_* 等）
                    的消费方都在本模块，patch 打在门面命名空间语义不变；
                    各子模块公开名在此显式 re-export，既有导入路径不变。
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import sys
import time
from typing import Any, Iterator

import numpy as np
from PIL import Image

from . import BackendConfigError, BackendUnavailableError, win_input
from .models import MessageType, WeChatMessage
from .visual_win32 import (
    capture_window, default_right_half_rect, dwm, ensure_window_visible,
    find_wechat_window, find_window_by_title, monitor_dpi_scale,
    monitor_work_area,
    position_window, position_window_visible, pull_window_into_view,
    resize_window_visible, u32, visible_frame_margins, visible_window_size,
    window_origin, window_rect, wt,
)
from .visual_vision import (
    _anchor_avatar, _bucket_avatar, _connected_boxes, _contains,
    _near_color, detect_boundary_x, detect_quote_line, drop_panel_contents,
    detect_avatar_tops, detect_bubble_colors, estimate_theme,
    find_bubble_boxes, find_media_boxes, find_panel_icon,
    filter_media_boxes, find_quote_content_box, region_changed,
)
from .visual_badge import (
    _BADGE_ANCHOR_MAX_DIST, _BADGE_CLICK_OFFSET_X, _BADGE_ROW_TOL,
    _ROW_COLOR_TOL, _color_close, _detect_red_clusters,
    _pick_block_near_badge,
)
from .visual_regions import (
    _MESSAGE_REGION_RATIO, _SESSION_REGION_RATIO, _TITLE_REGION_RATIO,
    WINDOW_SIZE, parse_title, regions_for_window, target_window_size,
)
from .visual_scale import (
    active_scale, area as _area, k as _k, px as _px, pxr as _pxr,
    set_active_scale,
)
from .voice_channel import (
    _VoiceChannel, _capsule_green_count, _get_voice_channel,
    _pick_cable_endpoints, alt_down, alt_up, _send_pill_visible,
)

logger = logging.getLogger(__name__)

# 界面主题：两套主题的像素判据分叉点（visual_vision 里按 colors["theme"] 选）。
_THEME_LABELS = {"light": "浅色", "dark": "深色"}
# 选中行高亮色（会话条目背景）两套主题的真机实测值：深色 (13,168,105)、
# 浅色 (21,172,112)（后者与深色默认值各通道差 ≤8，容差 12 内本就判得中，
# 这里按主题给初值是为了首帧就准，不依赖容差兜）。
_SELECTED_ROW_COLOR = {"dark": (13, 168, 105), "light": (21, 172, 112)}
# 选中行高亮「学习采样点」相对量（175% 标定物理值，运行时 ×k）：
# 采样点落在点击行**头像正下方**的行内空白带（高亮纯色区）中线——
#   横向 = 会话区左沿 + 52px（头像左缘 21 + 头像宽 63 的一半，正对头像中线）
#   纵向 = 名字块中心（点击坐标 y）+ 61px（行顶+40 → 头像底+88 → 行底+113）
# 这块空白带没有名字/预览/时间文字，也没有头像、未读角标、免打扰图标，
# 不会像贴会话区左沿的旧采样点那样被边缘抗锯齿或其他元素干扰。
_AVATAR_BELOW_SAMPLE_DX = 52
_AVATAR_BELOW_SAMPLE_DY = 61
# 「两次一致才学」：两次采样间隔（秒）与一致性的每通道容差
_LEARN_SAMPLE_GAP = 0.15
_LEARN_SAMPLE_TOL = 2

# 强制窗口几何（尺寸+位置）的三个闸（详见 VisualBackend.enforce_window_geometry）：
# 容差管「多大偏移算不一致」，复查间隔管「多久查一次」，静置管「刚调完等多久
# 再查」——调完立刻复查会读到微信重绘前的过渡尺寸，白调一次。
_SIZE_TOL = 4              # 像素：渲染取整/贴边吸附不触发调整
_SIZE_CHECK_INTERVAL = 1.0  # 秒：复查节流（0.5s 轮询下约每秒一次）
_SIZE_SETTLE = 1.5          # 秒：调整后静置期
# 半屏窗口逻辑宽下限：低于它微信会折叠成「图标栏 + 头像列 + 聊天」窄栏布局
# （会话列表不再显示名字、分界空谷过宽扫不出，三区域/头像判据全部失准）。
# 真机矩阵：2560x1600 下 225%（逻辑宽 569px）仍为两栏压缩布局可读；250%
# （512px）折叠窄栏读不到；1920x1080@175%（549px）可读。取 540 留余量：
# 标记不支持并告警暂停读取，用户调低缩放/提高分辨率后自动恢复。
_MIN_STANDARD_LOGICAL_W = 540
# 输入面板中心距**窗口底**的固定像素（真机标定，1300x1610：面板占 h-267~h-39，
# 中心 h-149）。窗口高度受工作区限制而变矮时同样成立——面板贴窗口底。
_INPUT_BOX_CENTER_FROM_BOTTOM = 149
# 输入面板上下沿距窗口底（175% 标定，与上一条同源：面板占 窗口底-267 ~
# 窗口底-39，中心 窗口底-149）。操作区域高亮画「整个输入面板」用。
_INPUT_PANEL_TOP_FROM_BOTTOM = 267
_INPUT_PANEL_BOTTOM_FROM_BOTTOM = 39
# 会话行相对标题行中心（点击 y）的上下沿（175% 标定：名字块中心 = 行顶+40、
# 行底 = 行顶+113 → 相对点击 y 为 -40 ~ +73）。操作区域高亮画会话行用。
_SESSION_ROW_TOP_FROM_CLICK = 40
_SESSION_ROW_BOTTOM_FROM_CLICK = 73
# 红圈锚点相对行顶的偏移与统一行高（175% 标定）：红圈在头像右上角，
# 中心 ≈ 行顶+22（OCR 名字行中心 ≈ 行顶+40）——两种点击来源锚点不同，
# 高亮过渡帧/回退几何按来源选锚；首选仍是 _selected_row_bbox 按选中高亮
# 色实测绿条 bbox（与微信自己的选中行逐像素重合，不依赖这两组常数）。
_SESSION_ROW_TOP_FROM_BADGE = 22
_SESSION_ROW_HEIGHT = 113

# 三区域一律用模块内置常量（visual_regions 的真机标定值）。
# 用户自定义画面标定（wx_ocr_region.json）已撤回：那套几何判据（头像窄带 =
# 框宽 2%~14%、期望头像高 = 框高÷18、媒体/气泡闸全是框的比例）只在"框 ==
# 聊天区"这一前提下成立，而微信布局不是等比的（会话列表固定像素宽、输入框
# 固定像素高），用户手画的大/小框会让这些常量整体漂移——真机事故：自设区域
# 后对方头像整列检不出（消息读不到）、自己侧漏检（自家图片被当对方消息）。
# 撤回后窗口尺寸/布局的适配责任回到程序侧：微信窗口按默认大小使用即可。



# ---------- OCR（RapidOCR：PP-OCRv5 mobile 模型，onnxruntime 后端） ----------

_OCR_ENGINE = None


def _get_ocr_engine():
    """懒加载 RapidOCR 引擎（rapidocr 3.x + PP-OCRv5 mobile，onnxruntime 后端）。
    不可用返回 None。

    引擎选型（真机 + 合成双验证，见 docs/OCR引擎升级评估.md）：
    - 模型锁 PP-OCRv5 mobile：热路径耗时与旧 PP-OCRv4 持平（消息区联合 OCR
      627ms vs 601ms），小字/生僻字/符号精度更高（下划线文件名、弯引号、
      群成员生僻字读对，头像幻影行消失）；默认的 PP-OCRv6 small 慢
      52%~3 倍，不用
    - rapidocr 3.x 构造参数是枚举（传字符串会被参数校验拒绝）；模型文件由
      打包预置进 rapidocr/models/（源码运行缺模型时按 registry 自动下载）
    - 替换更早的 winsdk Windows OCR：对微信 UI 噪声致命且随内容漂移
      （人名被整字误读、[图片]→隆片]），RapidOCR 同一张整窗截图全部读对
    """
    global _OCR_ENGINE
    if _OCR_ENGINE is not None:
        return _OCR_ENGINE
    try:
        from rapidocr import RapidOCR
        from rapidocr.utils.typings import ModelType, OCRVersion

        # intra_op_num_threads=2：限制 ONNX Runtime 推理线程数，避免 OCR
        # 全核打满（真机实测：小漓.exe 发现新消息时 CPU 100% 根因即此）。
        # rapidocr 3.x 默认 -1 吃满核，必须显式限 2；单次推理耗时 +5.6%
        # 换 CPU 从全核降到 2 核（tools/ocr_benchmark.py 真机实测）。
        #
        # Det.limit_side_len=224：v5 det 对默认「短边放大到 736」的预处理
        # 敏感——标题区裁剪（517x70）被放大 10.5 倍后整块检不出文本（真机
        # 复现，v4/v6 无此问题）。224 把放大倍率上限压到 ~3 倍：标题区
        # conf 1.0 恢复读取，条带主名行合并更完整；消息区/整窗（min 边
        # ≥736）本就不放大，参数对热路径零影响（分区实测见评估文档）。
        _OCR_ENGINE = RapidOCR(params={
            "Det.ocr_version": OCRVersion.PPOCRV5,
            "Det.model_type": ModelType.MOBILE,
            "Rec.ocr_version": OCRVersion.PPOCRV5,
            "Rec.model_type": ModelType.MOBILE,
            "Det.limit_side_len": 224,
            "Det.limit_type": "min",
            "EngineConfig.onnxruntime.intra_op_num_threads": 2,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        })
        return _OCR_ENGINE
    except Exception as e:
        logger.warning(f"RapidOCR 不可用: {e}")
        _OCR_ENGINE = False
        return None


def _norm_cjk(text: str) -> str:
    """清理 OCR 输出：中文单字间被 OCR 插入的空格去掉（'联 系 人 丁'→'联系人丁'），
    保留英文/数字内部空格（'20:14' 不受影响）。"""
    if not text:
        return text
    # CJK 与 CJK 之间的空格、CJK 与相邻标点之间的空格删除
    out = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text)
    out = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[，。！？：；、（）「」『』])", "", out)
    out = re.sub(r"(?<=[，。！？：；、（）「」『』])\s+(?=[\u4e00-\u9fff])", "", out)
    return out.strip()


def ocr_image(img: Image.Image, max_w: int = 0) -> list[dict]:
    """对图像做 RapidOCR 识别，返回 [{text, x, y, w, h}]（图像像素坐标）。

    大图先按 max_w 等比缩小（OCR 精度随缩放变化，默认不缩放）。
    返回空列表表示识别失败或无文本。
    """
    engine = _get_ocr_engine()
    if not engine:
        return []
    if max_w > 0 and img.width > max_w:
        ratio = max_w / img.width
        img = img.resize((max_w, int(img.height * ratio)), Image.LANCZOS)
    import numpy as np
    try:
        out = engine(np.array(img.convert("RGB")))
        # rapidocr 3.x 返回 RapidOCROutput（.txts/.scores/.boxes）；boxes 是
        # numpy 数组，禁真值判断（`or` 会 raise），逐字段 None 检查。
        txts = out.txts if out.txts is not None else []
        scores = out.scores if out.scores is not None else []
        boxes = out.boxes if out.boxes is not None else []
        items = []
        for box, text, _score in zip(boxes, txts, scores):
            text = _norm_cjk(str(text).strip())
            if not text:
                continue
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            x, y = min(xs), min(ys)
            x2, y2 = max(xs), max(ys)
            items.append({
                "text": text,
                "x": int(x), "y": int(y),
                "w": int(x2 - x), "h": int(y2 - y),
            })
        return items
    except Exception as e:
        logger.warning(f"OCR 识别失败: {e}")
        return []

# ---------- 消息块分析（组合层：归属只用头像，用户定案） ----------

def _region_fingerprint(img: Image.Image, box: tuple | None) -> int | None:
    """块区域感知哈希（dhash 8×8：9×8 灰度后比较水平相邻像素）。

    用途：群聊全接收模式的「已入史游标」判重。视觉通道没有跨轮消息 id
    （WeChatMessage.id 是批内序号 visual_N），块几何又会随滚动整体位移；
    只有像素内容在重复截帧之间稳定，所以用内容指纹判断「这张图/表情是不是
    刚才已经处理过的那条」。

    动画表情逐帧不同 → 指纹会变（判成新消息，宁可重复识别也不漏）。
    坐标口径与 analyze_blocks 一致（消息区 1x）。
    """
    if not box:
        return None
    try:
        t, b, l, r = (int(box[0]), int(box[1]), int(box[2]), int(box[3]))
        t = max(0, min(t, img.height - 1))
        b = max(t + 2, min(b, img.height))
        l = max(0, min(l, img.width - 1))
        r = max(l + 2, min(r, img.width))
        crop = img.crop((l, t, r, b)).convert("L").resize((9, 8))
        px = list(crop.getdata())
        bits = 0
        for y in range(8):
            row = y * 9
            for x in range(8):
                bits = (bits << 1) | (1 if px[row + x] > px[row + x + 1] else 0)
        return bits
    except Exception:
        return None


def _media_sender(lines: list[dict], media_box: tuple | None,
                  chat: str | None) -> str:
    """媒体消息的发送者名：媒体框上方那一行短文本（群聊发送者名的位置）。

    图片内部/下方的文字一律不算——真机图片里的字（'我不是'）不是消息内容，
    更不是发送者。取不到（私聊本来没有发送者行、OCR 漏读）退回会话名，
    绝不猜别的会话。
    """
    if not lines:
        return chat or ""
    top = media_box[0] if media_box else None
    cands: list[tuple[int, str]] = []
    for l in lines:
        cy = l["y"] + l["h"] // 2
        if top is not None and cy >= top - 2:
            continue
        t = (l.get("text") or "").strip()
        if not t or len(t) > 12 or re.match(r"^[\d:：\s]+$", t):
            continue
        cands.append((cy, t))
    if not cands:
        return chat or ""
    cands.sort()
    return cands[-1][1]


def analyze_blocks(img: Image.Image, colors: dict, bot_tops: list[int],
                   other_tops: list[int], skip_bot: int = 0) -> dict:
    """头像锚定的消息块分析（纯像素、无 OCR）：一条消息 = 一个头像。

    用户定案的流程（视觉层唯一入口，analyze_window 与 get_messages 共用）：
    1. 先确认 bot 最后一条消息 = 右侧头像 y 最大者（skip_bot 再往前数 N 条，
       占位回复语义保留）；2. 分析区上沿 = 该消息之后的下一条**对方**头像
       上边界，只有该上沿以下才是本轮对方新内容；3. 逐对方头像锚定一条
       消息，块 = 归属该头像的面板/媒体框并集，类型 text / image / file。
    归属只用头像（_anchor_avatar），气泡颜色只用于「找面板/媒体框」这类
    结构判定，不再参与 self/对方 判定；头像检测不到 = 该侧无新消息，
    不做任何颜色/中线降级。

    返回 dict：
      bot_last_top   int|None   bot 最后一条消息的头像 top
      region_top     int|None   分析区上沿（= 对方新消息第一条的上边框）
      other_new_tops [int,...]  本轮对方新消息的头像 top（升序）
      all_tops       [int,...]  全部头像 top（升序）
      blocks         [dict,...] 每个对方头像一条：{avatar_top, top, bottom,
                                left, right, kind, panel, media, icon, quote}
                                kind ∈ text / quote（面板下方引用竖线命中，
                                块底延伸到线底）/ image / file
      has_text       bool       含文字类消息块（text / quote）
      has_media      bool       含多媒体块（图片或文件卡片；quote 不算——
                                引用内容物不点击不裁剪，也不触发媒体防抖）
    """
    import numpy as np
    arr = np.asarray(img.convert("RGB"), dtype=np.int16)
    rh, rw = img.height, img.width
    all_tops = sorted(set(bot_tops) | set(other_tops))
    last_bot_top = None
    if bot_tops:
        skip = min(skip_bot, len(bot_tops) - 1)
        last_bot_top = sorted(bot_tops)[-(1 + skip)]
    other_new_tops = sorted(t for t in other_tops
                            if last_bot_top is None or t > last_bot_top)
    region_top = other_new_tops[0] if other_new_tops else None
    bubbles = find_bubble_boxes(img, colors)
    panels_all = [(t, b, l, r) for (t, b, l, r, is_self) in bubbles if not is_self]
    media_raw = find_media_boxes(img, colors)
    # 面板 ↔ 媒体框互含剔除（两个方向都要）：
    # - 媒体框在面板内 = 文件卡片的类型图标，不是图片（点它会打开用户文件）
    # - 面板在媒体框内 = 图片内容里与气泡色相近的色块（真机 fixture：图片块
    #   838~1117 内被判出「气泡框」869~928），不是消息
    panels = [p for p in panels_all
              if not any(_contains(m, p) for m in media_raw)]
    media = drop_panel_contents(media_raw, panels_all)
    icons = {}
    for p in panels:
        ic = find_panel_icon(arr, p, colors)
        if ic is not None:
            icons[p] = ic
    blocks = []
    for T in other_new_tops:
        anchored = [p for p in panels if _anchor_avatar(p[0], all_tops) == T]
        anchored_media = [m for m in media if _anchor_avatar(m[0], all_tops) == T]
        nxt = [t for t in all_tops if t > T]
        cap = (min(nxt) - 1) if nxt else (rh - 1)
        boxes = anchored + anchored_media
        panel = anchored[0] if anchored else None
        if boxes:
            bottom = min(max(b[1] for b in boxes), cap)
            left = min(b[2] for b in boxes)
            right = max(b[3] for b in boxes)
        else:
            # 头像在、框没检到（气泡色漂移等）：块范围退到下一个头像为止，
            # 类型按文字处理，保证该头像新消息的文字仍被读走；不做归属降级。
            bottom, left, right = cap, 0, rw
        # 引用竖线只对「有面板」的块检测（真图片消息没有面板）。命中即引用
        # 消息：面板外的游离媒体框是引用内容物（缩略图/文件图标），不当图片。
        quote = detect_quote_line(arr, colors, panel) if panel is not None else None
        quote_media = None
        if quote:
            # 引用内容物专用检测（低阈值）：通用媒体判据 40px 闸漏窄缩略图
            # （真机 30×55），这里在竖线条带内 24px 起判
            quote_media = find_quote_content_box(arr, colors, panel, quote)
        if panel is not None and icons.get(panel) is not None:
            kind = "file"
        elif panel is not None:
            # 有气泡面板 = 文字类消息（真图片媒体裸奔无面板）——面板下方
            # 竖线命中 → quote（块底延伸到线底，引用行才读得到）；否则 text
            # （游离媒体框若竖线漏检也按 text 处理，文字优先，绝不误判图片）。
            kind = "quote" if quote else "text"
        elif anchored_media:
            kind = "image"
        else:
            kind = "text"
        if quote:
            # 块底沿延伸到引用区底部：引用文字行在面板下方，按旧底沿（面板
            # 底）会被行归位整行丢弃（真机实测：引用文字从未进过模型）。
            bottom = max(bottom, quote[1] + 2)
        # 内容指纹（仅媒体/空块需要）：图片取媒体框，小表情取块顶一段窄带
        # （块底会延伸到下一个头像，带上下邻消息，不能整块哈希）。
        fp_src = None
        if kind == "image":
            fp_src = (anchored_media[0] if anchored_media
                      else (T, bottom, left, right))
        elif panel is None and quote is None:
            fp_src = (T, min(bottom, T + _pxr(80)), 0, rw)
        blocks.append({
            "avatar_top": T, "top": min(T, boxes[0][0]) if boxes else T,
            "bottom": bottom, "left": left, "right": right, "kind": kind,
            "panel": panel, "media": (anchored_media[0] if anchored_media else None),
            "icon": (icons.get(panel) if panel is not None else None),
            "quote": quote, "quote_media": quote_media,
            "fingerprint": _region_fingerprint(img, fp_src),
        })
    return {
        "bot_last_top": last_bot_top,
        "region_top": region_top,
        "other_new_tops": other_new_tops,
        "all_tops": all_tops,
        "blocks": blocks,
        "has_text": any(b["kind"] in ("text", "quote") for b in blocks),
        "has_media": any(b["kind"] in ("image", "file") for b in blocks),
    }

# 会话名匹配键：引号变体（全半角/弯直）与空白类字符一律剥掉。
# 与 xiaoli_app.memory_store.memory_key 同口径——但那在上层包，这里内联一份
# 避免底层（wx_backend）反向依赖上层（分层纪律）。
_KEY_QUOTE_CHARS = (
    "\u201c\u201d\u2018\u2019\u201e\u201f"
    "\u00ab\u00bb\u2039\u203a"
    "\u300c\u300d\u300e\u300f"
    "\uff02\u02bc\u0060\u00b4\"'"
)


def _norm_chat_key(name: str) -> str:
    """会话名归一化：剥引号变体与空白，供「按名找会话」匹配用。

    OCR 对引号半/全角极不稳（真机：「“闲聊”集团」会读出「闲聊”集团」
    「"闲聊"集团」「“ 闲聊 ” 集团」等变体），原样比较会找不到目标会话。
    """
    s = str(name or "").translate(str.maketrans("", "", _KEY_QUOTE_CHARS))
    return re.sub(r"\s+", "", s)


def _same_chat_name(a: str, b: str) -> bool:
    """两个会话名是否同一会话（容忍 OCR 变体与漏字）。

    归一化后相等，或一方是另一方的前缀。真机 OCR 会把「“闲聊”集团」读成
    「闲聊"集团」「闲聊”」等残缺形态；严格相等会把"同一会话"判成"不同会话"，
    于是对已选中的条目白点一下 → toggle 取消选中 → 消息区变空。
    """
    ka, kb = _norm_chat_key(a), _norm_chat_key(b)
    if not ka or not kb:
        return False
    return ka == kb or ka.startswith(kb) or kb.startswith(ka)


# 引用判型的文件名信号（用户定案：按「发送人：简笔画图标+文件名文字+类型
# 图标」的格式判文件引用，不看扩展名是否精确）。宽松文件名 token 作并联
# 信号——覆盖冒号被 OCR 吃掉、后缀读花（真机 xlsx→xIsx）的残缺形态；完整
# 文件名提取在上层 xiaoli_app.file_text——底层不反向依赖上层，这里内联。
_QUOTE_FILE_HINT_RE = re.compile(
    r"[\w\u4e00-\u9fff][\w\u4e00-\u9fff\-.+()（）]+?"
    r"\.[A-Za-z][A-Za-z0-9]{1,4}(?![A-Za-z0-9])")


def _line_overlaps_box(l, content_box, pad=4):
    """OCR 行的 x 跨度是否与内容物框相交（容差 pad）。行缺坐标（测试桩）
    返回 False——无法判定时不剔除。"""
    x, w = l.get("x"), l.get("w")
    if x is None or w is None:
        return False
    bl, br = content_box[2], content_box[3]
    return x < br + pad and x + w > bl - pad


def _quote_file_text_signal(below_lines, content_box):
    """「冒号后有正文文字」的几何判定：存在一行，其 x 跨度与内容物框**不相交**
    （文件名文字在类型图标左侧；缩略图内嵌文字的行落在缩略图框里 → 不算），
    且行内冒号后还有实质内容。行缺坐标（测试桩）时不给信号。"""
    if not content_box or len(content_box) != 4:
        return False
    for l in below_lines:
        if _line_overlaps_box(l, content_box):
            continue  # 与内容物框相交 → 缩略图内嵌文字，不算文件名
        text = str(l.get("text") or "")
        m = re.search(r"[:：]", text)
        if m and text[m.end():].strip():
            return True
    return False


def _quote_marker(below_lines, has_content=False, content_box=None):
    """引用区 OCR 行 → 注入前缀（纯函数，单测直测）。

    has_content：该引用块检出了内容物（缩略图/文件图标，find_quote_content_box
    或通用媒体框）。判型按用户定案的格式规则：
    - **文件引用** = 「发送人：简笔画图标+文件名文字+类型图标」——文字信号取
      `_quote_file_text_signal`（冒号后的正文行在内容物框左侧不相交）或宽松
      文件名 token（冒号被 OCR 吃掉/后缀读花的残缺形态，xlsx→xIsx 真机事故）
      任一命中；标注整行进模型，交按名定位的文件流程（定位不到就带着文件
      名文字降级为文字引用，绝不判成图片去点类型图标）；
    - **图片引用**：标注只留名字（「[引用 X发来的图片]」），缩略图内嵌的 OCR
      文字（真机事故：图上印的「好耶」被读走）不进标注——原图会被捕获随调
      发给模型，文字留着反而误导判型。
    无内容物保持旧逻辑（名字行以冒号结尾 = 图片引用）。
    """
    # 内容物框内的 OCR 行（缩略图内嵌文字/类型图标的字形，真机「好耶」、
    # Excel 图标「X」）不进标注——图被捕获随调/文件按名走流程，这些字留着
    # 只会误导判型与模型。
    kept = [l for l in below_lines
            if not (has_content and content_box
                    and _line_overlaps_box(l, content_box))]
    q = re.sub(r"\s+", " ",
               " ".join(l["text"] for l in kept)).strip()
    if not q:
        return ""
    if has_content:
        if _QUOTE_FILE_HINT_RE.search(q.replace("·", ".")) \
                or _quote_file_text_signal(kept, content_box):
            return f"[引用 {q}] "
        name = below_lines[0]["text"].strip().rstrip(":：").strip()
        return f"[引用 {name}发来的图片] "
    name = q.rstrip(":：").strip()
    if name and q.endswith((":", "：")):
        return f"[引用 {name}发来的图片] "
    return f"[引用 {q}] "

# ---------- 后端实现 ----------

class VisualBackend:
    """PrintWindow + 本地 OCR 的微信视觉后端。

    实现 wx_backend.WeChatBackend 协议。所有读操作：截图 → 区域 diff →
    有变化才 OCR。发送：坐标点击聚焦 + 键盘输入 + Enter。

    双主题：微信浅色/深色两套界面的像素判据不同（气泡与背景的明暗关系相反、
    色差量级也不同），初始化时识别一次主题并落 `_theme`，运行时每次分析由
    `detect_bubble_colors` 回带本帧主题、变化即跟随（用户在设置里切主题不用
    重启程序）。判据分叉点全在 visual_vision 的 `colors["theme"]` 上。
    """

    name = "visual"

    def __init__(self, poll_region: bool = True, **kwargs: Any):
        self._hwnd = None
        self._last_shot: Image.Image | None = None
        self._poll_region = poll_region
        self._closed = False
        # 最小化让权（True = 不自动恢复窗口，暂停监听等用户恢复；由 bot 按配置启用）
        self.wechat_minimize_yield = False
        self._yield_reason = None
        self._activity_path = None
        # 显示缩放过高导致微信折叠窄栏布局：_layout_key = 触发暂停的档位
        # （None = 正常）；_layout_unsupported = True 时视觉读取整体暂停。
        self._layout_key: int | None = None
        self._layout_unsupported = False
        # 消息发送方式：background（默认：文字 WM_CHAR；媒体后台剪贴板定向
        # 粘贴，不置前、粘贴后恢复剪贴板）/ clipboard（旧方案：置前微信 + 剪贴板粘贴）
        self.send_mode = "background"
        # 操作区域高亮（纯视觉提示）：总开关由 bot 在 _connect_wx 按配置写入
        # （配置默认开，见 config_store.AI_DEFAULTS）；后端自身初值 False，
        # 避免直接实例化（测试/工具）时弹出叠加层。overlay_foreground_only =
        # 仅微信在前台时显示。
        self.overlay_enabled = False
        self.overlay_foreground_only = True
        self._session_coords: dict[str, tuple[int, int]] = {}  # 会话名 → 屏幕中心点
        self._current_chat: str | None = None  # 当前选中的会话（微信 toggle 行为：已选中再点会取消）
        self._current_title: str | None = None  # 当前会话标题（read_title 权威名称）
        self._current_is_group: bool = False  # 当前会话是否群聊（标题含括号人数）
        # 界面主题：None = 尚未识别（connect 时按会话列表区∪消息区判定）。
        # 未知期间一律按深色判据（历史行为，且深色判据在浅色下只是退化不会崩）。
        self._theme: str | None = None
        # 选中行高亮色：命中该色 = 微信已选中该会话，调用方不点击防 toggle
        # 取消选中——像素判定零 OCR，事件热路径第一道闸。默认值按主题取真机
        # 实测色（深色 (13,168,105) / 浅色 (21,172,112)）；点击成功后
        # _learn_selected_row_color 会重采样覆盖，主题切换时回到该主题初值。
        self._selected_row_color: tuple[int, int, int] = _SELECTED_ROW_COLOR["dark"]
        # 强制窗口几何的复查节流时间戳（见 enforce_window_geometry）
        self._size_check_at: float = 0.0
        # 实测会话|聊天分界列（_measure_boundary）：窗口逻辑宽 < 标定宽时
        # 微信压缩会话列，静态锚 543.4×k 失准——空谷扫描实测值覆盖之。
        # _boundary_key = 上次测量时的截图尺寸 + 缩放档位（两者都不变不重扫）。
        self._boundary_x: int | None = None
        self._boundary_key: tuple | None = None
        # 三区域恒为模块内置常量（用户自定义标定已撤回，见文件头注释）
        self._apply_regions()

    def _apply_regions(self, size: tuple[int, int] | None = None) -> None:
        """按窗口**实际尺寸**算三区域（比例口径不变，下游无需感知）。

        竖向锚点由 `regions_for_window` 分「距顶固定」与「距底固定」两类：
        窗口高度受工作区限制而变矮时（任务栏可见的机器），消息区底沿跟着
        输入面板上沿一起上移，不会把输入框算进聊天记录。无尺寸（测试桩 /
        connect 之前）用标定窗口 WINDOW_SIZE，与改前完全一致。
        """
        if not size:
            # 未显式给尺寸：已连接时取当前窗口矩形（真实物理尺寸），构造期/
            # 测试桩（无句柄）才回退标定窗口 WINDOW_SIZE
            try:
                hwnd = getattr(self, "_hwnd", None)
                rect = window_rect(hwnd) if hwnd else None
                if rect:
                    size = (rect[2], rect[3])
            except Exception:
                size = None
        w, h = size if size else target_window_size(None)
        self._session_region, self._message_region, self._title_region = \
            regions_for_window(w, h, active_scale(),
                               boundary_px=self._boundary_x)

    def _measure_boundary(self, shot: Image.Image) -> None:
        """实测会话|聊天分界列（截图尺寸或缩放档位变化才重扫，纯像素零 OCR）。

        空谷扫描（detect_boundary_x）命中 → 覆盖静态锚并立即重算三区域
        （调用方 _refresh 返回的这张截图马上按新区域裁剪）；扫不出（纯色/
        异常帧）→ 回退静态锚。

        缓存键带当前缩放档位：同分辨率下只改显示缩放时截图尺寸不变，但
        会话列物理宽度 = 逻辑列宽 × 缩放（100%→150% 时 314→466px）——不
        重扫会拿旧档位的分界把聊天区左沿错切进会话列表（标题/消息读错位）。
        """
        key = (shot.size, active_scale())
        if key == self._boundary_key:
            return
        bx = detect_boundary_x(shot)
        prev_bx = self._boundary_x
        self._boundary_key = key
        self._boundary_x = bx
        # 尺寸或缩放档位变了就必须按新键重算三区域（旧实现 bx == 旧值——
        # 尤其两者都是 None——时提前 return，换分辨率/缩放后三区域仍停在
        # 旧窗口尺寸 × 旧档位算出的比例，识别与高亮一起错位）
        self._apply_regions(shot.size)
        if bx != prev_bx:
            if bx is not None:
                logger.info(f"[分界] 实测会话|聊天分界列 x={bx}"
                            f"（窗口 {shot.size[0]}x{shot.size[1]}，"
                            f"{active_scale()}% 档）")
            elif prev_bx is not None:
                logger.info(f"[分界] 空谷扫描未命中，回退静态锚"
                            f"（窗口 {shot.size[0]}x{shot.size[1]}，"
                            f"{active_scale()}% 档）")

    # ---- 强制窗口几何（尺寸强制 + 出屏救援；位置不钉死）----

    def enforce_window_geometry(self, force: bool = False,
                                now: float | None = None) -> bool:
        """把微信窗口钉回标定的**逻辑尺寸**（物理 = 标定 × k，放不下则按工作区收口）。

        为什么强制尺寸：三区域比例与全部像素判据（头像窄带 = 区域宽 2%~14%、
        气泡/媒体闸、媒体框尺寸闸）都按那台 1300x1610 的窗口标定——窗口尺寸
        一变这些常量整体错位（真机事故：窗口拉大后聊天区左边界从 0.415 挪到
        0.246，消息区左沿切进聊天区 → 整列头像检不出、消息读不到）。

        为什么按工作区收口：任务栏**没有隐藏**的机器上工作区只有 ~1516 高，
        1610 的窗口放不下，系统会把窗口截短——不改目标就会每轮复查都判
        "尺寸不对"、每秒重设一次并作废截图（真机事故：任务栏一显示，读取
        全废）。收口后目标 = 工作区高度，窗口矮一截由 `regions_for_window`
        的顶/底锚点接住（消息区仍是「聊天记录」那一段）。

        为什么位置只救援不钉死：点击是屏幕绝对坐标，窗口（部分）移出屏幕后
        pyautogui 点到屏幕外（切会话、点图片、发送全失灵），所以出屏必须拉回
        （`pull_window_into_view`，按窗口所在显示器工作区、可见内容口径）；
        但屏幕内的位置由用户说了算——历史缺陷：曾按「启动瞬间锚定 + 之后
        钉死」实现，启动时窗口恰好被用户挪在旁边（348,0）就把那当成用户的
        位置，用户想把窗口拖回右半屏被拽回 13 次（真机日志）。现在可见范围
        内的移动一概不管，只有越出工作区才出手。

        - `connect()` 里 `force=True` 调一次（对齐尺寸 + 出屏救援）；
        - 消息监听每轮（`iter_unread_sessions`）与每次截图分析入口
          （`analyze_window` / `get_messages`）复查一次。

        节流：复查间隔 `_SIZE_CHECK_INTERVAL`，调整后静置 `_SIZE_SETTLE`
        再复查（等微信重绘，避免和用户拖动打架打成一串调整）。容差
        `_SIZE_TOL` 像素（渲染取整/贴边吸附不折腾）。最大化窗口先
        SW_RESTORE 再改（SetWindowPos 对最大化窗口行为不可靠）。
        返回是否发生了调整。"""
        # getattr 兜底：测试常用 VisualBackend.__new__ 直构桩（不走 __init__），
        # 本方法挂在监听/分析热路径上，不能因为桩缺属性就抛异常
        if getattr(self, "_hwnd", None) is None or getattr(self, "_closed", False):
            return False
        t = time.monotonic() if now is None else now
        if not force and t < getattr(self, "_size_check_at", 0.0):
            return False
        self._size_check_at = t + _SIZE_CHECK_INTERVAL
        rect = window_rect(self._hwnd)
        if not rect:
            return False
        # 档位实时复查：窗口被拖到另一块缩放不同的屏时，判据口径随之换算
        # （窗口目标只看工作区，与档位无关——下轮复查生效）
        scale = monitor_dpi_scale(self._hwnd)
        if scale and scale != active_scale():
            set_active_scale(scale)
            logger.info(f"📏 显示缩放变化 → {scale}%，判据口径已跟随")
        area = monitor_work_area(self._hwnd)
        # 目标尺寸 = 工作区右半（用户定案：物理尺寸恒为半屏，跨档位不变）；
        # 工作区读不到时回退标定尺寸再按现有 rect 收口
        want_w, want_h = target_window_size(area)
        if area:
            want_w = min(want_w, max(1, area[2] - area[0]))
            want_h = min(want_h, max(1, area[3] - area[1]))
        # 布局过窄守卫：半屏窗口逻辑宽 < 下限 → 微信折叠窄栏布局（真机
        # 2560x1600@250% 逻辑宽 512px），三区域/空谷判据全失准。明确告警
        # 并暂停视觉读取（_refresh 返回 None），用户调低缩放后自动恢复；
        # 窗口仍照常回半屏，恢复后无需重启。
        cur_scale = active_scale()
        logical_w = (want_w * 100.0 / cur_scale) if cur_scale else 0.0
        too_narrow = bool(cur_scale and logical_w < _MIN_STANDARD_LOGICAL_W)
        if too_narrow:
            if getattr(self, "_layout_key", None) != cur_scale:
                self._layout_key = cur_scale
                self._layout_unsupported = True
                logger.warning(
                    f"[缩放] 显示缩放 {cur_scale}% 下半屏窗口逻辑宽仅 "
                    f"{logical_w:.0f}px（<{_MIN_STANDARD_LOGICAL_W}px），"
                    "微信会折叠成窄栏布局无法读取——请把显示缩放调低或提高分辨率")
                self._log_yield_activity(
                    "issue", "显示缩放过高，视觉通道已暂停",
                    f"{cur_scale}% 缩放下窗口逻辑宽 {logical_w:.0f}px 过窄，"
                    "微信进入窄栏布局；请调低显示缩放或提高分辨率",
                    reason="layout_too_narrow")
        elif getattr(self, "_layout_key", None) is not None:
            self._layout_key = None
            self._layout_unsupported = False
            logger.info(f"[缩放] 窗口逻辑宽 {logical_w:.0f}px 已恢复正常布局，"
                        "视觉通道恢复读取")
            self._log_yield_activity(
                "info", "显示缩放已恢复，继续监听",
                "窗口逻辑宽恢复正常，视觉通道恢复读取",
                reason="layout_restored")
        touched = []
        if abs(rect[2] - want_w) > _SIZE_TOL \
                or abs(rect[3] - want_h) > _SIZE_TOL:
            try:
                if u32.IsZoomed(self._hwnd):
                    u32.ShowWindow(self._hwnd, 9)  # SW_RESTORE
                    time.sleep(0.3)
            except Exception:
                pass
            # 只改尺寸，位置保持当前左上角（不钉死）
            if not position_window(self._hwnd, rect[0], rect[1], want_w, want_h):
                logger.warning("[窗口] 强制窗口尺寸失败（句柄异常？），下一轮重试")
                return False
            touched.append(f"尺寸 {want_w}x{want_h}（原 {rect[2]}x{rect[3]}）")
            rect = window_rect(self._hwnd) or rect
        # 出屏救援：可见内容越出工作区才拉回（完整可见时不做任何事）
        final = pull_window_into_view(self._hwnd)
        if final is not None and final != (rect[0], rect[1]):
            touched.append(f"位置拉回可见范围 {final}（原 {rect[0]},{rect[1]}）")
        # 区域随窗口实际尺寸重算（矮窗口下消息区底沿贴住输入面板上沿；
        # 尺寸没变也重算一次，纯本地换算，代价可忽略）
        self._apply_regions((rect[2], rect[3]))
        if not touched:
            return False
        logger.info("[窗口] 微信窗口已强制回标定几何：" + "、".join(touched))
        # 几何一变，上一帧截图（及其坐标系）作废：丢弃，免得拿旧坐标算点位
        self._last_shot = None
        self._size_check_at = t + _SIZE_SETTLE
        return True

    # ---- 界面主题（浅色 / 深色）----

    @property
    def theme(self) -> str | None:
        """当前生效的界面主题："light" / "dark"；尚未识别时为 None。"""
        return self._theme

    def detect_theme(self, shot: Image.Image | None = None) -> str | None:
        """识别微信界面主题（"light"/"dark"），截图失败返回 None。

        取会话列表区 ∪ 消息区的像素中位亮度判定。**不喂整窗**：微信 4.x 的
        窗口顶栏两套主题下都是深色（跟系统主题走），整窗中位会被它带偏；也不
        只看消息区：窗口刚打开时消息区可能空着。两区判定不一致时以会话列表区
        为准（列表任何时候都有内容，消息区可能被一张大图占满）。
        """
        if shot is None:
            shot = self._refresh(force=True, foreground=False)
        if shot is None:
            return None
        w, h = shot.size
        themes = []
        for (rl, rt, rr, rb) in (self._session_region, self._message_region):
            crop = shot.crop((int(w * rl), int(h * rt), int(w * rr), int(h * rb)))
            themes.append(estimate_theme(crop))
        return themes[0] if themes[0] == themes[1] else themes[0]

    def _note_theme(self, theme: str | None) -> None:
        """记录本帧主题；变化时套用主题相关默认值并记日志（主题未知忽略）。"""
        if theme not in ("light", "dark") or theme == self._theme:
            return
        prev = self._theme
        self._theme = theme
        self._selected_row_color = _SELECTED_ROW_COLOR[theme]
        if prev is not None:
            logger.info(f"🎨 微信界面主题切换：{_THEME_LABELS[prev]} → "
                        f"{_THEME_LABELS[theme]}（像素判据已跟随）")

    # ---- 协议：连接 ----

    def connect(self) -> bool:
        hwnd = find_wechat_window()
        if hwnd is None:
            raise BackendUnavailableError("未找到微信主窗口（请确认微信已登录并打开）")
        # 显示缩放档位：判据常量全部按 175% 真机标定，微信布局按逻辑像素
        # 固定（150% 真机实测验证），任意档位均可工作——窗口逻辑尺寸钉在
        # 标定值（物理 = 标定 × k），判据经 visual_scale 口径表换算。检测
        # 不出缩放（0）fail-open：按标定档口径工作并告警。
        scale = monitor_dpi_scale(hwnd)
        if scale:
            set_active_scale(scale)
            logger.info(f"📏 显示缩放 {scale}%——判据按 k={_k():.3f} 换算"
                        "（窗口恒为工作区右半屏）")
        else:
            logger.warning("📏 未能检测显示缩放，按标定档 175% 口径工作")
        self._hwnd = hwnd
        # 窗口几何：尺寸不再交给用户设置——逻辑尺寸钉在标定值（物理尺寸
        # 随档位 = 标定 × k，三区域与判据口径同源）；位置由用户自由摆放，
        # 只在（部分）移出屏幕导致点击失效时拉回可见范围。这里先对齐一次，
        # 之后每轮消息监听与每次分析入口复查（enforce_window_geometry）。
        self._ensure_not_iconic(force_restore=True)
        self.enforce_window_geometry(force=True)
        shot = capture_window(hwnd)
        if shot is None:
            raise BackendUnavailableError("PrintWindow 截图失败")
        self._last_shot = shot
        theme = self.detect_theme(shot)
        self._note_theme(theme)
        if theme:
            logger.info(f"🎨 识别到微信界面：{_THEME_LABELS[theme]}模式"
                        f"（气泡/媒体判据按该主题工作）")
        else:
            logger.warning("🎨 未识别到微信界面主题（截图区域为空），暂按深色判据工作")
        logger.info(f"✅ 视觉后端已连接（窗口 0x{hwnd:x} {shot.size[0]}x{shot.size[1]}）")
        return True

    def _foreground(self) -> bool:
        """把微信窗口强制置前（仅语音发送、媒体捕获等显式需要前台的链路用）。

        常规消息读取/点击/文本与文件发送已改为后台窗口消息（PrintWindow
        截图实测被全屏窗口遮挡仍可读，PostMessage 点击 / WM_CHAR 输入 /
        后台定向粘贴均不置前）；这里保留给语音发送（SendInput 右 Alt +
        虚拟声卡）、媒体捕获（查看器 Ctrl+C/ESC + 屏幕截图）以及调用方
        显式传 foreground=True 的场景。

        已在前台时快速返回（不 Alt 空击、不 sleep）。Windows 前台锁：
        非前台进程调用 SetForegroundWindow 会被静默拒绝，先 Alt 空击解除
        锁定；窗口最小化先 SW_RESTORE 恢复。"""
        if self._hwnd is None:
            return False
        try:
            if u32.GetForegroundWindow() == self._hwnd:
                return True  # 已在前台，无需操作
            if u32.IsIconic(self._hwnd):
                u32.ShowWindow(self._hwnd, 9)  # SW_RESTORE
            try:
                # VK_MENU(Alt) 空击解除前台锁
                u32.keybd_event(0x12, 0, 0, 0)
                u32.keybd_event(0x12, 0, 2, 0)  # KEYEVENTF_KEYUP
            except Exception:
                pass
            u32.SetForegroundWindow(self._hwnd)
            time.sleep(0.2)
            return True
        except Exception as e:
            logger.warning(f"[前置] 微信窗口置前失败: {e}")
            return False

    # ---- 协议：会话 ----

    def _log_yield_activity(self, status, title, summary,
                            reason="minimize_yield"):
        try:
            from xiaoli_app.activity_store import ActivityStore
            ActivityStore(getattr(self, "_activity_path", None)).add(
                status=status, title=title, summary=summary,
                reason=reason)
        except Exception:
            pass

    def _ensure_not_iconic(self, force_restore: bool = False) -> bool:
        """最小化哨兵：微信最小化后 GetWindowRect 返回任务栏占位矩形，
        PrintWindow 只能产出 ~276x45 的垃圾小图，红圈检测恒 0——静默漏
        消息（真机实测：不报错、不返回 None，就是看不见）。

        wechat_minimize_yield=True 且非 force_restore（连接阶段强制恢复以便
        截图）→ 让权模式：不拉回窗口，记 _yield_reason 并返回 True（调用方
        跳过本轮），用户手动恢复窗口后自动清除并继续。
        旧行为（默认 False）→ SW_RESTORE 恢复并告警。返回是否处于最小化态。"""
        if self._hwnd is None:
            return False
        try:
            if not u32.IsIconic(self._hwnd):
                if getattr(self, "_yield_reason", None):
                    self._yield_reason = None
                    logger.info("[让权] 微信窗口已恢复，继续监听")
                    self._log_yield_activity("info", "微信窗口已恢复",
                                             "继续监听消息")
                return False
        except Exception:
            return False
        if getattr(self, "wechat_minimize_yield", False) and not force_restore:
            if getattr(self, "_yield_reason", None) != "minimized":
                self._yield_reason = "minimized"
                logger.info("[让权] 微信窗口被最小化——不自动恢复窗口，暂停监听等待你恢复")
                self._log_yield_activity(
                    "skip", "微信窗口被最小化，已让权",
                    "不自动拉起窗口；恢复微信窗口后自动继续监听")
            return True
        u32.ShowWindow(self._hwnd, 9)  # SW_RESTORE
        time.sleep(0.3)
        logger.warning("[哨兵] 微信窗口被最小化，已自动恢复——最小化期间无法监听消息，请勿最小化微信")
        return True

    def _refresh(self, force: bool = False,
                 foreground: bool = False) -> Image.Image | None:
        """截图并做区域变化检测；无变化且非 force 时返回 None。

        默认后台静默截图（foreground=False）：PrintWindow 在微信被全屏
        置顶窗口完全遮挡时真机实测仍可读，常规读取/点击/发送一律不置前，
        不再打断用户。foreground=True 仅供语音发送、媒体捕获等显式需要
        前台的链路使用，会先 _foreground 把微信窗口置前。
        """
        if self._hwnd is None:
            raise BackendUnavailableError("后端未连接")
        if getattr(self, "_layout_unsupported", False):
            return None  # 缩放过高→微信窄栏布局：暂停读取等用户调低缩放
        if foreground:
            self._foreground()  # 被遮挡时 PrintWindow 返回黑图，先置前
        shot = capture_window(self._hwnd)
        if shot is None:
            return None
        # 尺寸骤缩哨兵：最小化/占位残帧（真机 276x45）远小于正常窗口面积，
        # 丢弃本帧并触发恢复（第二道防线，IsIconic 哨兵之外兜底）
        last = self._last_shot
        if last is not None:
            lw, lh = last.size
            if lw * lh > 0 and shot.size[0] * shot.size[1] < (lw * lh) * 0.15:
                logger.warning("[哨兵] 截图尺寸骤缩（疑似最小化占位帧），丢弃本帧")
                self._ensure_not_iconic()
                return None
        # 分界列实测：窗口尺寸变化时重扫（空谷扫描纯像素零 OCR），命中即
        # 覆盖静态锚并重算三区域——本帧随后的区域裁剪立即用新值。
        self._measure_boundary(shot)
        if not force and self._last_shot is not None:
            w, h = shot.size
            region = (
                int(w * self._session_region[0]), int(h * self._session_region[1]),
                int(w * self._session_region[2]), int(h * self._session_region[3]),
            )
            if not region_changed(self._last_shot, shot, region):
                return None
        self._last_shot = shot
        return shot

    def read_title(self, foreground: bool = False) -> str | None:
        """读右侧消息区顶部的当前会话标题（OCR）。

        标题是当前会话的权威名称：私聊即会话名，群聊形如
        '闲聊"集团(5)'（括号内人数）。返回标题原文；区域为空/失败返回 None。
        调用方用 parse_title 解析会话名与群聊标记。

        foreground：默认 False 后台静默截图（PrintWindow 被遮挡实测仍可读）；
        True 仅供语音等显式需要前台的链路使用（先置前微信再截图）。
        """
        shot = self._refresh(force=True, foreground=foreground)
        if shot is None:
            return None
        w, h = shot.size
        region = shot.crop((
            int(w * self._title_region[0]), int(h * self._title_region[1]),
            int(w * self._title_region[2]), int(h * self._title_region[3]),
        ))
        # 1x 原生 OCR（去 2x）：新引擎小字 1x 精度与 2x 持平（真机 conf 1.0），
        # 省一次 LANCZOS 放大和一半 OCR 耗时（820ms → ~110ms）
        items = ocr_image(region)
        # 标题可能被 OCR 拆成多段（真机：'"闲聊"' + '集团(5)' 两个独立项），
        # 按 x 排序拼接，而非只取最长单行——否则群聊标题缺左半
        texts = []
        for it in sorted(items, key=lambda i: i["x"]):
            t = (it["text"] or "").strip()
            if len(t) < 2 or not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", t):
                continue  # 排除单字符按钮噪声（如 'X'）与纯符号
            texts.append(t)
        return "".join(texts) or None

    def iter_sessions(self) -> Iterator[str]:
        """整窗 OCR + 按 y 聚类识别会话项。

        背景（实测）：Windows OCR 对整窗识别最准（会话列表区域放大 2 倍会把
        真机出现过整字误读，如人名被读成完全无关的另外三字）。整窗 OCR 中每个会话项可能拆成多行——
        主名（'联系人丁'）+ 标签行（'[ 视频 ]'）+ 消息预览（'群聊-联系人丁：…'）。
        按 y 聚类（同项行 y 差 < 36px，会话项间距 ~110px）合并，取聚类内
        第一个非标签文本为会话名，坐标为该行中心。

        会话列表列判定：x < 窗口宽*0.49（实测时间戳列 x≈432 在 58% 处，
        会话名 x≤365≈49%）。过滤 '搜索' 框与时间戳/日期行。
        """
        shot = self._refresh(force=True)
        if shot is None:
            return
        self._extract_session_names(shot)
        for name in self._session_coords:
            yield name

    def _extract_session_names(self, shot: Image.Image) -> dict[str, tuple[int, int]]:
        """整窗 OCR → 会话名 → 屏幕中心坐标（写 self._session_coords 并返回）。

        返回 {会话名: (屏幕x, 屏幕y)}；复用 iter_sessions 的聚类与清理逻辑，
        供 iter_sessions / iter_unread_sessions 共享。
        """
        w, h = shot.size
        items = ocr_image(shot)
        self._session_coords.clear()
        win_l, win_t = window_origin(self._hwnd)
        session_x_max = w * self._session_region[2]  # 列表区右边界（不含容差——+0.17 会把置顶会话的顶部标题 x≈0.42w 误纳为会话条目）

        # 1. 预筛选：会话列表列 + 过滤搜索框/时间戳
        cand = []
        for it in items:
            name = (it["text"] or "").strip()
            if not name or it["x"] >= session_x_max:
                continue
            if re.match(r"^[\d:：\s昨天前天上午下午晚上]+$", name):
                continue
            if "搜索" in name and len(name) <= 4:
                continue
            if len(name) < 2:
                continue
            cand.append(it)

        # 2. 按 y 聚类（标签行如 '[ 视频 ]' 与所属主名 y 差 ~38px，会话项间距 ~114px。
        #    阈值 45：并入标签/预览行，分隔不同会话项。）
        # 3. 每聚类取主名（标签/预览行除外 + OCR 残留清理，与条带路径共用）
        for cluster in self._cluster_list_rows(cand):
            picked = self._pick_main_name(cluster)
            if not picked:
                # 无主名（全是标签/预览）→ 跳过
                continue
            name, main_line = picked
            cx = win_l + main_line["x"] + main_line["w"] // 2
            cy = win_t + main_line["y"] + main_line["h"] // 2
            self._session_coords[name] = (cx, cy)
        return self._session_coords

    @staticmethod
    def _cluster_list_rows(blocks: list[dict]) -> list[list[dict]]:
        """按 y 把列表区 OCR 行聚成会话行（标题/标签/预览 y 差 <45px 同项）。

        会话项间距 ~110px、项内标题→预览 ~35px：阈值 45 恰好并入同项、
        分隔不同项。整表提名与按名定位共用本函数——两处各写一遍聚类必然
        漂移（真机缺陷：按名定位没聚类，把群聊预览行当成会话名）。
        """
        clusters: list[list[dict]] = []
        for it in sorted(blocks, key=lambda b: b["y"]):
            if clusters and it["y"] - clusters[-1][-1]["y"] < _pxr(45):
                clusters[-1].append(it)
            else:
                clusters.append([it])
        return clusters

    def _list_title_rows(self, blocks: list[dict]) -> list[tuple[str, dict, str]]:
        """列表区 OCR 行 → [(标题名, 标题行对象, 归一化键)]，每会话行只留标题行。

        预览行（群聊「发送者：内容」、私聊正文）、`[视频]/[图片]` 标签行、
        时间戳行都不是候选——它们由 `_pick_main_name` 在聚类内剔除。
        这是「按名定位」的单一事实源：**不得**直接拿原始 OCR 行做名字匹配
        （真机缺陷：群聊预览「联系人甲：yes, is me」被当成会话「联系人甲」命中，
        点击落进群里，随后标题复验不过 → 主动发起/追尾每次都被放弃）。
        """
        rows: list[tuple[str, dict, str]] = []
        for cluster in self._cluster_list_rows(blocks):
            picked = self._pick_main_name(cluster)
            if not picked:
                continue
            name, line = picked
            key = _norm_chat_key(name)
            if key:
                rows.append((name, line, key))
        return rows

    @staticmethod
    def _pick_main_name(lines: list[dict]) -> tuple[str, dict] | None:
        """从一组 OCR 行里挑会话主名，返回 (名字, 行对象)。

        跳过纯标签行/预览行/时间戳行，清理 OCR 残留（首尾非内容字符、
        引号内空格）。条带与整表两条提名路径共用同一套规则，保证名字
        口径一致；行对象供整表路径计算屏幕坐标。"""
        for it in sorted(lines, key=lambda i: i["y"]):
            t = (it.get("text") or "").strip()
            if not t or len(t) < 2:
                continue
            if re.match(r"^[\d:：\s昨天前天上午下午晚上]+$", t):
                continue
            if "搜索" in t and len(t) <= 4:
                continue
            if re.match(r"^[\s\[\]【】「」]*$", t):
                continue
            if "：" in t or ":" in t:
                continue
            if re.match(r"^[\s\[\]]{0,2}[\u4e00-\u9fff]{1,4}[\s\[\]]{0,2}$", t) \
                    and len(t) <= 6 and ("[" in t or "]" in t):
                continue
            # 只清引号内侧的 OCR 空格，**不剥首尾符号**——名字开头的引号/
            # emoji 属于名字本身（历史缺陷：剥首把 OCR 读对的「“闲聊”集团」
            # 削成「闲聊”集团」，再经键归一化成「闲聊集团」，用户在记忆页
            # 看到的是残缺名；真机日志 303 次「闲聊”」即此因）。
            name = t.strip()
            name = re.sub(r"\"\s+", "\"", name)
            name = re.sub(r"\s+\"", "\"", name)
            if name:
                return name, it
        return None

    def _name_at_badge(self, bcx: int, bcy: int, shot: Image.Image) -> str | None:
        """事件热路径 OCR ①：红圈所在行的会话名（只裁该行条带）。

        整表 OCR ~1.2s → 单行条带 ~0.3s。条带 = 会话列表区横向全宽 ×
        红圈 y ±58px（行高 ~110px，±58 覆盖主名+预览两行）。名字取条带内
        最上方的非标签/非预览行（与整表聚类同规则）。"""
        w, h = shot.size
        py = bcy - window_origin(self._hwnd)[1]
        l = int(w * self._session_region[0])
        r = int(w * self._session_region[2])
        half = _pxr(58)
        t0, t1 = max(0, py - half), min(h, py + half)
        if r <= l or t1 <= t0:
            return None
        strip = shot.crop((l, t0, r, t1))
        items = ocr_image(strip)
        if not items:
            return None
        picked = self._pick_main_name(items)
        return picked[0] if picked else None

    def iter_unread_sessions(self) -> Iterator[tuple[int, int]]:
        """仅迭代有未读红圈角标的会话（可选能力，wxauto 等后端可不提供）。

        **全程零 OCR**（用户定案：会话名在切过去之后，跟消息内容一起读）：
        1. 最小化哨兵 + 后台静默截图 → 红圈像素检测（毫秒级）
        2. 逐个红圈（按屏幕 y 自上而下）：
           a. `_is_row_selected(红圈 y)` 命中 → 该红圈属于当前已选中会话 →
              **不点击**（微信列表是 toggle：点已选中条目会取消选中、消息区变空）；
           b. 未命中 → `_click_badge_row()` 按红圈几何点击切过去（y + 45px
              横向偏移，真机标定），再用**像素复验**该行已选中；复验不过 =
              点击落空 → **不产出**（fail-closed：宁可不处理，也不认错会话）。
        3. 产出**位置条目** `(红圈中心 x, 红圈中心 y)`（屏幕坐标）。会话名不在
           这里取——`_handle_unread_session` 切过去后由 `get_messages` 的**联合
           OCR**（标题带 + 消息区一次读）给出权威名并刷新 `_current_title`。

        为什么不在迭代期读名字：列表名只是锚点、下游本来就用标题区覆盖它，
        而在迭代期读标题会白白多一次 OCR——一次处理事件本该只有联合那一次。
        真机依据：.rivet/scratch/probe_geo_judge.py（要不要切）、probe_geo_click.py
        （点击落点）、measure_ocr_budget.py（OCR 预算对比）。
        """
        if self._ensure_not_iconic():
            return  # 最小化态截图是占位垃圾（真机 276x45），恢复后下一轮再扫
        # 强制窗口尺寸：监听每轮复查一次（用户拖动/最大化/吸附都会在此被拉回，
        # 因为三区域与像素判据都按 WINDOW_SIZE 标定）
        self.enforce_window_geometry()
        if getattr(self, "_layout_unsupported", False):
            return  # 缩放过高→窄栏布局：已告警，暂停红圈扫描
        shot = self._refresh(force=True, foreground=False)  # 红圈轮询：后台静默截图，不置前打断用户
        if shot is None:
            return
        badges = _detect_red_clusters(shot, region=self._session_region)
        if not badges:
            return
        win_l, win_t = window_origin(self._hwnd)
        seen_rows: list[int] = []
        # 自上而下处理：与列表视觉顺序一致，也让「每轮只处理一个」的推进稳定
        for (bl, bt, br, bb) in sorted(badges, key=lambda b: (b[1], b[0])):
            bcx = win_l + (bl + br) // 2
            bcy = win_t + (bt + bb) // 2
            if any(abs(bcy - y) < _pxr(_BADGE_ROW_TOL) for y in seen_rows):
                continue  # 同一行的重复红圈簇：按行归并（不需要名字就能去重）
            seen_rows.append(bcy)
            if not self._is_row_selected(bcy):
                if not self._click_badge_row(bcx, bcy):
                    continue  # 点击后选中未转移 → 放弃该条目
            logger.debug(f"[未读] 红圈屏幕 ({bcx},{bcy}) → 条目（名字稍后由标题区给出）")
            yield (bcx, bcy)

    # ---------- 操作区域高亮（纯视觉提示，见 xiaoli_app.overlay） ----------

    def _ov_show(self, key, rects, ttl=None, force=False):
        """显示一个高亮阶段。关闭/空矩形/异常一律静默——视觉提示绝不能
        影响点击、输入与识别主流程。stub 直构（未走 __init__）默认关，
        避免测试桩触发真窗口。"""
        if not force and not getattr(self, "overlay_enabled", False):
            return
        rs = [r for r in (rects or []) if r]
        if not rs:
            return
        try:
            from xiaoli_app import overlay as _overlay
            _overlay.show(
                key, rs, ttl=ttl, force=bool(force),
                owner_hwnd=self._hwnd,
                foreground_only=bool(
                    getattr(self, "overlay_foreground_only", True)))
        except Exception:
            pass

    def _ov_hide(self, key):
        try:
            from xiaoli_app import overlay as _overlay
            _overlay.hide(key)
        except Exception:
            pass

    def _ov_switch(self, row_y, ttl: float = 1.4, source: str = "name",
                   row_bbox=None):
        """切会话高亮：会话列表行 + 标题带（窗口/区域缺失时静默跳过）。

        row_bbox：实测选中行 bbox（屏幕物理矩形，见 _selected_row_bbox）——
        给了就直接用它当会话行框（与微信绿条逐像素重合）；None 按 source
        （"name" OCR 名字行中心 / "badge" 红圈中心）反推过渡帧几何。
        """
        try:
            rects = []
            rr = row_bbox if row_bbox else self._session_row_rect(
                row_y, source=source)
            if rr:
                rects.append(rr)
            reg = getattr(self, "_title_region", None)
            if reg:
                tr = self._region_screen_rect(reg)
                if tr:
                    rects.append(tr)
            self._ov_show("switch", rects, ttl=ttl)
        except Exception:
            pass

    def _region_screen_rect(self, region):
        """三区域相对比例 (l, t, r, b) → 屏幕物理矩形 (l, t, r, b)。"""
        try:
            rect = window_rect(self._hwnd)
            if not rect or not region:
                return None
            win_l, win_t, w, h = rect
            if w <= 0 or h <= 0:
                return None
            l = win_l + int(w * region[0])
            t = win_t + int(h * region[1])
            r = win_l + int(w * region[2])
            b = win_t + int(h * region[3])
            if r - l < 2 or b - t < 2:
                return None
            return (l, t, r, b)
        except Exception:
            return None

    def _input_panel_rect(self):
        """整个输入面板的屏幕矩形（横向 = 消息区，纵向 = 窗口底-267k ~ -39k）。"""
        try:
            rect = window_rect(self._hwnd)
            if not rect:
                return None
            win_l, win_t, w, h = rect
            if w <= 0 or h <= 0:
                return None
            mr = getattr(self, "_message_region", None)
            if not mr:
                return None
            l = win_l + int(w * mr[0])
            r = win_l + int(w * mr[2])
            top = win_t + h - _pxr(_INPUT_PANEL_TOP_FROM_BOTTOM)
            bot = win_t + h - _pxr(_INPUT_PANEL_BOTTOM_FROM_BOTTOM)
            if r - l < 2 or bot - top < 2:
                return None
            return (l, top, r, bot)
        except Exception:
            return None

    def _input_focus_rect(self):
        """输入框聚焦点矩形（_input_box_rect 的 (l,t,w,h) → (l,t,r,b)）。"""
        try:
            box = self._input_box_rect()
        except Exception:
            box = None
        if not box:
            return None
        l, t, w, h = box
        return (l, t, l + w, t + h)

    def _session_row_rect(self, row_y, source: str = "name"):
        """会话列表某一行的屏幕矩形（横向 = 会话区，纵向按锚点 y 与来源反推）。

        source="name"：锚点 = OCR 名字行中心（行顶+40k，历史口径）；
        source="badge"：锚点 = 红圈中心（行顶+22k）——两种来源的行顶偏移
        不同（旧实现一律按 name 反推，红圈路径必整体上移约 18k）。行高统一
        113k。本方法只用于点击瞬间的过渡帧与实测失败时的回退；首选是
        _selected_row_bbox 按选中高亮色实测绿条 bbox。
        """
        try:
            rect = window_rect(self._hwnd)
            if not rect:
                return None
            win_l, win_t, w, h = rect
            if w <= 0 or h <= 0:
                return None
            sr = getattr(self, "_session_region", None)
            if not sr:
                return None
            l = win_l + int(w * sr[0])
            r = win_l + int(w * sr[2])
            if source == "badge":
                top = int(row_y) - _pxr(_SESSION_ROW_TOP_FROM_BADGE)
                bot = top + _pxr(_SESSION_ROW_HEIGHT)
            else:
                top = int(row_y) - _pxr(_SESSION_ROW_TOP_FROM_CLICK)
                bot = int(row_y) + _pxr(_SESSION_ROW_BOTTOM_FROM_CLICK)
            if r - l < 2 or bot - top < 2:
                return None
            return (l, top, r, bot)
        except Exception:
            return None

    def _selected_row_bbox(self, screen_y: int, shot=None):
        """按选中高亮色实测会话行像素块 bbox（屏幕物理坐标 (l,t,r,b) 或 None）。

        与 _is_row_selected 同一套颜色口径（_accepted_selected_colors，
        每通道容差 _ROW_COLOR_TOL）：在会话区裁剪里先按「行内命中像素数达
        阈值」找连续行带，取包含（或最靠近）锚点 screen_y 的那段，再求列
        范围。与缩放档位、分辨率、压缩布局、点击来源全部无关——框与微信
        自己的选中行绿条逐像素重合。无命中/异常返回 None（调用方回退几何）。
        传 shot 可复用调用方刚截的帧（省一次截图）。
        """
        try:
            if shot is None:
                shot = self._refresh(force=True, foreground=False)
            if shot is None:
                return None
            w, h = shot.size
            sr = getattr(self, "_session_region", None)
            if not sr:
                return None
            x0 = max(0, int(w * sr[0]))
            x1 = min(w, int(w * sr[2]))
            y0 = max(0, int(h * sr[1]))
            y1 = min(h, int(h * sr[3]))
            if x1 - x0 < 8 or y1 - y0 < 8:
                return None
            win_l, win_t = window_origin(self._hwnd)
            cy = int(screen_y) - win_t
            # 锚点上下各留一行高再多 20k：覆盖整行，又不把远处别的绿块算进来
            half = _pxr(_SESSION_ROW_HEIGHT) + _pxr(20)
            by0 = max(y0, cy - half)
            by1 = min(y1, cy + half)
            if by1 - by0 < 4:
                return None
            arr = np.asarray(
                shot.convert("RGB").crop((x0, by0, x1, by1)),
                dtype=np.int16)
            mask = np.zeros(arr.shape[:2], dtype=bool)
            for col in self._accepted_selected_colors():
                dif = np.abs(arr - np.array(col, dtype=np.int16))
                mask |= (dif <= _ROW_COLOR_TOL).all(axis=2)
            counts = mask.sum(axis=1)
            min_count = max(4, int((x1 - x0) * 0.25))
            rows = counts >= min_count
            if not rows.any():
                return None
            runs = []
            start = None
            for i, on in enumerate(rows):
                if on and start is None:
                    start = i
                elif not on and start is not None:
                    runs.append((start, i))
                    start = None
            if start is not None:
                runs.append((start, len(rows)))

            def _dist(run):
                ra, rb = by0 + run[0], by0 + run[1]
                if ra <= cy <= rb:
                    return 0
                return min(abs(cy - ra), abs(cy - rb))

            r0, r1 = min(runs, key=_dist)
            if _dist((r0, r1)) > _pxr(40):
                return None
            cols = np.where(mask[r0:r1, :].any(axis=0))[0]
            if len(cols) == 0:
                return None
            bx0 = x0 + int(cols[0])
            bx1 = x0 + int(cols[-1]) + 1
            top = by0 + r0
            bot = by0 + r1
            if bx1 - bx0 < 8 or bot - top < 8:
                return None
            return (win_l + bx0, win_t + top, win_l + bx1, win_t + bot)
        except Exception:
            return None

    def _ov_switch_refine(self, row_y, shot=None, ttl: float = 1.4,
                          source: str = "name"):
        """切换落地后用实测绿条 bbox 刷新 switch 框（拿不到保持过渡帧几何）。

        shot 可传调用方刚截的帧（_is_row_selected / read_title / _refresh
        已更新 _last_shot），省一次截图；None 时自行截一帧。
        """
        try:
            bbox = self._selected_row_bbox(row_y, shot=shot)
            if bbox:
                self._ov_switch(row_y, ttl=ttl, source=source,
                                row_bbox=bbox)
                logger.debug(f"[高亮] 切换行实测 bbox={bbox}（锚点 y={row_y}）")
                return bbox
        except Exception:
            pass
        return None

    def _voice_capsule_rect(self):
        """语音「松开发送」胶囊检测区（_capsule_green_count 同一区域：窗口
        底部 y 0.86~0.99h、x 0.5~0.95w）的屏幕矩形。"""
        try:
            rect = window_rect(self._hwnd)
            if not rect:
                return None
            win_l, win_t, w, h = rect
            if w <= 0 or h <= 0:
                return None
            return (win_l + int(w * 0.5), win_t + int(h * 0.86),
                    win_l + int(w * 0.95), win_t + int(h * 0.99))
        except Exception:
            return None

    def _blocks_read_rects(self, blocks, shot_w, shot_h):
        """analyze_blocks 的块列表 → 屏幕矩形（标题带 + 逐块面板/媒体框）。

        块内坐标是消息区裁剪子图的 1x 像素（panel/media 为 (t,b,l,r)，
        按区域左上角平移回屏幕物理坐标）。"""
        try:
            win_l, win_t = window_origin(self._hwnd)
            mr = self._message_region
        except Exception:
            return []
        ml = win_l + int(shot_w * mr[0])
        mt = win_t + int(shot_h * mr[1])
        rects = []
        try:
            tr = getattr(self, "_title_region", None)
            if tr:
                title = self._region_screen_rect(tr)
                if title:
                    rects.append(title)
        except Exception:
            pass
        for b in blocks or []:
            try:
                box = None
                if b.get("kind") == "image" and b.get("media"):
                    box = b["media"]
                elif b.get("panel"):
                    box = b["panel"]
                elif b.get("media"):
                    box = b["media"]
                if box and len(box) == 4:
                    top, bot, left, right = box
                else:
                    top, bot = b["top"], b["bottom"]
                    left, right = b["left"], b["right"]
                top, bot, left, right = (int(top), int(bot),
                                         int(left), int(right))
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
            if right - left < 2 or bot - top < 2:
                continue
            rects.append((ml + left, mt + top, ml + right, mt + bot))
        return rects

    def show_calibration_overlay(self) -> dict:
        """标定自检（设置页按钮）：把程序认为的工作区全部画出来约 3 秒。

        画出：会话区、标题带、消息区、分界列、整个输入面板与输入框聚焦框。
        强制显示（不受总开关/仅前台限制——用户点名要看），不修改任何状态。
        返回 {"ok": bool, "error": str}。"""
        if self._hwnd is None:
            return {"ok": False,
                    "error": "微信窗口未连接（请先启动小漓并连接微信）"}
        rects = []
        for reg in (self._session_region, self._title_region,
                    self._message_region):
            rr = self._region_screen_rect(reg)
            if rr:
                rects.append(rr)
        panel = self._input_panel_rect()
        if panel:
            rects.append(panel)
        focus = self._input_focus_rect()
        if focus:
            rects.append(focus)
        win = window_rect(self._hwnd)
        if win:
            win_l, win_t, w, h = win
            sr = self._session_region
            bx = win_l + int(w * sr[2])
            top = win_t + int(h * sr[1])
            bot = win_t + int(h * sr[3])
            if bot - top > 2:
                rects.append((bx - _pxr(3), top, bx + _pxr(3), bot))
        if not rects:
            return {"ok": False, "error": "无法计算窗口区域（微信窗口未连接）"}
        try:
            logger.info(
                f"[高亮] 标定自检：缩放 {active_scale()}%（k={_k():.3f}）"
                f"窗口 {win} 分界={self._boundary_x} "
                f"会话区={self._session_region} 消息区={self._message_region} "
                f"标题带={self._title_region} 矩形={rects}")
        except Exception:
            pass
        try:
            from xiaoli_app import overlay as _overlay
            _overlay.show("calibrate", rects, ttl=3.0, force=True,
                          owner_hwnd=self._hwnd, foreground_only=False)
        except Exception as e:
            return {"ok": False, "error": f"高亮叠加层不可用：{e}"}
        return {"ok": True, "count": len(rects)}

    def _click(self, x: int, y: int) -> bool:
        """统一鼠标点击入口（屏幕坐标）：定向投递到微信主窗口，防误点覆盖
        在微信上的通知/弹窗。坐标、等待、复验等既有流程不变，见 win_input。"""
        return win_input.click_wechat(self._hwnd, x, y)

    def _click_badge_row(self, bcx: int, bcy: int) -> bool:
        """点击红圈所在条目行，并**用像素复验选中已转移**（全程零 OCR）。

        红圈在头像左上角、条目主体在其右侧约 45px（`_BADGE_CLICK_OFFSET_X`
        真机标定）。复验依据与 `_is_row_selected` 同一套——微信用背景高亮标出
        选中条目。复验不过 = 点击落空 → 返回 False，调用方放弃该条目。
        """
        try:
            # 后台定向点击（PostMessage 直达微信主窗口）：不置前、不抢焦点
            self._click(bcx + _pxr(_BADGE_CLICK_OFFSET_X), bcy)
            # 过渡帧按红圈锚点几何（行顶 = 红圈中心 - 22k）；选中落地后
            # 再用实测绿条 bbox 刷新（框与微信选中行逐像素重合）
            self._ov_switch(bcy, source="badge")
            time.sleep(0.6)     # 等列表选中态与消息区刷新
        except Exception as e:
            logger.warning(f"[未读] 红圈 ({bcx},{bcy}) 点击失败: {e}")
            return False
        if self._selected_row_color is None:
            logger.debug("[未读] 无可比对的选中高亮色，信任本次点击")
            self._ov_switch_refine(bcy, source="badge")
            return True
        if not self._is_row_selected(bcy):
            logger.warning(
                f"[未读] 红圈 ({bcx},{bcy}) 点击后选中未转移——放弃该条目，防认错会话")
            self._ov_hide("switch")
            return False
        self._ov_switch_refine(bcy, shot=getattr(self, "_last_shot", None),
                               source="badge")
        return True

    def _anchor_badge(self, bcx: int, bcy: int) -> str | None:
        """红圈锚定 fallback：点击红圈右下（联系人条目），读顶部标题拿会话名。

        红圈在头像左上角，头像约 40px，条目主体在头像右侧约 45px 处。
        点击后当前会话切换，顶部标题区（x 居中、y 偏上）即会话名。
        """
        try:
            # 后台定向点击（不置前）
            self._click(bcx + 45, bcy)
            self._ov_switch(bcy, source="badge")
            time.sleep(0.6)
        except Exception as e:
            logger.warning(f"[锚定] 点击失败: {e}")
            return None
        shot = self._refresh(force=True)
        if shot is None:
            return None
        self._ov_switch_refine(bcy, shot=shot, source="badge")
        w, h = shot.size
        items = ocr_image(shot)
        for it in items:
            t = (it["text"] or "").strip()
            if 0.35 * w <= it["x"] <= 0.65 * w and it["y"] < 0.12 * h:
                if len(t) >= 2 and not re.match(r"^[\d:：\s]+$", t):
                    self._current_chat = t  # 锚定点击已切换会话，同步状态
                    logger.info(f"[锚定] 红圈 ({bcx},{bcy}) → 会话 {t!r}")
                    return t
        logger.warning(f"[锚定] 红圈 ({bcx},{bcy}) 点击后未读到顶部标题")
        return None

    def resolve_chat_coord(self, chat: str) -> tuple[int, int] | None:
        """按会话名现读列表区 OCR，返回该会话**标题行**的屏幕点击坐标。

        供「触发式发送」路径使用（定时/条件到点后要切到指定会话）：目标
        会话此刻通常**没有红圈**（消息早已读过），既无法靠红圈锚定，也可能
        不在 _session_coords 缓存里（只有走过的路径才填）。这里现截一帧、
        读列表区 OCR，按会话名匹配命中取该块中心。

        判据（与 `_extract_session_names` 同源，防两套口径漂移）：
        1. 列表区 crop OCR（~0.46s；比整窗 ~1.2s 快，且不含搜索框/消息区）；
        2. 按 y 聚类成会话行，每行**只取标题行**（`_list_title_rows`）——
           预览行/标签行/时间戳一律不是候选。真机缺陷：群聊预览行
           「联系人甲：yes, is me」曾被当成会话「联系人甲」命中，点击落进
           「某群聊」，随后标题复验不过、主动发起每次被放弃；
        3. 匹配分三档，档内必须唯一：
           - exact：归一化相等（最优）
           - truncated：候选是目标的 OCR 截断（`target.startswith(cand)`，
             且长度不少于目标的 60%——容忍真机「闲聊"集团」这类缺字）
           - extended：候选以目标开头（`cand.startswith(target)`，仅当
             以上两档全空且唯一——容忍记忆键来自更残缺的那次 OCR）
           档内有多个候选 = 无法确定是哪个会话 → **不点**（宁可不发，
           也不赌；同名联系人与群、名字互为前缀时都会走到这里）。
        """
        if self._hwnd is None:
            return None
        shot = self._refresh(force=True, foreground=False)
        if shot is None:
            return None
        w, h = shot.size
        sr = self._session_region
        sl, st = int(w * sr[0]), int(h * sr[1])
        srr, sbb = int(w * sr[2]), int(h * sr[3])
        blocks = ocr_image(shot.crop((sl, st, srr, sbb)))
        if not blocks:
            return None
        target = _norm_chat_key(chat)
        if not target:
            return None
        rows = self._list_title_rows(blocks)
        if not rows:
            logger.debug(f"[定位] 列表区没有可用的会话标题行（目标 {chat!r}）")
            return None
        tiers: dict[str, list[tuple[str, dict]]] = {
            "exact": [], "truncated": [], "extended": []}
        for name, line, key in rows:
            if key == target:
                tiers["exact"].append((name, line))
            elif target.startswith(key) and len(key) >= max(2, int(len(target) * 0.6)):
                tiers["truncated"].append((name, line))
            elif key.startswith(target):
                tiers["extended"].append((name, line))
        picked: tuple[str, str, dict] | None = None
        for tier in ("exact", "truncated", "extended"):
            hits = tiers[tier]
            if len(hits) == 1:
                picked = (tier, hits[0][0], hits[0][1])
                break
            if len(hits) > 1:
                logger.warning(
                    f"[定位] 会话 {chat!r} 命中 {len(hits)} 个{tier}候选"
                    f"（{[h[0] for h in hits]}），放弃点击（防认错会话）")
                return None
        if picked is None:
            logger.debug(f"[定位] 列表区未找到会话 {chat!r}，"
                         f"候选={[r[0] for r in rows]}")
            return None
        tier, name, line = picked
        if tier != "exact":
            logger.debug(f"[定位] {chat!r} 按 {tier} 命中标题行 {name!r}")
        win_l, win_t = window_origin(self._hwnd)
        return (win_l + sl + line["x"] + line["w"] // 2,
                win_t + st + line["y"] + line["h"] // 2)

    def _switch_chat(self, chat: str, force: bool = False) -> bool:
        """点击会话列表中的目标会话切换聊天。返回是否已切换。

        微信会话列表是 toggle 行为：点已选中的会话会取消选中、右侧消息区
        变空。因此已选中目标会话时直接返回，不重复点击（用户实测：再点一次
        就取消选中了）。force=True 强制点击，绕过已选中判断——用于
        get_messages 读到 0 条时的 toggle 兜底重试。

        已选中判定优先级（force=False）：
        1. UI 标题区 OCR（read_title）——**权威信号**：标题显示哪个会话，
           微信就停在哪个会话。标题是目标即已选中（不点击）；标题是**别的**
           会话即"不在目标"，此时不再看低优先级信号，直接走切换。
        2. 标题读不到时（被遮挡/OCR 空），才退回：选中高亮像素
           （_is_row_selected）→ 内存 _current_chat。
           低优先级信号**不得覆盖标题的否定证据**：_current_chat 只在点击
           成功时更新，用户手动切换微信不会通知本进程，拿它当依据会把
           "窗口停在别的会话"误判成"已在目标会话"（真机缺陷：小漓在联系人丁
           回复完、用户手动切到别的群，联系人丁再来消息时不切换、读到的是别的
           会话的消息）。

        坐标来源优先级：_session_coords 缓存（整窗 OCR 兼容通道填充，热路径
        不再主动重建）→ resolve_chat_coord 现读列表区 OCR（触发式发送主
        路径）。

        **点击后必须复验**（标题是权威信号）：标题非空且不是目标会话 →
        返回 False，且**不更新 _current_chat**。旧实现点完无条件
        `_current_chat = chat` 并返回 True，一旦定位误命中（真机：群聊
        预览行冒充会话名）就把状态写错——后续标题读不到的兜底分支会据此
        误判「已在目标会话」，反而跳过切换。标题读不到（遮挡/空）时保持
        旧语义：信任本次点击并更新状态，落点交给调用方的后台标题复验。
        复验用的这次标题 OCR 原本就存在（采样选中高亮色），零额外成本。
        """
        if not force:
            # 1) 标题区 OCR = 权威信号：它读到什么，微信就停在什么会话上。
            #    （后台静默截图，不置前打断用户）
            title = None
            try:
                title = self.read_title(foreground=False)
            except Exception:
                pass
            if title:
                if _same_chat_name(parse_title(title)[0], chat):
                    self._current_chat = chat
                    return True
                # 标题明确显示的是**别的**会话 → 当前不在目标会话，继续往下
                # 走切换。**不得**在这里退回 _current_chat：它只在点击成功时
                # 更新，用户手动切换微信不会通知本进程（真机缺陷：小漓在
                # 联系人丁回复完，用户手动切到「“闲聊”集团」，联系人丁再来新消息
                # 时被判为"已在目标会话"→ 不点击 → 读到的是闲聊集团的消息；
                # 真机探针实测标题='“闲聊”集团(5)' 而 _current_chat 仍='联系人丁'）。
            else:
                # 2) 标题读不到（窗口被遮挡 / OCR 空）→ 才退回像素高亮与内存
                #    状态，用来避免"重复点已选中条目 → toggle 取消选中"。
                try:
                    item_y = None
                    if chat in self._session_coords:
                        item_y = self._session_coords[chat][1]
                    if item_y is not None and self._is_row_selected(item_y):
                        self._current_chat = chat
                        return True
                except Exception:
                    pass
                if self._current_chat == chat:
                    return True  # 已选中（标题与像素都读不到时的最后兜底）
        coord = self._session_coords.get(chat)
        if coord is None:
            # 现读列表区 OCR 定位（触发式发送主路径）：目标会话没有红圈
            # （消息早已读过），整窗缓存通常没有它。列表区 crop (~0.46s) 比
            # 整窗 iter_sessions (~1.2s) 快 2.6 倍，语义也更干净（不含搜索
            # 框/消息区）——旧实现先跑一次整窗重建再落到这里，慢路径白花
            # 1.2s，已移除（iter_sessions 保留作后端协议兼容面）。
            coord = self.resolve_chat_coord(chat)
        if coord is None:
            logger.warning(f"[切换] 未找到会话 {chat!r} 的坐标")
            return False
        try:
            # 后台定向点击（PostMessage）：不置前微信，不抢焦点
            logger.info(f"[切换] 点击会话 {chat!r} @({coord[0]},{coord[1]}) force={force} _current_chat={self._current_chat!r}")
            self._click(coord[0], coord[1])
            # 锚点是 OCR 名字行中心（行顶+40k）
            self._ov_switch(coord[1], source="name")
            time.sleep(0.5)  # 等待消息区刷新
            # 点击后复验（标题是权威信号）：标题非空却不是目标会话 = 定位
            # 落空（真机：群聊预览行冒充会话名，点进了「某群聊」）。
            # 此时不认这次切换、不污染 _current_chat，返回 False 交调用方
            # fail-closed。标题读不到（遮挡/空）仍按旧语义信任本次点击——
            # 后台标题复验在上层（_ensure_chat_active），那一步读不到同样不发。
            title = None
            try:
                title = self.read_title(foreground=False)
            except Exception as e:
                logger.debug(f"[切换] 点击后读标题失败: {e}")
            parsed = parse_title(title)[0] if title else ""
            if title and not _same_chat_name(parsed, chat):
                logger.warning(
                    f"[切换] 点击后标题={parsed!r}，目标={chat!r}，落点不符"
                    "（定位误命中）——不认这次切换")
                self._ov_hide("switch")
                return False
            # 标题读到的这一帧就是切过去后的画面：按实测绿条 bbox 刷新框
            self._ov_switch_refine(coord[1],
                                   shot=getattr(self, "_last_shot", None),
                                   source="name")
            self._current_chat = chat
            if title:
                # 自学习选中高亮：标题确认已选中才采样该条目行背景色，
                # 避免把未选中行缓存成选中色导致后续误判。
                try:
                    self._learn_selected_row_color(coord[1])
                except Exception:
                    pass
            return True
        except Exception as e:
            logger.warning(f"[切换] 点击会话失败: {e}")
            return False

    def _accepted_selected_colors(self) -> list[tuple[int, int, int]]:
        """选中判定可接受的高亮色：主题标定色（稳定基准，永不丢弃）+ 学习色。

        标定色 = _SELECTED_ROW_COLOR 的主题真机实测常态色，是选中判定的保底
        基准：学习采样万一采到瞬时/异常颜色，也只会让白名单多一种颜色，不会
        让常态选中行被判成未选中（否则红圈点击复验失败、条目被丢弃）。学习色
        与标定色完全相同则不再重复列。
        """
        base = _SELECTED_ROW_COLOR.get(getattr(self, "_theme", None) or "dark",
                                       _SELECTED_ROW_COLOR["dark"])
        out = [base]
        learned = getattr(self, "_selected_row_color", None)
        if learned is not None and not any(
                _color_close(learned, c, tol=0) for c in out):
            out.append(learned)
        return out

    def _is_row_selected(self, red_badge_y_or_item_y: int) -> bool:
        """判断条目行背景是否命中选中高亮色（主题标定色 ∪ 学习色，阈值容差）。

        输入为条目行 y（屏幕坐标，红圈 y 或 OCR 名中心 y 均可——两者都落在
        该条目行内）。命中 = 微信 UI 已选中该会话，调用方不点击避免 toggle
        取消选中。
        后台静默截图（不置前）；状态检测必须 force 截图——region_changed
        相对上一帧 diff 不能用于当前状态检测（红圈已存在时两帧相同会漏读）。
        """
        if self._hwnd is None:
            return False
        shot = self._refresh(force=True, foreground=False)
        if shot is None:
            return False
        w, h = shot.size
        py = red_badge_y_or_item_y - window_origin(self._hwnd)[1]
        px = int(w * self._session_region[0]) + _pxr(5)  # 列表区左缘内侧空白带（避开头像/文字）
        if not (0 <= py < h and 0 <= px < w):
            return False
        try:
            rgb = shot.convert("RGB").getpixel((px, py))
        except Exception:
            return False
        return any(_color_close(rgb, c)
                   for c in self._accepted_selected_colors())

    def _sample_selected_row_pixel(self, screen_y: int):
        """按头像位置取一个选中行高亮采样点像素（失败返回 None）。

        采样点 = 会话区左沿 + 头像中线（_AVATAR_BELOW_SAMPLE_DX），纵坐标 =
        名字块中心 y + 头像下方空白带中线（_AVATAR_BELOW_SAMPLE_DY）；两者
        都是 175% 标定值，经 _pxr 按显示缩放 ×k 换算，跨分辨率/缩放档位
        与三区域锚点同一口径。
        """
        shot = self._refresh(force=True, foreground=False)
        if shot is None:
            return None
        w, h = shot.size
        py = (screen_y - window_origin(self._hwnd)[1]
              + _pxr(_AVATAR_BELOW_SAMPLE_DY))
        px = int(w * self._session_region[0]) + _pxr(_AVATAR_BELOW_SAMPLE_DX)
        if not (0 <= py < h and 0 <= px < w):
            return None
        try:
            return shot.convert("RGB").getpixel((px, py))
        except Exception:
            return None

    def _learn_selected_row_color(self, screen_y: int) -> None:
        """点击成功且标题非空后，采样该会话条目行背景色缓存为选中高亮色。

        进程内缓存即可（无需持久化）：微信主题变化后，下一次点击成功会
        重新采样覆盖旧值（主题标定色基准始终保留在 _accepted_selected_colors）。
        采样点锚在**头像位置**（头像正下方的行内空白带中线，见
        _sample_selected_row_pixel）——那块没有文字、头像、未读角标或免打扰
        图标；采样两次（间隔 _LEARN_SAMPLE_GAP）结果一致才更新缓存，采到
        过渡/重绘帧时两次颜色不同，跳过本次学习、保留原值。
        """
        if self._hwnd is None:
            return
        first = self._sample_selected_row_pixel(screen_y)
        if first is None:
            return
        time.sleep(_LEARN_SAMPLE_GAP)
        second = self._sample_selected_row_pixel(screen_y)
        if second is None:
            return
        if not _color_close(first, second, tol=_LEARN_SAMPLE_TOL):
            logger.debug(f"[高亮] 两次采样不一致 {first} vs {second}，"
                         "跳过本次学习（保留原缓存）")
            return
        self._selected_row_color = first
        logger.info(f"[高亮] 采样选中行背景色 {first}（y={screen_y}）")

    def get_messages(self, chat: str | None, limit: int | None = None,
                     assume_switched: bool = False,
                     skip_bot: int = 0,
                     include_media: bool = False) -> list[WeChatMessage]:
        """返回会话 chat **本轮对方新消息**（最近 limit 条）。消息区 OCR + 头像锚定合并。

        用户定案的分块规则（与 analyze_window 共用 analyze_blocks）：
        - 归属只用头像：一条消息 = 一个头像，消息文字范围 = [该消息头像上
          边界, 该消息块下边界]；块外文字（时间/日期分隔行、bot 自己的消息、
          更早的历史消息）一律不读；
        - 头像区域内的 OCR 文字按几何剔除（头像窄带 x ∩ 头像竖直区间）——
          头像图片上的字（真机幻影行「用户已无生命体征」）不是消息内容；
        - 块类型 image：块内文字全部丢弃（图片上的字不是消息）；块类型
          file：文字保留（文件名是文件流程唯一凭据），消息 type=FILE 供上层
          直接判文件，不再依赖 OCR 扩展名正则。
        sender：私聊 = 会话名；群聊 = 面板（气泡）外、气泡上方的短文本行
        （发送者名）；取不到就退回会话名。skip_bot 与 analyze_window 同源
        （占位回复剔除），必须传同一个值，否则分析区上沿会错位。

        include_media：把图片/小表情也产出为消息（type=IMAGE/EMOJI，content
        为 `[图片]`/`[表情]`，sender 取媒体框上方的发送者名行）。默认 False
        ——既有私聊/仅@路径只看文字与文件，媒体走专用捕获链路；群聊全接收
        模式需要逐条消息入史与游标判重，才打开它。

        assume_switched：同一处理事件里 analyze_window 刚完成「切换 + 读
        标题」时置 True——跳过重切与标题重读（省一次点击、两次 OCR，是
        事件热路径提速的核心）。标题/群聊标记直接用缓存；消息区读空时
        仍会走 force 重切兜底（toggle 取消选中防线保留）。
        """
        # 强制窗口尺寸：分析前复查（处理事件途中被改尺寸 → 本轮就拉回，
        # 免得按旧尺寸算出的坐标写进记忆/发送）
        self.enforce_window_geometry()
        if assume_switched and (chat is None or self._current_chat == chat):
            # 诊断行降 DEBUG：每个含文件/媒体的事件跑两遍读取管线（10s 防抖），
            # INFO 级会刷爆前端日志（bot_run.log）；排障看 bot.log 全量
            logger.debug(f"[读取] {chat!r} 标题={self._current_title!r}（复用切换结果）")
        else:
            if chat is None:
                logger.warning("[读取] 位置模式下未走联合路径（assume_switched=False），"
                               "无法确定会话 → 放弃本次读取")
                return []
            # 先切换到目标会话（visual 通道必须点击切换，无法像 wxauto4 ChatWith 直达）
            self._switch_chat(chat)
            # 读当前会话标题：会话名权威来源 + 群聊判定（标题带括号人数）。
            # 后台截图（PrintWindow 被遮挡实测仍可读）——不置前微信。
            title = self.read_title(foreground=False)
            if not title:
                # 标题区空（toggle 取消选中或截图失败）→ force 重切恢复后再读
                # 一次。名字比较退出切换判定——群名全半角/符号/emoji 的 OCR
                # 差异会让 startswith 误失败，白点 force 点击已选中会话导致
                # toggle 取消选中（真机日志：群聊名字后多带（数字）反复点击）。
                logger.warning(f"[读取] {chat!r} 标题={title!r}（空），force 重切")
                self._switch_chat(chat, force=True)
                title = self.read_title(foreground=False)
            logger.debug(f"[读取] {chat!r} 标题={title!r}")
            if title:
                name, is_group, _ = parse_title(title)
                self._current_title = name or chat
                self._current_is_group = is_group
        region = None
        items = []
        info: dict = {}
        for attempt in range(2):
            shot = self._refresh(force=True)
            if shot is None:
                logger.warning(f"[读取] {chat!r} 截图失败（capture_window 返回 None，句柄失效/窗口关闭？）attempt={attempt}")
                return []
            w, h = shot.size
            region_1x = shot.crop((
                int(w * self._message_region[0]), int(h * self._message_region[1]),
                int(w * self._message_region[2]), int(h * self._message_region[3]),
            ))
            # 1x 原生 OCR（去 2x）：新引擎小字 1x 精度与 2x 持平（真机逐行
            # 对比无内容丢失，省略号/头像噪声反而更好），消息区联合 OCR
            # 1579ms → 631ms。坐标口径全线 1x，几何阈值线性减半行为不变。
            region = region_1x
            if assume_switched and (chat is None or self._current_chat == chat):
                # ---- 联合裁剪 OCR（用户定案：事件内 OCR 一次）----
                # 标题带 + 消息区一次读：联合区 = 标题区 ∪ 消息区，下边框
                # 钉在标定消息区下沿（输入框永不入镜）。标题行 = 联合区内
                # 消息区上沿以上（1x 坐标）；消息行平移回消息区 1x 坐标系，
                # 下游气泡/头像/合并逻辑与旧路径完全共用。
                u_l = int(w * min(self._title_region[0], self._message_region[0]))
                u_t = int(h * min(self._title_region[1], self._message_region[1]))
                u_r = int(w * max(self._title_region[2], self._message_region[2]))
                u_b = int(h * max(self._title_region[3], self._message_region[3]))
                union = shot.crop((u_l, u_t, u_r, u_b))
                all_items = ocr_image(union)
                # 标题带钉在标定标题区内（center-y < 标题区下沿）——标题区
                # 下沿与消息区上沿之间夹缝的内容（真机实测：群聊首行
                # 「群友甲:[图片]」会混进标题串）不得污染标题，全部归消息带
                t_bot = int(h * self._title_region[3]) - u_t
                title_items = [it for it in all_items
                               if (it["y"] + it["h"] // 2) < t_bot]
                title = "".join(it["text"] for it in
                                sorted(title_items, key=lambda i: i["x"])).strip()
                # 空标题防线（自 analyze_window 迁入）：标题区读空多为
                # toggle 取消选中/黑图——force 重切，attempt 循环兜底重试
                if not title:
                    if chat is None:
                        # 位置模式：没有会话名可切，且标题区空说明窗口状态不可信
                        # （多为 toggle 取消选中）→ 放弃本次读取，让上层下一轮
                        # 重新按红圈定位。**不得**回落到列表/整窗 OCR 找会话。
                        logger.warning("[读取] 位置模式下标题区空（疑似取消选中），"
                                       "放弃本次读取，等下一轮红圈定位")
                        return []
                    logger.warning(f"[读取] {chat!r} 标题区空（联合 OCR），force 重切")
                    self._switch_chat(chat, force=True)
                else:
                    logger.debug(f"[读取] {chat!r} 标题={title!r}（联合 OCR）")
                    name, is_group, _ = parse_title(title)
                    self._current_title = name or chat
                    self._current_is_group = is_group
                    if chat is None:
                        # 位置模式（红圈几何链路）：调用方只知道条目位置，会话名
                        # 正是由这次联合 OCR 给出的——回填 chat，供私聊 sender
                        # 与每条消息的 chat 字段使用。不回填的话 sender=None 会被
                        # 上层的「对方消息」过滤整条丢掉（实测：消息读到但被丢）。
                        chat = self._current_title
                # 消息行平移回消息区 1x 坐标系（几何检测沿用消息区子图）；
                # 标题区下沿与消息区上沿夹缝的内容一并归消息带
                dx = int(w * self._message_region[0]) - u_l
                dy = int(h * self._message_region[1]) - u_t
                items = [dict(it, x=it["x"] - dx, y=it["y"] - dy)
                         for it in all_items if (it["y"] + it["h"] // 2) >= t_bot]
            else:
                # 单片 OCR（v2.1.3 废弃分片）：分片左右切边界会把整字切成两半
                # 误识（真机：「排」被切左半成「非」，产碎片「非序错乱」；探针
                # 稳定复现碎片「丙」「马」）。RapidOCR limit_side_len="min" 是
                # 短边不足才放大，宽图不压缩——分片解决的「压缩截断」不存在，
                # 单片读 40+ 字超长行一字不差。
                items = ocr_image(region)
            if items:
                # 头像检测 + 头像锚定的消息块分析（与 analyze_window 同一核心、
                # 同一张截图——OCR 坐标与块几何必须同源）。气泡颜色只用于结构
                # （找面板/媒体框/文件卡片图标），归属一律走头像。
                colors = detect_bubble_colors(region_1x)
                self._note_theme(colors.get("theme"))
                bot_tops = detect_avatar_tops(region_1x, colors.get("bg"), "right")
                other_tops = detect_avatar_tops(region_1x, colors.get("bg"), "left")
                info = analyze_blocks(region_1x, colors, bot_tops, other_tops,
                                      skip_bot=skip_bot)
                break
            # 消息区空白：可能 toggle 取消选中了（微信再点一次恢复选中）
            if attempt == 0:
                logger.info(f"[读取] {chat!r} 消息区读到 0 条，可能 toggle 取消选中，再点一次")
                self._switch_chat(chat, force=True)
        if not items:
            return []
        # 归属只用头像（用户定案）：analyze_blocks 给出本轮对方新消息的逐头像
        # 消息块；没有块 = 无对方新消息（头像检测不到也走这里，不做降级）。
        blocks = info.get("blocks") or []
        if not blocks:
            return []
        region_w, region_h = region_1x.width, region_1x.height
        # 头像带高 = 标定 63px 按档位换算（旧 region_h//18 在工作区收口的
        # 矮窗口下会小于真实头像，头像带竖直范围随之失准）
        avatar_h = max(_pxr(24), _pxr(63))
        # 头像窄带（与 detect_avatar_tops 的 x 窗口同源）：头像图片上的文字
        # 不是消息内容，必须按几何剔除——真机幻影行「用户已无生命体征」悬在
        # 头像上、且正好落在该条消息的文字范围内，不剔除会混进文件名 OCR。
        # 头像带 = 距区域左右缘的固定逻辑距离 ×k（与 detect_avatar_tops 同源）
        left_band = (_pxr(15), _pxr(105))
        right_band = (region_w - _pxr(120), region_w - _pxr(15))

        def _in_avatar(cy: int, cx: int) -> bool:
            for (x0, x1), tops in ((left_band, other_tops),
                                   (right_band, bot_tops)):
                if not (x0 <= cx <= x1):
                    continue
                for t in tops:
                    if t <= cy <= t + avatar_h:
                        return True
            return False

        def _is_noise(text: str) -> bool:
            """OCR 噪音：空文本，或全部是标点/符号/异常字符（无 CJK 无字母无数字）。

            单字符（如「1」「好」「在」「嗯」）是合法消息，不得当噪声过滤——
            用户实测发「1」是真实测试消息，曾被 len<2 规则误杀。
            """
            if not text:
                return True
            # 全部是标点/符号/异常字符（无 CJK 无字母无数字）
            if not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", text):
                return True
            return False

        # 逐行归位：剔噪 → 剔头像区文字 → 剔输入框"发送"按钮 → 按消息块收行。
        # 不属于任何消息块的文字（时间/日期分隔行、bot 自己的消息、更早的
        # 历史）一律丢弃——块边界由头像锚定，不猜、不降级。
        by_block: dict[int, list[dict]] = {}
        for it in items:
            text = it["text"]
            if _is_noise(text):
                continue
            cy = it["y"] + it["h"] // 2
            cx = it["x"] + it["w"] // 2
            if _in_avatar(cy, cx):
                continue
            # 输入框按钮噪声：微信输入框"发送"按钮固定在消息区右下角，OCR 会
            # 把它读成消息（真机日志：latest content='发送'）；同时防 x 靠右
            # 的按钮被并进消息尾部。
            if text == "发送" and it["x"] > 0.85 * region_w \
                    and it["y"] > 0.8 * region_h:
                continue
            hit = None
            for bi, blk in enumerate(blocks):
                if blk["top"] <= cy <= blk["bottom"]:
                    hit = bi
                    break
            if hit is None:
                continue
            by_block.setdefault(hit, []).append(it)

        msgs: list[WeChatMessage] = []
        seq = 0
        for bi, blk in enumerate(blocks):
            lines = by_block.get(bi) or []
            lines.sort(key=lambda i: (i["y"], i["x"]))
            if include_media and blk["kind"] == "image":
                # 图片本体由媒体捕获链路处理，这里只产出占位 + 发送者，供
                # 群聊全接收逐条入史/判重；图片内部的字仍然丢弃。
                seq += 1
                msgs.append(WeChatMessage(
                    id=f"visual_{seq}", chat=chat or "",
                    sender=_media_sender(lines, blk.get("media"), chat),
                    content="[图片]", type=MessageType.IMAGE,
                    y=blk["top"]))
                continue
            if not lines:
                if include_media and blk["kind"] == "text" \
                        and blk.get("panel") is None and not blk.get("media"):
                    # 无面板、无媒体的空块 = 微信自带小表情（❤ 实测 33x28
                    # 过不了通用媒体 40px 闸，OCR 也读不出字）。全接收模式
                    # 按消息记占位，否则这批消息在记忆里会整条消失。
                    seq += 1
                    msgs.append(WeChatMessage(
                        id=f"visual_{seq}", chat=chat or "", sender=chat or "",
                        content="[表情]", type=MessageType.EMOJI,
                        y=blk["top"]))
                continue
            if blk["kind"] == "image":
                # 图片消息：块内 OCR 文字全部丢弃——图片上的字不是消息内容
                # （真机 '我不是'）。图片本体由媒体捕获路径处理。
                continue
            panel = blk["panel"]
            # 引用块按面板底分家（panel = (top, bottom, left, right)）：
            # 面板内 = 正文；面板下方（引用区）= 引用行——引用行标注后前置
            # 到正文，模型才知道「回复的是哪条」。
            pb = panel[1] if panel is not None else None
            in_lines = lines if pb is None else [
                l for l in lines if (l["y"] + l["h"] // 2) <= pb + 2]
            below_lines = [] if pb is None else [
                l for l in lines if (l["y"] + l["h"] // 2) > pb + 2]
            sender = chat
            content_lines = in_lines
            # 群聊发送者名：面板（气泡）外、气泡上方的短文本行（真机
            # '群友乙'）；私聊没有这行，sender 退回会话名。
            if panel is not None and len(in_lines) > 1:
                head = in_lines[0]
                if (head["y"] + head["h"] // 2) < panel[0] \
                        and len(head["text"].strip()) <= 8:
                    sender = head["text"].strip()
                    content_lines = in_lines[1:]
            text = " ".join(l["text"] for l in content_lines).strip()
            text = re.sub(r"\s+", " ", text)
            quote_mark = ""
            if blk["kind"] == "quote":
                quote_mark = _quote_marker(
                    below_lines,
                    has_content=bool(blk.get("quote_media")
                                     or blk.get("media")),
                    content_box=(blk.get("quote_media")
                                 or blk.get("media")))
            content = (quote_mark + text).strip()
            if not content or _is_noise(content):
                continue
            seq += 1
            mtype = MessageType.FILE if blk["kind"] == "file" else MessageType.TEXT
            msgs.append(WeChatMessage(
                id=f"visual_{seq}",
                chat=chat,
                sender=sender,
                content=content,
                type=mtype,
                y=blk["top"],
            ))
            # 归位诊断（DEBUG 轨，只进 bot.log）：块类型/头像锚点/块范围/
            # 面板与图标全现场，排障 grep "[归位]" 即得。
            logger.debug(
                f"[归位] {text[:24]!r} -> {sender!r} kind={blk['kind']}"
                f" avatar_top={blk['avatar_top']}"
                f" block=({blk['top']},{blk['bottom']})"
                f" panel={panel} icon={blk['icon']}"
                f" right_tops={bot_tops} left_tops={other_tops}")

        if limit:
            msgs = msgs[-limit:]
        return msgs

    # ---- 协议：发送 ----

    def send_text(self, chat: str, text: str, hold_after_paste: float = 0.0) -> bool:
        """发送文本：按 send_mode 分派——background（默认，后台 WM_CHAR +
        后台回车，不置前不碰剪贴板）/ clipboard（旧方案，置前微信 + 剪贴板
        粘贴 + 回车）。"""
        if getattr(self, "send_mode", "background") == "clipboard":
            return self._send_text_clipboard(chat, text, hold_after_paste)
        return self._send_text_background(chat, text, hold_after_paste)

    def _send_text_clipboard(self, chat: str, text: str,
                             hold_after_paste: float = 0.0) -> bool:
        """旧方案：定位输入框 → 置前微信 → 点击聚焦 → 剪贴板粘贴 →（可选
        停留）→ 回车。保留给 send_mode=clipboard 的用户（兼容旧行为）。

        hold_after_paste：粘贴完成后、回车发送前的停留秒数——多条分段发送
        时，该停留让对方端看到「对方正在输入…」（活人感，用户定案）；
        0 = 粘贴后立即回车（默认，与旧版行为一致）。
        """
        try:
            import pyautogui
            rect = self._input_box_rect()
            if rect is None:
                logger.error("无法定位输入框")
                return False
            cx = rect[0] + rect[2] // 2
            cy = rect[1] + rect[3] // 2
            self._ov_show("input", [self._input_panel_rect(),
                                    (rect[0], rect[1],
                                     rect[0] + rect[2], rect[1] + rect[3])])
            self._foreground()  # 点击/键盘输入依赖前台，先置前微信窗口
            self._click(cx, cy)
            time.sleep(0.3)
            # 中文发送必须走剪贴板粘贴：typewrite 逐键模拟对非 ASCII 字符
            # 无法映射键位，按键序列被中文输入法拦截成"（）"（真机实测）
            import pyperclip
            pyperclip.copy(text)
            time.sleep(0.1)
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.2)
            if hold_after_paste and hold_after_paste > 0:
                time.sleep(float(hold_after_paste))
            pyautogui.press("enter")
            return True
        except Exception as e:
            logger.error(f"发送失败: {e}")
            return False
        finally:
            self._ov_hide("input")

    def _send_text_background(self, chat: str, text: str,
                              hold_after_paste: float = 0.0) -> bool:
        """新方案（默认）：定位输入框 → 后台点击聚焦 → WM_CHAR 写入 →
        （可选停留）→ 后台回车。全程不置前微信、不碰剪贴板：PostMessage
        点击输入框只投递到微信主窗口；WM_CHAR 逐 UTF-16 码元写当前聚焦
        输入框；回车走 WM_KEYDOWN/UP。真机实测微信后台甚至被全屏窗口遮挡
        时均可用。

        hold_after_paste：文本写入完成后、回车发送前的停留秒数——多条分段
        发送时，该停留让对方端看到「对方正在输入…」（活人感，用户定案）；
        0 = 写完立即回车（默认）。

        非 BMP 字符（emoji 代理对）POST WM_CHAR 无法输入：微信会丢弃，这里
        记录告警并跳过（回复风格本就禁 emoji；其余文字照常发出）。
        """
        try:
            rect = self._input_box_rect()
            if rect is None:
                logger.error("无法定位输入框")
                return False
            cx = rect[0] + rect[2] // 2
            cy = rect[1] + rect[3] // 2
            self._ov_show("input", [self._input_panel_rect(),
                                    (rect[0], rect[1],
                                     rect[0] + rect[2], rect[1] + rect[3])])
            # 后台定向点击输入框聚焦（PostMessage → 不抢前台）
            self._click(cx, cy)
            time.sleep(0.3)
            text = "" if text is None else str(text)
            skipped = win_input.has_non_bmp(text)
            if skipped:
                logger.warning(
                    f"[发送] 文本含 {skipped} 个非 BMP 字符（emoji 等），"
                    "WM_CHAR 无法输入，已跳过")
            if not win_input.post_text(self._hwnd, text):
                logger.error("发送失败: WM_CHAR 投递失败")
                return False
            time.sleep(0.2)
            if hold_after_paste and hold_after_paste > 0:
                time.sleep(float(hold_after_paste))
            if not win_input.post_enter(self._hwnd):
                logger.error("发送失败: 回车投递失败")
                return False
            return True
        except Exception as e:
            logger.error(f"发送失败: {e}")
            return False
        finally:
            self._ov_hide("input")

    # 语音发送时序常量（真机标定，蓝本 voice_send_dafeiyu.py）
    _VOICE_PRE_ALT = 1.2   # 按下右 Alt 后等录音启动（含胶囊检测前缓冲）
    _VOICE_TAIL = 0.6      # 音频写完后的尾巴（防尾字被截）
    _VOICE_AFTER = 2.5     # 松开后等微信完成发送

    def send_voice(self, chat: str, wav_path: str) -> bool:
        """发送语音消息：切目标会话（标题复验）→ 聚焦输入框 → SendInput
        物理右 Alt 触发微信录音 → 胶囊像素检测确认 → 经持久渲染流把音频
        写进虚拟声卡 → 尾音 → 松开（微信自动发送）。

        全程 fail-closed：端点缺失 / 环回质检 / 设备切换 / 会话复验 / 胶囊
        检测任一不过 → 返回 False（**该条确认未发出**，上层回退文本），
        绝不发静音、绝不发错人；默认录音设备 finally 三 role 恢复。
        返回 True = 已松开右 Alt，微信应已自动发出。
        """
        ch = _get_voice_channel()
        if ch is None:
            return False
        if not ch.ensure_stream():
            logger.warning(
                "[语音] VB-CABLE 端点不可用（请确认已安装 VB-CABLE 虚拟声卡）")
            return False
        try:
            data48, dur = ch.load_resampled(wav_path)
        except Exception as e:
            logger.error(f"[语音] 音频读取失败: {e}")
            return False
        if data48 is None or dur <= 0:
            logger.error("[语音] 音频内容为空，中止")
            return False
        if not ch.loopback_gate(data48):
            return False
        orig = ch.switch_default_capture()
        if orig is None:
            return False
        try:
            # 会话定位 + 标题复验（复用既有切换与引号变体等价口径，防发错人）
            self._foreground()
            title = self.read_title(foreground=True)
            cur = parse_title(title)[0] if title else ""
            if not _same_chat_name(cur, chat):
                if not self._switch_chat(chat):
                    logger.warning(f"[语音] 切换会话 {chat!r} 失败，中止")
                    return False
                title = self.read_title(foreground=True)
                cur = parse_title(title)[0] if title else ""
            if not _same_chat_name(cur, chat):
                logger.warning(f"[语音] 标题复验失败（{cur!r} ≠ {chat!r}），中止")
                return False
            self._foreground()
            time.sleep(0.3)
            rect = self._input_box_rect()
            if not rect:
                logger.warning("[语音] 无法定位输入框，中止")
                return False
            self._ov_show("voice", [
                self._input_panel_rect(),
                (rect[0], rect[1], rect[0] + rect[2], rect[1] + rect[3]),
                self._voice_capsule_rect(),
            ])
            self._click(rect[0] + rect[2] // 2, rect[1] + rect[3] // 2)
            time.sleep(0.5)
            if not alt_down(right=True):
                logger.warning("[语音] SendInput 右 Alt 按下失败，中止")
                return False
            time.sleep(self._VOICE_PRE_ALT)
            if not _send_pill_visible(self._hwnd):
                alt_up(right=True)
                logger.warning("[语音] 松开发送胶囊未出现（录音未触发），中止")
                return False
            ch.write(data48)
            time.sleep(self._VOICE_TAIL)
            alt_up(right=True)
            time.sleep(self._VOICE_AFTER)
            logger.info(f"🎤 [语音] 已发送给 {chat!r}（{dur:.1f}s）")
            return True
        finally:
            self._ov_hide("voice")
            ch.restore_default_capture(orig)

    def clear_unread_by_avatar_click(self, win: dict | None = None) -> bool:
        """后台点「最新一条对方消息头像下方」清未读红圈（真人消息未读）。

        点位全部按档位 ×k 换算（跨分辨率/缩放同构）：
          x = 消息区左缘 + 60×k（头像窄带 15~105 的中点）
          y = 消息区上缘 + avatar_top + 63×k（头像高）+ 16×k（头像下方留白）
        avatar_top 优先取本轮 analyze_window 的 other_blocks 最新块（多数
        路径已有，不再截帧）；没有（预算耗尽等未走分析的路径）才后台现截
        一帧、用左侧头像检测取最下方头像。投递走 win_input.post_click（纯
        PostMessage，不走系统点击兜底）——不置前、不切选中、不碰剪贴板。
        不截帧复检：清没清由下一轮红圈扫描观察（上层游标保证滞留也不循环）。
        真机验证（2560×1600@175%）：已选中会话行上的真人消息红圈一次清掉，
        前台不变、选中态不变、不弹窗；头像正下方 16×k 处为纯背景（头像底边
        由 63×k 头像高 + 留白覆盖）。
        """
        if self._hwnd is None:
            return False
        avatar_top = None
        if isinstance(win, dict):
            tops = []
            for b in (win.get("other_blocks") or []):
                try:
                    tops.append(int(b.get("avatar_top")))
                except (TypeError, ValueError, AttributeError):
                    continue
            if tops:
                avatar_top = max(tops)
        if avatar_top is None:
            shot = self._refresh(force=True, foreground=False)
            if shot is None:
                return False
            w, h = shot.size
            region = shot.crop((
                int(w * self._message_region[0]), int(h * self._message_region[1]),
                int(w * self._message_region[2]), int(h * self._message_region[3]),
            ))
            colors = detect_bubble_colors(region)
            tops = detect_avatar_tops(region, colors.get("bg"), "left")
            if not tops:
                return False
            avatar_top = max(tops)
        rect = window_rect(self._hwnd)
        if not rect:
            return False
        win_l, win_t, w, h = rect
        ml = int(w * self._message_region[0])
        mt = int(h * self._message_region[1])
        mb = int(h * self._message_region[3])
        x_px = ml + _pxr(60)
        y_px = mt + int(avatar_top) + _pxr(63) + _pxr(16)
        if not (mt <= y_px < mb):
            # 落点不在消息区内（消息被滚动/窗口异常）→ 不冒险点，交调用方回退
            return False
        pt = win_input.client_point(self._hwnd, win_l + x_px, win_t + y_px)
        if pt is None:
            return False
        ok = bool(win_input.post_click(self._hwnd, pt[0], pt[1]))
        if ok:
            hx, hy = win_l + x_px, win_t + y_px
            half = _pxr(26)
            self._ov_show("click", [(hx - half, hy - half,
                                     hx + half, hy + half)], ttl=0.9)
        return ok

    def mark_session_read_foreground(self) -> bool:
        """旧方案（剪贴板发送模式）：置前微信 + 真实点击输入框清红圈。

        后台 PostMessage 点输入框不被微信认作真实交互——已选中会话行上的
        真人消息红圈清不掉（真机与日志循环复现）；旧版剪贴板方案「强制前置
        后点击聊天框」可清。保留给 send_mode=clipboard 的零发送收尾
        （no_reply 等）使用；后台模式改走 clear_unread_by_avatar_click。
        """
        try:
            rect = self._input_box_rect()
            if rect is None:
                logger.warning("[已读] 无法定位输入框，红圈可能滞留")
                return False
            cx = rect[0] + rect[2] // 2
            cy = rect[1] + rect[3] // 2
            self._foreground()
            from .visual_win32 import per_monitor_dpi_context
            import pyautogui
            self._ov_show("input", [self._input_panel_rect(),
                                    (rect[0], rect[1],
                                     rect[0] + rect[2], rect[1] + rect[3])],
                          ttl=0.9)
            with per_monitor_dpi_context():
                pyautogui.click(cx, cy)
            time.sleep(0.3)
            logger.info("[已读] 已置前并点击输入框标记当前会话已读")
            return True
        except Exception as e:
            logger.warning(f"[已读] 置前点击输入框失败: {e}")
            return False

    def mark_session_read(self) -> bool:
        """点击一次输入框让当前会话标记已读（清红圈），不切换会话。

        微信只在会话获得窗口交互时才把新消息标记已读——当前会话已选中时
        _switch_chat 不点击（防 toggle 取消选中），「群聊无 @ 跳过回复」的
        流程全程零点击，红圈原样留在列表里，8s 退避后无限循环重处理。
        其余流程发送回复时点输入框顺带清圈，唯独该流程没有——点一次输入框
        补上（聚焦交互即标记已读，且不会像点会话行那样 toggle 取消选中）。"""
        try:
            rect = self._input_box_rect()
            if rect is None:
                logger.warning("[已读] 无法定位输入框，红圈可能滞留")
                return False
            cx = rect[0] + rect[2] // 2
            cy = rect[1] + rect[3] // 2
            self._ov_show("input", [self._input_panel_rect(),
                                    (rect[0], rect[1],
                                     rect[0] + rect[2], rect[1] + rect[3])],
                          ttl=0.9)
            # 后台定向点击输入框（不置前）
            self._click(cx, cy)
            time.sleep(0.3)
            logger.info("[已读] 已点击输入框标记当前会话已读")
            return True
        except Exception as e:
            logger.warning(f"[已读] 点击输入框失败: {e}")
            return False

    def _input_box_rect(self):
        """定位输入框（打字区域），返回屏幕坐标 (l,t,w,h)，中心点供点击聚焦。

        纵向**距窗口底固定**：输入面板上沿 = 窗口底 - 267px、面板高 228（真机
        标定，1300x1610），聚焦点取面板中心 ≈ 窗口底 - 149px。不能按窗口高
        比例算——工作区装不下标定尺寸时窗口更矮，比例点会落到聊天记录上
        （真机事故：任务栏可见后按 0.82h 算出的"输入框"点进了消息区）。
        横向优先用标定文件 `wx_input_box.json` 的 fx，缺省取消息区中线。
        """
        if self._hwnd is None:
            return None
        win = window_rect(self._hwnd)
        if not win:
            return None
        rect_l, rect_t, w, h = win
        cal = self._load_input_box_calibration()
        if cal:
            cx = rect_l + int(w * cal["fx"])
        else:
            mr = self._message_region
            cx = rect_l + int(w * (mr[0] + mr[2]) / 2)
        cy = rect_t + h - _pxr(_INPUT_BOX_CENTER_FROM_BOTTOM)
        bw = int(max(_pxr(120), w * (0.30 if cal else 0.45)))
        bh = _pxr(40)
        return (cx - bw // 2, cy - bh // 2, bw, bh)

    def _load_input_box_calibration(self):
        """读输入框标定值（相对窗口宽高比例）。无标定文件/非法值返回 None。"""
        try:
            cal_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "wx_input_box.json")
            if not os.path.isfile(cal_path):
                return None
            with open(cal_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            fx = data.get("fx")
            fy = data.get("fy")
            if isinstance(fx, (int, float)) and isinstance(fy, (int, float)):
                if 0 <= fx <= 1 and 0 <= fy <= 1:
                    return {"fx": float(fx), "fy": float(fy)}
        except (OSError, ValueError):
            pass
        return None

    def media_screen_boxes(self, min_top: int | None = None,
                           exclude_rows: list[tuple[int, int]] | None = None,
                           ) -> list[tuple[int, int, int, int]]:
        """检测消息区媒体内容（图片/视频/表情）的屏幕矩形，供点击与裁剪。

        截图消息区 → 探测气泡色 → find_media_boxes 检测「非背景非气泡」的
        大块媒体矩形 → 换算屏幕物理坐标（DPI 已 per-monitor aware，窗口
        rect 与截图同坐标系）。返回 [(l, t, r, b), ...] 屏幕坐标，按上→下
        （时间正序）排列；检测不到返回空。

        min_top：消息区 1x 坐标下沿阈值——只保留 top ≥ min_top 的框。上层
        传 analyze_window 的 bot_bottom（bot 最后回复之后第一条消息的上边
        框），即可只取对方本轮新媒体，排除 bot 自己的文件卡片与历史媒体。

        exclude_rows：消息区 1x 坐标 y 区间 [(top, bottom), ...]，上层传文件
        名 OCR 行区间——文件卡片的类型图标（W/PDF 彩色小方块）会从面板
        跳出成独立小媒体框（面板本身判气泡），与文件名行同块垂直相交，
        相交即排除；消息纵向堆叠保证跨块必不相交，真实图片不受影响。
        """
        if self._hwnd is None:
            return []
        shot = self._refresh(force=True)
        if shot is None:
            return []
        w, h = shot.size
        region = shot.crop((
            int(w * self._message_region[0]), int(h * self._message_region[1]),
            int(w * self._message_region[2]), int(h * self._message_region[3]),
        ))
        colors = detect_bubble_colors(region)
        self._note_theme(colors.get("theme"))
        if not (colors.get("self") or colors.get("other")):
            return []
        # 面板（气泡框）内部的框一律不算媒体：文件卡片的类型图标会跳出成
        # 独立小框，点它会打开用户文件（真机风险）——先剔除再过滤。
        panels = [(t, b, l, r) for (t, b, l, r, is_self)
                  in find_bubble_boxes(region, colors) if not is_self]
        # 引用内容物（面板下方竖线 span 内的缩略图/文件图标）不是可点图片：
        # 点引用区会跳去被引用的原消息、打断当前会话视图——按竖线 span 剔除
        # （浅色下白色缩略图与背景融合、媒体框检不全，竖线才是可靠边界）。
        import numpy as np
        arr = np.asarray(region.convert("RGB"), dtype=np.int16)
        quote_rows = []
        for p in panels:
            q = detect_quote_line(arr, colors, p)
            if q:
                pad = _pxr(4)
                quote_rows.append((q[0] - pad, q[1] + pad))
        boxes = [bx for bx in drop_panel_contents(find_media_boxes(region, colors),
                                                  panels)
                 if not any(bx[0] >= rt - _pxr(2) and bx[1] <= rb + _pxr(2)
                            for rt, rb in quote_rows)]
        boxes = filter_media_boxes(
            boxes, min_top=min_top, exclude_rows=exclude_rows)
        if not boxes:
            return []
        win_l, win_t = window_origin(self._hwnd)
        msg_l = win_l + int(w * self._message_region[0])
        msg_t = win_t + int(h * self._message_region[1])
        return [(msg_l + l, msg_t + t, msg_l + r, msg_t + b)
                for (t, b, l, r) in boxes]

    def box_screen_rect(self, box):
        """消息区 1x 框 (top, bottom, left, right) → 屏幕矩形 (l, t, r, b)。

        供引用内容物定点点击（引用图片缩略图在 media_screen_boxes 里被按
        竖线 span 剔除——通用图片流程不能点它，只有引用联动流程定向点）。
        坐标失败返回 None。"""
        if self._hwnd is None or not box or len(box) != 4:
            return None
        win = window_rect(self._hwnd)
        if not win:
            return None
        w, h = win[2], win[3]
        mr = self._message_region
        msg_l = win[0] + int(w * mr[0])
        msg_t = win[1] + int(h * mr[1])
        t, b, l, r = box
        return (msg_l + int(l), msg_t + int(t), msg_l + int(r), msg_t + int(b))

    def analyze_window(self, chat: str, foreground: bool = False,
                       skip_bot: int = 0,
                       assume_switched: bool = False) -> dict:
        """切会话 + 截图 + 头像锚定的消息块分析，返回窗口内消息结构（不 OCR）。

        供上层先判断「窗口内是否只有文字」还是「有图片/文件卡片」，再决定
        sleep 10s 防话没说完 / OCR 读文字。foreground=True 仅显式需要前台的
        调用方使用；默认 False 后台截图（不置前微信）。

        assume_switched：调用方在**同一次处理事件**里刚切过（红圈几何链路：
        `iter_unread_sessions` 已点击该行并用像素复验选中）→ 跳过首切，省
        一次点击与一次标题 OCR。只省首切——分析为空时的 force 重切兜底
        （toggle 取消选中防线）保留不动。

        归属判据（用户定案）：只用头像。右侧窄带非背景块 = bot 头像，左侧 =
        对方头像；一条消息 = 一个头像；分析区上沿 = bot 最后一条消息之后
        的下一条对方头像上边框，只有该上沿以下才判类型与分块。气泡颜色只
        用于结构（找面板/媒体框），不再参与 self/对方判定；头像检测不到即
        视作该侧无新消息，不做任何颜色/中线降级。

        skip_bot：跳过最近 N 条 bot 消息（占位回复剔除），分析区上沿随之
        上移——占位之前对方发来的消息仍纳入本轮。越界时收敛到
        len(bot_tops)-1 兜底不越界。

        返回 dict：
        {
            "bot_bottom": int | None,       # 分析区上沿 = 对方新消息第一条的上边框（1x）
            "other_first_top": int | None,  # 同上（文件候选阈值沿用的键）
            "other_text": [(t,b,l,r), ...],  # 对方文字消息的面板框
            "other_media": [(t,b,l,r), ...], # 对方图片/视频/表情的媒体矩形
            "other_files": [(t,b,l,r), ...], # 对方文件卡片的面板框（属多媒体，供 10s 防抖）
            "other_blocks": [dict, ...],     # 逐头像锚定的消息块（kind: text/image/file）
            "has_text": bool,
            "has_media": bool,              # 有图片或文件卡片
            "has_other": bool,              # 有 bot 之后的对方新消息（纯头像几何判据）
            "width": int, "height": int,
        }
        """
        # 强制窗口尺寸：分析前复查（三区域/头像判据都按 WINDOW_SIZE 标定）
        self.enforce_window_geometry()
        if not assume_switched:
            self._switch_chat(chat)
        # 纯像素分析（本函数不读标题）。事件内 OCR 预算：会话身份与群聊标记由
        # get_messages(assume_switched=True) 的**联合 OCR**（标题带 + 消息区
        # 一次读）给出——权威 is_group 在那里解析并刷新 _current_is_group；
        # 本返回值的 is_group 仅为缓存快照（可能来自上一轮事件），调用方必须
        # 在 _window_msgs 之后再取缓存。
        is_group = bool(getattr(self, "_current_is_group", False))
        empty = {"bot_bottom": None, "other_first_top": None,
                 "other_text": [], "other_media": [], "other_files": [],
                 "other_blocks": [], "skip_bot": skip_bot,
                 "has_text": False, "has_media": False, "has_other": False,
                 "is_group": is_group, "width": 0, "height": 0}
        for attempt in range(2):
            if attempt > 0:
                # 第一次分析结果为空：可能 toggle 取消选中（_switch_chat 标题
                # 检测在微信被遮挡时失败，误点击已选中会话），force 重切恢复选中。
                # 位置模式（assume_switched=True，调用方只知道未读条目位置、
                # 还不知道会话名）下没有名字可切——由上层用红圈位置重新点击。
                if chat:
                    self._switch_chat(chat, force=True)
                else:
                    logger.warning(
                        "[分析] 窗口疑似取消选中，但位置模式下无会话名可切，交由上层重试")
            shot = self._refresh(force=True, foreground=foreground)
            if shot is None:
                continue
            w, h = shot.size
            region = shot.crop((
                int(w * self._message_region[0]), int(h * self._message_region[1]),
                int(w * self._message_region[2]), int(h * self._message_region[3]),
            ))
            rw, rh = region.size
            colors = detect_bubble_colors(region)
            self._note_theme(colors.get("theme"))
            # 头像检测：右侧窄带 = bot 头像，左侧 = 对方头像（全流程唯一归属判据）。
            # 真机实测：bot 文件 r/w=0.83、对方长文字 r/w=0.80——宽度阈值切不开，
            # 头像一右一左天然分离，无需模板/颜色/宽度判据。
            bot_tops = detect_avatar_tops(region, colors.get("bg"), "right")
            other_tops = detect_avatar_tops(region, colors.get("bg"), "left")
            # 窗口完全空（无头像、无气泡色）→ 疑似 toggle 取消选中，重切兜底
            if not bot_tops and not other_tops \
                    and not (colors.get("self") or colors.get("other")):
                continue
            info = analyze_blocks(region, colors, bot_tops, other_tops,
                                  skip_bot=skip_bot)
            blocks = info["blocks"]
            # 操作区域高亮：本轮新消息块 + 标题带（读取阶段，ttl 覆盖随后的
            # 联合 OCR）；read 取代 switch，避免两个阶段叠框。
            try:
                if blocks:
                    self._ov_show("read",
                                  self._blocks_read_rects(blocks, w, h),
                                  ttl=1.5)
                    self._ov_hide("switch")
            except Exception:
                pass
            return {
                "bot_bottom": info["region_top"],
                "other_first_top": info["region_top"],
                # 框未检到的块（气泡色漂移）在列表里不出现——块本身仍在
                # other_blocks 里（文字照读），列表只收真实框。
                "other_text": [b["panel"] for b in blocks
                               if b["kind"] in ("text", "quote") and b["panel"]],
                "other_media": [b["media"] for b in blocks
                                if b["kind"] == "image" and b["media"]],
                "other_files": [b["panel"] for b in blocks
                                if b["kind"] == "file" and b["panel"]],
                "other_blocks": blocks,
                # skip_bot 原样回传：调用方随后调 get_messages 时必须传同一个
                # 值，否则两次分析的「分析区上沿」会错位（占位回复剔除失效）。
                "skip_bot": skip_bot,
                "has_text": info["has_text"],
                "has_media": info["has_media"],
                "has_other": bool(info["other_new_tops"]),
                "is_group": is_group,
                "width": rw, "height": rh,
            }
        return empty

    def block_screen_rect(self, top, bottom, x_span=None):
        """消息区 1x 竖向区间 [top, bottom] → 屏幕矩形（对方侧横向范围）。

        供空 emoji 块裁剪用：微信自带小表情（❤ 实测 33x28px）过不了媒体
        检测的 40px 尺寸闸，没有媒体框可点——只能按消息块区间直接裁主窗口
        当前帧。横向范围 = 距消息区左缘的固定逻辑距离 ×k（175% 标定
        112~448px）：**左沿避开头像带**（0.02 起裁会把头像窄带整个裁进图
        里，视觉模型对着用户的头像图片——真机事故：猫咪头像被描述成「已无
        生命体征」——而不是小表情本身），恰在气泡左缘之右。右侧不碰滚动条。
        坐标失败返回 None。"""
        if self._hwnd is None:
            return None
        win = window_rect(self._hwnd)
        if not win:
            return None
        rl, rt, w, h = win
        mr = self._message_region
        reg_l = rl + int(w * mr[0])
        reg_t = rt + int(h * mr[1])
        span = (_pxr(112), _pxr(448)) if x_span is None else x_span
        x0 = reg_l + int(span[0])
        x1 = reg_l + int(span[1])
        y0, y1 = reg_t + int(top), reg_t + int(bottom)
        if x1 - x0 < 10 or y1 - y0 < 10:
            return None
        return (x0, y0, x1, y1)

    def send_file(self, chat: str, file_path: str) -> bool:
        """协议占位：实际文件发送由上层任务回传/工具链路按 send_mode 处理。"""
        logger.warning("visual 后端 send_file 占位方法不应被直接调用")
        return False

    # ---- 协议：关闭 ----

    def close(self) -> None:
        self._closed = True
        try:
            from xiaoli_app import overlay as _overlay
            _overlay.clear()
        except Exception:
            pass
        self._hwnd = None
        self._last_shot = None


# ---------- 操作区域自检（设置页标定按钮 / 首页缩放重新检查 / 首启引导共用） ----------

def show_selfcheck_calibration(hwnd=None) -> dict:
    """区域自检：微信置前 → 窗口钉回工作区右半屏尺寸 → 刷新缩放/分界 → 高亮标定 6 框约 3 秒。

    与运行时 enforce_window_geometry 同一套窗口规则（只钉尺寸、位置不挪，
    部分移出屏幕才拉回；最小化先恢复）；不依赖后端已连接——引擎未初始化
    / 首启引导同样可用。返回 {ok, count, scale, window, error}。
    """
    try:
        hwnd = hwnd or find_wechat_window()
        if not hwnd:
            return {"ok": False, "error": "未找到微信主窗口，请先打开并登录微信"}
        ensure_window_visible(hwnd)  # 最小化先恢复（最小化时窗口矩形是任务栏占位）
        b = VisualBackend()
        b._hwnd = hwnd
        # 尺寸强制 + 实时缩放档位写入口径表（enforce 内部按工作区右半屏收口）
        b.enforce_window_geometry(force=True)
        # 微信置前（与语音/媒体链路同一套解前台锁逻辑）
        try:
            b._foreground()
        except Exception:
            pass
        # 等微信重排/重绘后截一帧实测分界、按新尺寸与档位重算三区域
        time.sleep(0.3)
        try:
            shot = capture_window(hwnd)
            if shot is not None:
                b._last_shot = shot
                b._measure_boundary(shot)
        except Exception:
            pass
        r = b.show_calibration_overlay()
        if not r.get("ok"):
            return r
        win = window_rect(hwnd)
        out = dict(r)
        out.update({
            "scale": active_scale(),
            "window": [win[2], win[3]] if win else None,
        })
        logger.info(
            f"[高亮] 区域自检完成：缩放 {out['scale']}% 窗口 {out['window']}")
        return out
    except Exception as e:
        return {"ok": False, "error": f"区域自检失败：{e}"}


def register():
    """注册 visual 后端（priority=1，auto 链第一优先——新版微信唯一通道，
    且无 wxauto 的窗口副作用）。"""
    from . import register_backend
    register_backend("visual", VisualBackend, priority=1)

# 模块导入即注册（wx_backend/__init__ 会显式调用，避免隐式副作用歧义，
# 这里保留函数便于测试与显式调用）
__all__ = [
    "VisualBackend", "register", "capture_window", "ocr_image",
    "region_changed", "find_wechat_window", "monitor_dpi_scale",
    "detect_quote_line", "show_selfcheck_calibration",
]
