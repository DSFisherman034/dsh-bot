#!/usr/bin/env python3
"""离线回放集：从决策账本/档案馆抽真实轮次，给 1017 和 1214 同一 prompt 跑对照。

不连 QQ、不建 DSH 会话、不发群；直接调模型的 OpenAI 兼容接口。

  # 抽 30 条决策记录（优先用 decision 账本，包含完整 prompt）
  python tools/replay_models.py extract --source decisions --limit 30

  # 用同一批 prompt 跑旧/新模型（只打日志，不碰群）
  python tools/replay_models.py run --preset former,current --limit 10
"""

from __future__ import annotations

import argparse
import asyncio
import configparser
import json
import re
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASES = ROOT / "logs" / "replay_cases.jsonl"
DEFAULT_RESULT = ROOT / "logs" / "replay_result.json"
DECISIONS = ROOT / "logs" / "decisions.jsonl"
INSPECT_DB = ROOT.parent / "inspect" / "inspect.db"
CONFIG_PATH = ROOT / "config.ini"


def _read_jsonl_tail(path: Path, limit: int = 500) -> list[dict]:
    if not path.exists():
        return []
    size = path.stat().st_size
    with path.open("rb") as fh:
        fh.seek(max(0, size - 5 * 1024 * 1024))
        raw = fh.read().decode("utf-8", "replace")
    lines = raw.splitlines()
    if size > 5 * 1024 * 1024:
        lines = lines[1:]
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def load_config(path: Path):
    cfg = configparser.ConfigParser()
    cfg.read(path, encoding="utf-8")
    return cfg


def model_presets(cfg):
    former_base = cfg.get("ai", "base_url", fallback="").strip()
    former_key = cfg.get("ai", "api_key", fallback="").strip()
    former_model = "deepseek-v4.1-flash-1017"
    current_base = cfg.get("chat", "base_url", fallback="https://api.deepseek.com").strip()
    current_model = cfg.get("chat", "model", fallback="deepseek-flash").strip()
    current_key = (cfg.get("chat", "api_key", fallback="") or "").strip() \
        or cfg.get("dsh", "api_key", fallback="").strip()
    return {
        "former": (former_base, former_key, former_model),
        "current": (current_base, current_key, current_model),
    }


def extract_decisions(limit: int, out: Path, path: Path = DECISIONS):
    seen = set()
    cases = []
    for rec in reversed(_read_jsonl_tail(path, max(500, limit * 10))):
        if rec.get("kind") != "decision":
            continue
        prompt = rec.get("prompt") or ""
        if not prompt.strip():
            continue
        key = rec.get("prompt_sha1") or prompt
        if key in seen:
            continue
        seen.add(key)
        cases.append({
            "id": rec.get("id"),
            "source": "decisions",
            "trigger": rec.get("trigger"),
            "path": rec.get("path"),
            "who": rec.get("who"),
            "system": rec.get("system") or "",
            "prompt": prompt,
            "recorded_reply": rec.get("reply") or "",
            "recorded_outcome": rec.get("outcome") or "",
        })
        if len(cases) >= limit:
            break
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as fh:
        for case in cases:
            fh.write(json.dumps(case, ensure_ascii=False) + "\n")
    print(f"抽出 {len(cases)} 条 → {out}")


def extract_inspect(limit: int, out: Path, db_path: Path):
    if not db_path.exists():
        raise SystemExit(f"档案馆数据库不存在：{db_path}")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(turns)")}
        where = "prompt!=''"
        if "group_openid" in cols:
            where += " AND group_openid IS NOT NULL"
        rows = conn.execute(
            "SELECT id,kind,prompt,reply,ts" + (",group_openid" if "group_openid" in cols else "")
            + f" FROM turns WHERE {where} ORDER BY ts DESC LIMIT ?",
            (limit,),
        ).fetchall()
    finally:
        conn.close()
    cases = []
    for r in rows:
        cases.append({
            "id": str(r["id"]),
            "source": "inspect",
            "trigger": r["kind"] or "qq",
            "path": "dsh",
            "who": "",
            "system": "",
            "prompt": r["prompt"] or "",
            "recorded_reply": r["reply"] or "",
            "recorded_outcome": "skip" if (r["reply"] or "").strip().upper().startswith("SKIP") else "reply",
            "group": r["group_openid"] if "group_openid" in rows[0].keys() else None,
        })
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as fh:
        for case in cases:
            fh.write(json.dumps(case, ensure_ascii=False) + "\n")
    print(f"抽出 {len(cases)} 条 → {out}")


