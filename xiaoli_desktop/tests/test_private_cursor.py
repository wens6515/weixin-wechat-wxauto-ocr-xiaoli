# -*- coding: utf-8 -*-
"""私聊 / 群聊仅 @ 的已读不再读游标：剥已处理前缀、空批跳过、提交与清空。"""
import unittest
from unittest import mock

from wx_backend.models import MessageType, WeChatMessage


class _FakeWx:
    _current_title = "王文生"
    _current_is_group = False

    def __init__(self):
        self.cur_win = {}
        self.cur_msgs = []
        self.cleared = []
        self.marked = []

    def set_round(self, blocks, msgs, bot_bottom=0):
        self.cur_win = {
            "other_blocks": blocks, "bot_bottom": bot_bottom, "skip_bot": 0,
            "has_other": bool(blocks), "has_text": True, "has_media": False,
        }
        self.cur_msgs = msgs

    def analyze_window(self, chat, skip_bot=0, assume_switched=False):
        return dict(self.cur_win)

    def get_messages(self, chat, assume_switched=False, skip_bot=0,
                     include_media=False):
        return list(self.cur_msgs)

    def clear_unread_by_avatar_click(self, win=None):
        self.cleared.append(win)
        return True

    def mark_session_read(self):
        self.marked.append(1)


def _blk(top, kind="text"):
    return {"avatar_top": top, "top": top, "bottom": top + 60,
            "kind": kind, "panel": (top, top + 60, 100, 300),
            "media": None, "fingerprint": None}


def _msg(sender, content, y, mtype=MessageType.TEXT, chat="王文生"):
    return WeChatMessage(id=f"v{y}", chat=chat, sender=sender,
                         content=content, type=mtype, y=y)


def _bot(wx):
    from xiaoli_bot import AgentBot
    b = AgentBot.__new__(AgentBot)
    b.nickname = "小漓"
    b._pending_placeholders = {}
    b._pending_files = {}
    b._chat_is_group = {}
    b._seen_cursor = {}
    b._cursor_pending = None
    b._turn_win = None
    b.wx = wx
    b.group_reply_mode = "mention"
    b.send_mode = "background"
    b._set_chat_group = lambda chat, is_group: None
    b._activity = lambda *a, **k: None
    b._add_history = lambda *a, **k: None
    b._handle_text_calls = []
    b._handle_text = lambda chat, sender, content, msg_id=None, \
        multi_sender=False, img_paths=None: (b._handle_text_calls.append(content)
                                             or True)
    return b


