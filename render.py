"""把 QQ 的原始消息体渲染成模型能读的文本。

为什么不用 botsns 的 tools：
- `replace_mention` 有 bug（`names[id]` 用了内置函数当 key，必抛 KeyError）；
- `replace_bilibili_ark` 只要内容里有 `jump_url:` 就当成 bilibili 卡片，别的 ark 会被吞掉。

这里的策略：
- @ 渲染成 `@名字(openid)`，保留 id，模型想 @ 谁时可以直接用；
- 引用渲染成 `[引用：…]` 前缀（botsns 已解析成 `message.quote`，120 字截断、折成一行）；
  引用的是图片时 content 为空：新版 botsns 把附件放在 `quote.attachments`，旧版只在原始包里，
  调用方（main.quote_prefix）算好引用块用 `quote_text=` 传进来，这里只负责拼；
- 表情渲染成 `[表情:名字＝🙂]`（对照表在 faces.py，QQ 黄豆表情光看名字看不懂）；
  单独发的「超级表情」（faceType=3）渲染成 `[超级表情:…]`；图片渲染成 `[图片]`；
- ark 只有确认是 bilibili 才去解析，失败或非 bilibili 一律留一个 `[卡片]` 占位，绝不吞内容。
"""

import json
import re
import base64

import httpx

import faces

MENTION_RE = re.compile(r"<@([A-Za-z0-9]{32})>")
# faceType=1 = 内联系统表情；faceType=3 = QQ「超级表情」（单独发的大号动画版，内容同一个），
# 两者都是 faceId + base64 ext，群里两种都见过（「流泪」「干饭」）
FACE_RE = re.compile(r'<faceType=([13]),faceId="(\d+)",ext="([^"]*)">')
IMAGE_MARK = '<faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0=">'
ARK_RE = re.compile(r"jump_url:\s*(\S+)")
BILI_RE = re.compile(r"(bilibili\.com|b23\.tv)")
BV_RE = re.compile(r"https://www\.bilibili\.com/video/([^?]+)\?")
QUOTE_CLIP = 120
# 引用的是图片/文件时 content 是空的：至少让模型知道「他在回复某条消息」，
# 别只看到一句「你强开了吗」就以为在问自己（2026-11-14 08:36 实例）。
QUOTE_MEDIA_PLACEHOLDER = "[引用：一条没有文字的消息（图片/文件之类）]"
# main.quote_prefix 补出来的格式：`[引用：Silverbird 发的图：手机屏幕截图…]`
QUOTE_AUTHOR_RE = re.compile(r"^\[引用：(.{1,40}?) 发的图")


async def render_incoming(message, quote_text: str | None = None) -> str:
    """把一条入站消息渲染成给模型看的文本。

    quote_text：调用方已经算好的引用块（被引用的图片得看原图才知道画了什么，
    botsns 的模板里没有附件，main.py 用 rawhook 补），给了就不再看 message.quote。
    """
    content = message.content or ""

    names = {m.openid: m.username for m in (getattr(message, "mentions", None) or [])}
    content = MENTION_RE.sub(lambda m: f"@{names.get(m.group(1), '某人')}({m.group(1)})", content)

    content = _faces(content)
    content = await _ark(content)

    # 引用（QQ 的「回复」/quote）：botsns 已经把 msg_elements[0] 解析成
    # message.quote.content，但以前只拿它判断"是不是在叫自己"，没进上下文。
    # 结果群里引用着说一句「，」「？」时，模型只看到标点，回「悟不出来」。
    content = content.strip()
    quote = quote_text if quote_text is not None else _render_quote(message, names)
    if quote:
        content = f"{quote} {content}".strip()
    return content


def _render_quote(message, names: dict[str, str]) -> str:
    """把被引用的那条消息压成一行 `[引用：…]`，没有就返回空串。"""
    q = getattr(message, "quote", None)
    if not q:
        return ""
    text = (getattr(q, "content", "") or "").strip()
    if not text:
        # 图片/文件消息的 content 就是空串（图在 msg_elements[0].attachments 里）。
        # 但 quote.id 有值说明确实引用了某条消息——整块丢掉的话，
        # 模型只会看到「你强开了吗」，会把「你」当成自己。
        return QUOTE_MEDIA_PLACEHOLDER if getattr(q, "id", None) else ""
    text = _faces(text)
    text = MENTION_RE.sub(lambda m: f"@{names.get(m.group(1), '某人')}", text)
    text = " ".join(text.split())  # 折成一行，别让引用里的换行拆散转录
    if len(text) > QUOTE_CLIP:
        text = text[:QUOTE_CLIP] + "…"
    return f"[引用：{text}]"


def quoted_author(text: str) -> str:
    """引用块是不是「某人 发的图」，是就返回那个人，不是返回空串。"""
    m = QUOTE_AUTHOR_RE.match((text or "").lstrip())
    return m.group(1).strip() if m else ""


def _faces(content: str) -> str:
    def face(m):
        super_face = m.group(1) == "3"
        try:
            name = json.loads(base64.b64decode(m.group(3)).decode("utf-8"))["text"]
            return faces.render(name, super_face=super_face)
        except Exception:
            return "[超级表情]" if super_face else "[表情]"

    content = FACE_RE.sub(face, content)
    return content.replace(IMAGE_MARK, "[图片]")


async def _ark(content: str) -> str:
    m = ARK_RE.search(content)
    if not m:
        return content

    url = m.group(1)
    head = content[: m.start()].strip()  # jump_url 之前的正文，必须保住

    if not BILI_RE.search(url):
        # 其它类型的 ark：不猜、不解析，只留占位
        return " ".join(x for x in (head, "[卡片]") if x)

    try:
        title, up, dur, view = await _bilibili(url)
        card = f"[bilibili卡片] {title} | up:{up} | {dur}秒 | 播放{view}"
    except Exception:
        card = "[bilibili卡片（解析失败）]"
    return " ".join(x for x in (head, card) if x)


async def _bilibili(url: str):
    headers = {"User-Agent": "Mozilla/5.0"}
    async with httpx.AsyncClient(headers=headers, timeout=8, follow_redirects=True) as client:
        resp = await client.get(url)
        m = BV_RE.search(str(resp.url)) or BV_RE.search(resp.text)
        if not m:
            raise ValueError("拿不到 bvid")
        bvid = m.group(1)
        detail = (await client.get(f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}")).json()
        data = detail["data"]
        return data["title"], data["owner"]["name"], data["duration"], data["stat"]["view"]