def extract_case_system(case) -> str:
    if case.get("system"):
        return case["system"]
    if case.get("path") == "brain":
        return (ROOT / "persona.md").read_text(encoding="utf-8")
    return (ROOT / "agent" / "AGENTS.md").read_text(encoding="utf-8")


async def ask_model(client, base_url, key, model, system, user, max_tokens, temperature):
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "enable_thinking": False,
    }
    r = await client.post(
        base_url.rstrip("/") + "/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json=payload, timeout=120,
    )
    r.raise_for_status()
    data = r.json()
    return data["choices"][0]["message"].get("content") or ""


async def run(cases_path: Path, presets, result_path: Path, limit: int,
              max_tokens: int, temperature: float, concurrency: int):
    import httpx

    cases = []
    for line in cases_path.read_text("utf-8").splitlines():
        if line.strip():
            cases.append(json.loads(line))
    cases = cases[:limit]
    if not cases:
        raise SystemExit("没有回放用例")
    sem = asyncio.Semaphore(max(1, concurrency))
    results = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(150, connect=15)) as client:
        async def one(case, name, cfg):
            base, key, model = cfg
            system = extract_case_system(case)
            async with sem:
                started = time.time()
                try:
                    reply = await ask_model(
                        client, base, key, model, system, case["prompt"],
                        max_tokens, temperature,
                    )
                    err = ""
                except Exception as exc:  # noqa: BLE001
                    reply, err = "", f"{type(exc).__name__}: {exc}"
                return {
                    "case": case.get("id"), "preset": name, "model": model,
                    "trigger": case.get("trigger"), "path": case.get("path"),
                    "recorded_outcome": case.get("recorded_outcome"),
                    "recorded_reply": case.get("recorded_reply"),
                    "reply": reply, "error": err,
                    "ms": int((time.time() - started) * 1000),
                }
        tasks = [one(c, name, cfg) for c in cases for name, cfg in presets]
        for fut in asyncio.as_completed(tasks):
            results.append(await fut)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), "utf-8")
    print(f"跑完 {len(results)} 次 → {result_path}")
    for r in results:
        short = (r["reply"] or r["error"]).replace("\n", " ")[:80]
        print(f"{r['preset']:7} {r['model']:28} {r['case']} {short}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    ex = sub.add_parser("extract")
    ex.add_argument("--source", choices=("decisions", "inspect"), default="decisions")
    ex.add_argument("--limit", type=int, default=30)
    ex.add_argument("--out", type=Path, default=DEFAULT_CASES)
    ex.add_argument("--decisions", type=Path, default=DECISIONS)
    ex.add_argument("--inspect-db", type=Path, default=INSPECT_DB)
    rn = sub.add_parser("run")
    rn.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    rn.add_argument("--preset", default="former,current")
    rn.add_argument("--limit", type=int, default=20)
    rn.add_argument("--max-tokens", type=int, default=120)
    rn.add_argument("--temperature", type=float, default=0.2)
    rn.add_argument("--concurrency", type=int, default=4)
    rn.add_argument("--result", type=Path, default=DEFAULT_RESULT)
    rn.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    cfg = load_config(CONFIG_PATH)
    presets = model_presets(cfg)
    if args.cmd == "extract":
        if args.source == "inspect":
            extract_inspect(args.limit, args.out, args.inspect_db)
        else:
            extract_decisions(args.limit, args.out, args.decisions)
        return
    names = [x.strip() for x in args.preset.split(",") if x.strip()]
    chosen = [(n, presets[n]) for n in names if n in presets]
    if not chosen:
        raise SystemExit("没有可用 preset：" + "，".join(names))
    if args.dry_run:
        cases = [json.loads(l) for l in args.cases.read_text("utf-8").splitlines() if l.strip()]
        print(f"dry-run：{len(cases[:args.limit])} 条用例，preset={names}")
        return
    asyncio.run(run(args.cases, chosen, args.result, args.limit,
                    args.max_tokens, args.temperature, args.concurrency))


if __name__ == "__main__":
    main()
