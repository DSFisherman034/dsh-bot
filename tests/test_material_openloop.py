"""暖场“未结话题”来源测试：不调模型、用 :memory:。"""

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import material  # noqa: E402
from memory import Memory  # noqa: E402

G = "GROUP_TEST"
DAY = 86400


class OpenLoopTest(unittest.TestCase):
    def setUp(self):
        self.mem = Memory(":memory:")
        now = time.time()
        self.mem.add_memory(G, "上次说要不要一起去看新出的模组，还没定", ts=now - 10 * DAY)
        self.mem.add_memory(G, "回头一起打", ts=now - 2 * DAY)
        self.mem.add_memory(G, "今天天气不错", ts=now - 20 * DAY)
        self.mem.add_memory(G, "政治话题还没聊完", ts=now - 15 * DAY)

    def test_open_loop_filters_age_and_cues(self):
        rows = material._open_loops(G, self.mem)
        self.assertEqual(len(rows), 1, rows)
        self.assertIn("模组", rows[0])
        self.assertIn("10 天前", rows[0])
        self.assertNotIn("政治", rows[0])
        self.assertNotIn("天气", rows[0])

    def test_memories_between_window(self):
        rows = self.mem.memories_between(G, older_than=7 * DAY, newer_than=60 * DAY)
        self.assertEqual(len(rows), 3, rows)
        self.assertTrue(all(time.time() - ts >= 7 * DAY for ts, _k, _t in rows))


if __name__ == "__main__":
    unittest.main(verbosity=2)
