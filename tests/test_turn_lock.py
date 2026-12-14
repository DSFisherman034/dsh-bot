"""每群决策串行锁的回归测试：不调模型、不发 QQ。

运行：cd dsh-bot && /opt/qqbot/venv/bin/python tests/test_turn_lock.py
"""

import asyncio
import configparser
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402


class _FakeMemory:
    def max_id(self, group):
        return 100


class TurnLockTest(unittest.IsolatedAsyncioTestCase):
    async def test_reply_group_holds_the_turn_lock_through_send(self):
        cfg = configparser.ConfigParser()
        cfg.read_dict({
            "dsh": {"attach_images": "true"},
            "behavior": {"quote_mode": "auto"},
        })
        events = []

        async def fake_ask(group, instruction, who="", message=None,
                           with_images=False, trigger="unknown"):
            events.append(("ask", who, "start"))
            await asyncio.sleep(0.03)
            events.append(("ask", who, "end"))
            return f"回-{who}"

        async def fake_send(group, text, msg_id=None, quote_id=None, since_id=None,
                            decision_id=None):
            events.append(("send", text, "start"))
            await asyncio.sleep(0.03)
            events.append(("send", text, "end"))
            return True

        with mock.patch.object(main, "CONFIG", cfg), \
                mock.patch.object(main, "MEMORY", _FakeMemory()), \
                mock.patch.object(main, "ask_dsh", side_effect=fake_ask), \
                mock.patch.object(main, "send_group", side_effect=fake_send), \
                mock.patch.object(main, "_typing_delay", return_value=0):
            await asyncio.gather(
                main.reply_group("group-1", "addressed", "A", msg_id="m1"),
                main.reply_group("group-1", "addressed", "B", msg_id="m2"),
            )

        self.assertEqual(len(events), 8)
        # 一轮必须走完 ask→send 才轮到下一轮，不能出现两个 ask 交叉
        for i in range(0, len(events), 4):
            chunk = events[i:i + 4]
            who = chunk[0][1]
            self.assertEqual(chunk[0][:2], ("ask", who))
            self.assertEqual(chunk[1][:2], ("ask", who))
            self.assertEqual(chunk[2][:2], ("send", f"回-{who}"))
            self.assertEqual(chunk[3][:2], ("send", f"回-{who}"))
            self.assertEqual([c[2] for c in chunk], ["start", "end", "start", "end"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
