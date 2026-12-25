"""DSH Bot —— 一个会自己看群、挑时机说话的 QQ 群友。

分工（与 /opt/simple-bot 一致）：
  - botsns：登录、token 刷新、webhook 接收、事件解析、被动回复 id 管理、发送
  - 本文件：编排（谁的话要理、什么时候说话、发什么）
  - brain.py：提示词与 LLM 调用
  - memory.py：群聊流水（重启不掉线）
  - persona.md：人设（改完立即生效，不用重启）

运行：/opt/qqbot/venv/bin/python /opt/dsh-bot/main.py
监听：127.0.0.1:3704（nginx 从 https://dshbot.rantindom.com:8443 反代）
"""

import asyncio
import configparser
import hashlib
import json
import logging
import random
import re
import sys
import time
import traceback
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import Request

sys.path.insert(0, "/opt")

from qqbot.botsns import QQClient, QQCallbacks, QQIntents  # noqa: E402
from qqbot.botsns.QQClient import exceptions as qqexc  # noqa: E402

from brain import Brain  # noqa: E402
from archive_recall import ArchiveRecall  # noqa: E402
from decisions import DecisionLog  # noqa: E402
from outbound import CURRENT_SEND, OutboundLog  # noqa: E402
from render import QUOTE_CLIP, quoted_author, render_incoming  # noqa: E402
import knowledge  # noqa: E402
import material  # noqa: E402
import media  # noqa: E402
import markup  # noqa: E402
import rawhook  # noqa: E402
from dshbridge import DshBridge  # noqa: E402
from memory import Memory  # noqa: E402
from seqretry import SeqStagger  # noqa: E402
from textfix import strip_cjk_ascii_spaces, strip_meta_leak, strip_sources  # noqa: E402

BASE_DIR = Path(__file__).resolve().parent
IMAGES_DIR = BASE_DIR / "images"
# [[img:3478444e]] 精确哈希，或 [[img:震惊脸]] 按描述找
IMG_MARKER = re.compile(r"\[\[img:([^\[\]\n]{1,60})\]\]")
IMG_SEARCH_RE = re.compile(r"\[\[img-search:([^\[\]\n]{1,80})\]\]")
IMG_SCOPE_RE = re.compile(r"\[\[img-scope:([^\[\]\n|]{1,60})\|([^\[\]\n]{1,120})\]\]")
IMG_HASH_RE = re.compile(r"h=([0-9a-f]{8})")
RECALL_MARK_RE = re.compile(
    r"\[\[\s*recall(?:\s*[:：]\s*([^\]\n]{0,80}))?\s*\]\]", re.I
)
SEND_PATH_RE = re.compile(r"^/v2/(groups|users)/([^/]+)/messages$")
# 判断"是不是在叫我"用；不含单字"鱼"，避免把"吃鱼"当成叫我
ADDRESS_NAMES = ("DSH", "大肥鱼", "小鲸鱼")
# 渲染后的 mention：@名字(openid)
AT_TARGET_RE = re.compile(r"@([^()\n]{1,32}?)\(([^)\n]{6,})\)")

# 发送报错里出现这些 = 这个群永远发不进去（群号无效/被踢/无权限），关掉主动发言别再烧 token。
# 禁言、频控是临时的，不要放进这里。
PERMANENT_SEND_ERRORS = (
    "无权限", "不是群成员", "非群成员", "已下线",
    "group_id无效", "40011036", "11321", "群不存在",
)

# botsns 的 ModuleError = 库写错了（调用方式/参数不对，或库本身有 bug），
# 不是群或网络的问题。这种要单独告诉用户，别混进「发不出去」里。
OWNER_OPENID = "82952E5885E92B9FACA668D1CC5DF08E"  # 深海渔民（dsh-bot 视角）
MODULE_ERROR_NOTIFIED: dict[str, float] = {}       # 同一错误 1 小时内只私信一次

# 40054005「消息被去重」：平台 2026-12-17 工单答复是「被动回复去重校验偶发误拦截」，
# 建议同群切换不同 msg_id 时不固定从 msg_seq=0 开始、错开使用序号。
# 新 msg_id 的起始 seq 在 seqretry.py 里错开；失败后重新分配，用下一个 seq 再试。
SEQ_RETRIES = 2          # 失败后最多再试 2 次（共 3 次）
SEQ_RETRY_DELAY = 1.0    # 第 n 次重试前等 n 秒
SEQ_STAGGER: SeqStagger | None = None

# ── 日志 ────────────────────────────────────────────────────────────────────
# 两份落点：
#   1) stdout → journal（dshbot 自己的 INFO 流程日志，跟以前一样）
#   2) logs/dsh-bot.log → 文件，额外收 botsns 的 DEBUG（收/发消息的完整 payload：
#      msg_id、msg_seq、原文）。botsns 只在 DEBUG 记这些，所以单独把 botsns
#      logger 放到 DEBUG，且 propagate=False——只进文件，不刷 stdout。
# 排查收发/msg id/seq 的问题直接看 logs/dsh-bot.log。
LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_PATH = LOG_DIR / "dsh-bot.log"

# botsns 的 DEBUG 带两类凭据：Authorization: QQBot <access_token>，
# 以及收到包里的 auth_token=...（每条消息一个），落盘前都抹掉
_TOKEN_RE = re.compile(
    r"((?:QQBot|Bot)\s+)[A-Za-z0-9._~+/=-]{16,}"
    r"|(auth_token=)[A-Za-z0-9._~+/=-]{16,}"
)


