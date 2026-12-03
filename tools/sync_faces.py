#!/usr/bin/env python3
"""把 botsns 的黄豆表情对照表同步进 dsh-bot/faces.py。

botsns 的 `QQClient/tools/replace_face.py` 里有一张 `descriptions` 字典
（facename → emoji，2026-12-03 是 186 项）。dsh-bot 只抄表、不调它的函数
（原因见 faces.py 头：硬取会 KeyError、不认 faceType=3），所以 botsns 更新后
要手动同步一次：

    /opt/qqbot/venv/bin/python dsh-bot/tools/sync_faces.py --check   # 只看差，退出码 1 表示有差
    /opt/qqbot/venv/bin/python dsh-bot/tools/sync_faces.py           # 重写 faces.py 的 FACES 段

改完要 install + restart dsh-bot 才生效。
"""

import argparse
import ast
import json
import sys
from pathlib import Path

DEFAULT_SOURCE = Path("/opt/qqbot/botsns/QQClient/tools/replace_face.py")
DEFAULT_TARGET = Path(__file__).resolve().parent.parent / "faces.py"
BEGIN = "# >>> FACES BEGIN"
END = "# <<< FACES END"


def read_source(path: Path) -> dict[str, str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "descriptions":
            return ast.literal_eval(node.value)
    raise SystemExit(f"{path} 里没找到 descriptions 字典")


def read_target(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    """读 faces.py 里的 FACES 和手写的 MEANINGS（没有文件就都是空）。"""
    if not path.exists():
        return {}, {}
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            name = getattr(node.targets[0], "id", "")
            if name in ("FACES", "MEANINGS"):
                found[name] = ast.literal_eval(node.value)
    return found.get("FACES", {}), found.get("MEANINGS", {})


def block(mapping: dict[str, str]) -> str:
    return "\n".join(
        f"    {json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)},"
        for k, v in mapping.items()
    )


def diff(old: dict[str, str], new: dict[str, str]):
    added = [(k, new[k]) for k in new if k not in old]
    removed = [(k, old[k]) for k in old if k not in new]
    changed = [(k, old[k], new[k]) for k in new if k in old and old[k] != new[k]]
    return added, removed, changed


def main() -> int:
    ap = argparse.ArgumentParser(description="同步 botsns 的黄豆表情对照表")
    ap.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    ap.add_argument("--target", type=Path, default=DEFAULT_TARGET)
    ap.add_argument("--check", action="store_true", help="只报告差异，不写文件")
    args = ap.parse_args()

    new = read_source(args.source)
    old, meanings = read_target(args.target)
    added, removed, changed = diff(old, new)
    bare = [k for k, v in new.items() if not v and k not in meanings]

    for k, v in added:
        print(f"+ {k} = {v}")
    for k, v in removed:
        print(f"- {k} = {v}")
    for k, before, after in changed:
        print(f"~ {k}: {before} -> {after}")

    if bare:
        print(f"⚠ 这些表情 botsns 是空描述、MEANINGS 里也没有：{bare}")
        print("  模型只看到名字，去 faces.py 的 MEANINGS 里补一句。")

    dirty = bool(added or removed or changed)
    if not dirty:
        print(f"没有差异（{len(new)} 项）")
        return 0
    if args.check:
        print(f"有差异：新增 {len(added)} / 删除 {len(removed)} / 修改 {len(changed)}")
        return 1

    text = args.target.read_text(encoding="utf-8")
    start = text.index(BEGIN)
    end = text.index(END)
    head = text[: start + len(BEGIN)]
    tail = text[end:]
    args.target.write_text(
        f"{head}\nFACES = {{\n{block(new)}\n}}\n{tail}", encoding="utf-8"
    )
    print(f"已写入 {args.target}（{len(new)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
