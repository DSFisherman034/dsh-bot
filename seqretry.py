"""同 seq 重试：验证 40054005「消息被去重」到底是不是平台自己判重了。

背景：botsns 的 `Public.get_an_available_id` / `get_seq_of_an_id` 每次调用都会把
`used_times` +1，所以「出错了再调一次」拿到的一定是**下一个** seq —— 这既不是同 seq
重试，也验证不了「平台是不是把同一个 (msg_id, msg_seq) 判了两次」。

这里在 dsh-bot 进程里给这两个分配方法套一层壳，**不碰 botsns 源码**：

  - 每次分配都记下 (群, msg_id, seq)；
  - `replay(group)` 期间，该群的下一次分配钉回上次那对值，且不再消耗 used_times。

失败的请求在 botsns 里已经 +1 过 used_times 了，重试钉回去不会重复记账。
结果只有两种：发出来了（那 40054005 就是偶然/平台侧问题，消息得救），
或者照样 40054005（说明平台确实按 (msg_id, msg_seq) 去重，seq 池子的账和它不一致）。
"""

from __future__ import annotations

import contextlib
import logging

log = logging.getLogger("dshbot.seqretry")

Pair = tuple[str, int]  # (msg_id, msg_seq)


class SeqReplay:
    """给 botsns 的 Public 实例打补丁，记录并回放 (msg_id, msg_seq)。"""

    def __init__(self, public):
        self.public = public
        # 群 -> 上一次真正发给平台的 (msg_id, seq)
        self._last: dict[str, Pair] = {}
        # 群 -> 本次要钉住的 (msg_id, seq)；只在 replay() 里存在
        self._pin: dict[str, Pair] = {}

        self._orig_available = public.get_an_available_id
        self._orig_seq_of = public.get_seq_of_an_id
        # 实例属性覆盖，不影响其他进程/其他 Public 实例
        public.get_an_available_id = self._available
        public.get_seq_of_an_id = self._seq_of

    # ---- 替换掉的两个分配函数 -------------------------------------------
    def _available(self, group_openid=None, user_openid=None):
        pin = self._pin.pop(group_openid, None) if group_openid else None
        if pin:
            log.info("同 seq 重放：群 %s 钉回 msg_id=%s seq=%s",
                     group_openid[:8], pin[0][:24], pin[1])
            return pin[0], pin[1]

        msg_id, seq = self._orig_available(group_openid=group_openid,
                                           user_openid=user_openid)
        if group_openid and msg_id is not None and seq is not None:
            self._last[group_openid] = (msg_id, seq)
        return msg_id, seq

    def _seq_of(self, msg_id, group_openid=None):
        # botsns 新版 get_seq_of_an_id(msg_id) 不再收 group_openid；
        # media.upload_and_send 还会把群传进来，用来做同 seq 重放。
        if group_openid is None:
            for g, pair in self._last.items():
                if pair[0] == msg_id:
                    group_openid = g
                    break
        pin = self._pin.pop(group_openid, None) if group_openid else None
        if pin and pin[0] == msg_id:
            log.info("同 seq 重放（仅@群）：群 %s msg_id=%s seq=%s",
                     group_openid[:8], msg_id[:24], pin[1])
            return pin[1]

        seq = self._orig_seq_of(msg_id)
        if group_openid and msg_id and seq is not None:
            self._last[group_openid] = (msg_id, seq)
        return seq

    # ---- 对调用方暴露的接口 ---------------------------------------------
    def last(self, group: str) -> Pair | None:
        return self._last.get(group)

    def has_pair(self, group: str) -> bool:
        return group in self._last

    @contextlib.contextmanager
    def replay(self, group: str):
        """进入重试：该群的下一次分配钉回上一次失败的那一对。

        yield 一个 bool：True = 确实钉住了（同 seq 重试），False = 没有可回放的
        (msg_id, seq)（比如仅@群里这个 id 根本不在 botsns 池子里，那次没带 seq）。
        """
        pair = self._last.get(group)
        if pair:
            self._pin[group] = pair
        try:
            yield pair is not None
        finally:
            self._pin.pop(group, None)
