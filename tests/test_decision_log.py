"""决策账本与 prompt 块统计的回归测试：不调模型。"""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
from decisions import DecisionLog  # noqa: E402
from memory import Memory  # noqa: E402


class DecisionLogTest(unittest.TestCase):
    def test_append_jsonl(self):
        with tempfile.TemporaryDirectory() as d:
            log = DecisionLog(Path(d) / "decisions.jsonl")
            log.write({"kind": "decision", "group": "g", "outcome": "reply"})
            log.write({"kind": "send", "group": "g", "sent": 1})
            lines = (Path(d) / "decisions.jsonl").read_text("utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            rec = json.loads(lines[0])
            self.assertEqual(rec["kind"], "decision")
            self.assertEqual(rec["v"], 1)
            self.assertIn("ts", rec)

    def test_build_prompt_reports_blocks(self):
        import configparser
        cfg = configparser.ConfigParser()
        cfg.read(Path(__file__).resolve().parents[1] / "config.ini", encoding="utf-8")
        old = (main.CONFIG, main.MEMORY, main.KNOWLEDGE, main.CLIENT)
        try:
            main.CONFIG = cfg
            main.MEMORY = Memory(":memory:")
            main.KNOWLEDGE = None
            main.CLIENT = None
            meta = {}
            prompt = main.build_dsh_prompt(
                "test-group", "这是测试指令", fresh=[("甲", "你好", time.time(), False)],
                meta=meta,
            )
        finally:
            main.CONFIG, main.MEMORY, main.KNOWLEDGE, main.CLIENT = old
        self.assertIn("这是测试指令", prompt)
        self.assertIn("now", meta["blocks"])
        self.assertIn("recent", meta["blocks"])
        self.assertIn("instruction", meta["blocks"])
        self.assertEqual(meta["chars"], sum(meta["blocks"].values()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
