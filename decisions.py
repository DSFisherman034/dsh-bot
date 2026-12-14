"""决策账本：append-only JSONL，给复盘/回放/档案馆看。

每一步模型调用记一条 decision，发送结果记一条 send。写失败绝不影响发消息。
"""

import json
import logging
import threading
import time
from pathlib import Path

log = logging.getLogger("dshbot")


class DecisionLog:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, record: dict) -> None:
        try:
            rec = {"v": 1, "ts": time.time()}
            rec.update(record)
            line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
            with self._lock:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(line)
        except Exception:
            log.exception("决策账本写入失败")
