"""群聊被动回复 msg_seq 分配（40054005 临时规避）。

平台 2026-12-17 工单答复：40054005 是「被动回复去重校验偶发误拦截」，
并建议同群切换不同 msg_id 做被动回复时不要固定从 msg_seq=0 开始，
错开使用序号。

botsns 的可用 id 池给每个 msg_id 的 seq 从 used_times=0 递增。这里在外层
给每个群的新 msg_id 轮换一个起始序号 1..4，再叠加 botsns 的 used_times：
同一 msg_id 之内序号仍然递增，不同 msg_id 的起始序号错开。单聊不处理。

兼容两版 botsns：
  - 2026-12-16 前：池子和 get_seq_of_an_id 在 Public 上；
  - 之后：池子挪到 QQClient.data_manager，get_seq_of_an_id 已删除。
media.py 发图时按实际存在的分配口径走。

不再做同 seq 回放：平台已确认是误拦截，同 seq 重发仍会被拦；调用方
失败后重新分配即可得到下一个 seq。
"""

from __future__ import annotations

import logging

log = logging.getLogger("dshbot.seqstagger")

# 每个群按新 msg_id 轮换的起始序号；避开平台误拦截的 seq=0。
_START_SEQ = (1, 2, 3, 4)


class SeqStagger:
    """给 botsns 的可用 id 分配套一层，错开同群不同 msg_id 的起始 seq。"""

    def __init__(self, target):
        self._orig_available = None
        self._orig_seq_of = None
        self._orig_insert = None
        self._last: dict[str, tuple[str, int]] = {}
        self._start: dict[tuple[str, str], int] = {}
        self._next_start: dict[str, int] = {}
        self._group_of: dict[str, str] = {}

        alloc = self._pick_allocator(target)
        self.allocator = alloc

        orig_available = getattr(alloc, "get_an_available_id", None)
        if callable(orig_available):
            self._orig_available = orig_available
            alloc.get_an_available_id = self._available

        orig_seq_of = getattr(alloc, "get_seq_of_an_id", None)
        if callable(orig_seq_of):
            self._orig_seq_of = orig_seq_of
            alloc.get_seq_of_an_id = self._seq_of

        orig_insert = getattr(alloc, "insert_an_available_id", None)
        if callable(orig_insert):
            self._orig_insert = orig_insert
            alloc.insert_an_available_id = self._insert

    @staticmethod
    def _pick_allocator(target):
        # 新版 botsns：QQClient.data_manager；旧版：QQClient.public。
        for attr in ("data_manager", "public"):
            obj = getattr(target, attr, None)
            if obj is not None and callable(getattr(obj, "get_an_available_id", None)):
                return obj
        if callable(getattr(target, "get_an_available_id", None)):
            return target
        raise AttributeError("找不到 botsns 的 get_an_available_id（data_manager/public）")

    def _send_seq(self, group: str, msg_id: str, raw_seq: int) -> int:
        key = (group, msg_id)
        base = self._start.get(key)
        if base is None:
            n = self._next_start.get(group, 0)
            base = _START_SEQ[n % len(_START_SEQ)]
            self._next_start[group] = n + 1
            self._start[key] = base
            log.debug("群 %s 新 msg_id 起始 seq=%d msg_id=%s",
                      group[:8], base, msg_id[:24])
        return base + int(raw_seq)

    def _available(self, group_openid=None, user_openid=None):
        msg_id, seq = self._orig_available(
            group_openid=group_openid, user_openid=user_openid)
        if group_openid and msg_id is not None and seq is not None:
            self._group_of[msg_id] = group_openid
            seq = self._send_seq(group_openid, msg_id, seq)
            self._last[group_openid] = (msg_id, seq)
        return msg_id, seq

    def _seq_of(self, msg_id, group_openid=None):
        if group_openid is None:
            group_openid = self._group_of.get(msg_id)
        if group_openid is None:
            for g, pair in self._last.items():
                if pair[0] == msg_id:
                    group_openid = g
                    break
        seq = self._orig_seq_of(msg_id)
        if group_openid and msg_id and seq is not None:
            seq = self._send_seq(group_openid, msg_id, seq)
            self._last[group_openid] = (msg_id, seq)
        return seq

    def _insert(self, msg_id, received_time, group_openid=None, user_openid=None):
        if group_openid and msg_id:
            self._group_of[msg_id] = group_openid
        return self._orig_insert(
            msg_id, received_time,
            group_openid=group_openid, user_openid=user_openid)

    # ---- 供日志/测试查看 ------------------------------------------------
    def last(self, group: str):
        return self._last.get(group)

    def start_seq(self, group: str, msg_id: str):
        return self._start.get((group, msg_id))