class TestPrivateReadCursor(unittest.TestCase):
    def test_new_message_only_processes_new_tail(self):
        wx = _FakeWx()
        bot = _bot(wx)
        wx.set_round([_blk(100)], [_msg("王文生", "A", 100)])
        self.assertTrue(bot._handle_unread_session((1489, 172), switched=True))
        self.assertEqual(bot._handle_text_calls, ["A"])
        # 第二轮：旧 A 仍在屏上 + 新 B —— 游标剥掉 A，只处理 B
        wx.set_round([_blk(100), _blk(200)],
                     [_msg("王文生", "A", 100), _msg("王文生", "B", 200)])
        self.assertTrue(bot._handle_unread_session((1489, 172), switched=True))
        self.assertEqual(bot._handle_text_calls, ["A", "B"])
        # 第三轮：屏幕上只有已处理过的 A/B（红圈滞留）→ 不调模型、清圈、已处理
        cleared_before = len(wx.cleared)
        self.assertTrue(bot._handle_unread_session((1489, 172), switched=True))
        self.assertEqual(bot._handle_text_calls, ["A", "B"])
        self.assertEqual(len(wx.cleared), cleared_before + 1)

    def test_failure_does_not_commit_and_retries(self):
        wx = _FakeWx()
        bot = _bot(wx)
        bot._handle_text = lambda chat, sender, content, msg_id=None, \
            multi_sender=False, img_paths=None: (bot._handle_text_calls.append(content)
                                                 or False)
        wx.set_round([_blk(100)], [_msg("王文生", "A", 100)])
        self.assertFalse(bot._handle_unread_session((1489, 172), switched=True))
        self.assertEqual(bot._seen_cursor.get("王文生"), None)
        # 重试成功才提交
        bot._handle_text = lambda chat, sender, content, msg_id=None, \
            multi_sender=False, img_paths=None: (bot._handle_text_calls.append(content)
                                                 or True)
        self.assertTrue(bot._handle_unread_session((1489, 172), switched=True))
        self.assertEqual(bot._handle_text_calls, ["A", "A"])
        self.assertEqual(len(bot._seen_cursor["王文生"]), 1)

    def test_repeated_identical_message_keeps_one_new(self):
        wx = _FakeWx()
        bot = _bot(wx)
        wx.set_round([_blk(100)], [_msg("王文生", "在吗", 100)])
        self.assertTrue(bot._handle_unread_session((1489, 172), switched=True))
        # 用户又发一条一样的：旧 + 新两条都可见 → 剥 1 留 1，仍会回复新条
        wx.set_round([_blk(100), _blk(200)],
                     [_msg("王文生", "在吗", 100), _msg("王文生", "在吗", 200)])
        self.assertTrue(bot._handle_unread_session((1489, 172), switched=True))
        self.assertEqual(bot._handle_text_calls, ["在吗", "在吗"])

    def test_media_missing_fingerprint_is_not_stripped(self):
        bot = _bot(_FakeWx())
        cnt = 0
        for _ in range(2):
            blocks = [{"avatar_top": 100, "top": 100, "bottom": 200,
                       "kind": "image", "panel": None, "media": (100, 200, 10, 90),
                       "fingerprint": None}]
            items = bot._cursor_items("王文生", [], {"other_blocks": blocks})
            new_items = bot._cursor_peek_new("王文生", items)
            cnt += len(new_items)
            bot._cursor_commit("王文生", new_items)
        self.assertEqual(cnt, 2, "指纹缺失的媒体不剥（宁重不丢）")

    def test_cursor_filter_win_narrows_blocks_and_bot_bottom(self):
        bot = _bot(_FakeWx())
        w = {"other_blocks": [_blk(100), _blk(200)], "bot_bottom": 100,
             "has_other": True, "has_text": True, "has_media": False}
        items = bot._cursor_items("王文生", [_msg("王文生", "A", 100),
                                              _msg("王文生", "B", 200)], w)
        new_items = bot._cursor_peek_new("王文生", items)
        self.assertEqual(len(new_items), 2)
        bot._cursor_commit("王文生", new_items)
        items2 = bot._cursor_items("王文生", [_msg("王文生", "A", 100),
                                               _msg("王文生", "B", 200)], w)
        new2 = bot._cursor_peek_new("王文生", items2)
        self.assertEqual(new2, [])
        # 只剩 B 为新增的过滤
        w2 = dict(w)
        items_all = bot._cursor_items("王文生", [_msg("王文生", "A", 100),
                                                   _msg("王文生", "B", 200)], w2)
        bot._seen_cursor.clear()
        bot._cursor_commit("王文生", items_all[:1])
        new3 = bot._cursor_peek_new("王文生", items_all)
        self.assertEqual([it["content"] for it in new3], ["B"])
        win_new = bot._cursor_filter_win(w, new3)
        self.assertEqual([b["top"] for b in win_new["other_blocks"]], [200])
        self.assertEqual(win_new["bot_bottom"], 200)
        self.assertFalse(win_new["has_media"])
        self.assertTrue(win_new["has_text"])

    def test_send_clears_cursor(self):
        wx = _FakeWx()
        bot = _bot(wx)
        bot._seen_cursor = {"王文生": [("t", "王文生", "A")]}
        wx.send_text = mock.Mock()
        bot._split_reply_parts = lambda text: [text]
        bot._segment_hold = lambda: 0.0
        self.assertEqual(bot._send_parts("王文生", "hi"), 1)
        self.assertNotIn("王文生", bot._seen_cursor)

    def test_cursor_clear_invalidates_same_chat_pending_only(self):
        bot = _bot(_FakeWx())
        items = [{"sig": ("t", "王文生", "A")}]
        bot._cursor_pending = ("王文生", items)
        bot._cursor_clear("别人")
        self.assertEqual(bot._cursor_pending, ("王文生", items))
        bot._cursor_clear("王文生")
        self.assertIsNone(bot._cursor_pending)

    def test_repeated_message_after_reply_is_processed(self):
        """回复发出清空游标后，外层不得把本轮批次再提交回去——对方随后
        重发同文（截图里的第二条「对啊」）必须当新消息处理，不能被剥空。"""
        wx = _FakeWx()
        bot = _bot(wx)

        def handle(chat, sender, content, msg_id=None, multi_sender=False,
                   img_paths=None):
            bot._handle_text_calls.append(content)
            bot._cursor_clear(chat)  # 模拟回复气泡发出（发送链路内部会调）
            return True

        bot._handle_text = handle
        wx.set_round([_blk(100)], [_msg("王文生", "对啊", 100)])
        self.assertTrue(bot._handle_unread_session((1489, 172), switched=True))
        self.assertIsNone(bot._seen_cursor.get("王文生"))
        # 下一轮：bot 已回复，旧「对啊」在 bot 气泡上方不在窗口里，
        # 窗口只剩对方新发的一条同文消息
        wx.set_round([_blk(320)], [_msg("王文生", "对啊", 320)])
        self.assertTrue(bot._handle_unread_session((1489, 172), switched=True))
        self.assertEqual(bot._handle_text_calls, ["对啊", "对啊"])

    def test_mention_repeated_message_after_reply_is_processed(self):
        """群聊仅 @ 同一游标：回复后群里重发同文 @ 消息也不能被剥掉。"""
        wx = _FakeWx()
        wx._current_title = "闲聊集团"
        wx._current_is_group = True
        bot = _bot(wx)
        bot.group_reply_mode = "mention"
        bot._chat_is_group = {}

        def handle(chat, sender, content, msg_id=None, multi_sender=False,
                   img_paths=None):
            bot._handle_text_calls.append(content)
            bot._cursor_clear(chat)
            return True

        bot._handle_text = handle
        wx.set_round([_blk(100)],
                     [_msg("群友乙", "@小漓 来不来", 100, chat="闲聊集团")])
        self.assertTrue(bot._handle_unread_session((1489, 172), switched=True))
        self.assertIsNone(bot._seen_cursor.get("闲聊集团"))
        wx.set_round([_blk(320)],
                     [_msg("群友乙", "@小漓 来不来", 320, chat="闲聊集团")])
        self.assertTrue(bot._handle_unread_session((1489, 172), switched=True))
        self.assertEqual(bot._handle_text_calls,
                         ["@小漓 来不来", "@小漓 来不来"])

    def test_mention_mode_at_filter_works_with_cursor(self):
        wx = _FakeWx()
        wx._current_title = "闲聊集团"
        wx._current_is_group = True
        bot = _bot(wx)
        bot.group_reply_mode = "mention"
        # 第一轮：群里发了未 @ 的消息 → 跳过 + 清圈（不提交游标）
        wx.set_round([_blk(100)], [_msg("群友乙", "今晚开黑吗", 100, chat="闲聊集团")])
        bot._chat_is_group = {}
        # 群聊消息处理会走 is_group 分支；用 _set_chat_group mock 已覆盖
        self.assertFalse(bot._handle_unread_session((1489, 172), switched=True))
        self.assertEqual(bot._handle_text_calls, [])
        # 第二轮：旧的非 @ + 新 @ → @ 过滤后只处理新 @ 消息
        wx.set_round([_blk(100), _blk(200)],
                     [_msg("群友乙", "今晚开黑吗", 100, chat="闲聊集团"),
                      _msg("群友乙", "@小漓 来不来", 200, chat="闲聊集团")])
        self.assertTrue(bot._handle_unread_session((1489, 172), switched=True))
        self.assertEqual(bot._handle_text_calls, ["@小漓 来不来"])
        # 第三轮：再发新 @ → 只处理最新那条
        wx.set_round([_blk(100), _blk(200), _blk(300)],
                     [_msg("群友乙", "今晚开黑吗", 100, chat="闲聊集团"),
                      _msg("群友乙", "@小漓 来不来", 200, chat="闲聊集团"),
                      _msg("群友乙", "@小漓 快点", 300, chat="闲聊集团")])
        self.assertTrue(bot._handle_unread_session((1489, 172), switched=True))
        self.assertEqual(bot._handle_text_calls, ["@小漓 来不来", "@小漓 快点"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
