"""群聊长期知识库：qwen3.7-flash 抽取 + 每轮按相关度注入。

和 memory.py 的 `memories` 分工：
- memories = 「什么时候发生了什么」的流水摘要，60 天自动过期；
- knowledge = 「以后一直要用到」的事实/约定/技术结论，不自动过期。

几条设计约束：
1. 按群隔离（`dc:` 私聊不单独建库；私信里管理时定位到他最近说话的群）。
2. 抽取是增量的：游标存在 state 的 `kn:<群>`，只把游标之后的新消息交给模型。
   同时把已有条目一起给模型，要求它「同一件事用 update 改原条目」，避免越积越旧。
3. 每次拼 prompt 时现查 SQLite，不缓存；`/知识+/-/~` 改完下一句话立即生效。
4. prompt 里明确写「这份是本轮最新版，以前轮次的知识条目作废」——DSH 会话是
   长期持久的，光删库不够，旧知识还留在模型的历史上下文里。
"""

import difflib
import json
import logging
import re
import time
from datetime import datetime

import httpx

log = logging.getLogger("dshbot")

CMD_PREFIX = "/知识"
_WS_RE = re.compile(r"\s+")
_NUM_PREFIX_RE = re.compile(r"^\s*(?:[-•*]|\d+[.、)])\s*")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_RE = re.compile(r"[A-Za-z0-9_+#.-]{2,}")
# 自动抽取的硬过滤：真名/住址/证件/密码这类不进知识库（玩笑「漏真名了」也在这里挡）
_PRIVACY_RE = re.compile(r"真名|真实姓名|本名|身份证|手机号|电话号码|家庭住址|账号密码|银行卡")

EXTRACT_SYSTEM = (
    "你是群聊知识库维护员。从「新聊天」里提取值得长期记住的知识，更新到知识库。\n"
    "只提取以后还用得上、且不容易从常识推出的内容：\n"
    "- 群友的长期偏好、习惯、身份、设备、在做的项目/仓库；\n"
    "- 群里的约定、规则、称呼、梗的由来；\n"
    "- 技术结论：某问题的原因/解决方案/版本号/PR/配置，写清对象和结论；\n"
    "- 已经发生、以后还会被提到的决定或计划变化。\n"
    "不要提取：寒暄、情绪、一次性玩笑、没有结论的猜测、机器人自己的话。\n"
    "不要提取真实姓名、住址、电话、身份证、账号密码等隐私；昵称和玩笑称呼别当真名。\n"
    "已确认的版本号/发布节点/价格可以收；只是群里转述的传闻要标「（未确认）」，别写成事实。\n"
    "每条一句话，20-60 字，中文，写清具体对象（项目/软件/人/编号），"
    "不要用「他」「这个」「那个」这种指代。\n"
    "只输出 JSON，不要 Markdown，不要解释。"
)


def _norm(text: str) -> str:
    """去空白/标点，用来判重；保留中英文数字。"""
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", (text or "").lower())


def _clean_content(text) -> str:
    """清洗模型/用户给的一条知识：去编号、压空白、截断。"""
    if not isinstance(text, str):
        return ""
    text = _NUM_PREFIX_RE.sub("", text).strip()
    text = _WS_RE.sub(" ", text)
    text = text.strip().strip('"').strip("“”").strip()
    return text[:300].strip()


def _grams(text: str) -> set[str]:
    """中文二元组 + 英文/数字词，给「这轮聊天和哪条知识相关」打分。"""
    text = text or ""
    grams: set[str] = set(_ASCII_RE.findall(text.lower()))
    for run in _CJK_RE.findall(text):
        if len(run) <= 2:
            grams.add(run)
        else:
            grams.update(run[i:i + 2] for i in range(len(run) - 1))
    return grams


def _is_command(content: str) -> bool:
    return (content or "").strip().startswith(CMD_PREFIX)


def _parse_ops(text: str):
    """从模型输出里抠 JSON；允许它先思考几句或包 ```json。"""
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    decoder = json.JSONDecoder()
    obj = None
    for i, ch in enumerate(raw):
        if ch != "{":
            continue
        try:
            obj, _end = decoder.raw_decode(raw[i:])
            break
        except Exception:
            continue
    if not isinstance(obj, dict):
        return None
    ops = obj.get("ops")
    if not isinstance(ops, list):
        return None
    return ops


