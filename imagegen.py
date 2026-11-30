"""可选生图：OpenRouter Images API + 生图前的大肥鱼元素检查。

用户 2026-11-30 定：
- 只在对方明确要求画图/生图时才调用，平时不主动生（一张约 1/3 元）。
- 生图前先用 qwen3.7-flash 做语义路由：结合最近对话判断这张图是不是「大肥鱼/小鲸鱼」。
  是的话带参考图 `/home/dsfisherman/dsh/参考图.png`，提示词里固定写「画大肥鱼」，
  模型只给这次的一句话差异点（换绿毛、单脚站立），角色外观以参考图为准。
- 价格原因不写进给模型的提示词，这里也不在 prompt 里提钱。

模块保持无全局状态，方便脱离 main.py 单测。
"""

import base64
import io
import logging
import mimetypes
import os
import re
from pathlib import Path

import httpx

log = logging.getLogger("imagegen")

# 明确要求生图。宁可漏（模型还会自己判断），不要在闲聊里误触发。
#   「帮我画…」「画一张…」「画个…」「生图/生成图/出图」「画大肥鱼」
GEN_REQUEST_RE = re.compile(
    r"(?:帮我|给我|替我|你|能不能|可以|来|整|弄|搞)\s*(?:画|绘)"
    r"|(?:画|绘)\s*(?:一|个|张|幅|副|只|下|点)"
    r"|生图|生成图|出图|做(?:一[张个]?|张|个)?图|整(?:一[张个]?|张|个)?图|来(?:一[张个]?|张|个)?图"
    r"|(?:生成|做|整|弄|搞|画)(?:一|个|张)?(?:大肥鱼|小鲸鱼|鲸鱼娘|表情包|头像|壁纸|插画|海报)"
)

# 参考图缺失时只记日志，不用写死的角色外观补提示词：
# 大肥鱼的长相/配色/服装以参考图为准，生图描述由模型自己写（2026-12-01 用户定）。

_MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def explicit_request(text: str) -> bool:
    """这段文字里有没有明确的「画一张图」请求。"""
    text = text or ""
    if re.search(r"(?:什么是|啥是|什么意思|是什么|怎么用|干嘛的)", text):
        return False   # 「生图是什么」是在问，不是在要
    return bool(GEN_REQUEST_RE.search(text))


def build_prompt(desc: str, related: bool, has_ref: bool) -> str:
    """拼最终生图提示词。

    涉及大肥鱼时固定告诉生图模型「画大肥鱼」，模型只给这次的一句话差异点
    （换绿毛、单脚站立）；不把发色/服装/风格/构图写死在这里。
    """
    desc = (desc or "").strip()
    if not related:
        return desc
    prompt = "画大肥鱼。" + desc
    if has_ref:
        prompt += (
            "\n参考图是大肥鱼的角色设定，按上面的差异点改，不要复刻设定图的排版、文字或多视图；"
            "画成一张独立的新图。"
        )
    return prompt


def load_api_key(cfg) -> str:
    """OpenRouter key：环境变量 > [imagegen] api_key > key_file 里的 OPENROUTER_API_KEY。"""
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if key:
        return key
    key = (cfg.get("imagegen", "api_key", fallback="") or "").strip()
    if key:
        return key
    path = (cfg.get("imagegen", "key_file", fallback="") or "").strip()
    if not path:
        return ""
    try:
        for line in Path(path).expanduser().read_text("utf-8").splitlines():
            line = line.strip()
            if line.startswith("OPENROUTER_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        log.warning("读不到 OpenRouter key 文件：%s", path)
    return ""


def ref_path(cfg) -> Path | None:
    raw = (cfg.get("imagegen", "ref_image", fallback="") or "").strip()
    return Path(raw).expanduser() if raw else None


def _data_url(path: Path) -> str:
    mime = mimetypes.guess_type(str(path))[0] or "image/png"
    data = base64.b64encode(path.read_bytes()).decode()
    return f"data:{mime};base64,{data}"


async def is_dafeiyu(desc: str, context: str, base_url: str, api_key: str,
                     model: str) -> bool:
    """问 qwen3.7-flash：结合最近对话，这次要画的是不是大肥鱼/小鲸鱼。

    只看描述不够：模型可能只写「换绿毛」「单脚站立」这种一句话差异点，
    所以把最近几条对话一起给它做语义判断，不做关键词匹配。
    失败按「不是」处理（不带参考图也要能画，别把整个生图卡死）。
    只输出 YES/NO，enable_thinking=false 省钱也省延迟。
    """
    if not base_url or not api_key:
        return False
    system = "你只做画面分类，只输出 YES 或 NO，不解释。"
    user = (
        "下面是群里最近的对话，以及这次要画的图。判断这张图是不是要画"
        "「大肥鱼/小鲸鱼」这个角色：\n"
        "- 她是一个蓝白配色、圆滚滚的鲸鱼娘，蓝色长发、鲸鱼尾巴、头顶呆毛；\n"
        "- 画她本人、她的动作/表情/换装/改色，都算；\n"
        "- 只是普通鱼、鲸鱼、海鲜、水族箱、鱼形玩偶，或者画的是别的东西，不算。\n"
        "- 这是 QQ 群，群里的 bot 就是「小鲸鱼」，群友平时也叫她「大肥鱼」；\n"
        "  群友说「画个鱼」「画个绿毛鱼」这种，可能是在说她，结合对话判断。\n"
        "先看「这次的图」，再结合对话判断它在说谁；拿不准就 NO。只输出 YES 或 NO。\n\n"
        "最近的对话：\n" + ((context or "").strip()[-1500:] or "（无）") + "\n\n"
        "这次的图：" + (desc or "")
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.0,
        "max_tokens": 4,
        "enable_thinking": False,
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=8.0)) as http:
            resp = await http.post(f"{base_url.rstrip('/')}/chat/completions",
                                   headers=headers, json=payload)
            resp.raise_for_status()
            msg = (resp.json().get("choices") or [{}])[0].get("message") or {}
            out = (msg.get("content") or "").strip().upper()
        return out.startswith("YES") or out.startswith("是") or out.startswith("TRUE")
    except Exception as exc:
        log.warning("大肥鱼检查失败（按不是处理）：%s", exc)
        return False