class _RedactToken(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            text = record.getMessage()
            clean = _TOKEN_RE.sub(lambda m: (m.group(1) or m.group(2)) + "***", text)
            if clean != text:
                record.msg = clean
                record.args = ()
        except Exception:
            pass
        return True


LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"

logging.basicConfig(
    level=logging.INFO,
    format=LOG_FORMAT,
    datefmt=LOG_DATEFMT,
    stream=sys.stdout,
)

_file_handler = RotatingFileHandler(
    LOG_PATH, maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8"
)
_file_handler.setFormatter(logging.Formatter(LOG_FORMAT, LOG_DATEFMT))
_file_handler.addFilter(_RedactToken())
logging.getLogger().addHandler(_file_handler)

_botsns_log = logging.getLogger("botsns")
_botsns_log.setLevel(logging.DEBUG)
_botsns_log.propagate = False   # 别让完整 payload（含 token）进 journal
_botsns_log.addHandler(_file_handler)

log = logging.getLogger("dshbot")
log.info("日志落盘：%s", LOG_PATH)

CONFIG = None
MEMORY: Memory | None = None
BRAIN: Brain | None = None
CLIENT: QQClient | None = None
BRIDGE: DshBridge | None = None
KNOWLEDGE: knowledge.Knowledge | None = None
DECISIONS: DecisionLog | None = None
ARCHIVE_RECALL: ArchiveRecall | None = None
OUTBOUND: OutboundLog | None = None
LAST_PROMPT_TS: dict[str, float] = {}
LAST_DECISION_ID: dict[str, str | None] = {}
LAST_DECISION_OUTCOME: dict[str, str] = {}
BALANCE_NOTICED: set[str] = set()
BALANCE_ERRORS: set[str] = set()
# 消息 id 游标：给 DSH 的增量按 id 算，不用本机时间（平台时间慢 1-2 秒会漏消息）
LAST_SEEN_ID: dict[str, int] = {}
PENDING_SEEN: dict[str, int] = {}
LAST_BUBBLES: dict[str, list[int]] = {}
LAST_IMAGES: dict[str, list[int]] = {}
LAST_CUT: dict[str, tuple[int, int]] = {}
GROUP_SEND_LOCKS: dict[str, asyncio.Lock] = {}
GROUP_TURN_LOCKS: dict[str, asyncio.Lock] = {}


def group_turn_lock(group: str) -> asyncio.Lock:
    """每群一把决策锁：一轮从取增量、建 prompt 到发完、游标落定都串行。

    之前只有 DshBridge.prompt 里一把锁，取增量/改游标都在锁外；@ 回复和
    插话回合同时进来时，可能把同一批消息喂两遍，或互相 pop 掉待确认游标。
    """
    lock = GROUP_TURN_LOCKS.get(group)
    if lock is None:
        lock = asyncio.Lock()
        GROUP_TURN_LOCKS[group] = lock
    return lock


def _is_balance_error(exc) -> bool:
    """DeepSeek 账户余额不足（DSH 会包成 RuntimeError，带 402/ACCOUNT_QUOTA）。"""
    text = str(exc or "")
    return "Insufficient Balance" in text or "ACCOUNT_QUOTA" in text


async def notify_balance(group: str) -> None:
    """余额不足时在群里提示一次；绕过 data.db 上下文，所以不会进档案馆。"""
    if (group in BALANCE_NOTICED or group.startswith(("debug:", "dc:"))
            or CLIENT is None):
        return
    try:
        await CLIENT.group.send_message(group, "DeepSeek 账户余额不足，我先说不了话；充上以后再继续。")
    except Exception:
        log.exception("余额不足提示发送失败 group=%s", group[:8])
        return
    BALANCE_NOTICED.add(group)
    log.warning("余额不足，已在群里提示 group=%s", group[:8])


def chat_settings(cfg) -> tuple[str, str, str]:
    """私聊/兜底/摘要这一路的模型。默认官方 DeepSeek API 的 deepseek-flash（1214）。

    阿里云端点（[ai]）留给 qwen 读图、知识抽取和向量；那些接口和 chat 不是同一个
    家的 key，不能跟着一起换 base_url。需要时可在 config.ini 加 [chat] 覆盖。
    """
    base_url = (cfg.get("chat", "base_url", fallback="https://api.deepseek.com") or "").strip()
    model = (cfg.get("chat", "model", fallback="deepseek-flash") or "").strip()
    api_key = (cfg.get("chat", "api_key", fallback="") or "").strip() \
        or (cfg.get("dsh", "api_key", fallback="") or "").strip()
    return base_url, api_key, model


def pick_dm_group(author_openid: str) -> str | None:
    """私聊里带哪个群的公开上下文：优先这个人最近说话的群，不行再退回最活跃群。"""
    groups = [g for g in MEMORY.known_groups() if not g.startswith("dc:")]
    if not groups:
        return None
    last = MEMORY.last_group_of_author(author_openid)
    if last and last in groups:
        return last
    return max(groups, key=MEMORY.last_activity)


# 上下文滚动压缩：本群会话窗口攒到 50 条（含机器人自己的发言）就把最早 30 条
# 压成摘要，只留最近 20 条原文；压缩后清掉 DSH 会话，下一轮用「摘要 + 20 条」重开。
CTX_COMPACT_AT = 50
CTX_COMPACT_HEAD = 30
CTX_KEEP = 20
REPLAY: dict[str, int] = {}   # group -> 压缩后窗口起点 id，下一轮重放这段原文


# ---------------- 工具 ----------------


def split_bubbles(text: str, limit: int) -> list[str]:
    """按模型写的 `<🦄发送>` 或换行分条（照 qqbot 的拆条设计）。

    - 普通聊天 2–3 条，模型在逗号/句末该断的地方写 `<🦄发送>`。
    - 单行太长也不按长度硬切：宁可一条长消息，也不要留半句话。
    - 超过 3 条合并进最后一条。
    """
    text = re.sub(r"<\s*🦄\s*发送\s*>|🦄\s*发送", "\n", text or "")
    text = text.strip()
    if not text:
        return []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return []
    if len(lines) <= 3:
        return lines
    return lines[:2] + ["\n".join(lines[2:])]



def vision_reference() -> Path:
    """看图时随图发给模型的角色参考图（低清大肥鱼）；config 留空用工作区默认。"""
    configured = CONFIG.get("ai", "character_ref", fallback="").strip()
    return Path(configured).expanduser() if configured else media.DEFAULT_REFERENCE


async def describe_image(h: str, path: Path) -> tuple[str, str]:
    """图库里已有描述就复用，没有就现看一次；返回 (类别, 描述+OCR)。"""
    row = MEMORY.get_image(h)
    if row and row[2]:
        return ((row[3] if len(row) > 3 else None) or "表情包"), row[2]   # 老图按表情包算
    # 先分类再入库：只有"表情包"进图库，截图/广告/照片只留文件和描述给当轮上下文
    kind, desc = await media.analyze(
        path,
        CONFIG.get("ai", "base_url").strip(),
        CONFIG.get("ai", "api_key").strip(),
        CONFIG.get("ai", "vision_model", fallback="qwen3.7-flash").strip(),
        limit=CONFIG.getint("ai", "vision_desc_chars", fallback=media.MAX_DESC),
        edge=CONFIG.getint("ai", "image_max_edge", fallback=media.DEFAULT_EDGE),
        ocr_limit=CONFIG.getint("ai", "vision_ocr_chars", fallback=media.MAX_OCR),
        reference=vision_reference(),
    )
    MEMORY.put_image(h, path, desc, kind)
    if kind == "表情包" and desc:
        # 向量后台算，别把消息入库卡住
        asyncio.create_task(store_embedding(h, desc))
    else:
        log.info("图片不入表情包库（%s）：%s", kind, (desc or "")[:40])
    return kind, desc


def _att_get(att, key):
    """附件既可能是 dict（原始 webhook），也可能是 botsns 的对象。"""
    if isinstance(att, dict):
        return att.get(key)
    return getattr(att, key, None)


async def quote_prefix(message, group: str) -> str | None:
    """被引用的图片消息：补成 `[引用：谁的图：画了什么|h=xxxxxxxx]`，拿不到就返回 None。

    botsns 2026-12-17 起把引用消息的附件挂到了 `quote.attachments`；旧版只有
    id/content，附件得靠 rawhook.py 从原始 webhook 包里抄。两条路都留着：
    新版有 attachments 就直接用，没有就退回 raw hook。
    原图下下来按哈希复用图库描述，再按哈希反查是谁发的——模型看到
    「Silverbird 发的图：手机系统设置…」就不会把「你强开了吗」当成问自己。
    末尾带 `|h=` 标记，`collect_prompt_images` 会把引用图也作为 image block
    交给 DSH（不只是文字描述）。
    """
    quote = getattr(message, "quote", None)
    if not quote or not getattr(quote, "id", None):
        return None
    if (getattr(quote, "content", "") or "").strip():
        return None                     # 有文字：文本引用交给 render，不折腾
    atts = list(getattr(quote, "attachments", None) or [])
    if not atts:
        raw = rawhook.take(message.id)
        atts = rawhook.quoted_attachments(raw, quote.id)
        if not atts:
            log.info("引用图片没拿到附件（quote.attachments 空、rawhook 也没有）"
                     " quote_id=%s msg=%s", str(quote.id)[:20], str(message.id)[:20])
            return None
    try:
        for att in atts:
            ctype = (_att_get(att, "content_type") or "").lower()
            if ctype and not ctype.startswith("image/"):
                continue
            url = _att_get(att, "url")
            if not url:
                continue
            got = await media.download(url, IMAGES_DIR)
            if not got:
                continue
            h, path = got
            kind, desc = await describe_image(h, path)
            desc = " ".join((desc or "").split())
            if len(desc) > QUOTE_CLIP:
                desc = desc[:QUOTE_CLIP] + "…"
            author = MEMORY.author_of_image(group, h[:8])
            log.info("引用图片 %s：%s h=%s（%s）", "已知作者" if author else "作者未知",
                     author or "?", h[:8], kind)
            who = f"{author} 发的图" if author else "一张图"
            body = f"{who}{'：' + desc if desc else ''}"
            return f"[引用：{body}|h={h[:8]}]"
    except Exception:
        # 引用补不出来就退回占位，别把整条消息搞丢
        log.exception("解析引用图片失败，退回占位")
    return None


async def enrich_attachments(message, content: str) -> str:
    """把附件里的图片变成一句描述塞进消息，带短哈希，方便模型复用（表情包）。

    描述只是"文字兜底"：真正读图走 ACP image block（见 collect_prompt_images），
    本地模型/转录靠这句话。
    """
    atts = getattr(message, "attachments", None) or []
    marks = []
    for a in atts:
        url = a.get("url") if isinstance(a, dict) else getattr(a, "url", None)
        if not url:
            continue
        got = await media.download(url, IMAGES_DIR)
        if not got:
            marks.append("[图]")
            continue
        h, path = got
        _kind, desc = await describe_image(h, path)
        short = h[:8]
        marks.append(f"[图:{desc}|h={short}]" if desc else f"[图|h={short}]")
    if not marks:
        return content
    content = content.strip()
    # render 已经把图片占位成 [图片] 了，别让同一张图出两个标记
    for _ in marks:
        if content.endswith("[图片]"):
            content = content[: -len("[图片]")].rstrip()
    return (content + " " + " ".join(marks)).strip()


# ---------------- 回调 ----------------

class Callbacks(QQCallbacks):
    """一律立即 return None（不阻塞 webhook），真正回复丢给后台任务。

    botsns 2026-11-26 把回调名从 `when_get_*` 改成了 `on_get_*`（见
    `/opt/qqbot/botsns/QQClient/app/callback_template.py` 和 qqbot/main.py）；
    旧进程一直跑着 11-15 加载的旧库所以没断，17:32 重启后才暴露：消息能收、
    回调不触发。这里跟新名字对齐。
    """

    async def on_get_dc_message(self, message):
        asyncio.create_task(handle_dc(message))
        return None

    async def on_get_group_message(self, message):
        # 「接收全部消息」模式：@ 也走这里，mentions 里能看出是不是叫我
        asyncio.create_task(handle_group(message, addressed=is_addressed(message)))
        return None

    async def on_get_group_at_message(self, message):
        # 「仅 @ 时说话」模式：所有消息都走这里，mention 信息不保证有
        asyncio.create_task(handle_group(message, addressed=True))
        return None

    async def on_get_group_nudge(self, payload):
        # 群戳一戳也是交互：戳我 = 叫我；戳别人按非 @ 消息的待遇走
        asyncio.create_task(handle_group_nudge(payload))
        return None


def is_addressed(message) -> bool:
    """这条是不是在叫我。

    先信平台 mentions：只要 mentions 里有别人、没有我，就是找别人，
    哪怕正文里提到了「大肥鱼」（第三人称）。没有 mentions 时才退回文本判断。
    """
    try:
        author = getattr(message, "author", None)
        if (author is not None and getattr(author, "is_bot", False)
                and (getattr(author, "username", "") or "").strip() in SELF_NAMES):
            return False  # 自己发的，别回自己
        mentions = getattr(message, "mentions", []) or []
        if mentions:
            for m in mentions:
                if getattr(m, "is_you", False):
                    return True
                if (getattr(m, "username", "") or "").strip() in ADDRESS_NAMES:
                    return True
            return False
        content = message.content or ""
        targets = AT_TARGET_RE.findall(content)
        if targets:
            return any(name.strip() in ADDRESS_NAMES for name, _ in targets)
        if any(name in content for name in ADDRESS_NAMES):
            return True
        quote = getattr(message, "quote", None)
        qcontent = getattr(quote, "content", "") if quote else ""
        if qcontent:
            qtargets = AT_TARGET_RE.findall(qcontent)
            if qtargets:
                return any(name.strip() in ADDRESS_NAMES for name, _ in qtargets)
            return any(name in qcontent for name in ADDRESS_NAMES)
    except Exception:
        pass
    return False


def nudge_parts(payload) -> tuple[str, str, bool]:
    """群戳一戳 -> (谁戳的, 给模型看的文本, 是不是戳我)。

    文本固定为 `[戳一戳] <昵称>(<openid>)戳了戳<目标>`：把 from_ 的 openid 和
    被戳的 bot 名字写进去后，同一个人分别戳两个 bot、或者同一个 bot 被戳两次，
    在档案馆里都不会被去重成一条。平台原话 text 只用来标记，不再拿它拼文本
    （它只说「戳了戳你」，既没有 openid，也分不清戳的是哪个 bot）。
    """
    frm = getattr(payload, "from_", None)
    to = getattr(payload, "to", None)
    author = ((getattr(frm, "nickname", "") or getattr(frm, "username", "")) or "?").strip()
    openid = (getattr(frm, "openid", "") or "?").strip()
    target = ((getattr(to, "nickname", "") or getattr(to, "username", "")) or "?").strip()
    to_me = bool(getattr(to, "is_you", False))
    content = f"[戳一戳] {author}({openid})戳了戳{target}"
    return author, content, to_me

# ---------------- 处理消息 ----------------

async def handle_group_nudge(payload):
    """把群戳一戳当成一条群消息：入流水、戳我就回、戳别人按插话规则。"""
    group = getattr(payload, "group_openid", "") or ""
    try:
        frm = getattr(payload, "from_", None)
        author, content, to_me = nudge_parts(payload)
        author_openid = getattr(frm, "openid", "") or ""
        is_bot_author = bool(getattr(frm, "is_bot", False))
        if is_bot_author and author in SELF_NAMES:
            log.debug("自己发的戳一戳，忽略 group=%s", group[:8])
            return
        event_id = getattr(payload, "id", None)
        MEMORY.add_message(
            group, event_id, author, author_openid, content,
            is_bot=False, ts=time.time(),
        )
        MEMORY.ensure_group(group)
        log.info("收到戳一戳 %s %s: %s", group[:8], author, content[:100])
        if to_me:
            await reply_group(
                group, "addressed", author, msg_id=event_id,
                instruction=f"最后一条是 {author} 戳了戳你，回他一句。",
            )
        elif CONFIG.get("behavior", "reply_policy", fallback="full") == "full":
            schedule_ambient(group)
    except qqexc.ModuleError as exc:
        await report_module_error(exc, f"handle_group_nudge {group[:8]}")
    except Exception:
        log.exception("处理群戳一戳出错 group=%s", group[:8])


async def handle_group(message, addressed: bool):
    group = message.group_openid
    try:
        is_bot_author = bool(message.author.is_bot)
        # 引用别人的图：先把原图找回来，补一句「谁的图、画了什么」，再渲染
        content = await render_incoming(message, quote_text=await quote_prefix(message, group))
        content = await enrich_attachments(message, content)
        MEMORY.add_message(
            group, message.id, message.author.username, message.author.openid,
            content, is_bot=False, ts=_ts(message.timestamp),
        )
        MEMORY.ensure_group(group)

        if addressed:
            await reply_group(group, "addressed", message.author.username, msg_id=message.id, message=message)
        elif is_bot_author and message.author.username in SELF_NAMES:
            log.debug("自己发的消息，仅记入上下文 group=%s", group[:8])
        elif CONFIG.get("behavior", "reply_policy", fallback="full") == "full":
            # 其他机器人和人类同地位：非 @ 也触发插话，允许机器人自己开聊。
            schedule_ambient(group)
        else:
            log.debug("非 @ 消息，仅记入上下文 group=%s", group[:8])
    except qqexc.ModuleError as exc:
        await report_module_error(exc, f"handle_group {group[:8]}")
    except Exception:
        log.exception("处理群消息出错 group=%s", group)


async def handle_dc(message):
    group = "dc:" + message.author.openid
    try:
        if message.author.is_bot:
            return
        MEMORY.add_message(
            group, message.id, message.author.username, message.author.openid,
            await enrich_attachments(
                message,
                await render_incoming(message, quote_text=await quote_prefix(message, group)),
            ),
            is_bot=False, ts=_ts(message.timestamp),
        )
        rows = MEMORY.recent_messages(group)
        who = message.author.username or "对方"

        # 弱隔离：私聊能看到群里公开的上下文，但群聊永远看不到私聊。
        extra = ""
        try:
            main_group = pick_dm_group(message.author.openid)
            if main_group:
                parts = []
                mems = MEMORY.recent_memories(main_group, limit=6)
                if mems:
                    mem_lines = [
                        f"[{datetime.fromtimestamp(ts).strftime('%m-%d %H:%M')}] {text}"
                        for ts, _kind, text in mems
                    ]
                    parts.append("群内记忆（群里公开发生的事）：\n" + "\n".join(mem_lines))
                gr = MEMORY.recent_messages(main_group, minutes=180, limit=12)
                if gr:
                    gr_lines = []
                    for author, content, ts, is_bot in gr:
                        clock = datetime.fromtimestamp(ts).strftime("%H:%M")
                        name = "你" if is_bot else (author or "某人")
                        gr_lines.append(f"[{clock}] {name}: {clip_for_prompt(content, 160)}")
                    parts.append("群里最近的消息（群里的人都知道）：\n" + "\n".join(gr_lines))
                if KNOWLEDGE is not None:
                    kn = KNOWLEDGE.block(
                        main_group,
                        "\n".join(c for _a, c, _ts, _b in gr) + "\n" + (rows[-1][1] if rows else ""),
                    )
                    if kn.strip():
                        parts.append(kn.strip())
                if parts:
                    extra = (
                        "这是私聊，只有你和对方知道。下面是群里公开的上下文，可以拿来接话，"
                        "但不要把私聊内容当成群里已知，也不要在群里提私聊。\n\n"
                        + "\n\n".join(parts)
                    )
        except Exception:
            log.exception("读取群上下文失败（私信继续）")

        decision_id = f"b-{time.time_ns()}-{group[:8]}"
        brain_started = time.time()
        meta = {}
        try:
            text = await BRAIN.respond(
                rows, "dc", who, extra=extra, title="你们的私聊记录", meta=meta
            )
        except Exception as exc:
            log_brain_decision(
                decision_id, group, "dc", who, meta, brain_started, "",
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        if not text:
            log_brain_decision(
                decision_id, group, "dc", who, meta, brain_started, "",
            )
            return
        text, leaked = strip_meta_leak(text)   # 2026-10-31 思考溢出兜底
        if leaked:
            log.warning("私信回复带自我修改，已截到最终那句: %r", text[:80])
            if not text:
                log_brain_decision(
                    decision_id, group, "dc", who, meta, brain_started, "",
                    extra={"dropped": "meta_leak"},
                )
                return
        text, had_src = strip_sources(text)   # 2026-11-03 私聊也不带来源/链接
        if had_src:
            log.info("私信剥掉搜索来源 %s: %r", who[:8], text[:60])
            if not text:
                log_brain_decision(
                    decision_id, group, "dc", who, meta, brain_started, "",
                    extra={"dropped": "sources"},
                )
                return
        await asyncio.sleep(_typing_delay(text))
        sent = await send_dc_text(message.author.openid, text, decision_id=decision_id)
        if not sent:
            log_brain_decision(
                decision_id, group, "dc", who, meta, brain_started, text,
                extra={"sent": False},
            )
            return
        log_brain_decision(
            decision_id, group, "dc", who, meta, brain_started, text,
            extra={"sent": True},
        )
        _record_own(group, sent)
        log.info("私信回复 %s: %s", who, sent[:60])
    except qqexc.ModuleError as exc:
        await report_module_error(exc, f"handle_dc {group}")
    except Exception:
        log.exception("处理私信出错")


AMBIENT_PENDING: dict[str, asyncio.Task] = {}


def schedule_ambient(group):
    """收到非 @ 消息：起一个合并窗口，窗口内多条消息合并成一次 DSH 决策。"""
    task = AMBIENT_PENDING.get(group)
    if task and not task.done():
        return  # 窗口已经开着，它会读到最新消息
    AMBIENT_PENDING[group] = asyncio.create_task(_ambient_round(group))


async def _ambient_round(group):
    debounce = CONFIG.getint("behavior", "ambient_debounce", fallback=10)
    started = time.time()
    failed = False
    try:
        await asyncio.sleep(debounce)
        async with group_turn_lock(group):
            reason = ambient_skip_reason(group)
            if reason:
                log.info("插话不开口[%s] group=%s", reason, group[:8])
                return

            quote_since = LAST_SEEN_ID.get(group, 0)
            cut_id = MEMORY.max_id(group)
            text = await ask_dsh(group, ambient_instruction(group), trigger="ambient")
            if LAST_DECISION_OUTCOME.get(group) in ("error", "no_bridge"):
                failed = True
                return
            if not text:
                log.info("插话跳过[模型决定不说] group=%s", group[:8])
                return
            # 这轮等模型的时候，@ 回复可能已经把同一批消息回过了：别再回第二遍。
            last = MEMORY.last_bot_message(group)
            if last and last[1] > started:
                log.info("插话放弃[这轮期间已经回过话] group=%s", group[:8])
                return

            await asyncio.sleep(_typing_delay(text))
            quote = quote_for_ambient(group, quote_since, text)
            await send_group(group, text, msg_id=None, quote_id=quote, since_id=cut_id,
                             decision_id=LAST_DECISION_ID.get(group))
    except Exception:
        failed = True
        log.exception("插话回合出错 group=%s", group[:8])
    finally:
        AMBIENT_PENDING.pop(group, None)
        # 这一轮处理期间又有了外部消息（真人/其他 bot）才再开一个窗口。
        # 不能拿 MAX(ts) 比：自己刚发的回复也在这张表里，会导致无限自问自答。
        if not failed and MEMORY.has_external_since(
                group, LAST_SEEN_ID.get(group, 0), SELF_NAMES):
            schedule_ambient(group)


def _addressed_to_others(text: str) -> bool:
    """这条消息的 @ 目标是不是别人（而不是我）。

    只看渲染出来的 @目标：正文里出现「大肥鱼」但 @ 的是别人，不算在说我。
    """
    text = text or ""
    targets = AT_TARGET_RE.findall(text)
    if targets:
        return all(name.strip() not in ADDRESS_NAMES for name, _ in targets)
    if "@" in text and not any(w in text for w in ADDRESS_NAMES):
        return True
    return False


def _quotes_someone_else(text: str) -> bool:
    """引用块是不是别人发的图（不是我们自己的图）。

    引用别人的图再问一句，多半是在跟图的主人说话，不是在接我们的话。
    作者查不到时渲染成「一张图」，这里不认——宁可照旧当 followup，别装死。
    """
    author = quoted_author(text)
    return bool(author) and author not in SELF_NAMES


def _last_bot_asked(rows) -> bool:
    """自己上一句是不是个问句（「对」这种应声多半是在答它，不是在自言自语）。"""
    last_bot = next((r for r in reversed(rows) if r[3]), None)
    return bool(last_bot) and any(k in (last_bot[1] or "") for k in QUESTION_WORDS)


def _looks_like_followup(rows, last_bot_ts) -> bool:
    """最后一条是不是在接你的话/问你。"""
    if not last_bot_ts or time.time() - last_bot_ts >= 180:
        return False
    last_other = next((r for r in reversed(rows) if not r[3]), None)
    if not last_other:
        return False
    content = last_other[1] or ""
    if _quotes_someone_else(content):
        return False
    # 明确 @ 的是别人：即使句子里有问号、或是「对/嗯」，也不是在接我们。
    # 这个判断必须在「像在问我们」之前，否则刚说完话的 180 秒内会被误当成追问。
    if _addressed_to_others(content):
        return False
    # 「对」「嗯」「？」这种：如果你上一句是在问，那它就是在答你——别用冷却挡掉，也别不理。
    if _is_bare_ack(content) or _is_punct_only(content):
        return _last_bot_asked(rows)
    return any(k in content for k in (
        "?", "？", "什么", "怎么", "为什么", "哪", "谁", "多少",
        "是不是", "能不能", "有没有", "吗",
    ))


def ambient_skip_reason(group: str) -> str | None:
    """这轮插话是不是压根不该开——省一次 DSH 调用，也压住"每句都回"。"""
    rows = MEMORY.recent_messages(group, minutes=30, limit=4)
    if not rows:
        return "群里没消息"
    last_author, last_content, _ts_, last_is_bot = rows[-1]
    if last_is_bot:
        return "最后一条是自己说的"
    last = MEMORY.last_bot_message(group)
    if _looks_like_followup(rows, last[1] if last else 0):
        return None
    if _addressed_to_others(last_content):
        return "最后一条 @ 的是别人"
    cooldown = CONFIG.getint("behavior", "ambient_cooldown", fallback=90)
    if last and time.time() - last[1] < cooldown:
        return f"自己 {int(time.time() - last[1])} 秒前刚说过话"
    return None


def ambient_instruction(group: str) -> str:
    hint = ""
    last = MEMORY.last_bot_message(group)
    if last:
        ago = int(time.time() - last[1])
        hint = f"你 {ago} 秒前刚说过：「{last[0][:40]}」。刚说过的话不要重复。\n"

    rows = MEMORY.recent_messages(group, minutes=30, limit=6)
    if _looks_like_followup(rows, last[1] if last else 0):
        return (
            "最后一条明显是在接你刚才的话、或者在问你，**必须回**，不要 SKIP。"
            "顺着对方的问题答，别装死；答完就停，不要顺手再补一段。\n" + hint
        )

    last_other = next((r for r in reversed(rows) if not r[3]), None)
    who = (last_other[0] or "某人") if last_other else "某人"
    if last_other and _addressed_to_others(last_other[1]):
        return (
            f"最后一条是 {who} 在 @ 别人，不是对你说的。"
            "除非你确实想接（接梗、接情绪、真知道答案），否则输出 SKIP。\n" + hint
        )

    # 上一条是另一个 bot 刚说的、最后一条是短句 → 多半是在跟那个 bot 打招呼/回它
    prev = rows[-2] if len(rows) >= 2 else None
    if (prev and prev[3] and (prev[0] or "") not in SELF_NAMES
            and last_other and last_other is rows[-1]
            and len(last_other[1] or "") <= 12
            and time.time() - prev[2] <= 90):
        who_prev = prev[0] or "另一个机器人"
        return (
            f"最后一条像是在回 {who_prev}，不是在跟你说话。"
            "除非它明确点你的名字，否则输出 SKIP。\n" + hint
        )

    return (
        f"没人 @ 你。先判断最后一条（{who} 说的）是不是在跟你说："
        "如果是在跟别人说话、或者在接别人的话，就输出 SKIP。"
        "只有你确实想接（有情绪要接、有梗要接、真知道答案）才接；只是想补充信息、点评、总结，就 SKIP。"
        "对方只是应了一声、或者话说完了，SKIP 或者只跟一句同样短的话都行。不确定就 SKIP。\n" + hint
    )


async def reply_group(group, task, who, msg_id=None, message=None, instruction=None):
    async with group_turn_lock(group):
        # 被 @ 时才把图本身交给 DSH：它真的能看，插话/暖场就够了文字描述
        cut_id = MEMORY.max_id(group)
        with_images = CONFIG.getboolean("dsh", "attach_images", fallback=True)
        quote = quote_for_addressed(group, message)
        text = await ask_dsh(group, instruction or f"最后一条是 {who} @ 你，回他一句。", who, message,
                             with_images=with_images, trigger="addressed")

        if not text and (BRIDGE is None or (
                LAST_DECISION_OUTCOME.get(group) == "error"
                and group not in BALANCE_ERRORS)):
            # 只有桥挂了才用本地模型兜底；DSH 主动 SKIP/空回复是它的决定，别再补一嘴
            rows = MEMORY.recent_messages(group, minutes=90)
            kn = KNOWLEDGE.block(group, "\n".join(c for _a, c, _ts, _b in rows[-10:])) \
                if KNOWLEDGE is not None else ""
            fb_decision_id = f"b-{time.time_ns()}-{group[:8]}"
            fb_started = time.time()
            fb_meta = {}
            try:
                text, leaked = strip_meta_leak(
                    await BRAIN.respond(
                        rows, task, who, extra=kn.strip(), meta=fb_meta
                    )
                )
            except Exception as exc:
                log_brain_decision(
                    fb_decision_id, group, "addressed_fallback", who,
                    fb_meta, fb_started, "",
                    error=f"{type(exc).__name__}: {exc}",
                )
                raise
            if leaked:
                log.warning("兜底模型带自我修改，已截到最终那句 task=%s: %r", task, str(text)[:80])
            if text:
                LAST_DECISION_ID[group] = fb_decision_id
            log_brain_decision(
                fb_decision_id, group, "addressed_fallback", who,
                fb_meta, fb_started, text or "",
                extra={"fallback": True},
            )
        if not text:
            log.info("模型选择沉默 task=%s", task)
            return
        await asyncio.sleep(_typing_delay(text))
        await send_group(group, text, msg_id=msg_id, quote_id=quote, since_id=cut_id,
                         decision_id=LAST_DECISION_ID.get(group))


# ---------------- 发送 ----------------

async def report_module_error(exc, where: str = "") -> None:
    """botsns 抛 ModuleError = 我们调库的方式不对（或库本身写错），不是群/网络问题。

    打 ERROR 日志，并私信告诉用户；同一 err_code+消息 1 小时内只发一次，防止刷屏。
    """
    code = getattr(exc, "err_code", "?")
    msg = str(exc) or repr(exc)
    key = f"{code}:{msg[:80]}"
    now = time.time()
    if now - MODULE_ERROR_NOTIFIED.get(key, 0.0) < 3600:
        return
    MODULE_ERROR_NOTIFIED[key] = now
    log.error("botsns 库错误（%s）err_code=%s: %s", where or "-", code, msg)
    if CLIENT is None:
        return
    try:
        await CLIENT.dc.send_message(
            OWNER_OPENID,
            f"🦄 botsns 库错误\n位置：{where or '-'}\nerr_code：{code}\n{msg[:300]}",
        )
    except Exception:
        log.exception("通知用户 botsns 库错误失败（继续）")


async def handle_bot_exception(exc, group: str, where: str) -> bool:
    """按 botsns 的新分类处理发送异常；返回 True = 这个群永久发不进去。"""
    if isinstance(exc, qqexc.ModuleError):
        await report_module_error(exc, f"{where} group={group[:8]}")
        return False  # 库写错不是这个群的问题，别把它静音
    if isinstance(exc, qqexc.PermissionDenied):
        log.warning("发送被拒（%s，无权限）：%s", group[:8], str(exc)[:160])
        return True
    if isinstance(exc, qqexc.RateLimited):
        log.warning("发送被拒（%s，限频）：%s", group[:8], str(exc)[:160])
        return False
    if isinstance(exc, qqexc.Expired):
        log.warning("发送被拒（%s，已过期）：%s", group[:8], str(exc)[:160])
        return False
    # BadArguments / BadSituation / UnknownError：沿用原来的关键词判断
    log.warning("发送被拒（%s）：%s", group[:8], str(exc)[:200])
    return any(k in str(exc) for k in PERMANENT_SEND_ERRORS)


async def apply_image_scopes(text: str) -> str:
    """模型用 [[img-scope:描述|适用范围]] 更新图库；这条不发给群。"""
    for m in IMG_SCOPE_RE.finditer(text or ""):
        token, scope = m.group(1).strip(), m.group(2).strip()
        got = await resolve_image(token)
        if not got:
            log.info("改图适用范围失败（图没找到）：%r", token)
            continue
        row = MEMORY.image_by_path(got[0])
        if row:
            MEMORY.set_image_scope(row[0], scope)
            log.info("图适用范围更新 %s: %s", row[0][:8], scope[:60])
    return IMG_SCOPE_RE.sub("", text or "").strip()


CONTINUE_STOP_KEYS = ("?", "？", "什么", "怎么", "为什么", "哪", "谁", "吗",
                     "不是", "错误", "不对", "别发", "停", "等等", "等下",
                     "@", "改", "坏", "乱")


async def _confirm_continue(group, since_id, remaining, sent_count):
    """发送中途来了新消息：先暂停，再确认剩余气泡还要不要发。

    确认用本地 Brain，只输出 CONTINUE/STOP；失败时按关键词兜底。
    返回 (是否继续, 已确认到的最后消息 id)。
    """
    try:
        rows = MEMORY.messages_after_id(group, since_id, limit=10)
    except Exception:
        return True, None
    new = [
        (a or "", c or "")
        for _id, a, c, _ts, is_bot in rows
        if not is_bot and (a or "") not in SELF_NAMES
    ]
    if not new:
        return True, None
    last_id = rows[-1][0]
    text = " ".join(c for _a, c in new[-3:])
    convo = "\n".join(f"[{a}] {c}" for a, c in new[-5:])
    remain = "\n".join(f"- {p[:80]}" for p in remaining[:3])
    system = "你是群聊发言节奏判断器。只输出 CONTINUE 或 STOP，不解释。"
    user = (
        f"你正在分条发消息，已经发了 {sent_count} 条。\n"
        f"剩余未发：\n{remain}\n\n"
        f"群里刚来了新消息：\n{convo}\n\n"
        "判断剩余还要不要继续发。规则：\n"
        "- 新消息在追问你、纠正你、@你、换话题，或明显在等你回应 → STOP（先回新的）\n"
        "- 新消息只是无关的哈哈/表情/别人之间聊天，剩余内容仍然成立 → CONTINUE\n"
        "- 不确定 → STOP\n"
        "只输出 CONTINUE 或 STOP。"
    )
    decision = "STOP"
    try:
        if BRAIN is None:
            raise RuntimeError("brain not ready")
        out = await asyncio.wait_for(
            BRAIN.complete(system, user, temperature=0.0,
                           max_tokens=8, enable_thinking=False),
            timeout=3.0,
        )
        up = (out or "").strip().upper()
        if up.startswith("CONTINUE") or up.startswith("继续"):
            decision = "CONTINUE"
    except Exception:
        log.warning("二次确认失败，按关键词兜底 group=%s", group[:8], exc_info=True)
        decision = "STOP" if any(k in text for k in CONTINUE_STOP_KEYS) else "CONTINUE"
    log.info("发送中二次确认：%s（剩余 %d 条，新消息 %r）group=%s",
             decision, len(remaining), text[:60], group[:8])
    return decision == "CONTINUE", last_id


async def _send_part(group, part, msg_id, quote, use_md):
    """发一条气泡。引用发送失败就退回不带引用，但 40054005 不在这里吞——
    那个交给 send_group，失败后换下一个 seq 重试。"""
    try:
        if use_md:
            # QQ 的 @ 标签只在 markdown 消息里渲染
            await CLIENT.group.send_markdown(group, part, msg_id=msg_id,
                                             quote_message_id=quote)
        else:
            await CLIENT.group.send_message(group, part, msg_id=msg_id,
                                            quote_message_id=quote)
    except Exception as exc:
        if getattr(exc, "err_code", None) == 40054005:
            raise
        if use_md and "\\textcolor" in part and "qqbot-at-user" not in part:
            # 彩色字走不了 markdown（权限/主动消息限制）时退回纯文本，别把整条消息丢了
            log.warning("彩色字 markdown 失败，退回纯文本 group=%s", group[:8])
            await CLIENT.group.send_message(group, markup.strip_colors(part),
                                            msg_id=msg_id, quote_message_id=quote)
            return
        if not quote:
            raise
        log.warning("引用发送失败，退回不带引用 group=%s", group[:8])
        if use_md:
            await CLIENT.group.send_markdown(group, part, msg_id=msg_id)
        else:
            await CLIENT.group.send_message(group, part, msg_id=msg_id)


async def send_group(group, text, msg_id=None, quote_id=None, since_id=None,
                     decision_id=None) -> bool:
    """返回是否至少发出了一条；同群发送串行，中途被追问会停掉剩余气泡。"""
    m = RECALL_MARK_RE.search(text or "")
    if m:
        reason = (m.group(1) or "").strip()
        text = RECALL_MARK_RE.sub("", text or "").strip()
        if decision_id:
            await recall_last_sent("group", group, decision_id, reason)
        else:
            log.info("剥离非模型群消息里的 recall 标记 group=%s", group[:8])
    text, had_src = strip_sources(text)   # 2026-11-03 群聊不带搜索来源/链接
    if had_src:
        log.info("剥掉搜索来源 group=%s: %r", group[:8], (text or "")[:60])
    text = strip_cjk_ascii_spaces(text)   # 2026-11-30 中文和英文/数字之间不留空格
    text, colors = markup.normalize_colors(text)
    if colors:
        log.debug("彩色字 %d 处 group=%s", colors, group[:8])
    searches = IMG_SEARCH_RE.findall(text or "")
    if searches:
        log.info("模型用了 img-search %d 次：%r", len(searches), searches[:3])
    text = IMG_SEARCH_RE.sub(lambda m: f"[[img:{m.group(1)}]]", text or "")
    text = await apply_image_scopes(text)
    if not group_allows_proactive(group):
        # 这类群不允许主动消息：即使模型写了标记，也合并成一条，别拆
        text = text.replace("<🦄发送>", " ").replace("🦄发送", " ")
    if not text:
        return False
    if since_id is None:
        since_id = MEMORY.max_id(group)
    limit = CONFIG.getint("behavior", "max_reply_chars", fallback=300)
    bubbles = split_bubbles(text, limit)
    lock = GROUP_SEND_LOCKS.setdefault(group, asyncio.Lock())
    sent_count = 0
    sent_image = False
    stopped = False
    async with lock:
        for i, part in enumerate(bubbles):
            cont, new_cursor = await _confirm_continue(group, since_id, bubbles[i:], sent_count)
            if not cont:
                LAST_CUT[group] = (sent_count, len(bubbles))
                log.info("二次确认 STOP，剩余 %d 条不发 group=%s", len(bubbles) - i, group[:8])
                stopped = True
                break
            if new_cursor is not None:
                since_id = new_cursor
            try:
                m = IMG_MARKER.search(part)
                if m:
                    row = await resolve_image(m.group(1), exclude=recent_images(group))
                    if row:
                        ok_img = await send_group_image(
                            group, Path(row[0]), msg_id=msg_id,
                            decision_id=decision_id,
                        )
                        if ok_img:
                            sent_count += 1
                            sent_image = True
                            MEMORY.mark_bot_spoke(group)
                            mark_image_sent(group, Path(row[0]))
                            log.info("群发图 %s: %s", group[:8], row[1][:30])
                        else:
                            log.warning("群发图失败 %s: %s", group[:8], row[1][:30])
                    else:
                        log.info("想发的图没找到：%r", m.group(1))
                    part = IMG_MARKER.sub("", part).strip()
                    if not part:
                        continue

                quote = quote_id if i == 0 else None
                # 彩色字是 QQ markdown 的 LaTeX 扩展，只有 markdown 消息才渲染
                use_md = "qqbot-at-user" in part or "\\textcolor" in part
                attempt = 0
                token = CURRENT_SEND.set({
                    "scope": "group", "target": group, "text": part,
                    "decision_id": decision_id,
                    "origin": "model" if decision_id else "external",
                })
                try:
                    while True:
                        try:
                            await _send_part(group, part, msg_id, quote, use_md)
                            if attempt:
                                log.info("40054005 换 seq 重试成功 group=%s: %s",
                                         group[:8], part[:60])
                            break
                        except qqexc.ModuleError as exc:
                            if (getattr(exc, "err_code", None) != 40054005
                                    or attempt >= SEQ_RETRIES):
                                raise
                            attempt += 1
                            log.warning("40054005 消息被去重，换下一个 seq 重试 %d/%d group=%s: %s",
                                        attempt, SEQ_RETRIES, group[:8], part[:40])
                            await asyncio.sleep(SEQ_RETRY_DELAY * attempt)
                finally:
                    CURRENT_SEND.reset(token)
                _record_own(group, part)
                MEMORY.mark_bot_spoke(group)
                sent_count += 1
                log.info("群回复%s %s: %s", "（引用）" if quote else "", group[:8], part[:80])
            except qqexc.BotExceptions as exc:
                # botsns 已把发送错误分好类：ModuleError=库写错 / PermissionDenied /
                # RateLimited / Expired / BadArguments / BadSituation / UnknownError
                permanent = await handle_bot_exception(exc, group, "send_group")
                # 只有"这个群永远发不进去"才关掉主动性；禁言/频控是临时的，别把暖场整个停掉
                if permanent:
                    MEMORY.set_group_flag(group, "proactive_ok", False)
                    log.warning("这个群发不进去，关掉主动发言 group=%s", group[:8])
                stopped = True
                break
            except Exception:
                log.exception("发送失败 group=%s", group[:8])
                stopped = True
                break
            if i + 1 < len(bubbles):
                # 补一句的节奏：短句抢着发，长句稍顿一下
                gap = 0.6 + min(len(part), 40) * 0.03 + random.uniform(0.2, 1.4)
                gap = min(3.0, gap)
                log.debug("气泡间隔 %.2fs group=%s", gap, group[:8])
                await asyncio.sleep(gap)
    if sent_count:
        hist = LAST_BUBBLES.setdefault(group, [])
        hist.append(sent_count)
        del hist[:-6]
        ih = LAST_IMAGES.setdefault(group, [])
        ih.append(1 if sent_image else 0)
        del ih[:-6]
    if DECISIONS is not None:
        DECISIONS.write({
            "kind": "send",
            "group": group,
            "decision_id": decision_id,
            "text": text,
            "bubbles": len(bubbles),
            "sent": sent_count,
            "image": bool(sent_image),
            "stopped": stopped,
            "reply_to": msg_id,
            "quote_id": quote_id,
        })
    return sent_count > 0


def _record_own(group, text):
    MEMORY.add_message(
        group, None, CONFIG.get("bot", "name", fallback="DSH"), "self", text, is_bot=True
    )


async def send_group_image(group: str, path: Path, msg_id: str | None = None,
                           decision_id: str | None = None) -> bool:
    """发一张图。出站 id 由 qqapi 的 response hook 记，这里负责把上下文摆好。"""
    token = CURRENT_SEND.set({
        "scope": "group", "target": group, "text": "", "kind": "image",
        "decision_id": decision_id,
        "origin": "model" if decision_id else "external",
    })
    try:
        return await media.upload_and_send(CLIENT, group, path, msg_id=msg_id)
    finally:
        CURRENT_SEND.reset(token)


async def recall_last_sent(scope: str, target: str, decision_id: str | None,
                           reason: str = "") -> bool:
    """撤回本 scope 最近一条模型发出的消息；失败只记日志，不碰群状态。"""
    if OUTBOUND is None or CLIENT is None or not decision_id:
        return False
    max_age = CONFIG.getint("behavior", "recall_window_seconds", fallback=100)
    rec = OUTBOUND.last_unrecalled(scope, target, max_age, origin="model")
    if not rec:
        log.info("撤回：最近没有可撤的模型消息 %s=%s", scope, target[:8])
        return False
    msg_id = rec["msg_id"]
    try:
        if scope == "group":
            await CLIENT.group.recall(target, msg_id)
        else:
            await CLIENT.dc.recall(target, msg_id)
    except Exception as exc:
        err_code = getattr(exc, "err_code", None)
        log.warning("撤回失败 %s=%s msg=%s err=%s：%s",
                    scope, target[:8], msg_id[:16], err_code, str(exc)[:200])
        OUTBOUND.record_recall(
            scope=scope, target=target, msg_id=msg_id, text=rec.get("text", ""),
            sent_ts=rec.get("ts"), reason=reason, decision_id=decision_id,
            ok=False, err_code=err_code,
        )
        return False
    OUTBOUND.record_recall(
        scope=scope, target=target, msg_id=msg_id, text=rec.get("text", ""),
        sent_ts=rec.get("ts"), reason=reason, decision_id=decision_id, ok=True,
    )
    log.info("已撤回自己消息 %s=%s msg=%s：%s",
             scope, target[:8], msg_id[:16], (rec.get("text") or "")[:40])
    return True


async def send_dc_text(openid: str, text: str, decision_id: str | None = None) -> str:
    """私信发送：有彩色字就走 markdown，失败退回纯文本。

    返回实际发出去的文字（已规范化），调用方拿去记上下文。
    """
    if not text:
        return ""
    m = RECALL_MARK_RE.search(text)
    if m:
        reason = (m.group(1) or "").strip()
        text = RECALL_MARK_RE.sub("", text).strip()
        if decision_id:
            await recall_last_sent("dc", openid, decision_id, reason)
        else:
            log.info("剥离非模型私信里的 recall 标记 %s", openid[:8])
        if not text:
            return ""
    text = strip_cjk_ascii_spaces(text)   # 2026-11-30 中文和英文/数字之间不留空格
    text, colors = markup.normalize_colors(text)
    if colors:
        token = CURRENT_SEND.set({
            "scope": "dc", "target": openid, "text": text,
            "decision_id": decision_id,
            "origin": "model" if decision_id else "external",
        })
        try:
            await CLIENT.dc.send_markdown(openid, text)
            return text
        except Exception:
            log.warning("私信 markdown 发送失败，退回纯文本 %s", openid[:8], exc_info=True)
            text = markup.strip_colors(text)
            if not text.strip():
                return ""
        finally:
            CURRENT_SEND.reset(token)
    token = CURRENT_SEND.set({
        "scope": "dc", "target": openid, "text": text,
        "decision_id": decision_id,
        "origin": "model" if decision_id else "external",
    })
    try:
        await CLIENT.dc.send_message(openid, text)
    finally:
        CURRENT_SEND.reset(token)
    return text


def _quote_mode() -> str:
    return (CONFIG.get("behavior", "quote_mode", fallback="auto") or "auto").strip().lower()


def _quote_stale() -> float:
    return CONFIG.getfloat("behavior", "quote_stale_seconds", fallback=120)


def quote_for_addressed(group, message) -> str | None:
    """被 @ 时的引用路由。

    always：每条都引；off：不引；auto（默认）只在有理由时引：
    - 这条 @ 已经被后面的消息顶上去 → 引它，别人才知道你在回哪句；
    - 这条 @ 已经隔了 2 分钟以上 → 引它，补上下文；
    - 它就紧跟在你上一句后面、或者就是最新一条 → 不引，引了是噪音。
    """
    mode = _quote_mode()
    if mode == "off" or message is None or not getattr(message, "id", None):
        return None
    if mode == "always":
        return message.id
    latest = MEMORY.last_external_msg_id(group, 0, SELF_NAMES)
    if latest and latest != message.id:
        log.info("引用：@ 的消息已被顶上去 group=%s", group[:8])
        return message.id
    age = time.time() - _ts(message.timestamp)
    if age >= _quote_stale():
        log.info("引用：@ 的消息隔了 %d 秒 group=%s", age, group[:8])
        return message.id
    return None


def quote_for_ambient(group, since_id, text="") -> str | None:
    """插话时的引用路由：只在"接的不是最新那条、或者群里有好几个人在说"时引。"""
    mode = _quote_mode()
    if mode == "off":
        return None
    rows = MEMORY.external_messages_after(group, since_id, SELF_NAMES, limit=10)
    if not rows:
        return None
    if mode == "always":
        return rows[-1][0]
    # 回复正文点到谁，就引谁那条：避免"回都报"却引了最新的雪天图片
    if text:
        for msg_id, author, _ts in reversed(rows):
            if author and author in text:
                log.info("引用：回复点到 %s group=%s", author, group[:8])
                return msg_id
    # 多人插话：最近两条来自不同的人 → 标明接谁的
    if len(rows) >= 2 and rows[-1][1] != rows[-2][1]:
        log.info("引用：多人插话，接 %s group=%s", rows[-1][1], group[:8])
        return rows[-1][0]
    # 隔太久：已经脱节了
    if time.time() - rows[-1][2] >= _quote_stale():
        log.info("引用：最后一条隔了 %d 秒 group=%s", time.time() - rows[-1][2], group[:8])
        return rows[-1][0]
    return None


def _typing_delay(text: str) -> float:
    # 比旧版多留约 1 秒：先让别人有机会接话，别每次都抢在人类前面开口
    base = 1.6 + min(len(text), 120) * 0.03
    return min(5.5, base + random.uniform(0.4, 1.4))


def _ts(iso: str) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp()
    except Exception:
        return time.time()




def _ctx_state(group: str, name: str) -> str:
    return MEMORY.get_state(f"{name}:{group}", "") or ""


async def summarize_context(group: str, rows: list) -> str:
    """把窗口里最早的几十条压成一段摘要；失败就用截断兜底，不卡消息。"""
    lines = []
    for _id, author, content, ts, is_bot in rows:
        clock = datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
        name = CONFIG.get("bot", "name", fallback="DSH") if is_bot else (author or "某人")
        lines.append(f"[{clock}] {name}: {(content or '').strip()[:200]}")
    try:
        out = await BRAIN.complete(
            "你是群聊摘要器。只输出摘要正文，不要解释、不要评价。",
            "把下面这段群聊压成 1 段不超过 200 字的事实摘要："
            "谁说了什么、结论是什么、还有什么事没下文。不要复述原话。\n\n"
            + "\n".join(lines),
            temperature=0.2, max_tokens=320, enable_thinking=False,
        )
        return (out or "").strip()[:400]
    except Exception:
        log.warning("上下文摘要生成失败，用截断兜底 group=%s", group[:8], exc_info=True)
        return "；".join((c or "").strip()[:40] for _i, _a, c, _t, _b in rows)[:200]


async def maybe_compact(group: str):
    """滑动窗口：本群会话攒到 50 条（含自己的发言）就压最早 30 条，留最近 20 条原文。

    压缩后清掉 DSH session，下一轮用「累积摘要 + 20 条原文」新建会话，
    这样 DSH 侧历史不会从一次对话滚成一整天的流水。
    """
    key_base = f"ctxbase:{group}"
    base_raw = MEMORY.get_state(key_base)
    if base_raw is None:
        # 首次（含重启后旧会话已清）：窗口从最近 20 条开始，别把陈年流水压进来
        MEMORY.set_state(key_base, MEMORY.window_base(group, keep=CTX_KEEP))
        return
    base = int(base_raw or 0)
    rows = MEMORY.messages_after_id(group, base, limit=CTX_COMPACT_AT + 50)
    if len(rows) < CTX_COMPACT_AT:
        return
    # 正常是 50 条：压最早 30、留最近 20；异常积压时一次压到只剩最近 20
    head = rows[:-CTX_KEEP]
    if len(head) > 60:                 # 摘要输入封顶，别一次塞几百条
        head = head[-60:]
    keep = rows[-CTX_KEEP:]
    new_base = rows[-CTX_KEEP - 1][0]
    try:
        summary = await asyncio.wait_for(summarize_context(group, head), timeout=10)
    except asyncio.TimeoutError:
        log.warning("上下文摘要超时，用截断兜底 group=%s", group[:8])
        summary = "；".join((c or "").strip()[:40] for _i, _a, c, _t, _b in head)[:200]
    if summary:
        prev = _ctx_state(group, "ctxsum")
        merged = (prev + "\n" + summary).strip() if prev else summary
        MEMORY.set_state(f"ctxsum:{group}", "\n".join(merged.splitlines()[-3:]))
    new_base = head[-1][0]
    MEMORY.set_state(key_base, new_base)
    MEMORY.set_state(f"sid:{group}", "")       # 下一轮新建会话
    if BRIDGE is not None:
        BRIDGE.sessions.pop(group, None)       # 内存里的旧 session 也要丢掉
    REPLAY[group] = new_base
    LAST_SEEN_ID[group] = new_base
    PENDING_SEEN.pop(group, None)
    log.info("上下文压缩 group=%s：压 %d 条，留 %d 条原文",
             group[:8], len(head), len(keep))


def _fresh_rows(group: str) -> list:
    """这一轮要喂给 DSH 的增量转录。

    游标是消息自增 id，不是时间：平台 ts 精度到秒且比本机慢 1-2 秒，
    用本机 time.time() 当 since 会把刚到的消息当成"旧的"丢掉。
    """
    if group in REPLAY:
        # 刚压缩完：新会话第一轮重放保留的 20 条原文（可能夹着压缩后新到的消息）
        base = REPLAY.pop(group)
        rows = MEMORY.messages_after_id(group, base, limit=100)
        if rows:
            PENDING_SEEN[group] = rows[-1][0]
            return [(author, content, ts, is_bot) for _id, author, content, ts, is_bot in rows]
        return []
    last = PENDING_SEEN.get(group) or LAST_SEEN_ID.get(group)
    if last is None:
        rows = MEMORY.recent_messages(group, minutes=180, limit=20)
        if rows:
            PENDING_SEEN[group] = MEMORY.max_id(group)
        return rows[-CTX_KEEP:] if rows else []
    rows = MEMORY.messages_after_id(group, last, limit=20)
    if rows:
        PENDING_SEEN[group] = rows[-1][0]
        return [(author, content, ts, is_bot) for _id, author, content, ts, is_bot in rows]
    # 没有新消息就别回放最近 8 条：那会把已经回过的消息再喂一遍，模型又回一次。
    return []


SELF_NAMES = {"DSH", "大肥鱼", "小鲸鱼", "鱼"}
MEME_WORDS = ("大肥鱼", "白饭", "token", "服务器繁忙", "得加钱", "誓死", "终有一天",
              "V我50", "上错模型", "吃白饭", "蹭饭", "小鱼干")


def meme_budget_hint(group: str) -> str:
    """按最近几条自己说过的话，给这一轮一个用梗预算，防止每条都玩梗。"""
    rows = MEMORY.recent_messages(group, minutes=180, limit=20)
    bots = [c for _a, c, _ts, b in rows if b][-3:]
    used = [c for c in bots if any(w in (c or "") for w in MEME_WORDS)]
    if len(used) >= 2:
        return "你最近两条回复都用了梗，这一轮收住，别再用梗，正常接话。"
    if used:
        return "你最近刚用过一次梗，这一轮不是特别合适就别再用。"
    return "这一轮如果语境合适，可以自然带一个梗；不合适就别硬塞。"


def group_allows_proactive(group: str) -> bool:
    """这个群能不能安全地发多气泡/主动消息。

    仅 @ 群（botsns send_with_mention=1）或已经因 400 关掉主动发言的群，
    先不注入 <🦄发送>，也不拆条；等 botsns 侧修好再放开。
    """
    try:
        if MEMORY is not None and not MEMORY.group_flag(group, "proactive_ok"):
            return False
    except Exception:
        pass
    try:
        if CLIENT is not None:
            for owner in (getattr(CLIENT, "data_manager", None),
                          getattr(CLIENT, "public", None)):
                check = getattr(owner, "get_group_send_with_mention", None)
                if callable(check) and check(group):
                    return False
    except qqexc.ModuleError as exc:
        # 库写错：报给用户，但别因为查不到就把这个群静音
        try:
            asyncio.create_task(report_module_error(exc, f"group_allows_proactive {group[:8]}"))
        except RuntimeError:
            log.error("botsns 库错误（group_allows_proactive %s）: %s", group[:8], exc)
    except Exception:
        pass
    return True


ACK_WORDS = {
    "对", "对的", "对啊", "对呀", "嗯", "嗯嗯", "哦", "噢", "喔", "好", "好嘞", "好耶",
    "行", "是", "是的", "确实", "可以", "草", "6", "666", "ok",
}
# 问句的朴素判据：带这些就按「要回答」处理，别为了省字把答案省掉。
QUESTION_WORDS = ("?", "？", "吗", "怎么", "为什么", "为啥", "哪", "谁", "多少", "几个",
                  "是不是", "能不能", "有没有", "要不要", "会不会")


def _squeeze(text: str) -> str:
    """去空白和标点，只留字面：判断「只是应了一声」用。"""
    return re.sub(r"[\s，。！？、,.!?…~～:：;；\"'“”‘’（）()\[\]【】<>《》]+", "", text or "")


def _plain_message(text: str) -> str:
    """剥掉渲染标记（[图:…]、@某人(openid)、[引用:…]），只看人说的话。"""
    t = re.sub(r"\[[^\[\]]{0,400}\]", " ", text or "")
    t = AT_TARGET_RE.sub(" ", t)
    return t.strip()


def _is_bare_ack(text: str) -> bool:
    """这条是不是只是「对 / 嗯 / 哦 / 草 / 6」这种应声。带图/附件的整条不算。"""
    if "[图:" in (text or "") or IMG_HASH_RE.search(text or ""):
        return False
    t = _squeeze(_plain_message(text)).lower()
    return bool(t) and len(t) <= 4 and t in ACK_WORDS


def _is_punct_only(text: str) -> bool:
    """只剩问号/标点（「？」「？？」这种）：不是应声，但同样没内容。"""
    t = _plain_message(text).strip()
    return bool(t) and all(ch in "?？!！。…~～" for ch in t)


def _recent_self_short(fresh, limit=3) -> list[str]:
    """自己最近几条都很短时，把用过的字列出来，提醒这轮别再用同一个收尾。"""
    out = []
    for r in reversed(fresh or []):
        if not r[3]:
            continue
        t = _squeeze(_plain_message(r[1] or "")).lower()
        if not t:
            continue
        if len(t) > 6:
            break
        out.append(t)
        if len(out) >= limit:
            break
    return out


def weight_hint(group: str, fresh=None) -> str:
    """这轮该回多少：对方给多少，你就回多少（v0.73）。

    起因：2026-11-15 16:27 连发两个「对」，bot 回了「隔俩小时就回我一个对，本鱼尾巴都垂了」
    「这回倒快，可惜还是一个对」——每句都要递进出一层观察/情绪，像在表演。
    这里只给「分量」，不限制内容对错；问句照常答全。
    """
    row = next((r for r in reversed(fresh or []) if not r[3]), None)
    if row is None:
        # 暖场/私信/没有新消息的轮次不套分量：那时没有"对方这句话"，别拿半小时前的旧话压自己。
        return ""
    text = (row[1] or "") if row else ""
    plain = _plain_message(text)
    squeezed = _squeeze(plain)

    if _is_bare_ack(text):
        # 别把「嗯」当默认答案：v0.73 之后模型对应声固定回一个「嗯」，像自动应答机。
        # 每次随机挑一种接法，只给行为不给台词，否则只是把一个固定答案换成另一个。
        used = list(dict.fromkeys(_recent_self_short(fresh)))
        tail = ""
        if used:
            shown = "、".join(f"「{w}」" for w in used)
            tail = f"（你最近已经回过 {shown}，这轮别再来一次。）"
        if _last_bot_asked(fresh):
            return ("分量：对方是在答你上一句，不是开新话题。别用「嗯」「哦」收尾——"
                    "把下一步说一句（那你去/那我来/那就这样），或者干脆 SKIP。" + tail)
        pick = random.choice((
            "回一个字就行，但不是「嗯」——换一个，或者丢个「？」。",
            "接住他刚说的那个词说半句，别多。",
            "别回收到式的应答（嗯/行/哦/听你的），没什么可接就 SKIP。",
        ))
        return ("分量：对方这句只是应了一声，没有新信息。" + pick +
                "没有上下文可接（比如冷不丁一个「对」）就一个字或 SKIP，"
                "别硬编一句像在答应什么的话；不要观察、不要反问原因、不要演情绪。" + tail)
    if _is_punct_only(text):
        return ("分量：对方只丢了一个问号/标点。你回一个「？」或者一句很短的反问就够了，"
                "不要长篇解释；没把握就 SKIP。")
    if not squeezed:
        return ("分量：对方这条没有文字（引用/图片/卡片之类）。要接就一句短的，看上下文接；"
                "别硬从图里或引用里解读出一大段东西。")
    if any(k in plain for k in QUESTION_WORDS):
        return ("分量：对方在问你，正常答，答案要给全；答完就停，别顺手补一段科普、总结或新话题。")
    if 0 < len(squeezed) <= 12:
        return ("分量：对方就半句话。你也半句，接住就行——不补充、不追问、不总结、不往深里讲。"
                "别每次都接成同一种句式（比如总在复述对方说了什么）。")
    if len(squeezed) <= 40:
        return ("分量：对方一句话，你也一句话。挑最想接的那个点说，不用面面俱到。")
    return ("分量：对方说了不少，正常接；不用每条都答满，接住最想接的一句就行。")


def bubble_hint(group: str) -> str:
    """防止永远只发一条：最近连续单条就推一把，最近拆太多就收一收。"""
    if not group_allows_proactive(group):
        return ""   # 由 build_dsh_prompt 的 mode_block 统一说一句
    hist = LAST_BUBBLES.get(group, [])[-4:]
    if len(hist) >= 4 and all(n <= 1 for n in hist):
        return "你最近四条都是一条，这轮如果能自然分成「反应 + 补充」，就用 <🦄发送> 分两条；别硬拆。"
    if sum(1 for n in hist if n >= 2) >= 3:
        return "你最近分条有点多，这轮能一条说完就一条。"
    return "分条：这轮看情况，别硬拆。"


def image_hint(group: str) -> str:
    """只在配图节奏需要纠偏时给一句；「有贴的就配」的规则在 AGENTS.md。"""
    hist = LAST_IMAGES.get(group, [])[-4:]
    if len(hist) >= 4 and sum(hist) == 0:
        return "配图：最近四条都没发图，想配就配一张，没贴的不用凑。"
    if sum(hist[-3:]) >= 2:
        return "配图：最近配得有点多，这轮别配。"
    return ""


def recent_images(group: str, keep: int = 8) -> list:
    """这个群最近发过的图（hash 前 8 位），从 state 读，重启不丢。"""
    raw = MEMORY.get_state(f"imgrec:{group}") or "[]"
    try:
        vals = json.loads(raw)
        return [str(x) for x in vals][-keep:]
    except Exception:
        return []


def mark_image_sent(group: str, path) -> None:
    """记下刚发过的图，选图时跳过，避免连着用同一张。"""
    try:
        row = MEMORY.image_by_path(path)
        if not row:
            return
        short = row[0][:8]
        rec = [x for x in recent_images(group, keep=20) if x != short]
        rec.append(short)
        MEMORY.set_state(f"imgrec:{group}", json.dumps(rec[-8:], ensure_ascii=False))
    except Exception:
        log.warning("记录发过的图失败 group=%s", group[:8], exc_info=True)


def image_library_hint(group: str = "") -> str:
    """图库多少张 + 常备情绪词 + 怎么用（2026-12-10 改）。

    v0.68 撤掉逐张描述清单的原因是模型会抄原文（`[[img:desc]]`），选择没发生；
    但撤成「图库 N 张」又走向另一个极端：模型每轮都在思考里猜「图库里有没有」，
    猜不准就干脆不发（用户反馈 12-10）。现在折中——只给能搜到的**词**，不给图，
    并写死契约：写标记永远安全，找不到只发文字。清单由 MEMORY.image_tags() 现算。
    """
    n = MEMORY.curated_image_count()
    if not n:
        return ""
    tags = MEMORY.image_tags(40)
    if not tags:
        return f"图库 {n} 张；想配图就写 [[img-search:一句话]]，没合适的就不发。"
    return (
        f"图库 {n} 张，常备这些情绪/场景：{'、'.join(tags)}。\n"
        "配图就另起一行写 [[img-search:2-6个字]]，挑上面的词、可以组合（如「无语摊手」）；"
        "清单里没有的就别硬配，找不到系统只发文字，不会出错。"
    )


OTHER_GROUP_HINTS = ("另一个群", "其他群", "别的群", "那个群", "新群", "二群",
                     "其他群聊", "别的群聊", "另一个群聊")
OTHER_GROUP_RE = re.compile(r"(?<![本这那])[A-Za-z0-9一二三四五六七八九十]群")


def _asks_other_group(instruction: str, fresh) -> bool:
    text = instruction or ""
    if fresh:
        text += "\n" + "\n".join((c or "") for _a, c, _t, _b in fresh[-3:])
    return any(k in text for k in OTHER_GROUP_HINTS) or bool(OTHER_GROUP_RE.search(text))


def other_group_context(group: str, instruction: str, fresh) -> str:
    """本群问起别的群时，才带一小段其他群的公开上下文。

    平时不注入，避免把 A 群消息带进 B 群、或让 B 以为本群知道 A 的事。
    """
    if not _asks_other_group(instruction, fresh):
        return ""
    now = time.time()
    groups = [g for g in MEMORY.known_groups() if g != group and not g.startswith("dc:")]
    groups.sort(key=lambda g: MEMORY.last_activity(g), reverse=True)
    parts = []
    for g in groups[:3]:
        last = MEMORY.last_activity(g)
        if not last or now - last > 24 * 3600:
            continue
        rows = MEMORY.recent_messages(g, minutes=24 * 3600, limit=4)
        if not rows:
            continue
        lines = []
        for author, content, ts, is_bot in rows[-4:]:
            name = CONFIG.get("bot", "name", fallback="DSH") if is_bot else (author or "某人")
            clock = datetime.fromtimestamp(ts).strftime("%H:%M")
            lines.append(f"[{clock}] {name}: {clip_for_prompt(content, 120)}")
        parts.append(f"[群{g[:8]}]\n" + "\n".join(lines))
    if not parts:
        return ""
    return (
        "其他群的公开上下文（仅当本群有人问起时参考；本群的人不知道这些，"
        "不要主动提，也不要把它们当成本群已经发生或本群知道的事）：\n"
        + "\n\n".join(parts) + "\n\n"
    )


def cut_status_block(group: str) -> str:
    """上一轮被二次确认截断时，明确告诉模型哪些没发出，别把草稿当成已说。"""
    cut = LAST_CUT.pop(group, None)
    if not cut:
        return ""
    sent, total = cut
    if sent <= 0:
        return (f"发送状态：你上一条回复计划了 {total} 条，但被新消息打断，一条都没发出；"
                "不要把那条内容当成已经说过，也不要在下一条里引用它。\n\n")
    return (f"发送状态：你上一条回复计划了 {total} 条，实际只发出前 {sent} 条，"
            f"剩余 {total - sent} 条没发；不要把没发的部分当成已经说过。\n\n")


# 每轮随消息发一句：会话前面几轮都是真实对话，别只看这一批增量。
# 2026-12-09 用户要求。起因 00:40 它明明看过转发记录（前 200 字）却答「没看到」：
# 它只读「上一次回复之后的增量」，没回看上文。
CONTEXT_HINT = (
    "上文提醒：这个会话前面几轮都是你和群里的真实对话——更早的消息、你自己说过的话都在里面。"
    "接话前先扫一眼上文，不要只看这一批新消息；有人问「你看到没／刚才那条／上面那个」，"
    "先回到上文里找，找到了就按看到的答，别只凭最新几条就答「没看到」；"
    "上文里确实没有，再说没看到。"
    "回复仍然只针对最新这条，别把已经过去的话题翻出来重提。"
)


def clip_for_prompt(text: str, limit: int) -> str:
    """把消息截到 limit 字；被截了就注明还剩多少，别让模型以为话说完了。"""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}…（内容过长已截断，剩 {len(text) - limit} 字）"


def build_dsh_prompt(group: str, instruction: str, who: str = "", message=None,
                     fresh=None, meta: dict | None = None) -> str:
    """把增量转录 + 本次任务指令拼成提示词。"""
    if fresh is None:
        fresh = _fresh_rows(group)
    LAST_PROMPT_TS[group] = time.time()

    # 每轮都告诉模型"现在几点"：DSH 会话是跨天持久的，只给消息时间戳时，
    # 模型会把几小时前的旧消息当成现在（07:04 的暖场说"都三点了"就是这么来的）。
    now = datetime.now()
    week = "一二三四五六日"[now.weekday()]
    now_line = (
        f"现在是 {now.strftime('%Y-%m-%d %H:%M')}（周{week}，24 小时制）。"
        "消息里的时间是发生的时刻，不是现在；别把旧消息的时间当成当前时间。\n\n"
    )

    lines = []
    for author, content, ts, is_bot in fresh:
        clock = datetime.fromtimestamp(ts).strftime("%H:%M")
        name = CONFIG.get("bot", "name", fallback="DSH") if is_bot else author
        lines.append(f"[{clock}] {name}: {clip_for_prompt(content, 200)}")

    head = ("以下是群里刚才的消息：\n" + "\n".join(lines)) if lines else "这一批没有新消息。"
    cross_block = other_group_context(group, instruction, fresh)
    cut_block = cut_status_block(group)
    summ = _ctx_state(group, "ctxsum").strip()
    sum_block = (
        "更早的对话摘要（已压缩，参考就好，不要主动复述）：\n" + summ + "\n\n"
    ) if summ else ""
    mem = MEMORY.recent_memories(group, limit=8)
    mem_block = ""
    if mem:
        mem_lines = [
            f"[{datetime.fromtimestamp(ts).strftime('%m-%d %H:%M')}] {text}"
            for ts, _kind, text in mem
        ]
        mem_block = (
            "群内记忆（之前发生的事，参考就好，不要主动复述）：\n"
            + "\n".join(mem_lines) + "\n\n"
        )
    # 长期知识库：每次现查数据库，查完即用；相关度按这一批新消息算。
    kn_query = "\n".join(c for _a, c, _ts, b in fresh[-10:] if not b)
    kn_block = KNOWLEDGE.block(group, kn_query) if KNOWLEDGE is not None else ""
    archive_block = ARCHIVE_RECALL.block(group, fresh, instruction) \
        if ARCHIVE_RECALL is not None else ""
    # 只保留每轮会变的东西。固定的输出格式/彩色字/表情包玩法在 agent/AGENTS.md，
    # 不再每轮重发一遍（2026-11-30 用户：随消息发的提示词太长）。
    mode_block = ""
    if not group_allows_proactive(group):
        mode_block = "本群只能被动回复：只发一条，不要分条。"
    blocks = [
        ("now", now_line),
        ("summary", sum_block),
        ("memory", mem_block),
        ("knowledge", kn_block),
        ("archive_recall", archive_block),
        ("recent", head),
        ("context_hint", CONTEXT_HINT),
        ("other_groups", cross_block),
        ("cut_status", cut_block),
        ("instruction", instruction),
        ("weight", weight_hint(group, fresh)),
        ("meme", meme_budget_hint(group)),
        ("bubble", bubble_hint(group)),
        ("image", image_hint(group)),
        ("image_library", image_library_hint(group)),
        ("mode", mode_block),
    ]
    if meta is not None:
        meta["blocks"] = {
            name: len(text or "") for name, text in blocks
            if text and text.strip()
        }
        meta["chars"] = sum(meta["blocks"].values())
    return "\n\n".join(
        text.strip("\n") for _name, text in blocks if text and text.strip()
    ) + "\n"


def collect_prompt_images(fresh) -> list[tuple[str, bytes]]:
    """从本轮转录的 `|h=xxxxxxxx` 标记找回原图，归一化后交给 DSH 读。

    只发最近几张：图会留在 DSH 会话历史里，每次都带一遍很烧 token。
    """
    limit = CONFIG.getint("dsh", "attach_max_images", fallback=2)
    if limit <= 0:
        return []
    edge = CONFIG.getint("ai", "image_max_edge", fallback=media.DEFAULT_EDGE)

    hashes: list[str] = []
    for _author, content, _ts, _is_bot in fresh:
        for h in IMG_HASH_RE.findall(content or ""):
            if h not in hashes:
                hashes.append(h)

    payloads = []
    for h in hashes[-limit:]:
        row = MEMORY.find_image(h)
        if not row:
            continue
        got = media.prepare(Path(row[0]), edge=edge)
        if got:
            payloads.append(got)
    return payloads


def image_embed_text(desc: str, use_when: str = "") -> str:
    """算 embedding 用的文本 = 画面描述 + 适用场合（v0.68）。

    光靠一句画面描述，短句区分度太低：「请我吃顿好的」对「捧着蓝碗干饭」只有 0.42。
    把「什么时候用」也写进去，检索才有东西可匹配。
    """
    d = (desc or "").strip()
    u = (use_when or "").strip()
    return f"{d}；适用：{u}" if u else d


async def store_embedding(h: str, desc: str, use_when: str = ""):
    """把图片描述算成向量存起来（失败就算了，查图时还会懒补）。"""
    model = CONFIG.get("ai", "embedding_model", fallback="").strip()
    text = image_embed_text(desc, use_when)
    if not text or not model:
        return
    vecs = await media.embed_texts(
        [text], CONFIG.get("ai", "base_url").strip(),
        CONFIG.get("ai", "api_key").strip(), model, timeout=8.0,
    )
    if vecs:
        MEMORY.set_image_emb(h, media.pack_vec(vecs[0]))


async def _ensure_embeddings(rows):
    """给还没算向量的图补一批 embedding（10 条一批，接口对批量有上限）。"""
    missing = [(h, image_embed_text(desc, use)) for h, _p, desc, emb, use in rows
               if emb is None and desc]
    if not missing:
        return rows
    model = CONFIG.get("ai", "embedding_model", fallback="").strip()
    if not model:
        return rows
    base = CONFIG.get("ai", "base_url").strip()
    key = CONFIG.get("ai", "api_key").strip()
    done = 0
    for start in range(0, len(missing), 10):
        chunk = missing[start:start + 10]
        vecs = await media.embed_texts([t for _h, t in chunk], base, key, model, timeout=8.0)
        if not vecs or len(vecs) != len(chunk):
            break  # 接口挂了就先这样，剩下的下次懒补
        for (h, _t), v in zip(chunk, vecs):
            MEMORY.set_image_emb(h, media.pack_vec(v))
        done += len(chunk)
    if done:
        log.info("补算图片向量 %s 张", done)
    return MEMORY.images_with_emb()


async def match_image(query: str, exclude=()):
    """按一句场景描述找库里最像的图，返回 (path, desc) 或 None。

    exclude = 这个群最近发过的图（hash 前 8 位），直接排除，避免连着用同一张。
    """
    ex = set(exclude or ())
    rows = [r for r in MEMORY.images_with_emb() if r[0][:8] not in ex]
    if not rows:
        return None
    threshold = CONFIG.getfloat("ai", "image_match_threshold", fallback=0.45)
    model = CONFIG.get("ai", "embedding_model", fallback="").strip()

    if model:
        rows = await _ensure_embeddings(rows)
        vecs = await media.embed_texts(
            [query], CONFIG.get("ai", "base_url").strip(),
            CONFIG.get("ai", "api_key").strip(), model, timeout=6.0,
        )
        if vecs:
            best, best_score = None, -1.0
            for _h, path, desc, emb, _use in rows:
                if not emb:
                    continue
                score = media.cosine(vecs[0], media.unpack_vec(emb))
                if score > best_score:
                    best, best_score = (path, desc), score
            if best and best_score >= threshold:
                return best, best_score
            log.info("按描述找图没找到：%r（最高 %.2f < %.2f）", query, best_score, threshold)
            return None

    # 兜底：字面二元组匹配
    best, best_score = None, -1.0
    for _h, path, desc, _emb, _use in rows:
        score = media.local_score(query, desc or "")
        if score > best_score:
            best, best_score = (path, desc), score
    if best and best_score >= 0.5:
        return best, best_score
    log.info("按描述找图没找到（字面）：%r（最高 %.2f）", query, best_score)
    return None


async def search_images(query: str, limit: int = 5):
    """按描述/情绪搜图库，返回 top-N（含 hash/desc/scope/score）。"""
    limit = max(1, min(int(limit), 20))
    rows = MEMORY.images_with_emb()
    if not rows:
        return []
    meta = {h: (d, s) for h, d, s in MEMORY.image_library(1000)}
    model = CONFIG.get("ai", "embedding_model", fallback="").strip()
    results = []
    if model:
        rows = await _ensure_embeddings(rows)
        vecs = await media.embed_texts(
            [query], CONFIG.get("ai", "base_url").strip(),
            CONFIG.get("ai", "api_key").strip(), model, timeout=8.0,
        )
        if vecs:
            for h, _path, desc, emb, _use in rows:
                if not emb:
                    continue
                score = media.cosine(vecs[0], media.unpack_vec(emb))
                d, s = meta.get(h, (desc, ""))
                results.append({"hash": h, "desc": d or desc or "", "scope": s or "", "score": score})
    if not results:
        for h, _path, desc, _emb, _use in rows:
            d, s = meta.get(h, (desc, ""))
            results.append({
                "hash": h, "desc": d or desc or "", "scope": s or "",
                "score": media.local_score(query, desc or ""),
            })
    results.sort(key=lambda r: r["score"], reverse=True)
    return results[:limit]


async def resolve_image(token: str, exclude=()):
    """`[[img:<8位哈希>]]` 精确找；描述是库里原文就先取那张；都不是才走 embedding 匹配。

    暖场由头会把库里某张图的 desc 原样给模型，模型原样写回来——这时候不该让语义检索
    去猜（2026-11-10 就是猜成了另一张）。返回 (path, desc) 或 None。
    """
    t = token.strip()
    if re.fullmatch(r"[0-9a-f]{8}", t):
        row = MEMORY.find_image(t)
        if row:
            return row[0], row[1]
    exact = MEMORY.find_image_by_desc(t)
    if exact:
        log.info("按描述精确找到图：%r → %s", t, (exact[1] or "")[:24])
        return exact[0], exact[1]
    got = await match_image(t, exclude=exclude)
    if not got:
        return None
    (path, desc), score = got
    log.info("按描述找到图：%r → %s（%.2f）", t, (desc or "")[:24], score)
    return path, desc


def last_spoke_hint(group: str) -> str:
    """告诉模型自己刚才说过什么，避免复读。"""
    last = MEMORY.last_bot_message(group)
    if not last:
        return ""
    ago = int(time.time() - last[1])
    return f"\n你 {ago} 秒前刚说过：「{last[0][:40]}」，这次别再重复那个说法或那个话题。"


def log_brain_decision(decision_id, group, trigger, who, meta, started,
                       reply, error="", extra=None):
    """给私聊/兜底的本地模型调用也记一笔，字段和 DSH 决策对齐。"""
    if DECISIONS is None:
        return
    user_prompt = meta.get("user", "")
    rec = {
        "kind": "decision",
        "id": decision_id,
        "group": group,
        "trigger": trigger,
        "who": who,
        "incoming_msg_id": None,
        "path": "brain",
        "model": meta.get("model") or (BRAIN.model if BRAIN else ""),
        "base_url": meta.get("base_url", ""),
        "instruction": "",
        "prompt": user_prompt,
        "prompt_chars": len(user_prompt),
        "prompt_sha1": hashlib.sha1(user_prompt.encode("utf-8")).hexdigest()
        if user_prompt else "",
        "blocks": {},
        "block_chars": 0,
        "system": meta.get("system", ""),
        "raw_reply": meta.get("raw_reply", ""),
        "reply": reply or "",
        "outcome": "error" if error else ("skip" if not reply else "reply"),
        "leaked": False,
        "error": error[:500],
        "duration_ms": int((time.time() - started) * 1000),
    }
    if extra:
        rec.update(extra)
    DECISIONS.write(rec)


async def ask_dsh(group: str, instruction: str, who: str = "", message=None,
                  with_images: bool = False, trigger: str = "unknown") -> str | None:
    """所有"要不要说话、说什么"都问 DSH。返回 None 表示这次不说话。"""
    if BRIDGE is None:
        LAST_DECISION_OUTCOME[group] = "no_bridge"
        return None
    LAST_DECISION_ID[group] = None
    started = time.time()
    decision_id = f"{time.time_ns()}-{group[:8]}"
    meta: dict = {}
    prompt = ""
    images: list[tuple[str, bytes]] = []
    sid = None

    def record(outcome, raw_text="", reply="", error="", leaked=False, sid=None):
        LAST_DECISION_OUTCOME[group] = outcome
        if DECISIONS is None:
            return
        DECISIONS.write({
            "kind": "decision",
            "id": decision_id,
            "group": group,
            "trigger": trigger,
            "who": who,
            "incoming_msg_id": getattr(message, "id", None) if message else None,
            "path": "dsh",
            "model": "dsh:" + CONFIG.get("dsh", "profile", fallback=""),
            "sid": sid or BRIDGE.sessions.get(group),
            "instruction": instruction,
            "prompt": prompt,
            "prompt_chars": len(prompt),
            "prompt_sha1": hashlib.sha1(prompt.encode("utf-8")).hexdigest() if prompt else "",
            "blocks": meta.get("blocks") or {},
            "block_chars": meta.get("chars", 0),
            "attached_images": len(images),
            "raw_reply": raw_text,
            "reply": reply,
            "outcome": outcome,
            "leaked": leaked,
            "error": error[:500],
            "duration_ms": int((time.time() - started) * 1000),
        })

    key = f"sid:{group}"
    try:
        await maybe_compact(group)   # 窗口到 50 条先压成摘要，再取本轮增量
        fresh = _fresh_rows(group)
        prompt = build_dsh_prompt(group, instruction, who, message, fresh=fresh,
                                  meta=meta)
        images = collect_prompt_images(fresh) if with_images else []
        text = await BRIDGE.prompt(
            group, prompt,
            resume_sid=MEMORY.get_state(key),
            images=images,
        )
        BALANCE_ERRORS.discard(group)
        BALANCE_NOTICED.discard(group)
        # 这一批消息已经进了 DSH 会话，游标才推进；失败不推进，下一轮重发
        LAST_SEEN_ID[group] = PENDING_SEEN.pop(group, LAST_SEEN_ID.get(group, 0))
        sid = BRIDGE.sessions.get(group)
        if sid and MEMORY.get_state(key) != sid:
            MEMORY.set_state(key, sid)
        if images:
            log.info("DSH 带图 %s 张（共 %d 字节）group=%s",
                     len(images), sum(len(d) for _m, d in images), group[:8])
    except Exception as exc:
        PENDING_SEEN.pop(group, None)  # 没送进去，下一轮重发这一批
        balance_error = _is_balance_error(exc)
        if balance_error:
            BALANCE_ERRORS.add(group)
        log.exception("DSH 桥调用失败")
        record("error", error=f"{type(exc).__name__}: {exc}")
        if balance_error:
            await notify_balance(group)
        return None
    sid = BRIDGE.sessions.get(group)
    if not text:
        record("empty", sid=sid)
        return None
    raw_text = text
    text, leaked = strip_meta_leak(text)   # 模型偶尔把"等等/改一下"写进正文
    if leaked:
        log.warning("模型把思考写进正文，已只留最后候选 group=%s: %r",
                    group[:8], text[:80])
    if not text:
        record("empty", raw_text=raw_text, sid=sid, leaked=leaked)
        return None
    if text.strip().upper().startswith("SKIP"):
        record("skip", raw_text=raw_text, reply=text, sid=sid, leaked=leaked)
        return None
    LAST_DECISION_ID[group] = decision_id
    record("reply", raw_text=raw_text, reply=text, sid=sid, leaked=leaked)
    return text


# ---------------- 心跳：群安静时自己起话头 ----------------

async def housekeeping_loop():
    """每天清一次 7 天前的消息（以前只在启动时清）。"""
    while True:
        await asyncio.sleep(12 * 3600)
        try:
            MEMORY.prune(days=7)
            log.info("清理完成：%s", MEMORY.stats())
        except Exception:
            log.exception("清理出错")


HEARTBEAT_INSTRUCTION = (
    "群里冷场了，没人说话。你是负责暖场的那个。"
    "用下面这条由头起一个话头：一句具体的、能接的话——问一句后续、吐槽一句、说个小发现。"
    "不要播报新闻，不要解释材料从哪来。"
    "只发一句，不要自问自答，不要一次发好几条，不要问「在吗」「有人吗」。"
    "由头跟群里最近聊的对不上，宁可输出 SKIP。"
)


SUMMARY_INTERVAL = 1800
SUMMARY_MIN_MESSAGES = 12


def _memory_clip(content: str) -> str:
    """记忆摘要的单条上限。带图消息是「描述｜文字：OCR」，不能再按 160 字截。"""
    text = (content or "").strip()
    return text[:320] if text.startswith("[图:") else text[:160]


async def summarize_group(group: str) -> int:
    """把一批群消息压成 1-3 条事件记忆，存库；失败不推进游标。"""
    if BRAIN is None:
        return 0
    since = float(MEMORY.get_state(f"mem:{group}") or 0)
    rows = MEMORY.messages_after(group, since, limit=80)
    if len(rows) < SUMMARY_MIN_MESSAGES:
        return 0
    lines = []
    for author, content, ts, _ in rows:
        clock = datetime.fromtimestamp(ts).strftime("%H:%M")
        lines.append(f"[{clock}] {author}: {_memory_clip(content)}")
    system = (
        "你是群聊记录员。从下面的群聊里提取 1-3 条值得以后记住的群内事件/约定/变化。\n"
        "每条一句话，只写事实，不评价、不编造，不要 Markdown，不要编号。\n"
        "写清具体对象：涉及哪个项目/扩展/仓库/issue 编号，用原名写出来；"
        "技术问题要写清是什么问题、谁提的、结论是什么（修复/关闭/回复/没下文），"
        "不要只写「Minecraft」「代码修复」「游戏」这种泛称。\n"
        "截图里有明确结论（issue 被修复/关闭、版本号、报错）就写进事件，别只写「发了截图」。\n"
        "群友吐槽识图/回复不算主要事件，除非没有别的事可记。\n"
        "例：A 提的某 VSCode 扩展参数补全 bug，作者用 PR #123 修复并关闭。\n"
        "没有就只输出 NONE。"
    )
    meta = {}
    try:
        text = await BRAIN.complete(
            system, "群聊：\n" + "\n".join(lines),
            temperature=0.2, max_tokens=400, enable_thinking=False,
            thinking="disabled", meta=meta,
        )
    except Exception:
        log.exception("群记忆总结调用失败 group=%s", group[:8])
        return 0
    events = []
    for line in (text or "").splitlines():
        line = line.strip().lstrip("-•* ").strip()
        if not line or line.upper() == "NONE":
            continue
        events.append(line)
    if meta.get("finish_reason") == "length" and events:
        # 被 token 上限截断时最后一行可能是半句，丢掉它，别把断句写进群记忆
        events = events[:-1]
        log.warning("群记忆总结被截断（finish_reason=length），最后一行已丢弃 group=%s",
                    group[:8])
    if len(events) == 1:
        parts = [p.strip() for p in events[0].split("。") if p.strip()]
        if len(parts) > 1:
            events = parts
    for e in events[:3]:
        MEMORY.add_memory(group, e)
    MEMORY.set_state(f"mem:{group}", str(rows[-1][2]))
    return len(events[:3])


async def memory_loop():
    await asyncio.sleep(5)
    while True:
        try:
            for group in MEMORY.known_groups():
                n = await summarize_group(group)
                if n:
                    log.info("群记忆 +%d 条 group=%s", n, group[:8])
        except Exception:
            log.exception("群记忆总结出错")
        await asyncio.sleep(SUMMARY_INTERVAL)


async def knowledge_loop():
    """后台增量抽知识：每 10 分钟看一次，每个群攒够 min_messages 条才调模型。"""
    await asyncio.sleep(90)
    while True:
        try:
            if CONFIG.getboolean("knowledge", "enabled", fallback=True) and KNOWLEDGE is not None:
                min_messages = CONFIG.getint("knowledge", "min_messages", fallback=12)
                for group in MEMORY.known_groups():
                    if group.startswith(("dc:", "debug:")):
                        continue
                    res = await KNOWLEDGE.extract(group, min_messages=min_messages)
                    if res.get("added") or res.get("updated") or res.get("deleted"):
                        log.info("知识库 +%d ~%d -%d group=%s",
                                 res["added"], res["updated"],
                                 res.get("deleted", 0), group[:8])
        except Exception:
            log.exception("知识库后台抽取出错")
        await asyncio.sleep(CONFIG.getint("knowledge", "interval", fallback=600))


def _warm_state(group: str) -> dict:
    raw = MEMORY.get_state(f"warm:{group}")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_warm_state(group: str, st: dict):
    try:
        MEMORY.set_state(f"warm:{group}", json.dumps(st, ensure_ascii=False))
    except Exception:
        log.exception("保存暖场状态失败 group=%s", group[:8])


async def _maybe_warmup(group: str):
    """够条件才暖场：有人在、冷场够久、不烦人、有由头。"""
    if group.startswith("dc:"):
        return  # 私聊不暖场
    now = time.time()
    st = _warm_state(group)
    if now < float(st.get("silent_until", 0) or 0):
        return
    if not MEMORY.group_flag(group, "proactive_ok"):
        return
    if 1 <= datetime.now().hour < 7:
        return

    idle = CONFIG.getint("behavior", "warmup_idle", fallback=1800)
    alive = CONFIG.getint("behavior", "warmup_alive", fallback=21600)
    cooldown = CONFIG.getint("behavior", "warmup_cooldown", fallback=10800)
    daily_max = CONFIG.getint("behavior", "warmup_daily_max", fallback=3)
    miss_stop = CONFIG.getint("behavior", "warmup_miss_stop", fallback=2)
    silent = CONFIG.getint("behavior", "warmup_silent", fallback=86400)

    last_act = MEMORY.last_activity(group)
    if now - last_act < idle:
        return                       # 还有人在说话，不用暖
    if now - last_act > alive:
        return                       # 太久没人，说了也没人看

    # 上一次暖场有没有人接：没人接记一笔，连着两次就歇一天
    pending = st.pop("pending_id", None)
    if pending is not None:
        if MEMORY.has_external_since(group, int(pending), SELF_NAMES):
            st["miss"] = 0
        else:
            st["miss"] = int(st.get("miss", 0) or 0) + 1
            if st["miss"] >= miss_stop:
                st["silent_until"] = now + silent
                st["miss"] = 0
                log.info("暖场连着没人接，静默 %d 小时 group=%s",
                         silent // 3600, group[:8])

    if now < float(st.get("silent_until", 0) or 0):
        _save_warm_state(group, st)
        return
    if now - float(st.get("last_ts", 0) or 0) < cooldown:
        _save_warm_state(group, st)
        return

    today = datetime.now().strftime("%Y-%m-%d")
    if st.get("day") != today:
        st["day"] = today
        st["count"] = 0
    if int(st.get("count", 0) or 0) >= daily_max:
        _save_warm_state(group, st)
        return

    last_bot = MEMORY.last_bot_message(group)
    if last_bot and now - last_bot[1] < 600:
        _save_warm_state(group, st)
        return

    stuff = await material.collect(group, MEMORY)
    if not stuff:
        log.info("暖场：没有合格由头，跳过 group=%s", group[:8])
        st["last_ts"] = now - cooldown + 1800
        _save_warm_state(group, st)
        return

    instruction = (HEARTBEAT_INSTRUCTION + last_spoke_hint(group)
                   + f"\n\n手上的由头：\n{stuff}")
    cut_id = MEMORY.max_id(group)
    text = await ask_dsh(group, instruction, trigger="heartbeat")
    if not text:
        st["last_ts"] = now - cooldown + 1800
        _save_warm_state(group, st)
        log.info("暖场：模型选择不说，半小时后再看 group=%s", group[:8])
        return

    await asyncio.sleep(_typing_delay(text))
    ok = await send_group(group, text, msg_id=None, since_id=cut_id,
                          decision_id=LAST_DECISION_ID.get(group))
    if ok:
        st["last_ts"] = now
        st["count"] = int(st.get("count", 0) or 0) + 1
        st["pending_id"] = MEMORY.max_id(group)
        log.info("暖场发出（今天第 %d 次）group=%s", st["count"], group[:8])
    else:
        st["last_ts"] = now - cooldown + 1800
        log.info("暖场发送失败 group=%s", group[:8])
    _save_warm_state(group, st)


async def heartbeat_loop():
    if not CONFIG.getboolean("behavior", "heartbeat_enabled", fallback=False):
        log.info("暖场已关闭（heartbeat_enabled=false）")
        return
    if CONFIG.get("behavior", "reply_policy", fallback="mention_only") != "full":
        log.info("reply_policy=mention_only，暖场不开口")
        return
    interval = CONFIG.getint("behavior", "heartbeat_interval", fallback=300)
    while True:
        await asyncio.sleep(interval)
        for group in MEMORY.known_groups():
            try:
                async with group_turn_lock(group):
                    await _maybe_warmup(group)
            except Exception:
                log.exception("暖场出错 group=%s", group[:8])



async def start_bridge():
    global BRIDGE
    if not CONFIG.getboolean("dsh", "enabled", fallback=False):
        log.info("DSH 桥未启用")
        return
    bridge = DshBridge(
        CONFIG.get("dsh", "exe", fallback="~/.local/bin/dsh"),
        CONFIG.get("dsh", "profile", fallback="qq"),
        CONFIG.get("dsh", "agent_cwd", fallback="/opt/dsh-bot/agent"),
        CONFIG.get("dsh", "api_key", fallback=""),
    )
    try:
        await bridge.start()
        BRIDGE = bridge
    except Exception:
        log.exception("DSH 桥启动失败，@ 回复走本地模型")


# ---------------- 启动 ----------------

async def main():
    global CONFIG, MEMORY, BRAIN, CLIENT, SEQ_STAGGER, KNOWLEDGE, DECISIONS, ARCHIVE_RECALL, OUTBOUND

    CONFIG = configparser.ConfigParser()
    CONFIG.read(BASE_DIR / "config.ini", encoding="utf-8")
    DECISIONS = DecisionLog(BASE_DIR / "logs" / "decisions.jsonl")
    OUTBOUND = OutboundLog(BASE_DIR / "logs" / "message_events.jsonl")
    if CONFIG.getboolean("recall", "enabled", fallback=True):
        ARCHIVE_RECALL = ArchiveRecall(
            CONFIG.get("recall", "db_path", fallback="~/dsh/inspect/inspect.db"),
            limit=CONFIG.getint("recall", "limit", fallback=5),
            snippet_chars=CONFIG.getint("recall", "snippet_chars", fallback=160),
        )
        log.info("档案馆只读回查：%s", ARCHIVE_RECALL.path)

    appid = CONFIG.get("bot", "appid").strip()
    appsecret = CONFIG.get("bot", "appsecret").strip()
    host = CONFIG.get("bot", "host", fallback="127.0.0.1").strip()
    port = CONFIG.getint("bot", "port", fallback=3704)
    db_path = CONFIG.get("bot", "db_path", fallback=str(BASE_DIR / "data.db"))

    MEMORY = Memory(db_path)
    MEMORY.prune(days=7)
    # 首次启用压缩机制时，窗口从最近 20 条开始，别把几天的旧流水压进摘要
    for _g in MEMORY.known_groups():
        if MEMORY.get_state(f"ctxbase:{_g}") is None:
            MEMORY.set_state(f"ctxbase:{_g}", MEMORY.window_base(_g, keep=CTX_KEEP))
    chat_base, chat_key, chat_model = chat_settings(CONFIG)
    BRAIN = Brain(
        {
            "base_url": chat_base,
            "api_key": chat_key,
            "model": chat_model,
            "temperature": CONFIG.getfloat("ai", "temperature", fallback=0.9),
            "max_tokens": CONFIG.getint("ai", "max_tokens", fallback=260),
            "name": CONFIG.get("bot", "name", fallback="DSH"),
        },
        BASE_DIR / "persona.md",
    )
    kn_model = (CONFIG.get("knowledge", "model", fallback="").strip()
                or CONFIG.get("ai", "vision_model", fallback="").strip()
                or chat_model)
    KNOWLEDGE = knowledge.Knowledge(
        MEMORY,
        base_url=CONFIG.get("ai", "base_url").strip(),
        api_key=CONFIG.get("ai", "api_key").strip(),
        model=kn_model,
        prompt_limit=CONFIG.getint("knowledge", "prompt_limit", fallback=30),
        prompt_max_chars=CONFIG.getint("knowledge", "prompt_max_chars", fallback=2400),
        max_entries=CONFIG.getint("knowledge", "max_entries", fallback=200),
        timeout=CONFIG.getfloat("knowledge", "timeout", fallback=30.0),
    )
    log.info("知识库已就绪 model=%s", kn_model or "-")
    log.info(
        "模型角色：私聊/兜底/摘要=%s @ %s；知识抽取=%s；读图=%s；向量=%s；DSH 主路径 profile=%s",
        chat_model or "-", chat_base or "-", kn_model or "-",
        CONFIG.get("ai", "vision_model", fallback=""),
        CONFIG.get("ai", "embedding_model", fallback=""),
        CONFIG.get("dsh", "profile", fallback=""),
    )

    # botsns 加 ws 后 Intents 默认全 False，webhook 模式也按它过滤；
    # 不显式打开就是「收到包、回调不触发」——消息全被静默丢掉。
    intents = QQIntents()
    intents.get_dc_message = True
    intents.get_group_message = True
    intents.get_group_at_message = True
    intents.join_group = True

    try:
        # botsns 新版把 callback 挪到第三个位置（host/port 改成关键字参数），
        # 且 connect_method 默认成了 "websocket"（用户正在加 ws 支持）。
        # 这里显式声明 webhook，参数全部对上新签名。
        CLIENT = QQClient(
            appid, appsecret, Callbacks(),
            connect_method="webhook",
            intents=intents,
            host=host, port=port,
        )
    except qqexc.ModuleError as exc:
        await report_module_error(exc, "QQClient() 构造")
        raise

    # 新版 botsns 把 FastAPI 的创建挪进了 App.run() 里的 setup_webhook()，
    # 但 /send 等路由必须在 run 之前挂上。先手动建一次，再把 setup_webhook
    # 变成空操作——否则 run() 会重建一个只有 webhook 路由的 app，路由全丢。
    if not hasattr(CLIENT.app, "app"):
        CLIENT.app.setup_webhook()
    CLIENT.app.setup_webhook = lambda: None

    SEQ_STAGGER = SeqStagger(CLIENT)
    log.info("群聊被动回复 msg_seq 错开已就绪")

    # 把 QQ 接口 4xx 的 trace_id 记下来：40054005 要找平台排查，只有 msg_id 不够，
    # 腾讯那边认的是 trace_id（响应头 X-Tps-Trace-Id / body 里的 trace_id）。
    async def _log_qq_trace(resp):
        try:
            if resp.status_code < 400 or "/messages" not in str(resp.request.url):
                return
            tid = (resp.headers.get("X-Tps-Trace-Id")
                   or resp.headers.get("x-tps-trace-id") or "-")
            data = await resp.aread()
            body = (data or b"")[:300].decode("utf-8", "replace")
            log.warning("QQ接口%d trace=%s %s body=%s", resp.status_code, tid,
                        str(resp.request.url).split("/v2/")[-1][:48], body)
        except Exception:
            log.warning("记录 QQ trace 失败", exc_info=True)

    async def _record_qq_send(resp):
        """捞发送成功响应里的出站消息 id；回调出错绝不影响发送。"""
        try:
            if resp.request.method != "POST":
                return
            m = SEND_PATH_RE.match(resp.request.url.path)
            if not m or resp.status_code >= 400:
                return
            await resp.aread()
            try:
                body = resp.json()
            except Exception:
                return
            msg_id = body.get("id")
            if not msg_id or OUTBOUND is None:
                return
            try:
                payload = json.loads(resp.request.content or b"{}")
            except Exception:
                payload = {}
            scope = "group" if m.group(1) == "groups" else "dc"
            msg_type = payload.get("msg_type")
            if msg_type == 2:
                sent_text = (payload.get("markdown") or {}).get("content", "")
                kind = "markdown"
            elif msg_type == 7:
                sent_text = ""
                kind = "image"
            else:
                sent_text = payload.get("content", "")
                kind = "text"
            ctx = CURRENT_SEND.get() or {}
            OUTBOUND.record_send(
                scope=scope, target=m.group(2), msg_id=msg_id,
                text=ctx.get("text") if ctx.get("text") is not None else sent_text,
                kind=ctx.get("kind") or kind,
                origin=ctx.get("origin") or "external",
                decision_id=ctx.get("decision_id"),
                msg_seq=payload.get("msg_seq"),
                incoming_msg_id=payload.get("msg_id"),
                quote_id=(payload.get("message_reference") or {}).get("message_id"),
            )
        except Exception:
            log.debug("记录出站回执失败（继续）", exc_info=True)

    try:
        CLIENT.public.qqapi.event_hooks["response"].append(_log_qq_trace)
        CLIENT.public.qqapi.event_hooks["response"].append(_record_qq_send)
        log.info("QQ 接口 trace 记录已挂上")
    except Exception:
        log.warning("挂 trace 记录失败", exc_info=True)

    send_token = CONFIG.get("send", "token", fallback="").strip()

    @CLIENT.app.app.post("/send")
    async def send_api(request: Request):
        """给 DSH 用的出站口：POST {group, text}，需要 token。"""
        token = request.headers.get("x-token") or request.query_params.get("token")
        if not send_token or token != send_token:
            return {"ok": False, "error": "unauthorized"}
        body = await request.json()
        group = (body.get("group") or "").strip()
        text = (body.get("text") or "").strip()
        image = (body.get("image") or "").strip()   # 图片哈希前 8 位，可单独发图
        if image:
            row = await resolve_image(image)   # 8 位哈希精确找，否则按描述匹配
            if not row:
                return {"ok": False, "error": "image not found"}
            try:
                ok = await send_group_image(group, Path(row[0]))
            except qqexc.ModuleError as exc:
                await report_module_error(exc, "send_api image")
                return {"ok": False, "error": "botsns 库错误（详见日志/私信）",
                        "err_code": getattr(exc, "err_code", None)}
            if ok:
                mark_image_sent(group, Path(row[0]))
            return {"ok": ok, "sent": "image", "desc": row[1]}
        if not group or not text:
            return {"ok": False, "error": "group and text required"}
        ok = await send_group(group, text, msg_id=None)
        return {"ok": ok, **({} if ok else {"error": "send failed"})}

    @CLIENT.app.app.post("/send_dc")
    async def send_dc_api(request: Request):
        """出站私信：POST {openid, text}，需要 token。"""
        token = request.headers.get("x-token") or request.query_params.get("token")
        if not send_token or token != send_token:
            return {"ok": False, "error": "unauthorized"}
        body = await request.json()
        openid = (body.get("openid") or "").strip()
        text = (body.get("text") or "").strip()
        if not openid or not text:
            return {"ok": False, "error": "openid and text required"}
        text, had_src = strip_sources(text)   # 2026-11-03 私信也不带来源/链接
        if had_src:
            log.info("出站私信剥掉搜索来源 %s: %r", openid[:8], text[:60])
            if not text:
                return {"ok": False, "error": "only sources, nothing to send"}
        try:
            sent = await send_dc_text(openid, text)
        except qqexc.ModuleError as exc:
            await report_module_error(exc, "send_dc_api")
            return {"ok": False, "error": "botsns 库错误（详见日志/私信）",
                    "err_code": getattr(exc, "err_code", None)}
        except Exception as exc:
            log.exception("私信发送失败")
            return {"ok": False, "error": str(exc)}
        if not sent:
            return {"ok": False, "error": "empty after color strip"}
        _record_own("dc:" + openid, sent)
        return {"ok": True}

    @CLIENT.app.app.get("/image_scope")
    async def image_scope_list(request: Request):
        """看图库描述 + 适用范围；token 保护。"""
        token = request.headers.get("x-token") or request.query_params.get("token")
        if not send_token or token != send_token:
            return {"ok": False, "error": "unauthorized"}
        rows = MEMORY.image_library(50)
        return {
            "images": [
                {"hash": h[:8], "desc": d, "scope": s}
                for h, d, s in rows
            ]
        }

    @CLIENT.app.app.get("/image_search")
    async def image_search(request: Request):
        """按描述/情绪搜图库：GET /image_search?q=摸鱼&limit=5，token 保护。"""
        token = request.headers.get("x-token") or request.query_params.get("token")
        if not send_token or token != send_token:
            return {"ok": False, "error": "unauthorized"}
        q = (request.query_params.get("q") or "").strip()
        if not q:
            return {"ok": False, "error": "q required"}
        try:
            limit = int(request.query_params.get("limit", "5"))
        except ValueError:
            limit = 5
        results = await search_images(q, limit)
        return {
            "ok": True,
            "query": q,
            "results": [
                {
                    "hash": r["hash"][:8],
                    "desc": r["desc"],
                    "scope": r["scope"],
                    "score": round(r["score"], 3),
                }
                for r in results
            ],
        }

    @CLIENT.app.app.get("/image_sources")
    async def image_sources(request: Request):
        """返回图源登记表；后加的源先存入口，不急着接。"""
        token = request.headers.get("x-token") or request.query_params.get("token")
        if not send_token or token != send_token:
            return {"ok": False, "error": "unauthorized"}
        try:
            sources = json.loads((BASE_DIR / "image_sources.json").read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "sources": sources}

    @CLIENT.app.app.post("/image_scope")
    async def image_scope_set(request: Request):
        """改某张图的适用范围：POST {image, scope}；image 可传 8 位哈希或描述。"""
        token = request.headers.get("x-token") or request.query_params.get("token")
        if not send_token or token != send_token:
            return {"ok": False, "error": "unauthorized"}
        body = await request.json()
        image = (body.get("image") or "").strip()
        scope = (body.get("scope") or "").strip()
        if not image:
            return {"ok": False, "error": "image required"}
        got = await resolve_image(image)
        if not got:
            return {"ok": False, "error": "image not found"}
        row = MEMORY.image_by_path(got[0])
        if not row:
            return {"ok": False, "error": "image record not found"}
        MEMORY.set_image_scope(row[0], scope)
        log.info("图适用范围 %s：%s", row[0][:8], scope[:80])
        return {"ok": True, "hash": row[0][:8], "desc": got[1][:80], "scope": scope}

    @CLIENT.app.app.post("/debug_reply")
    async def debug_reply(request: Request):
        """本地测试口：喂一条消息，返回它会发的话；不往群里发。"""
        token = request.headers.get("x-token") or request.query_params.get("token")
        if not send_token or token != send_token:
            return {"ok": False, "error": "unauthorized"}
        body = await request.json()
        text = (body.get("text") or "").strip()
        task = (body.get("task") or "ambient").strip()
        if not text:
            return {"ok": False, "error": "text required"}
        if BRIDGE is None:
            return {"ok": False, "error": "bridge not ready"}
        if body.get("reset"):
            BRIDGE.sessions.pop("debug:persona", None)
        if task == "addressed":
            instruction = "最后一条是 深海渔民 @ 你，回他一句。"
        else:
            instruction = ("没人 @ 你。能接就接，别太保守；只有完全无关、"
                           "或者说了只会显得多余，才输出 SKIP。")
        prompt = build_dsh_prompt(
            "debug:persona", instruction,
            fresh=[("深海渔民", text, time.time(), False)],
        )
        try:
            reply = await BRIDGE.prompt("debug:persona", prompt)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "reply": reply}

    @CLIENT.app.app.get("/groups")
    async def groups_api():
        return {"groups": MEMORY.active_groups(minutes=60 * 24 * 7)}

    @CLIENT.app.app.middleware("http")
    async def log_webhook_headers(request, call_next):
        # 只为了核对 QQ 到底发不发签名头，确认后可以删
        if request.method == "POST" and request.url.path == "/":
            sig = request.headers.get("x-signature-ed25519")
            ts = request.headers.get("x-signature-timestamp")
            log.info("webhook 头 sig=%s ts=%s ua=%s",
                     (sig[:12] + "…") if sig else "无", ts or "无",
                     request.headers.get("user-agent", "?"))
            log.info("webhook 全部头 client=%s %s", request.client.host if request.client else "?",
                     {k: (v[:24] + "…" if len(v) > 24 else v) for k, v in request.headers.items()})
        return await call_next(request)

    @CLIENT.app.app.get("/health")
    async def health():
        return {"ok": True, "service": "dsh-bot", "time": datetime.now().isoformat(timespec="seconds")}

    @CLIENT.app.app.get("/stats")
    async def stats():
        return MEMORY.stats()

    # webhook 的原文再抄一份：botsns 的模板只带 quote.id/content，
    # 被引用的图片（content 为空）附件在原始包里，靠这个才能补出「谁的图、画了什么」。
    CLIENT.app.app.add_middleware(rawhook.Capture)

    log.info("DSH Bot 启动 appid=%s %s:%s model=%s", appid, host, port, BRAIN.model)
    asyncio.create_task(start_bridge())
    asyncio.create_task(heartbeat_loop())
    asyncio.create_task(memory_loop())
    asyncio.create_task(knowledge_loop())
    asyncio.create_task(housekeeping_loop())
    try:
        await CLIENT.run()
    except qqexc.ModuleError as exc:
        await report_module_error(exc, "CLIENT.run()")
        raise


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
