"""ask_dsh 主路径的决策账本回归：假桥 + :memory:，不调模型。"""

import configparser
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
from decisions import DecisionLog  # noqa: E402
from memory import Memory  # noqa: E402

G = "GROUP_TEST"


class _FakeBridge:
    def __init__(self):
        self.sessions = {G: "sid-1"}
        self.prompts = []

    async def prompt(self, group, prompt, resume_sid=None, images=None):
        self.prompts.append(prompt)
        return "好的"


class _BalanceBridge:
    def __init__(self):
        self.sessions = {G: "sid-1"}
        self.calls = 0

    async def prompt(self, group, prompt, resume_sid=None, images=None):
        self.calls += 1
        raise RuntimeError(
            "Internal error: turn failed: Insufficient Balance "
            "(request_id: test-balance)"
        )


class _FakeGroup:
    def __init__(self):
        self.sent = []

    async def send_message(self, group, content, **kwargs):
        self.sent.append((group, content))


class _FakeClient:
    def __init__(self):
        self.group = _FakeGroup()


class AskDshLedgerTest(unittest.IsolatedAsyncioTestCase):
    async def test_ask_dsh_writes_decision(self):
        cfg = configparser.ConfigParser()
        cfg.read(Path(__file__).resolve().parents[1] / "config.ini", encoding="utf-8")
        mem = Memory(":memory:")
        mem.add_message(G, "m1", "甲", "u1", "你好")
        with tempfile.TemporaryDirectory() as d:
            logpath = Path(d) / "decisions.jsonl"
            bridge = _FakeBridge()
            with mock.patch.object(main, "CONFIG", cfg), \
                    mock.patch.object(main, "MEMORY", mem), \
                    mock.patch.object(main, "BRIDGE", bridge), \
                    mock.patch.object(main, "KNOWLEDGE", None), \
                    mock.patch.object(main, "CLIENT", None), \
                    mock.patch.object(main, "ARCHIVE_RECALL", None), \
                    mock.patch.object(main, "DECISIONS", DecisionLog(logpath)), \
                    mock.patch.dict(main.LAST_SEEN_ID, {}, clear=True), \
                    mock.patch.dict(main.PENDING_SEEN, {}, clear=True), \
                    mock.patch.dict(main.LAST_DECISION_ID, {}, clear=True), \
                    mock.patch.dict(main.LAST_DECISION_OUTCOME, {}, clear=True):
                text = await main.ask_dsh(G, "测试指令", who="甲", trigger="addressed")
                self.assertEqual(text, "好的")
                self.assertEqual(main.LAST_DECISION_OUTCOME.get(G), "reply")
                self.assertTrue(bridge.prompts and "测试指令" in bridge.prompts[0])
                line = logpath.read_text("utf-8").splitlines()[0]
                rec = json.loads(line)
                self.assertEqual(rec["kind"], "decision")
                self.assertEqual(rec["trigger"], "addressed")
                self.assertEqual(rec["outcome"], "reply")
                self.assertEqual(rec["reply"], "好的")
                self.assertIn("recent", rec["blocks"])

    async def test_balance_error_notifies_once_and_stays_out_of_history(self):
        cfg = configparser.ConfigParser()
        cfg.read(Path(__file__).resolve().parents[1] / "config.ini", encoding="utf-8")
        mem = Memory(":memory:")
        mem.add_message(G, "m1", "甲", "u1", "你好")
        bridge = _BalanceBridge()
        client = _FakeClient()
        with mock.patch.object(main, "CONFIG", cfg), \
                mock.patch.object(main, "MEMORY", mem), \
                mock.patch.object(main, "BRIDGE", bridge), \
                mock.patch.object(main, "CLIENT", client), \
                mock.patch.object(main, "KNOWLEDGE", None), \
                mock.patch.object(main, "ARCHIVE_RECALL", None), \
                mock.patch.object(main, "DECISIONS", None), \
                mock.patch.object(main, "BALANCE_NOTICED", set()), \
                mock.patch.object(main, "BALANCE_ERRORS", set()), \
                mock.patch.dict(main.LAST_SEEN_ID, {}, clear=True), \
                mock.patch.dict(main.PENDING_SEEN, {}, clear=True), \
                mock.patch.dict(main.LAST_DECISION_ID, {}, clear=True), \
                mock.patch.dict(main.LAST_DECISION_OUTCOME, {}, clear=True):
            self.assertIsNone(
                await main.ask_dsh(G, "测试指令", who="甲", trigger="addressed"))
            self.assertIsNone(
                await main.ask_dsh(G, "测试指令", who="甲", trigger="addressed"))
            self.assertEqual(bridge.calls, 2)
            # 只提示一次，提示内容走 QQ，不写 data.db（所以不会进下一轮 prompt/档案馆）
            self.assertEqual(len(client.group.sent), 1)
            self.assertIn("余额不足", client.group.sent[0][1])
            rows = mem.recent_messages(G, minutes=60, limit=10)
            self.assertFalse(any(row[3] for row in rows), rows)
            self.assertIn(G, main.BALANCE_ERRORS)

    async def test_ambient_does_not_reschedule_after_failure(self):
        cfg = configparser.ConfigParser()
        cfg.read(Path(__file__).resolve().parents[1] / "config.ini", encoding="utf-8")
        cfg.set("behavior", "ambient_debounce", "0")
        mem = Memory(":memory:")
        mem.add_message(G, "m1", "甲", "u1", "你好")
        scheduled = []

        async def fake_ask(group, instruction, trigger="unknown"):
            main.LAST_DECISION_OUTCOME[group] = "error"
            return None

        with mock.patch.object(main, "CONFIG", cfg), \
                mock.patch.object(main, "MEMORY", mem), \
                mock.patch.object(main, "ask_dsh", fake_ask), \
                mock.patch.object(main, "ambient_skip_reason", lambda g: None), \
                mock.patch.object(main, "ambient_instruction", lambda g: "测试"), \
                mock.patch.object(main, "schedule_ambient",
                                  lambda g: scheduled.append(g)), \
                mock.patch.object(main, "AMBIENT_PENDING", {}), \
                mock.patch.dict(main.LAST_DECISION_OUTCOME, {}, clear=True), \
                mock.patch.object(main, "BALANCE_NOTICED", set()), \
                mock.patch.object(main, "BALANCE_ERRORS", set()):
            await main._ambient_round(G)
            self.assertEqual(scheduled, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
