"""轻量 SQLite 记忆：群消息流水 + 每个群的运行状态。

设计原则：
- 只有一个连接，全部访问都在事件循环线程里（异步 HTTP 不切线程），不加锁。
- 消息只留 7 天，避免无限增长；上下文窗口由查询时的 minutes/limit 控制。
"""

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_openid TEXT NOT NULL,
    msg_id TEXT,
    author TEXT,
    author_openid TEXT,
    content TEXT,
    ts REAL NOT NULL,
    is_bot INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_messages_group_ts ON messages(group_openid, ts);
CREATE TABLE IF NOT EXISTS groups (
    group_openid TEXT PRIMARY KEY,
    last_bot_ts REAL DEFAULT 0,
    proactive_ok INTEGER DEFAULT 1,
    ambient_ok INTEGER DEFAULT 1,
    note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS images (
    hash TEXT PRIMARY KEY,
    path TEXT,
    desc TEXT,
    scope TEXT DEFAULT '',
    ts REAL
);
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_openid TEXT NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL DEFAULT 'event',
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memories_group_ts ON memories(group_openid, ts);
CREATE TABLE IF NOT EXISTS knowledge (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_openid TEXT NOT NULL,
    content TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'auto',
    ts REAL NOT NULL,
    updated_ts REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    source_msg_ids TEXT NOT NULL DEFAULT '',
    source_authors TEXT NOT NULL DEFAULT '',
    extracted_ts REAL
);
CREATE INDEX IF NOT EXISTS idx_knowledge_group_ts ON knowledge(group_openid, updated_ts);
"""

# 提示词里「图库常备」清单的词表：只认这些词，避免从 desc 里抽出「关键词=」之类的垃圾。
# 顺序就是提示词里的展示顺序（常用的靠前，长尾在后，超出 40 个截断）。2026-12-10 加。
IMAGE_TAG_VOCAB = (
    "无语 无奈 摊手 服了 尴尬 难绷 绷不住 破防 看戏 吃瓜 震惊 吓到 "
    "委屈 求饶 哭 生气 哼 嫌弃 疑惑 问号 懵 思考 卡住 得意 好耶 被夸 笑 "
    "开心 比心 卖萌 可爱 害羞 捂脸 困 睡觉 熬夜 摸鱼 躺平 干饭 饿 围观 "
    "点赞 同意 拒绝 不行 偷看 打赏 穷 早上好 你好 害怕 慌 摆烂 叹气 敷衍 "
    "阴阳怪气 嘲笑 损人 呆滞 佩服 加班 累"
).split()


class Memory:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self):
        """老库补列：图片向量（描述 embedding）+ 适用范围 scope + 图片类别 kind。"""
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(images)")}
        if "emb" not in cols:
            self.conn.execute("ALTER TABLE images ADD COLUMN emb BLOB")
        if "scope" not in cols:
            self.conn.execute("ALTER TABLE images ADD COLUMN scope TEXT DEFAULT ''")
        if "kind" not in cols:
            # 老图 kind 为 NULL：按"表情包"处理（它们都是当初特意收进图库的）；
            # 新图入库时由视觉模型判定，只有"表情包"进图库。
            self.conn.execute("ALTER TABLE images ADD COLUMN kind TEXT")
        if "use_when" not in cols:
            # 检索用：这张图适合什么场合/情绪（和 desc 一起算 embedding，见 v0.68）。
            self.conn.execute("ALTER TABLE images ADD COLUMN use_when TEXT DEFAULT ''")
        if "blocked" not in cols:
            # 1 = 不参与检索/发送（竖中指、脏话、辱骂这类不适合群里主动发的图）。
            # 2026-12-10 放开检索池时加的：池子变大，得能挡掉几张。
            self.conn.execute("ALTER TABLE images ADD COLUMN blocked INTEGER DEFAULT 0")
        kcols = {r[1] for r in self.conn.execute("PRAGMA table_info(knowledge)")}
        # 长期知识库的出处/状态。旧库补列；status=superseded 表示作废但留底，
        # 不参与注入，也不物理删除。
        if "status" not in kcols:
            self.conn.execute(
                "ALTER TABLE knowledge ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"
            )
        if "source_msg_ids" not in kcols:
            self.conn.execute(
                "ALTER TABLE knowledge ADD COLUMN source_msg_ids TEXT NOT NULL DEFAULT ''"
            )
        if "source_authors" not in kcols:
            self.conn.execute(
                "ALTER TABLE knowledge ADD COLUMN source_authors TEXT NOT NULL DEFAULT ''"
            )
        if "extracted_ts" not in kcols:
            self.conn.execute("ALTER TABLE knowledge ADD COLUMN extracted_ts REAL")
        self.conn.commit()

    # ---------- 消息 ----------

    def add_message(self, group, msg_id, author, author_openid, content, is_bot=False, ts=None):
        self.conn.execute(
            "INSERT INTO messages(group_openid,msg_id,author,author_openid,content,ts,is_bot)"
            " VALUES (?,?,?,?,?,?,?)",
            (group, msg_id, author, author_openid, (content or "")[:2000], ts or time.time(), 1 if is_bot else 0),
        )
        self.conn.commit()

    def recent_messages(self, group, minutes=90, limit=40):
        """返回 [(author, content, ts, is_bot), ...]，按时间正序。"""
        rows = self.conn.execute(
            "SELECT author, content, ts, is_bot FROM messages"
            " WHERE group_openid=? AND ts >= ? ORDER BY ts DESC, id DESC LIMIT ?",
            (group, time.time() - minutes * 60, limit),
        ).fetchall()
        return list(reversed(rows))

    def last_activity(self, group):
        row = self.conn.execute(
            "SELECT MAX(ts) FROM messages WHERE group_openid=?", (group,)
        ).fetchone()
        return row[0] or 0

    def last_bot_message(self, group):
        row = self.conn.execute(
            "SELECT content, ts FROM messages WHERE group_openid=? AND is_bot=1"
            " ORDER BY ts DESC, id DESC LIMIT 1",
            (group,),
        ).fetchone()
        return row  # (content, ts) or None

    def prune(self, days=7):
        self.conn.execute("DELETE FROM messages WHERE ts < ?", (time.time() - days * 86400,))
        self.conn.execute("DELETE FROM memories WHERE ts < ?", (time.time() - 60 * 86400,))
        self.conn.commit()

    def messages_after(self, group, ts, limit=80):
        """某时间点之后的非 bot 消息，按时间正序；给群记忆总结用。"""
        rows = self.conn.execute(
            "SELECT author, content, ts, is_bot FROM messages"
            " WHERE group_openid=? AND ts>? AND is_bot=0 ORDER BY ts DESC, id DESC LIMIT ?",
            (group, ts, limit),
        ).fetchall()
        return list(reversed(rows))

    def max_id(self, group):
        """该群最后一条消息的自增 id；没有就 0。"""
        row = self.conn.execute(
            "SELECT MAX(id) FROM messages WHERE group_openid=?", (group,)
        ).fetchone()
        return row[0] or 0

    def window_base(self, group, keep=20):
        """最近 keep 条消息窗口的起点（id 游标）；给上下文压缩用。

        id 可能因清理有空洞，减 1 后多带上几条也无妨，只用于确定窗口边界。
        """
        rows = self.conn.execute(
            "SELECT id FROM messages WHERE group_openid=? ORDER BY id DESC LIMIT ?",
            (group, keep),
        ).fetchall()
        if not rows:
            return 0
        return max(0, rows[-1][0] - 1)

    def messages_after_id(self, group, after_id, limit=20):
        """id 游标之后的增量，按 id 正序：[(id, author, content, ts, is_bot), ...]。

        用 id 而不用 ts 做游标：ts 是平台时间、精度到秒，且实测比本机慢 1-2 秒，
        拿本机时间当 since 会漏掉刚到的消息。
        """
        rows = self.conn.execute(
            "SELECT id, author, content, ts, is_bot FROM messages"
            " WHERE group_openid=? AND id>? ORDER BY id DESC LIMIT ?",
            (group, after_id, limit),
        ).fetchall()
        return list(reversed(rows))

    def external_messages_after(self, group, after_id, self_names, limit=10):
        """id 之后的外部消息，正序：[(msg_id, author, ts), ...]。"""
        names = tuple(self_names)
        marks = ",".join("?" * len(names)) if names else "NULL"
        rows = self.conn.execute(
            "SELECT msg_id, author, ts FROM messages WHERE group_openid=? AND id>?"
            f" AND NOT (is_bot=1 AND author IN ({marks})) AND msg_id IS NOT NULL"
            " ORDER BY id DESC LIMIT ?",
            (group, after_id, *names, limit),
        ).fetchall()
        return list(reversed(rows))

    def last_external_msg_id(self, group, after_id=0, self_names=()):
        """最近一条外部消息的平台 msg_id（引用用）；没有就 None。"""
        names = tuple(self_names)
        marks = ",".join("?" * len(names)) if names else "NULL"
        row = self.conn.execute(
            "SELECT msg_id FROM messages WHERE group_openid=? AND id>?"
            f" AND NOT (is_bot=1 AND author IN ({marks})) AND msg_id IS NOT NULL"
            " ORDER BY id DESC LIMIT 1",
            (group, after_id, *names),
        ).fetchone()
        return row[0] if row else None

    def has_external_since(self, group, after_id, self_names):
        """id 之后有没有"外部"消息（真人或其他 bot）；自己发的不算。

        续轮判断必须排除自己：机器人回复的 ts 永远晚于本轮 prompt 时间，
        以前用 MAX(ts) 比较会导致每轮都续、自问自答。
        """
        names = tuple(self_names)
        marks = ",".join("?" * len(names))
        row = self.conn.execute(
            "SELECT 1 FROM messages WHERE group_openid=? AND id>?"
            f" AND NOT (is_bot=1 AND author IN ({marks})) LIMIT 1",
            (group, after_id, *names),
        ).fetchone()
        return bool(row)

    # ---------- 群事件记忆 ----------

    def add_memory(self, group, text, kind="event", ts=None):
        text = (text or "").strip()
        if not text:
            return
        self.conn.execute(
            "INSERT INTO memories(group_openid,ts,kind,text) VALUES (?,?,?,?)",
            (group, ts or time.time(), kind, text[:500]),
        )
        self.conn.commit()

    def recent_memories(self, group, limit=8):
        """[(ts, kind, text), ...]，按时间正序，最近的 limit 条。"""
        rows = self.conn.execute(
            "SELECT ts, kind, text FROM memories WHERE group_openid=?"
            " ORDER BY ts DESC, id DESC LIMIT ?",
            (group, limit),
        ).fetchall()
        return list(reversed(rows))

    def memories_between(self, group, older_than=0, newer_than=None, limit=200):
        """时间窗口内的群记忆（时间正序）；给暖场找 7 天~60 天前的未结话题。"""
        now = time.time()
        lo = now - newer_than if newer_than else 0
        hi = now - older_than
        rows = self.conn.execute(
            "SELECT ts, kind, text FROM memories WHERE group_openid=?"
            " AND ts<=? AND ts>=? ORDER BY ts DESC, id DESC LIMIT ?",
            (group, hi, lo, limit),
        ).fetchall()
        return list(reversed(rows))

    # ---------- 长期知识库 ----------
    #
    # 和 memories 的区别：memories 是「什么时候发生了什么」的流水摘要（60 天），
    # knowledge 是「以后一直要用到的事实/约定/技术结论」（不自动过期）。
    # source='manual' 是历史手写条目（不会自动删），'auto' 是 qwen 从聊天里抽的。

    @staticmethod
    def _json_text(value):
        """出处字段存 JSON 数组；也接受已经序列化好的字符串。"""
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        try:
            return json.dumps(list(value), ensure_ascii=False)
        except TypeError:
            return str(value)

    def add_knowledge(self, group, content, source="auto", ts=None,
                      source_msg_ids=None, source_authors=None,
                      status="active", extracted_ts=None):
        content = (content or "").strip()
        if not content:
            return 0
        now = time.time()
        extracted_ts = now if extracted_ts is None else extracted_ts
        cur = self.conn.execute(
            "INSERT INTO knowledge(group_openid,content,source,ts,updated_ts,"
            "status,source_msg_ids,source_authors,extracted_ts)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (group, content[:500], source, ts or now, now,
             status or "active", self._json_text(source_msg_ids),
             self._json_text(source_authors), extracted_ts),
        )
        self.conn.commit()
        return cur.lastrowid

    def update_knowledge(self, kid, content, group=None, source_msg_ids=None,
                         source_authors=None, status=None, extracted_ts=None):
        """改一条知识；group 给了就同时校验归属，防止跨群误改。"""
        content = (content or "").strip()
        if not content:
            return 0
        sets = ["content=?", "updated_ts=?"]
        params = [content[:500], time.time()]
        if source_msg_ids is not None:
            sets.append("source_msg_ids=?")
            params.append(self._json_text(source_msg_ids))
        if source_authors is not None:
            sets.append("source_authors=?")
            params.append(self._json_text(source_authors))
        if status is not None:
            sets.append("status=?")
            params.append(status)
        if extracted_ts is not None:
            sets.append("extracted_ts=?")
            params.append(extracted_ts)
        if group is None:
            cur = self.conn.execute(
                "UPDATE knowledge SET " + ",".join(sets) + " WHERE id=?",
                (*params, kid),
            )
        else:
            cur = self.conn.execute(
                "UPDATE knowledge SET " + ",".join(sets)
                + " WHERE id=? AND group_openid=?",
                (*params, kid, group),
            )
        self.conn.commit()
        return cur.rowcount

    def delete_knowledge(self, kid, group=None):
        """作废一条知识（保留原文与出处，不物理删除）。"""
        now = time.time()
        if group is None:
            cur = self.conn.execute(
                "UPDATE knowledge SET status='superseded', updated_ts=? WHERE id=?",
                (now, kid),
            )
        else:
            cur = self.conn.execute(
                "UPDATE knowledge SET status='superseded', updated_ts=?"
                " WHERE id=? AND group_openid=?",
                (now, kid, group),
            )
        self.conn.commit()
        return cur.rowcount

    def clear_knowledge(self, group):
        cur = self.conn.execute(
            "UPDATE knowledge SET status='superseded', updated_ts=?"
            " WHERE group_openid=? AND status!='superseded'",
            (time.time(), group),
        )
        self.conn.commit()
        return cur.rowcount

    def get_knowledge(self, kid, group=None):
        if group is None:
            return self.conn.execute(
                "SELECT id, content, source, ts, updated_ts FROM knowledge WHERE id=?",
                (kid,),
            ).fetchone()
        return self.conn.execute(
            "SELECT id, content, source, ts, updated_ts FROM knowledge"
            " WHERE id=? AND group_openid=?",
            (kid, group),
        ).fetchone()

    def get_knowledge_full(self, kid, group=None):
        sql = ("SELECT id, content, source, ts, updated_ts, status,"
               " source_msg_ids, source_authors, extracted_ts FROM knowledge WHERE id=?")
        params = [kid]
        if group is not None:
            sql += " AND group_openid=?"
            params.append(group)
        return self.conn.execute(sql, params).fetchone()

    def list_knowledge(self, group, limit=200):
        """未作废的条目：[(id, content, source, ts, updated_ts), ...]，最近更新的在前。"""
        rows = self.conn.execute(
            "SELECT id, content, source, ts, updated_ts FROM knowledge"
            " WHERE group_openid=? AND status!='superseded'"
            " ORDER BY updated_ts DESC, id DESC LIMIT ?",
            (group, limit),
        ).fetchall()
        return rows

    def list_knowledge_full(self, group, limit=200, include_superseded=False):
        """带出处/状态的完整条目，给注入和档案馆看。"""
        where = "group_openid=?"
        params = [group]
        if not include_superseded:
            where += " AND status!='superseded'"
        rows = self.conn.execute(
            "SELECT id, content, source, ts, updated_ts, status,"
            " source_msg_ids, source_authors, extracted_ts FROM knowledge"
            f" WHERE {where} ORDER BY updated_ts DESC, id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        return rows

    def count_knowledge(self, group):
        row = self.conn.execute(
            "SELECT COUNT(*) FROM knowledge WHERE group_openid=? AND status!='superseded'",
            (group,),
        ).fetchone()
        return row[0] if row else 0

    def knowledge_groups(self):
        return self.conn.execute(
            "SELECT group_openid, COUNT(*) FROM knowledge WHERE status!='superseded'"
            " GROUP BY group_openid"
        ).fetchall()

    def knowledge_messages_after(self, group, after_id, limit=80):
        """抽取知识用的增量：按 id 正序取最老的 limit 条，不跳消息。

        和 messages_after_id 不同：那个按 id DESC 取最新 N 条，消息一多会跳过
        中间一段；知识抽取有游标，必须按顺序一条不落地往前推。
        """
        rows = self.conn.execute(
            "SELECT id, author, content, ts, is_bot FROM messages"
            " WHERE group_openid=? AND id>? AND is_bot=0 ORDER BY id ASC LIMIT ?",
            (group, after_id, limit),
        ).fetchall()
        return rows

    def last_group_of_author(self, author_openid, exclude_dc=True):
        """这个人最近在哪个群说过话（私信里管知识库时用来定位目标群）。"""
        sql = ("SELECT group_openid FROM messages WHERE author_openid=?"
               + (" AND group_openid NOT LIKE 'dc:%'" if exclude_dc else "")
               + " ORDER BY id DESC LIMIT 1")
        row = self.conn.execute(sql, (author_openid,)).fetchone()
        return row[0] if row else None

    # ---------- 群状态 ----------

    def ensure_group(self, group):
        self.conn.execute(
            "INSERT OR IGNORE INTO groups(group_openid) VALUES (?)", (group,)
        )
        self.conn.commit()

    def group_flag(self, group, name):
        self.ensure_group(group)
        row = self.conn.execute(
            f"SELECT {name} FROM groups WHERE group_openid=?", (group,)
        ).fetchone()
        return bool(row[0]) if row else True

    def set_group_flag(self, group, name, value):
        self.ensure_group(group)
        self.conn.execute(
            f"UPDATE groups SET {name}=? WHERE group_openid=?", (1 if value else 0, group)
        )
        self.conn.commit()

    def mark_bot_spoke(self, group, ts=None):
        self.ensure_group(group)
        self.conn.execute(
            "UPDATE groups SET last_bot_ts=? WHERE group_openid=?", (ts or time.time(), group)
        )
        self.conn.commit()

    def known_groups(self):
        """所有见过的群，不论最近有没有人说话。"""
        rows = self.conn.execute("SELECT group_openid FROM groups").fetchall()
        return [r[0] for r in rows]

    def active_groups(self, minutes=45):
        rows = self.conn.execute(
            "SELECT group_openid, MAX(ts) AS t FROM messages WHERE is_bot=0"
            " GROUP BY group_openid HAVING t >= ?",
            (time.time() - minutes * 60,),
        ).fetchall()
        return [r[0] for r in rows]

    # ---------- 图片 ----------

    def get_image(self, h):
        row = self.conn.execute(
            "SELECT hash, path, desc, kind FROM images WHERE hash=?", (h,)
        ).fetchone()
        return row

    def put_image(self, h, path, desc, kind="表情包"):
        """kind：表情包 / 截图 / 广告 / 照片 / 其他；只有"表情包"会进图库。"""
        self.conn.execute(
            "INSERT INTO images(hash,path,desc,kind,ts) VALUES (?,?,?,?,?)"
            " ON CONFLICT(hash) DO UPDATE SET desc=excluded.desc, path=excluded.path,"
            " kind=excluded.kind",
            (h, str(path), desc or "", kind or "表情包", time.time()),
        )
        self.conn.commit()

    def set_image_kind(self, h, kind):
        self.conn.execute("UPDATE images SET kind=? WHERE hash=?", (kind, h))
        self.conn.commit()

    def images_for_classify(self):
        """[(hash, path, kind), ...] 全量，给回填分类用。"""
        return self.conn.execute("SELECT hash, path, kind FROM images ORDER BY ts").fetchall()

    def author_of_image(self, group, short):
        """哪条消息带过这张图（content 里有 `h=xxxxxxxx`）→ 作者名。

        给「引用的是谁的图」用：引用图片时 botsns 不给附件，靠图和原消息对上。
        只查 7 天内的流水（prune 之后老图可能已经没了，忍）。
        """
        if not group or not short:
            return ""
        row = self.conn.execute(
            "SELECT author FROM messages WHERE group_openid=? AND content LIKE ?"
            " ORDER BY ts DESC, id DESC LIMIT 1",
            (group, f"%h={short}%"),
        ).fetchone()
        return (row[0] if row else "") or ""

    def find_image(self, prefix):
        row = self.conn.execute(
            "SELECT path, desc FROM images WHERE hash LIKE ? LIMIT 1", (prefix + "%",)
        ).fetchone()
        return row

    def find_image_by_desc(self, text):
        """按描述原文找图：先看是不是某张图 desc 的前缀，再看是不是里面的片段。

        暖场由头（material._image）会把库里的 desc 原样抄给模型，模型再原样写回
        `[[img:<desc>]]`。这种「说的就是库里那张」的情况不该交给语义检索去猜
        ——2026-11-10 心+滚字那张就是这么被猜成另一张蓝角黄脸的。
        """
        t = (text or "").strip()
        if len(t) < 6:
            return None
        safe = t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        row = self.conn.execute(
            "SELECT path, desc FROM images"
            " WHERE (kind IS NULL OR kind='表情包')"
            " AND desc LIKE ? ESCAPE '\\' ORDER BY ts DESC LIMIT 1",
            (safe + "%",),
        ).fetchone()
        if row:
            return row
        if len(t) >= 12:
            row = self.conn.execute(
                "SELECT path, desc FROM images"
                " WHERE (kind IS NULL OR kind='表情包')"
                " AND desc LIKE ? ESCAPE '\\' ORDER BY length(desc) ASC LIMIT 1",
                ("%" + safe + "%",),
            ).fetchone()
        return row

    def set_image_emb(self, h, blob):
        self.conn.execute("UPDATE images SET emb=? WHERE hash=?", (blob, h))
        self.conn.commit()

    def images_with_emb(self):
        """[(hash, path, desc, emb, use_when), ...]，按时间正序。

        2026-12-10 起：所有被判成「表情包」的图都进检索池。以前只放 scope 非空的
        那 25 张自标图，把群友发的橘猫摊手、海豹无语、难绷这类更对味的挡在外面
        （用户定：只要判定为表情包就应该能被发出去）。截图/照片/广告/其他照旧不进。
        """
        rows = self.conn.execute(
            "SELECT hash, path, desc, emb, use_when FROM images"
            " WHERE (kind IS NULL OR kind='表情包') AND COALESCE(blocked,0)=0"
            " ORDER BY ts"
        ).fetchall()
        return rows

    def curated_image_count(self):
        row = self.conn.execute(
            "SELECT COUNT(*) FROM images WHERE (kind IS NULL OR kind='表情包')"
            " AND COALESCE(blocked,0)=0"
        ).fetchone()
        return row[0] if row else 0

    def image_tags(self, limit: int = 36):
        """图库里实际有货的高频配图词，按命中张数排序，给提示词拼「常备」清单。

        只从 desc / use_when 里匹配固定词表（不自由抽词），免得清单里混进
        「关键词=」「来源=」这种后台垃圾；词表外的低频词宁可不列。
        """
        rows = self.conn.execute(
            "SELECT COALESCE(desc,''), COALESCE(use_when,'') FROM images"
            " WHERE (kind IS NULL OR kind='表情包') AND COALESCE(blocked,0)=0"
        ).fetchall()
        hits = {}
        for desc, use in rows:
            text = f"{desc} {use}"
            for w in IMAGE_TAG_VOCAB:
                if w in text:
                    hits[w] = hits.get(w, 0) + 1
        # 按词表顺序（人工排的常用度），不按命中张数：摊手这类只有一张图的词
        # 命中数少，按 count 排会被「笑」「可爱」挤掉，但恰恰是最该让模型知道的。
        return [w for w in IMAGE_TAG_VOCAB if hits.get(w)][:limit]

    def set_image_blocked(self, h, blocked=True):
        """1 = 不进检索池，也不会被发出去（脏话、竖中指、辱骂这类）。"""
        self.conn.execute(
            "UPDATE images SET blocked=? WHERE hash=?", (1 if blocked else 0, h)
        )
        self.conn.commit()

    def set_image_use(self, h, use_when):
        self.conn.execute(
            "UPDATE images SET use_when=? WHERE hash=?", ((use_when or "")[:500], h)
        )
        self.conn.commit()

    def image_by_path(self, path):
        row = self.conn.execute(
            "SELECT hash, scope FROM images WHERE path=? LIMIT 1", (str(path),)
        ).fetchone()
        return row

    def set_image_scope(self, h, scope):
        self.conn.execute(
            "UPDATE images SET scope=? WHERE hash=?", ((scope or "")[:500], h)
        )
        self.conn.commit()

    def image_library(self, limit=20):
        """[(hash, desc, scope), ...]，有适用范围的排前面；只含表情包（不含截图/广告）。"""
        rows = self.conn.execute(
            "SELECT hash, desc, scope FROM images"
            " WHERE kind IS NULL OR kind='表情包'"
            " ORDER BY CASE WHEN scope IS NULL OR scope='' THEN 1 ELSE 0 END, ts DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return rows

    # ---------- 键值状态 ----------

    def get_state(self, key, default=None):
        row = self.conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_state(self, key, value):
        self.conn.execute(
            "INSERT INTO state(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
        self.conn.commit()

    def stats(self):
        return {
            "messages": self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            "groups": self.conn.execute("SELECT COUNT(*) FROM groups").fetchone()[0],
            "memories": self.conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0],
            "knowledge": self.conn.execute("SELECT COUNT(*) FROM knowledge").fetchone()[0],
            "db": self.path,
        }