def parse_image_payload(payload: dict) -> tuple[bytes | None, str, str | None, float | None]:
    """从 Images API 响应里取第一张图：返回 (bytes, mime, url, cost)。

    b64_json 优先；只有 url 时把 url 也返回，由调用方下载。
    """
    item = ((payload or {}).get("data") or [{}])[0] or {}
    mime = item.get("media_type") or "image/png"
    cost = ((payload or {}).get("usage") or {}).get("cost")
    b64 = item.get("b64_json")
    if b64:
        try:
            return base64.b64decode(b64), mime, None, cost
        except Exception:
            log.warning("生图返回的 base64 解不开")
            return None, mime, None, cost
    return None, mime, item.get("url"), cost


async def generate(desc: str, cfg, ai_base_url: str, ai_api_key: str,
                   ai_model: str, context: str = "") -> dict:
    """走 OpenRouter /images 生图。

    返回 {data, mime, related, used_ref, cost}；失败抛异常。
    """
    key = load_api_key(cfg)
    if not key:
        raise RuntimeError("没有 OpenRouter key（[imagegen] api_key / key_file）")

    prompt = (desc or "").strip()
    if not prompt:
        raise RuntimeError("生图描述为空")

    related = await is_dafeiyu(prompt, context, ai_base_url, ai_api_key, ai_model)
    refs = []
    used_ref = False
    ref = ref_path(cfg)
    if related and ref and ref.exists():
        try:
            refs.append({"type": "image_url", "image_url": {"url": _data_url(ref)}})
            used_ref = True
            log.info("生图带大肥鱼参考图：%s", ref)
        except Exception:
            log.warning("读参考图失败，纯文生图：%s", ref, exc_info=True)
    elif related:
        log.warning("这是大肥鱼生图，但参考图不存在：%s（纯文生图，不补写死的外观）", ref)

    prompt = build_prompt(prompt, related, used_ref)

    payload = {
        "model": (cfg.get("imagegen", "model",
                          fallback="openai/gpt-image-2.6-sunburst") or "").strip(),
        "prompt": prompt,
        "response_format": "b64_json",
    }
    aspect = (cfg.get("imagegen", "aspect_ratio", fallback="") or "").strip()
    if aspect and aspect.lower() != "auto":
        payload["aspect_ratio"] = aspect
    quality = (cfg.get("imagegen", "quality", fallback="") or "").strip()
    if quality and quality.lower() != "auto":
        payload["quality"] = quality
    if refs:
        payload["input_references"] = refs

    url = (cfg.get("imagegen", "base_url",
                   fallback="https://openrouter.ai/api/v1") or "").strip()
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    timeout = cfg.getfloat("imagegen", "timeout", fallback=180.0)
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=15.0)) as http:
        resp = await http.post(f"{url.rstrip('/')}/images", headers=headers, json=payload)
        if resp.status_code != 200:
            raise RuntimeError(f"OpenRouter HTTP {resp.status_code}: {resp.text[:300]}")
        body = resp.json()
        usage = body.get("usage") or {}
        data, mime, img_url, cost = parse_image_payload(body)
        if not data and img_url:
            got = await http.get(img_url, timeout=60.0)
            got.raise_for_status()
            data = got.content
            mime = got.headers.get("content-type", mime).split(";")[0]
        if not data:
            raise RuntimeError("OpenRouter 没返回图片：" + str(body)[:300])
    if cost is None:
        log.info("生图完成 mime=%s bytes=%d related=%s ref=%s tokens=%s/%s",
                 mime, len(data), related, used_ref,
                 usage.get("prompt_tokens"), usage.get("completion_tokens"))
    else:
        log.info("生图完成 mime=%s bytes=%d related=%s ref=%s tokens=%s/%s cost=$%.4f",
                 mime, len(data), related, used_ref,
                 usage.get("prompt_tokens"), usage.get("completion_tokens"),
                 float(cost))
    return {
        "data": data,
        "mime": mime,
        "related": related,
        "used_ref": used_ref,
        "cost": cost,
        "usage": usage,
    }


def ext_for_mime(mime: str) -> str:
    return _MIME_EXT.get((mime or "").lower(), ".png")


def compress_for_chat(data: bytes, max_bytes: int = 600_000,
                      max_edge: int = 1536, quality: int = 85):
    """生成图太大就压成 JPEG，返回 (bytes, mime)；不用压就返回 None。

    QQ 抓公网图发群有约 10 秒超时（40034003 富媒体文件上传超时）：
    1.6MB 的 PNG 实测 6–10 秒，偶尔就卡死；压到 ~200KB 只要 2–3 秒。
    透明图铺白底，避免 JPEG 黑底。
    """
    if len(data) <= max_bytes:
        return None
    try:
        from PIL import Image
    except Exception:
        log.warning("没装 Pillow，生成图不压缩")
        return None
    try:
        im = Image.open(io.BytesIO(data))
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        im.thumbnail((max_edge, max_edge), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, "JPEG", quality=quality, optimize=True)
        return out.getvalue(), "image/jpeg"
    except Exception:
        log.warning("压缩生成图失败，按原图发", exc_info=True)
        return None

