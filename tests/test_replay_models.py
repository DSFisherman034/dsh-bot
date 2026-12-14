"""回放工具的单测：抽档案馆用例 + mock HTTP，不调真实模型。"""

import asyncio
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import replay_models  # noqa: E402


class ReplayToolsTest(unittest.TestCase):
    def test_extract_inspect_cases(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "inspect.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE turns (id INTEGER PRIMARY KEY, kind TEXT,"
                         " prompt TEXT, reply TEXT, ts REAL, group_openid TEXT)")
            conn.execute("INSERT INTO turns VALUES(1,'qq','测试 prompt','回复',?,?)",
                         (time.time(), "A" * 32))
            conn.commit()
            conn.close()
            out = Path(d) / "cases.jsonl"
            replay_models.extract_inspect(5, out, db)
            cases = [json.loads(l) for l in out.read_text("utf-8").splitlines()]
            self.assertEqual(len(cases), 1)
            self.assertEqual(cases[0]["prompt"], "测试 prompt")
            self.assertEqual(cases[0]["source"], "inspect")

    def test_ask_model_payload_and_reply(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["json"] = json.loads(request.content)
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "好的"}}]
            }, request=request)

        async def go():
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as client:
                return await replay_models.ask_model(
                    client, "http://x/v1", "key", "model-x",
                    "sys", "user", 10, 0.2,
                )
        reply = asyncio.run(go())
        self.assertEqual(reply, "好的")
        self.assertEqual(seen["path"], "/v1/chat/completions")
        self.assertEqual(seen["json"]["model"], "model-x")
        self.assertEqual(seen["json"]["messages"][0]["content"], "sys")


if __name__ == "__main__":
    unittest.main(verbosity=2)
