#!/opt/qqbot/venv/bin/python
"""给图库里没有「什么时候发」的表情包补标签（use_when），再重算向量。

背景（2026-12-10）：
    检索池从「scope 非空的 25 张」放开到「所有表情包 84 张」之后，那 59 张
    群友发的图只有画面描述进向量（「一只体型圆润的橘白相间猫咪…」），
    对短 query（「摊手无语」「难绷」）分数只有 0.3-0.5，基本搜不到。
    先让模型按画面写一组「什么时候发」的短词，拼进 embedding 文本，短 query 才连得上。

用法（读写 /opt/dsh-bot/data.db）：
    /opt/qqbot/venv/bin/python dsh-bot/tools/autolabel_stickers.py --dry-run
    /opt/qqbot/venv/bin/python dsh-bot/tools/autolabel_stickers.py --limit 5
    /opt/qqbot/venv/bin/python dsh-bot/tools/autolabel_stickers.py            # 只补空的
    /opt/qqbot/venv/bin/python dsh-bot/tools/autolabel_stickers.py --all      # 全部重打

--dry-run 只打印标签、不写库、不算向量。
"""

import argparse
import asyncio
import configparser
import sys
from pathlib import Path

import httpx

CONFIG_PATH = Path("/opt/dsh-bot/config.ini")
DB = "/opt/dsh-bot/data.db"

# 不适合在群里主动发的（竖中指 / 脏话 / 辱骂），直接 blocked=1，不进检索池。
BLOCKED_HASHES = {
    "e913f758",  # 竖中指 + 真人脸
    "d8730899",  # 虾 +「夹你寄吧」
    "7013c65b",  # 白发动漫 +「臭婊子」
    "d8b645f3",  # 龙头叼烟 +「造谣与辱骂」
    "d0343a42",  # 龙头叼烟 +「攻击与辱骂」
}

PROMPT = """这是 dsh-bot 图库里的表情包。画面描述：{desc}

请写「什么时候该发这张图」：给 4-8 个中文短词，用空格分隔，覆盖它表达的情绪和适用场合。
用群里聊天时会说的话，别写抽象标签；不要编号、不要标点、不要解释。
例子：无语 服了 摆烂 不想说话 离谱
只输出这些词。"""


def load_config():
    cfg = configparser.ConfigParser()
    if not cfg.read(CONFIG_PATH, encoding="utf-8"):
        sys.exit(f"读不到 {CONFIG_PATH}")
    return cfg


async def label_one(client, cfg, desc):
    base = cfg.get("ai", "base_url").strip()
    key = cfg.get("ai", "api_key").strip()
    model = cfg.get("ai", "vision_model", fallback="qwen3.7-flash").strip()
    prompt = PROMPT.format(desc=(desc or "")[:150])
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 120,
        "temperature": 0.3,
    }
    for extra in ({"enable_thinking": False}, {}):
        try:
            resp = await client.post(
                f"{base.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={**payload, **extra},
            )
            if resp.status_code >= 400:
                continue
            msg = resp.json()["choices"][0]["message"]
            text = (msg.get("content") or msg.get("reasoning_content") or "").strip()
            text = " ".join(text.replace("，", " ").replace("、", " ").split())
            return " ".join(text.split()[:8])
        except Exception:
            continue
    return ""


def media_embed_text(desc, use_when):
    """和 main.image_embed_text 保持一致。"""
    d = (desc or "").strip()
    u = (use_when or "").strip()
    return f"{d}；适用：{u}" if u else d


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--all", action="store_true", help="已有 use_when 的也重打")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--db", default=DB)
    args = ap.parse_args()

    cfg = load_config()
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from memory import Memory  # noqa: E402
    import media  # noqa: E402

    mem = Memory(args.db)
    rows = mem.conn.execute(
        "SELECT hash, desc, use_when FROM images"
        " WHERE (kind IS NULL OR kind='表情包') AND COALESCE(blocked,0)=0 ORDER BY ts"
    ).fetchall()
    todo = [r for r in rows if args.all or not (r[2] or "").strip()]
    if args.limit:
        todo = todo[: args.limit]
    print(f"表情包 {len(rows)} 张，要打标 {len(todo)} 张")

    sem = asyncio.Semaphore(args.concurrency)
    results = []

    async def one(h, desc):
        async with sem:
            tags = await label_one(client, cfg, desc)
        print(f"{h[:8]}  {(desc or '')[:26]}…  →  {tags}")
        results.append((h, desc, tags))

    async with httpx.AsyncClient(timeout=40.0) as client:
        await asyncio.gather(*(one(h, d) for h, d, _u in todo))

    if args.dry_run:
        print("dry-run，不写库")
        return

    wrote = blocked = 0
    for h, _d, tags in results:
        if h[:8] in BLOCKED_HASHES:
            mem.set_image_blocked(h)
            blocked += 1
            continue
        if tags:
            mem.set_image_use(h, tags)
            wrote += 1
    print(f"写入 use_when：{wrote}/{len(results)} 张；屏蔽 {blocked} 张")

    # 重算全部表情包的向量（desc + use_when）
    model = cfg.get("ai", "embedding_model", fallback="").strip()
    base = cfg.get("ai", "base_url").strip()
    key = cfg.get("ai", "api_key").strip()
    if not model:
        print("没有 embedding_model，跳过向量")
        return
    allrows = mem.images_with_emb()
    done = 0
    for start in range(0, len(allrows), 10):
        chunk = allrows[start:start + 10]
        texts = [media_embed_text(d, u) for _h, _p, d, _e, u in chunk]
        vecs = await media.embed_texts(texts, base, key, model, timeout=20.0)
        if not vecs or len(vecs) != len(chunk):
            print(f"!! embedding 失败（第 {start} 批），停")
            return
        for (h, _p, _d, _e, _u), v in zip(chunk, vecs):
            mem.set_image_emb(h, media.pack_vec(v))
        done += len(chunk)
        print(f"  向量 {done}/{len(allrows)}")
    print("完成")


if __name__ == "__main__":
    asyncio.run(main())
