"""群戳一戳的回归测试：不调模型、不碰生产库。

运行：cd dsh-bot && /opt/qqbot/venv/bin/python tests/test_nudge.py
"""

import asyncio
import configparser
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
from memory import Memory  # noqa: E402


def nudge(to_me=True, text="小华戳了戳你", from_bot=False, author="小华"):
    return SimpleNamespace(
        group_openid="G",
        from_=SimpleNamespace(
            openid="U1", username=author, nickname=author, is_bot=from_bot
        ),
        to=SimpleNamespace(
            openid="BOT", username="大肥鱼", nickname="大肥鱼",
            is_bot=True, is_you=to_me,
        ),
        text=text,
    )


class NudgeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = Memory(str(Path(self.tmp.name) / "data.db"))
        cfg = configparser.ConfigParser()
        cfg.read_dict({"behavior": {"reply_policy": "full"}})
        self.patches = [
            mock.patch.object(main, "MEMORY", self.memory),
            mock.patch.object(main, "CONFIG", cfg),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.memory.conn.close()
        self.tmp.cleanup()

    def test_nudge_parts_marks_action(self):
        author, content, to_me = main.nudge_parts(nudge())
        self.assertEqual(author, "小华")
        self.assertEqual(content, "[戳一戳] 小华(U1)戳了戳大肥鱼")
        self.assertTrue(to_me)

    def test_nudge_parts_ignores_platform_text(self):
        _, content, to_me = main.nudge_parts(nudge(text="", to_me=False))
        self.assertFalse(to_me)
        self.assertEqual(content, "[戳一戳] 小华(U1)戳了戳大肥鱼")

    async def test_nudge_to_me_is_stored_and_answered(self):
        reply = mock.AsyncMock()
        ambient = mock.Mock()
        with mock.patch.object(main, "reply_group", reply), \
                mock.patch.object(main, "schedule_ambient", ambient):
            await main.handle_group_nudge(nudge())
        rows = self.memory.recent_messages("G")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "[戳一戳] 小华(U1)戳了戳大肥鱼")
        reply.assert_awaited_once()
        args, kwargs = reply.await_args
        self.assertEqual(args[0], "G")
        self.assertIn("戳了戳你", kwargs["instruction"])
        self.assertIsNone(kwargs["msg_id"])
        ambient.assert_not_called()

    async def test_nudge_to_other_goes_ambient(self):
        reply = mock.AsyncMock()
        ambient = mock.Mock()
        with mock.patch.object(main, "reply_group", reply), \
                mock.patch.object(main, "schedule_ambient", ambient):
            await main.handle_group_nudge(nudge(to_me=False))
        self.assertEqual(len(self.memory.recent_messages("G")), 1)
        reply.assert_not_awaited()
        ambient.assert_called_once_with("G")

    async def test_self_nudge_is_ignored(self):
        with mock.patch.object(main, "schedule_ambient", mock.Mock()):
            await main.handle_group_nudge(nudge(from_bot=True, author="大肥鱼"))
        self.assertEqual(self.memory.recent_messages("G"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
