"""QQ markdown 的少量排版：彩色字。

QQ 的 markdown 消息（msg_type=2）支持 LaTeX 扩展，官方文档「Markdown 扩展语法」
里的写法是：

    $\\textcolor{#FF0000}{\\text{都报}}$

模型爱写成各种变体：`\\textcolor{#F00}{都报}`（三位色）、`\\color{red}{...}`、
少写 `$`、或者不带 `\\text{}`。这里统一成 QQ 文档里能渲染的形式：

    $\\textcolor{#RRGGBB}{\\text{内容}}$

几段相邻的颜色会合并进一对 `$...$`（QQ 的示例就是一对 `$` 里串多个
`\\textcolor`），避免 `$$` 被当成块公式。颜色写坏、内容里带 LaTeX 特殊字符、
或者 `$...$` 外面还套着别的公式时，就放弃上色、只保留文字——宁可没颜色，
也不要把原始 LaTeX 发进群里。

单独成模块是为了能脱离 main.py 单测（main.py 一 import 就连 botsns、开生产库）。
"""

import re

# QQ 文档演示过颜色名；模型要是用了名字，一并换成 HEX，输出口径统一。
_COLOR_NAMES = {
    "red": "#FF0000",
    "green": "#00AA00",
    "blue": "#0000FF",
    "black": "#000000",
    "white": "#FFFFFF",
    "yellow": "#FFD700",
    "orange": "#FF8C00",
    "purple": "#800080",
    "pink": "#FF8FAB",
    "gray": "#808080",
    "grey": "#808080",
    "brown": "#8B4513",
    "cyan": "#00FFFF",
    "magenta": "#FF00FF",
}

# 颜色属性最多 40 字，够放下 #RRGGBB / 颜色名；命中的 `$` 也算进 token，收尾的 `$` 另外吃。
_CMD = re.compile(r"\$?\s*\\(?:textcolor|color)\s*\{\s*([^{}]{0,40}?)\s*\}\s*\{")
_TEXT_ARG = re.compile(r"^\\text\s*\{([^{}]*)\}$", re.S)
_HEX3 = re.compile(r"^[0-9a-fA-F]{3}$")
_HEX6 = re.compile(r"^[0-9a-fA-F]{6}$")


def _norm_color(raw: str) -> str | None:
    """#F00 / #ff0000 / red → #RRGGBB；不认识就返回 None。"""
    s = (raw or "").strip()
    low = s.lower()
    if low in _COLOR_NAMES:
        return _COLOR_NAMES[low]
    if s.startswith("#"):
        s = s[1:]
    if _HEX3.fullmatch(s):
        s = "".join(c * 2 for c in s)
    if _HEX6.fullmatch(s):
        return "#" + s.upper()
    return None


def _take_group(text: str, open_idx: int) -> tuple[str | None, int]:
    """从 `{` 开始取平衡花括号里的内容；不闭合返回 (None, 文本长度)。"""
    depth = 0
    for i in range(open_idx, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1:i], i + 1
    return None, len(text)


def _unwrap(content: str) -> str:
    """`\\text{都报}` → `都报`；别的内容原样。"""
    body = (content or "").strip()
    m = _TEXT_ARG.fullmatch(body)
    return m.group(1) if m else body


def _colorable(body: str) -> bool:
    """内容里不能有会破坏 `\\text{}` / `$...$` 的字符（含换行和分条标记）。"""
    return bool(body) and not any(ch in body for ch in "\\{}$%&#_^~\n\r<>")


def _parse(text: str) -> list[tuple]:
    """切成 [("text", 原文) | ("color", #HEX, 内容)]。"""
    items: list[tuple] = []
    pos = 0
    while pos < len(text):
        m = _CMD.search(text, pos)
        if not m:
            items.append(("text", text[pos:]))
            break
        if m.start() > pos:
            items.append(("text", text[pos:m.start()]))
        content, end = _take_group(text, m.end() - 1)
        if content is None:
            # 花括号没闭合：丢掉命令，剩下的全当正文，别把原始 LaTeX 发出去
            items.append(("text", text[m.end():]))
            break
        body = _unwrap(content)
        color = _norm_color(m.group(1))
        if color and _colorable(body):
            items.append(("color", color, body))
        elif body:
            items.append(("text", body))
        # 吃掉表达式后面的收尾 `$`；相邻的两段颜色才能并进同一对 `$...$`
        if end < len(text) and text[end] == "$":
            end += 1
        pos = end
    return items


def _render(items: list[tuple]) -> str:
    out: list[str] = []
    i = 0
    while i < len(items):
        if items[i][0] == "text":
            out.append(items[i][1])
            i += 1
            continue
        segs: list[str] = []
        while i < len(items) and items[i][0] == "color":
            _kind, color, body = items[i]
            segs.append(f"\\textcolor{{{color}}}{{\\text{{{body}}}}}")
            i += 1
        out.append("$" + "".join(segs) + "$")
    return "".join(out)


def normalize_colors(text: str) -> tuple[str, int]:
    """规范化彩色字，返回 (新文字, 上色段数)。没有颜色时原样返回。"""
    if not text:
        return text, 0
    items = _parse(text)
    count = sum(1 for item in items if item[0] == "color")
    if not count and not _CMD.search(text):
        return text, 0
    return _render(items), count


def has_color(text: str) -> bool:
    return any(item[0] == "color" for item in _parse(text or ""))


def strip_colors(text: str) -> str:
    """去掉颜色标记、只留文字（给不支持 markdown 的发送路径兜底）。"""
    return "".join(
        item[1] if item[0] == "text" else item[2] for item in _parse(text or "")
    )
