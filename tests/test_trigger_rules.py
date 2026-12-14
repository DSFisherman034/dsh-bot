"""插话触发判断的回归测试：不调模型、不碰 data.db。

运行：cd dsh-bot && /opt/qqbot/venv/bin/python tests/test_trigger_rules.py
"""

import sys
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402


def rows(*items):
    """items: (author, content, is_bot, age_seconds)"""
    now = time.time()
    return [(a, c, now - age, b) for a, c, b, age in items]


class FollowupRulesTest(unittest.TestCase):
    def setUp(self):
        self.bot_at = time.time() - 20

    def test_question_at_someone_else_is_not_followup(self):
        msgs = rows(
            ("鱼", "我在", True, 20),
            ("深海渔民", "@别人(ABCDEF123456) 你吃了吗？", False, 2),
        )
        self.assertTrue(main._addressed_to_others(msgs[-1][1]))
        self.assertFalse(main._looks_like_followup(msgs, self.bot_at))

    def test_ack_at_someone_else_is_not_followup(self):
        msgs = rows(
            ("鱼", "今天吃啥？", True, 20),
            ("深海渔民", "@别人(ABCDEF123456) 嗯", False, 2),
        )
        self.assertFalse(main._looks_like_followup(msgs, self.bot_at))

    def test_question_to_bot_by_name_is_followup(self):
        msgs = rows(
            ("鱼", "我在", True, 20),
            ("深海渔民", "大肥鱼你吃了吗？", False, 2),
        )
        self.assertFalse(main._addressed_to_others(msgs[-1][1]))
        self.assertTrue(main._looks_like_followup(msgs, self.bot_at))

    def test_question_at_bot_is_followup(self):
        msgs = rows(
            ("鱼", "我在", True, 20),
            ("深海渔民", "@大肥鱼(ABCDEF123456) 你吃了吗？", False, 2),
        )
        self.assertFalse(main._addressed_to_others(msgs[-1][1]))
        self.assertTrue(main._looks_like_followup(msgs, self.bot_at))

    def test_quote_of_someone_else_is_not_followup(self):
        msgs = rows(
            ("鱼", "我在", True, 20),
            ("深海渔民", "「某某说的」你吃了吗？", False, 2),
        )
        # quoted_author 只认特定渲染格式；这里直接验证 quote 判定不被漏掉。
        with mock.patch.object(main, "quoted_author", return_value="别人"):
            self.assertTrue(main._quotes_someone_else(msgs[-1][1]))
            self.assertFalse(main._looks_like_followup(msgs, self.bot_at))

    def test_stale_bot_message_is_not_followup(self):
        msgs = rows(
            ("鱼", "我在", True, 200),
            ("深海渔民", "你吃了吗？", False, 2),
        )
        self.assertFalse(main._looks_like_followup(msgs, self.bot_at - 200))


if __name__ == "__main__":
    unittest.main(verbosity=2)
