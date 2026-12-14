"""档案馆只读回查的群隔离/触发条件测试：用临时 inspect 形状 SQLite。"""

import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from archive_recall import ArchiveRecall  # noqa: E402

G1 = "A" * 32
G2 = "B" * 32


class ArchiveRecallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "inspect.db"
        conn = sqlite3.connect(self.db)
        conn.execute("""CREATE TABLE messages (
            id INTEGER PRIMARY KEY, ts REAL, day TEXT, minute INTEGER, author TEXT,
            text TEXT, kind TEXT, is_bot INTEGER, turn_id INTEGER, img_hash TEXT,
            gap REAL, src TEXT, key TEXT UNIQUE, group_openid TEXT)""")
        rows = [
            (1, time.time() - 86400, G1, "甲", "上次那个 Minecraft 模组叫什么来着",
             "text", 0, "prompt", "k1"),
            (2, time.time() - 80000, G1, "乙", "Minecraft 模组叫 Create，上次说过了",
             "text", 0, "prompt", "k2"),
            (3, time.time() - 86400, G2, "丙", "上次那个 Minecraft 模组叫什么来着",
             "text", 0, "prompt", "k3"),
            (4, time.time() - 40000, G2, "丁", "Create 模组（别的群）",
             "text", 0, "prompt", "k4"),
            (5, time.time() - 50000, G1, "甲", "Create 模组（跳过行）",
             "skip", 1, "skip", "k5"),
            (6, time.time() - 50000, G1, "甲", "Create 模组（turn）",
             "text", 1, "turn", "k6"),
        ]
        for rid, ts, grp, author, text, kind, is_bot, src, key in rows:
            conn.execute(
                "INSERT INTO messages(ts,day,minute,author,text,kind,is_bot,turn_id,"
                "img_hash,gap,src,key,group_openid) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ts, "2026-12-14", int(ts // 60), author, text, kind, is_bot,
                 None, None, None, src, key, grp),
            )
        conn.commit()
        conn.close()
        self.recall = ArchiveRecall(self.db, limit=5, snippet_chars=160)

    def tearDown(self):
        self.tmp.cleanup()

    def test_search_is_group_scoped_and_skips_non_display_rows(self):
        rows = self.recall.search(G1, "还记得上次 Minecraft 模组叫什么吗")
        self.assertTrue(rows)
        self.assertTrue(all(r["author"] in ("甲", "乙") for r in rows))
        self.assertFalse(any("别的群" in r["text"] for r in rows))
        self.assertFalse(any("跳过行" in r["text"] for r in rows))
        self.assertFalse(any("（turn）" in r["text"] for r in rows))

    def test_search_other_group_isolated(self):
        rows = self.recall.search(G2, "上次那个 Minecraft 模组叫什么来着")
        self.assertTrue(rows)
        self.assertTrue(all(("别的群" in r["text"]) or r["author"] in ("丙", "丁")
                            for r in rows))
        self.assertFalse(any(r["author"] in ("甲", "乙") for r in rows))

    def test_search_empty_group_or_missing_db(self):
        self.assertEqual(self.recall.search("", "上次 Minecraft"), [])
        self.assertEqual(ArchiveRecall(Path(self.tmp.name) / "no.db").search(G1, "上次 Minecraft"), [])

    def test_block_only_when_history_cue(self):
        fresh = [("甲", "上次那个 Minecraft 模组叫什么来着", time.time(), False)]
        block = self.recall.block(G1, fresh)
        self.assertIn("档案馆只读", block)
        self.assertIn("Create", block)
        fresh2 = [("甲", "今天 Minecraft 帧数不错", time.time(), False)]
        self.assertEqual(self.recall.block(G1, fresh2), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
