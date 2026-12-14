"""知识库出处、状态、软删除与注入措辞的回归测试：不调模型、用 :memory:。"""

import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from knowledge import Knowledge  # noqa: E402
from memory import Memory  # noqa: E402

G = "GROUP_TEST"
OTHER = "AAAA"


class FakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)

    async def complete(self, system, user):
        return self.replies.pop(0) if self.replies else '{"ops":[]}'


def msg(mem, i, author, content):
    mem.add_message(G, f"m{i}", author, OTHER, content, ts=time.time() + i)


def kn(mem, reply):
    return Knowledge(
        mem, base_url="", api_key="", model="", llm=FakeLLM([reply]),
        prompt_limit=30, prompt_max_chars=2400, max_entries=200,
    )


def message_ids(mem):
    return [r[0] for r in mem.conn.execute(
        "SELECT id FROM messages WHERE group_openid=? ORDER BY id", (G,)
    )]


class KnowledgeProvenanceTest(unittest.IsolatedAsyncioTestCase):
    async def test_add_records_source_ids_and_authors(self):
        mem = Memory(":memory:")
        for i in range(3):
            msg(mem, i, "深海渔民", f"第{i}条：我在做 dsh-bot 的知识库")
        ids = message_ids(mem)
        reply = json.dumps({
            "ops": [{
                "op": "add",
                "content": "深海渔民在做 dsh-bot 的知识库功能",
                "source_msg_ids": [ids[0], ids[1]],
            }]
        }, ensure_ascii=False)
        res = await kn(mem, reply).extract(G, force=True, min_messages=1)
        self.assertTrue(res["ok"], res)
        rows = mem.list_knowledge_full(G)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row[5], "active")
        self.assertEqual(json.loads(row[6]), [ids[0], ids[1]])
        self.assertEqual(json.loads(row[7]), ["深海渔民"])
        self.assertIsNotNone(row[8])

    async def test_missing_source_falls_back_to_batch_and_unverified(self):
        mem = Memory(":memory:")
        msg(mem, 0, "深海渔民", "听说这次发布可能是 12 月，未确认")
        reply = json.dumps({
            "ops": [{"op": "add", "content": "下次发布在 12 月（未确认）"}]
        }, ensure_ascii=False)
        res = await kn(mem, reply).extract(G, force=True, min_messages=1)
        self.assertTrue(res["ok"], res)
        row = mem.list_knowledge_full(G)[0]
        self.assertEqual(row[5], "unverified")
        self.assertEqual(json.loads(row[6]), message_ids(mem))

    async def test_update_replaces_provenance(self):
        mem = Memory(":memory:")
        msg(mem, 0, "甲", "旧说法")
        msg(mem, 1, "乙", "新说法")
        ids = message_ids(mem)
        kid = mem.add_knowledge(
            G, "这是旧的说法内容", source="auto", source_msg_ids=[ids[0]],
            source_authors=["甲"],
        )
        reply = json.dumps({
            "ops": [{
                "op": "update", "id": kid, "content": "这是新的说法内容",
                "source_msg_ids": [ids[1]],
            }]
        }, ensure_ascii=False)
        res = await kn(mem, reply).extract(G, force=True, min_messages=1)
        self.assertEqual(res["updated"], 1, res)
        row = mem.get_knowledge_full(kid, G)
        self.assertEqual(row[1], "这是新的说法内容")
        self.assertEqual(json.loads(row[6]), [ids[1]])
        self.assertEqual(json.loads(row[7]), ["乙"])

    async def test_delete_is_soft_and_excluded_from_injection(self):
        mem = Memory(":memory:")
        msg(mem, 0, "甲", "一条会被作废的知识")
        kid = mem.add_knowledge(
            G, "会被作废的知识", source="auto", source_msg_ids=[1],
            source_authors=["甲"],
        )
        reply = json.dumps({
            "ops": [{"op": "delete", "id": kid, "reason": "过时"}]
        }, ensure_ascii=False)
        res = await kn(mem, reply).extract(G, force=True, min_messages=1)
        self.assertEqual(res["deleted"], 1, res)
        self.assertEqual(mem.list_knowledge(G), [])
        self.assertEqual(mem.count_knowledge(G), 0)
        full = mem.list_knowledge_full(G, include_superseded=True)
        self.assertEqual(len(full), 1)
        self.assertEqual(full[0][5], "superseded")
        self.assertEqual(kn(mem, '{"ops":[]}').block(G, "作废"), "")

    def test_block_shows_provenance_and_unverified(self):
        mem = Memory(":memory:")
        mem.add_knowledge(
            G, "下次发布在 12 月", source="auto",
            source_msg_ids=[7], source_authors=["深海渔民"],
            status="unverified",
        )
        block = kn(mem, "").block(G, "发布")
        self.assertIn("深海渔民说的", block)
        self.assertIn("未确认", block)
        self.assertIn("别在群里说出来", block)


if __name__ == "__main__":
    unittest.main(verbosity=2)