class Knowledge:
    def __init__(self, memory, *, base_url: str, api_key: str, model: str,
                 prompt_limit: int = 30, prompt_max_chars: int = 2400,
                 max_entries: int = 200, timeout: float = 30.0, llm=None):
        self.memory = memory
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.model = model or ""
        self.prompt_limit = max(1, int(prompt_limit))
        self.prompt_max_chars = max(300, int(prompt_max_chars))
        self.max_entries = max(20, int(max_entries))
        self.llm = llm
        self._extracting: set[str] = set()
        self.client = None if llm is not None else httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=10.0)
        )

    async def aclose(self):
        if self.client is not None:
            await self.client.aclose()

    # ---------------- LLM ----------------

    async def complete(self, system: str, user: str) -> str:
        if self.llm is not None:
            return await self.llm.complete(system, user)
        if not (self.base_url and self.api_key and self.model):
            raise RuntimeError("知识库模型没有配置（base_url/api_key/model）")
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.2,
            "max_tokens": 900,
            "enable_thinking": False,
        }
        headers = {"Authorization": f"Bearer {self.api_key}",
                   "Content-Type": "application/json"}
        last = None
        for attempt in range(2):
            try:
                resp = await self.client.post(
                    f"{self.base_url}/chat/completions", headers=headers, json=payload
                )
                resp.raise_for_status()
                data = resp.json()
                msg = (data.get("choices") or [{}])[0].get("message") or {}
                return (msg.get("content") or "").strip()
            except Exception as exc:
                last = exc
                # 有的端点不认 enable_thinking，去掉再试一次
                if attempt == 0 and "enable_thinking" in str(exc):
                    payload.pop("enable_thinking", None)
                    continue
                if attempt == 0:
                    await _sleep(0.8)
        raise RuntimeError(f"知识库模型调用失败: {last!r}")

    # ---------------- 抽取 ----------------

    async def extract(self, group: str, *, min_messages: int = 12,
                      limit: int = 80, force: bool = False) -> dict:
        """同一群同时只跑一个抽取（后台循环和 /知识 整理 可能撞车）。"""
        if group in self._extracting:
            return {"ok": True, "messages": 0, "added": 0, "updated": 0,
                    "skipped": 0, "reason": "busy"}
        self._extracting.add(group)
        try:
            return await self._extract(group, min_messages=min_messages,
                                       limit=limit, force=force)
        finally:
            self._extracting.discard(group)

    async def _extract(self, group: str, *, min_messages: int = 12,
                       limit: int = 80, force: bool = False) -> dict:
        """把游标之后的新消息交给 qwen，增量更新知识库。

        返回 {ok, messages, added, updated, skipped, reason}。
        失败不推进游标，下一轮重试。
        """
        out = {"ok": False, "messages": 0, "added": 0, "updated": 0,
               "skipped": 0, "reason": ""}
        if not group or group.startswith("dc:"):
            out["reason"] = "dc"
            return out

        cursor_key = f"kn:{group}"
        raw_cursor = self.memory.get_state(cursor_key)
        if raw_cursor is None:
            # 首次启用：不回放全部 7 天，只从最近约 150 条开始，够 bootstrap 了。
            start = max(0, self.memory.max_id(group) - 150)
            self.memory.set_state(cursor_key, str(start))
        else:
            try:
                start = int(float(raw_cursor))
            except (TypeError, ValueError):
                start = 0

        raw_rows = self.memory.knowledge_messages_after(group, start, limit=limit)
        if not raw_rows:
            out["ok"] = True
            out["reason"] = "no-new-messages"
            return out
        out["messages"] = len(raw_rows)

        rows = [r for r in raw_rows
                if not _is_command(r[2]) and (r[2] or "").strip()]
        if len(rows) < min_messages and not force:
            # 游标不推进，等攒够；如果这批已经取满，说明后面还有，别卡死。
            if len(raw_rows) >= limit:
                self.memory.set_state(cursor_key, str(raw_rows[-1][0]))
                out["ok"] = True
                out["reason"] = "batch-full-but-no-usable-text"
                return out
            out["ok"] = True
            out["reason"] = "not-enough-messages"
            return out

        entries = self.memory.list_knowledge(group, limit=self.max_entries)
        system = EXTRACT_SYSTEM
        user = self._extract_user(entries, rows)
        try:
            text = await self.complete(system, user)
        except Exception:
            log.exception("知识抽取调用失败 group=%s", group[:8])
            out["reason"] = "llm-failed"
            return out

        ops = _parse_ops(text)
        if ops is None:
            log.warning("知识抽取输出不是 JSON group=%s: %r", group[:8], text[:300])
            out["reason"] = "bad-json"
            return out

        added, updated, skipped = self._apply_ops(group, entries, ops)
        # 模型成功处理过这批才推进游标；否则下一轮会重复抽同一批。
        self.memory.set_state(cursor_key, str(raw_rows[-1][0]))
        out.update(ok=True, added=added, updated=updated, skipped=skipped)
        if added or updated:
            log.info("知识库更新 group=%s +%d ~%d（看了 %d 条消息）",
                     group[:8], added, updated, len(rows))
        return out

    def _extract_user(self, entries, rows) -> str:
        if entries:
            existing = "\n".join(f"{r[0]} | {r[1]}" for r in entries)
        else:
            existing = "（空）"
        lines = []
        for _id, author, content, ts, _bot in rows:
            clock = datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
            text = (content or "").strip().replace("\n", " ")[:240]
            lines.append(f"[{clock}] {author or '某人'}: {text}")
        return (
            "已有知识（id | 内容）：\n" + existing + "\n\n"
            "新聊天：\n" + "\n".join(lines) + "\n\n"
            "输出 JSON，格式：\n"
            '{"ops":[{"op":"add","content":"..."},'
            '{"op":"update","id":12,"content":"..."}]}\n'
            "规则：\n"
            "- 新事实和已有条目讲同一件事 → 用 update 改那条（保留 id），不要重复 add。\n"
            "- 已有条目被新聊天明确修正/推翻 → update 成最新说法。\n"
            "- 只是补充细节、不冲突 → 可以 update 合并，也可以 add 新条目。\n"
            "- 不要输出 delete；不要修改无关条目；没有值得记的就输出 {\"ops\":[]}。\n"
            "- 一次最多 10 条。"
        )

    def _apply_ops(self, group: str, entries, ops) -> tuple[int, int, int]:
        added = updated = skipped = 0
        current = [tuple(r) for r in entries]
        by_id = {r[0]: r for r in current}
        for op in ops[:10]:
            if not isinstance(op, dict):
                skipped += 1
                continue
            kind = str(op.get("op") or "").strip().lower()
            content = _clean_content(op.get("content"))
            if content and _PRIVACY_RE.search(content):
                skipped += 1
                continue
            if kind == "add":
                if len(content) < 4:
                    skipped += 1
                    continue
                same = self._similar(current, content)
                if same:
                    if _norm(same[1]) != _norm(content):
                        self.memory.update_knowledge(same[0], content, group)
                        updated += 1
                        current = [tuple(r) for r in
                                   self.memory.list_knowledge(group, self.max_entries)]
                        by_id = {r[0]: r for r in current}
                    else:
                        skipped += 1
                    continue
                kid = self.memory.add_knowledge(group, content, source="auto")
                added += 1
                row = (kid, content, "auto", time.time(), time.time())
                current.insert(0, row)
                by_id[kid] = row
            elif kind == "update":
                try:
                    kid = int(op.get("id"))
                except (TypeError, ValueError):
                    skipped += 1
                    continue
                if kid not in by_id or len(content) < 4:
                    skipped += 1
                    continue
                if _norm(by_id[kid][1]) == _norm(content):
                    skipped += 1
                    continue
                self.memory.update_knowledge(kid, content, group)
                updated += 1
                row = (kid, content, by_id[kid][2], by_id[kid][3], time.time())
                by_id[kid] = row
                current = [row if r[0] == kid else r for r in current]
            else:
                skipped += 1
        return added, updated, skipped

    @staticmethod
    def _similar(entries, content):
        """找和新知识几乎一样的老条目（模型没按 update 写时的兜底）。"""
        normalized = _norm(content)
        if len(normalized) < 4:
            return None
        for row in entries:
            other = _norm(row[1])
            if not other:
                continue
            if normalized == other:
                return row
            if (min(len(normalized), len(other)) >= 10
                    and (normalized in other or other in normalized)):
                return row
            if difflib.SequenceMatcher(None, normalized, other).ratio() >= 0.9:
                return row
        return None

    # ---------------- 注入 ----------------

    def select(self, group: str, query: str = "", limit: int | None = None,
               max_chars: int | None = None):
        """挑这轮要注入的条目：装得下就全给，装不下按相关度 + 新鲜度取。"""
        limit = self.prompt_limit if limit is None else max(1, int(limit))
        max_chars = self.prompt_max_chars if max_chars is None else max(300, int(max_chars))
        rows = self.memory.list_knowledge(group, limit=self.max_entries)
        if not rows:
            return []
        if len(rows) <= limit and sum(len(r[1]) for r in rows) <= max_chars:
            return rows

        qg = _grams(query)
        ranked = []
        for idx, row in enumerate(rows):
            overlap = len(qg & _grams(row[1])) if qg else 0
            recency = 1.0 - idx / max(1, len(rows))
            ranked.append((overlap * 3.0 + recency, row))
        ranked.sort(key=lambda x: x[0], reverse=True)

        picked, used = [], 0
        for _score, row in ranked:
            if len(picked) >= limit:
                break
            if picked and used + len(row[1]) > max_chars:
                continue
            picked.append(row)
            used += len(row[1])
        picked.sort(key=lambda r: r[4], reverse=True)
        return picked

    def block(self, group: str, query: str = "") -> str:
        """拼成每轮提示词里的一段；没有知识就返回空串。"""
        rows = self.select(group, query)
        if not rows:
            return ""
        lines = [
            f"[{datetime.fromtimestamp(r[4]).strftime('%m-%d')}] {r[1]}"
            for r in rows
        ]
        return (
            "知识库（你记得的长期事实/约定/技术结论，按和这轮聊天的相关度挑的。"
            "只在自然相关时用，别逐条念，别主动提「知识库」这个词。\n"
            "这份是本轮最新版：以前轮次里出现过的知识条目一律作废，以这份为准；"
            "和新消息冲突时以新消息为准，拿不准的别当事实说。）\n"
            + "\n".join(lines) + "\n\n"
        )

    def format_list(self, group: str, keyword: str = "") -> str:
        rows = self.memory.list_knowledge(group, limit=self.max_entries)
        if keyword:
            rows = [r for r in rows if keyword in r[1]]
        if not rows:
            if keyword:
                return f"没有找到包含「{keyword}」的知识。"
            return "本群知识库还是空的。\n发 /知识+ 内容 添加。"
        title = (f"包含「{keyword}」的知识 {len(rows)} 条：" if keyword
                 else f"本群知识库 {len(rows)} 条（最近更新在前）：")
        lines = [title]
        for r in rows[:20]:
            tag = "手" if r[2] == "manual" else "自"
            text = r[1] if len(r[1]) <= 100 else r[1][:100] + "…"
            lines.append(f"#{r[0]} [{tag}] {text}")
        if len(rows) > 20:
            lines.append(f"……还有 {len(rows) - 20} 条，发 /知识 搜 关键词 过滤")
        if not keyword:
            lines.append("")
            lines.append("[手]=手动加的，[自]=qwen 自动抽的")
            lines.append("增：/知识+ 内容　删：/知识- 编号　改：/知识~ 编号 新内容")
            lines.append("整理：/知识 整理　搜索：/知识 搜 关键词")
        return "\n".join(lines)

    # ---------------- 命令 ----------------

    async def handle_command(self, group: str, text: str, *,
                             is_owner: bool = False,
                             allow_members: bool = False) -> tuple[bool, str]:
        """处理 /知识 系列命令；不是命令就返回 (False, "")。"""
        text = (text or "").strip()
        if not text.startswith(CMD_PREFIX):
            return False, ""

        rest = text[len(CMD_PREFIX):]
        action, arg = self._parse_action(rest)
        if action == "list":
            return True, self.format_list(group)
        if action == "search":
            key = arg.strip()
            if not key:
                return True, "用法：/知识 搜 关键词"
            return True, self.format_list(group, keyword=key)
        if action == "help":
            return True, self._usage()

        if not is_owner and not allow_members:
            return True, "知识库的增删改只有深海渔民能做；看可以发 /知识。"

        if action == "add":
            content = _clean_content(arg)
            if len(content) < 4:
                return True, "用法：/知识+ 要记住的内容（至少 4 个字）"
            for row in self.memory.list_knowledge(group, limit=self.max_entries):
                if _norm(row[1]) == _norm(content):
                    return True, f"这条已经有了：#{row[0]}"
            kid = self.memory.add_knowledge(group, content, source="manual")
            return True, f"记住了 #{kid}：{content}"

        if action == "delete":
            kid = self._parse_id(arg)
            if not kid:
                return True, "用法：/知识- 编号（编号看 /知识）"
            row = self.memory.get_knowledge(kid, group)
            if not row:
                return True, f"本群没有 #{kid} 这条知识。"
            self.memory.delete_knowledge(kid, group)
            return True, f"删掉了 #{kid}：{row[1][:40]}"

        if action == "edit":
            m = re.match(r"(\d+)\s+(.+)", arg.strip(), re.S)
            if not m:
                return True, "用法：/知识~ 编号 新的内容"
            kid, content = int(m.group(1)), _clean_content(m.group(2))
            if len(content) < 4:
                return True, "新内容至少 4 个字。"
            if not self.memory.get_knowledge(kid, group):
                return True, f"本群没有 #{kid} 这条知识。"
            self.memory.update_knowledge(kid, content, group)
            return True, f"改好了 #{kid}：{content}"

        if action == "clear":
            if "确认" not in arg:
                n = self.memory.count_knowledge(group)
                return True, f"确认要清空本群全部 {n} 条知识？发 /知识 清空 确认"
            n = self.memory.clear_knowledge(group)
            return True, f"清空了 {n} 条知识。"

        if action == "extract":
            res = await self.extract(group, force=True, min_messages=1)
            if res.get("reason") == "busy":
                return True, "正在整理，等这一轮跑完再看。"
            if not res.get("ok"):
                return True, f"整理失败（{res.get('reason') or '未知原因'}），下一轮会自动重试。"
            if res.get("added") or res.get("updated"):
                return True, (
                    f"看了 {res['messages']} 条新消息，新增 {res['added']} 条、"
                    f"更新 {res['updated']} 条。发 /知识 看最新。"
                )
            return True, (
                f"看了 {res['messages']} 条新消息，没有值得记的新知识。"
                if res.get("messages") else "没有新消息要整理。"
            )

        return True, self._usage()

    @staticmethod
    def _parse_action(rest: str) -> tuple[str, str]:
        rest = (rest or "").strip()
        if not rest:
            return "list", ""
        if rest[0] in "+-~":
            return {"+": "add", "-": "delete", "~": "edit"}[rest[0]], rest[1:].strip()
        word, _, arg = rest.partition(" ")
        arg = arg.strip()
        table = {
            "列表": "list", "查看": "list", "list": "list",
            "添加": "add", "加": "add", "新增": "add", "add": "add",
            "删除": "delete", "删": "delete", "del": "delete", "delete": "delete",
            "修改": "edit", "改": "edit", "edit": "edit",
            "整理": "extract", "提取": "extract", "刷新": "extract",
            "清空": "clear",
            "搜": "search", "搜索": "search", "查": "search", "search": "search",
            "帮助": "help", "help": "help", "用法": "help",
        }
        return table.get(word.lower(), "help"), arg

    @staticmethod
    def _parse_id(arg: str):
        m = re.search(r"\d+", arg or "")
        return int(m.group(0)) if m else 0

    @staticmethod
    def _usage() -> str:
        return (
            "/知识 看列表\n"
            "/知识+ 内容 添加\n"
            "/知识- 编号 删除\n"
            "/知识~ 编号 新内容 修改\n"
            "/知识 搜 关键词\n"
            "/知识 整理（马上从新聊天里抽）\n"
            "/知识 清空 确认"
        )


async def _sleep(seconds: float):
    import asyncio
    await asyncio.sleep(seconds)
