import os
import unittest
import importlib.util

# 加载被测模块（不依赖包路径；相对本测试文件定位源码目录）
spec = importlib.util.spec_from_file_location(
    "wechat_bot",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 "wechat_bot.py"))
wb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wb)
WeChatBot = wb.WeChatBot


class _CaptureWx:
    """捕获 send_text 的假后端"""
    def __init__(self):
        self.sent = []
    def send_text(self, chat, text, hold_after_paste=0.0):
        self.sent.append((chat, text))


def _make_bot():
    bot = WeChatBot.__new__(WeChatBot)
    bot.nickname = "小漓"
    bot._pending_placeholders = {}
    bot.wx = _CaptureWx()
    return bot


class TestSendTextSplit(unittest.TestCase):
    def test_plain_text_no_split(self):
        """不含空行：单条发送，行为零变化"""
        bot = _make_bot()
        bot._send_text("你好呀～今天过得怎么样？", "小明")
        self.assertEqual(bot.wx.sent, [("小明", "你好呀～今天过得怎么样？")])
        self.assertEqual(bot._pending_placeholders, {})

    def test_double_newline_split(self):
        """\n\n 拆成两段，逐段去首尾空白"""
        bot = _make_bot()
        bot._send_text("第一段内容\n\n第二段内容", "小明")
        self.assertEqual(bot.wx.sent, [("小明", "第一段内容"), ("小明", "第二段内容")])
        self.assertEqual(bot._pending_placeholders, {})

    def test_blank_line_with_spaces(self):
        """空行带空格（\n \n）：仍按空行拆分"""
        bot = _make_bot()
        bot._send_text("甲\n \n乙", "小明")
        self.assertEqual(bot.wx.sent, [("小明", "甲"), ("小明", "乙")])

    def test_consecutive_blank_lines(self):
        """\n\n\n 连续多空行：合并为一次拆分，不产生空段"""
        bot = _make_bot()
        bot._send_text("开头\n\n\n结尾", "小明")
        self.assertEqual(bot.wx.sent, [("小明", "开头"), ("小明", "结尾")])

    def test_placeholder_never_split(self):
        """占位消息：永不拆分，单条发送，计数 +1"""
        bot = _make_bot()
        bot._send_text("正在处理，请稍等～\n\n别急哦", "小明", placeholder=True)
        self.assertEqual(bot.wx.sent, [("小明", "正在处理，请稍等～\n\n别急哦")])
        self.assertEqual(bot._pending_placeholders, {"小明": 1})

    def test_pop_reset_once_after_split(self):
        """拆分多条后：占位计数只归零一次（pop 幂等）"""
        bot = _make_bot()
        bot._pending_placeholders["小明"] = 2
        bot._send_text("一段\n\n二段", "小明")
        self.assertEqual(bot.wx.sent, [("小明", "一段"), ("小明", "二段")])
        self.assertEqual(bot._pending_placeholders, {})

    def test_plain_text_resets_placeholder(self):
        """普通单条回复：占位归零（既有语义保留）"""
        bot = _make_bot()
        bot._pending_placeholders["小明"] = 1
        bot._send_text("回你啦", "小明")
        self.assertEqual(bot.wx.sent, [("小明", "回你啦")])
        self.assertEqual(bot._pending_placeholders, {})

    def test_leading_trailing_blank_lines(self):
        """首尾空行：不产生空段"""
        bot = _make_bot()
        bot._send_text("\n\n正文内容\n\n", "小明")
        self.assertEqual(bot.wx.sent, [("小明", "正文内容")])


if __name__ == "__main__":
    unittest.main()


class _HoldWx:
    """记录每段 hold_after_paste 的假后端"""
    def __init__(self):
        self.holds = []
    def send_text(self, chat, text, hold_after_paste=0.0):
        self.holds.append(hold_after_paste)


class TestSegmentHold(unittest.TestCase):
    """段间节奏：两互斥开关（抖动优先于等待，可都关）。默认 = 固定 2s
    （历史行为不变）；参数走 getattr 缺省——老测试桩/半初始化实例不炸。"""

    def _bot(self, **attrs):
        bot = _make_bot()
        bot.wx = _HoldWx()
        for k, v in attrs.items():
            setattr(bot, k, v)
        return bot

    def test_default_fixed_two_seconds(self):
        bot = self._bot()
        self.assertEqual(bot._segment_hold(), 2.0)

    def test_wait_off_jitter_off_zero(self):
        bot = self._bot(segment_wait_enabled=False,
                        segment_jitter_enabled=False)
        self.assertEqual(bot._segment_hold(), 0.0)

    def test_wait_custom_seconds(self):
        bot = self._bot(segment_wait_enabled=True, segment_wait_seconds=1.0)
        self.assertEqual(bot._segment_hold(), 1.0)

    def test_jitter_takes_priority_over_wait(self):
        from unittest import mock
        bot = self._bot(segment_wait_enabled=True,
                        segment_wait_seconds=2.0,
                        segment_jitter_enabled=True,
                        segment_jitter_min=1.5, segment_jitter_max=3.0)
        with mock.patch("wechat_bot.random.uniform", return_value=2.25):
            self.assertEqual(bot._segment_hold(), 2.25)

    def test_jitter_inverted_bounds_clamp_to_min(self):
        from unittest import mock
        bot = self._bot(segment_jitter_enabled=True,
                        segment_jitter_min=2.0, segment_jitter_max=1.0)
        with mock.patch("wechat_bot.random.uniform",
                        side_effect=lambda lo, hi: (lo + hi) / 2) as mu:
            self.assertEqual(bot._segment_hold(), 2.0)
            mu.assert_called_once_with(2.0, 2.0)

    def test_send_parts_holds_first_zero_then_rhythm(self):
        from unittest import mock
        bot = self._bot(segment_wait_enabled=True, segment_wait_seconds=2.0)
        with mock.patch.object(bot, "_segment_hold", return_value=2.0):
            bot._send_parts("小明", "甲\n\n乙\n\n丙")
        self.assertEqual(bot.wx.holds, [0.0, 2.0, 2.0])

    def test_single_newline_split(self):
        """单换行也分次发送（用户定案：模型用单 \n 分句时旧逻辑整段一起发）"""
        bot = _make_bot()
        bot._send_text("第一句\n第二句", "小明")
        self.assertEqual(bot.wx.sent,
                         [("小明", "第一句"), ("小明", "第二句")])

    def test_single_newline_with_trailing_spaces(self):
        bot = _make_bot()
        bot._send_text("句子甲  \n句子乙", "小明")
        self.assertEqual(bot.wx.sent,
                         [("小明", "句子甲"), ("小明", "句子乙")])
