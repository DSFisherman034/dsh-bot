"""只读利用档案馆（inspect.db）：本群历史短片段回查。

档案馆是用户看的，这里只打开只读连接，不写、不改标记、不碰会话原文。
群隔离只认 group_openid，查不到群映射的旧消息一律不返回。
"""

import logging
import re
import sqlite3
from datetime import datetime
from pathlib import Path

log = logging.getLogger("dshbot")

HISTORY_CUES = (
    "上次", "上回", "之前", "以前", "当时", "来着", "还记得", "记不记得",
    "你说过", "说过", "那个事", "老早", "翻一下", "查一下记录", "几号",
    "哪天", "前面说", "前面提到",
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_RE = re.compile(r"[A-Za-z0-9_+#.-]{2,}")
_STOP_GRAMS = {
    "什么", "怎么", "为什么", "是不是", "可以", "那个", "这个", "我们",
    "你们", "他们", "一个", "就是", "不是", "没有", "上次", "之前", "以前",
    "当时", "记得", "说过", "来着", "一下", "记录", "哪天", "几号", "时候",
    "知道", "告诉", "叫什", "么名", "名字", "有没", "有没", "那个", "这事",
}
_STOP_ASCII = {"the", "and", "for", "with", "that", "this", "what", "how",
               "when", "where", "who", "did", "was", "were", "are", "you"}


def _terms(text: str, max_terms: int = 14) -> list[str]:
    text = text or ""
    terms: list[str] = []
    for m in _ASCII_RE.findall(text.lower()):
        if m not in _STOP_ASCII and m not in terms:
            terms.append(m)
    for run in _CJK_RE.findall(text):
        if len(run) == 1:
            continue
        for i in range(len(run) - 1):
            bg = run[i:i + 2]
            if bg not in _STOP_GRAMS and bg not in terms:
                terms.append(bg)
    return terms[:max_terms]


def _like(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class ArchiveRecall:
    def __init__(self, db_path, limit: int = 5, snippet_chars: int = 160):
        self.path = Path(db_path).expanduser()
        self.limit = max(1, int(limit))
        self.snippet_chars = max(40, int(snippet_chars))
        self._warned = False

    def _connect(self):
        return sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=3)

    def search(self, group: str, query: str, exclude_texts=()) -> list[dict]:
        group = (group or "").strip().upper()
        if not group or group.startswith(("DC:", "DEBUG:")):
            return []
        terms = _terms(query)
        if not self.path.exists() or not terms:
            return []
        exclude = {t.strip() for t in exclude_texts if t}
        where = " OR ".join(["text LIKE ? ESCAPE '\\'"] * len(terms))
        sql = (
            "SELECT ts, author, text FROM messages"
            " WHERE group_openid=? AND src IN ('prompt','log')"
            " AND kind NOT IN ('skip','event') AND (" + where + ")"
            " ORDER BY ts DESC, id DESC LIMIT 300"
        )
        try:
            conn = self._connect()
            try:
                rows = conn.execute(sql, [group, *[_like(t) for t in terms]]).fetchall()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            if not self._warned:
                self._warned = True
                log.info("档案馆只读查询不可用（继续不注入）：%s", exc)
            return []
        scored = []
        for ts, author, text in rows:
            text = (text or "").strip()
            if not text or text in exclude:
                continue
            low = text.lower()
            score = sum(1 for t in terms if t in low)
            scored.append((score, ts, author, text))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        out = []
        for score, ts, author, text in scored[:self.limit]:
            snippet = re.sub(r"\s+", " ", text)[:self.snippet_chars]
            out.append({
                "ts": ts,
                "time": datetime.fromtimestamp(ts).strftime("%m-%d %H:%M"),
                "author": author,
                "text": snippet,
                "score": score,
            })
        return out

    def block(self, group: str, fresh, instruction: str = "") -> str:
        """只在最近消息明显在翻旧账时才查，避免每轮都塞一段历史。"""
        recent = [c or "" for _a, c, _ts, is_bot in (fresh or [])[-3:] if not is_bot]
        cue_text = "\n".join(recent)
        if not cue_text or not any(cue in cue_text for cue in HISTORY_CUES):
            return ""
        results = self.search(group, cue_text, exclude_texts=[c for _a, c, _t, _b in fresh or []])
        if not results:
            return ""
        lines = [f"[{r['time']}] {r['author']}: {r['text']}" for r in results]
        return (
            "档案馆只读查到的本群旧消息（时间在当时，不是现在；只是旧摘要，"
            "别主动提档案馆/回查，相关就用，不相关就忽略）：\n"
            + "\n".join(lines) + "\n\n"
        )
