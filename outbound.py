"""出站消息回执 + 撤回账本（append-only JSONL）。

botsns 的发送方法成功时返回 None，平台响应里的出站 id 会被丢掉；main 里装在
qqapi 上的 response hook 负责把 id 捡回来，写进本文件。撤回也记在这里。
档案馆只读这个文件，不碰 dsh-bot 的会话/上下文。
"""

import contextvars
import json
import logging
import threading
import time
from collections import deque
from pathlib import Path

log = logging.getLogger("dshbot")

# send_group/send_dc_text 在真正调用 API 前 set，response hook 读。
CURRENT_SEND = contextvars.ContextVar("dsh_current_send", default=None)


class OutboundLog:
    def __init__(self, path, recent_limit: int = 600):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._recent = deque(maxlen=recent_limit)
        self._seen_ids: set[str] = set()
        self._recalled_ids: set[str] = set()
        self._load_tail()

    def _load_tail(self):
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                tail = deque(fh, maxlen=600)
        except OSError:
            return
        for line in tail:
            try:
                rec = json.loads(line)
            except (ValueError, TypeError):
                continue
            if rec.get("kind") == "send":
                self._recent.append(rec)
                if rec.get("msg_id"):
                    self._seen_ids.add(rec["msg_id"])
            elif rec.get("kind") == "recall" and rec.get("ok") and rec.get("msg_id"):
                self._recalled_ids.add(rec["msg_id"])

    def _append(self, rec):
        try:
            line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
            with self._lock:
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
        except Exception:
            log.exception("出站账本写入失败")

    def record_send(self, *, scope: str, target: str, msg_id: str, text: str = "",
                    kind: str = "text", origin: str = "external",
                    decision_id: str | None = None, msg_seq=None,
                    incoming_msg_id: str | None = None, quote_id: str | None = None,
                    ts: float | None = None):
        msg_id = str(msg_id or "").strip()
        if not msg_id or msg_id in self._seen_ids:
            return
        rec = {
            "v": 1, "kind": "send", "ts": time.time() if ts is None else ts,
            "scope": scope, "target": target, "msg_id": msg_id, "msg_seq": msg_seq,
            "text": text or "", "send_kind": kind, "origin": origin,
            "decision_id": decision_id, "incoming_msg_id": incoming_msg_id,
            "quote_id": quote_id,
        }
        self._seen_ids.add(msg_id)
        self._recent.append(rec)
        self._append(rec)

    def record_recall(self, *, scope: str, target: str, msg_id: str, text: str = "",
                      sent_ts: float | None = None, reason: str = "",
                      decision_id: str | None = None, ok: bool = True,
                      err_code=None):
        msg_id = str(msg_id or "").strip()
        if not msg_id:
            return
        if ok and msg_id in self._recalled_ids:
            return
        rec = {
            "v": 1, "kind": "recall", "ts": time.time(),
            "scope": scope, "target": target, "msg_id": msg_id,
            "text": text or "", "sent_ts": sent_ts, "reason": reason,
            "decision_id": decision_id, "ok": bool(ok), "err_code": err_code,
        }
        if ok:
            self._recalled_ids.add(msg_id)
        self._append(rec)

    def last_unrecalled(self, scope: str, target: str, max_age: float,
                        origin: str | None = None) -> dict | None:
        now = time.time()
        for rec in reversed(self._recent):
            if rec.get("kind") != "send":
                continue
            if rec.get("scope") != scope or rec.get("target") != target:
                continue
            if rec.get("msg_id") in self._recalled_ids:
                continue
            if now - float(rec.get("ts") or 0) > max_age:
                continue
            if origin is not None and rec.get("origin") != origin:
                continue
            return rec
        return None
