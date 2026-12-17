"""群聊被动回复 msg_seq 错开（40054005 临时规避）的回归测试。

不连 QQ、不调模型；用 botsns 当前 DataManager，以及一个模拟旧版 Public
的分配器，验证：

  - 同群新 msg_id 的起始 seq 不是 0，且相邻 msg_id 错开；
  - 同一个 msg_id 内 seq 继续递增；
  - 单聊 seq 不变；
  - 旧版 get_seq_of_an_id 路径也被套上偏移。
"""

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, "/opt")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qqbot.botsns.QQClient.data_manager import DataManager  # noqa: E402

from seqretry import SeqStagger  # noqa: E402


class _Client:
    def __init__(self, data_manager):
        self.data_manager = data_manager


class _OldAllocator:
    """模拟 2026-12-16 前的 botsns Public 分配口径。"""

    def __init__(self):
        self.used = {}

    def insert_an_available_id(self, msg_id, received_time,
                               group_openid=None, user_openid=None):
        self.used[msg_id] = 0

    def get_seq_of_an_id(self, msg_id):
        seq = self.used.get(msg_id, 0)
        self.used[msg_id] = seq + 1
        return seq

    def get_an_available_id(self, group_openid=None, user_openid=None):
        return None, None


class SeqStaggerTest(unittest.TestCase):
    def test_group_seq_starts_nonzero_and_staggers(self):
        dm = DataManager(":memory:")
        now = time.time()
        dm.insert_an_available_id("m1", now, group_openid="G1")
        dm.insert_an_available_id("m2", now + 1, group_openid="G1")
        dm.insert_an_available_id("b1", now, group_openid="G2")
        dm.insert_an_available_id("u1", now, user_openid="U")
        stagger = SeqStagger(_Client(dm))

        self.assertEqual(dm.get_an_available_id(group_openid="G1"), ("m1", 1))
        self.assertEqual(dm.get_an_available_id(group_openid="G1"), ("m1", 2))
        # 把 m1 用完（第 5 次后 botsns 会删掉它）
        self.assertEqual(dm.get_an_available_id(group_openid="G1"), ("m1", 3))
        self.assertEqual(dm.get_an_available_id(group_openid="G1"), ("m1", 4))
        self.assertEqual(dm.get_an_available_id(group_openid="G1"), ("m1", 5))
        # 换下一个 msg_id，起始 seq 错开到 2，而不是再从 0 开始
        self.assertEqual(dm.get_an_available_id(group_openid="G1"), ("m2", 2))
        self.assertEqual(stagger.start_seq("G1", "m1"), 1)
        self.assertEqual(stagger.start_seq("G1", "m2"), 2)

        # 另一个群独立轮换，从 1 开始
        self.assertEqual(dm.get_an_available_id(group_openid="G2"), ("b1", 1))
        # 单聊不偏移
        self.assertEqual(dm.get_an_available_id(user_openid="U"), ("u1", 0))

    def test_old_get_seq_of_an_id_path(self):
        old = _OldAllocator()
        stagger = SeqStagger(old)
        old.insert_an_available_id("m9", time.time(), group_openid="G")
        old.insert_an_available_id("m10", time.time(), group_openid="G")

        self.assertEqual(old.get_seq_of_an_id("m9"), 1)
        self.assertEqual(old.get_seq_of_an_id("m9"), 2)
        self.assertEqual(old.get_seq_of_an_id("m10", "G"), 2)
        self.assertEqual(stagger.start_seq("G", "m9"), 1)
        self.assertEqual(stagger.start_seq("G", "m10"), 2)


if __name__ == "__main__":
    unittest.main()
