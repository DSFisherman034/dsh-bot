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


if __name__ == "__main__":
    unittest.main(verbosity=2)
