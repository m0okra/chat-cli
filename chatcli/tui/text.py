# -*- coding: utf-8 -*-
"""终端文本的度量与重排：可见宽度、截断、按列切片、按宽度换行。

这些函数必须**忽略 ANSI/OSC/APC 转义**、按"显示列"而不是 `len()` 算宽度，
否则中文一律错位。整个 TUI 的排版正确性都押在这一层上，所以单独成文件、单独测试。

几条约定：

- 东亚宽度 W/F 算 2 列，组合字符（Mn/Me/零宽连接符等）算 0 列，其余算 1 列
  —— 与 `chatcli/console.py` 的老规则一致，只是多处理了 0 宽字符。
- 样式不跨行：每一行渲染完由 `Screen` 统一补 `\\x1b[0m`。`wrap()` 在换行处会**重新
  贴一遍当时的 SGR 前缀**，所以调用方不需要自己拼接。
- 不支持"反向查询某个列对应哪个字符"之外的排版魔法：需要定位光标的组件（编辑器）
  自己在逐字符遍历时记列号。
"""

from __future__ import annotations

import re
import unicodedata

RESET = "\x1b[0m"

# CSI: ESC [ 参数 中间字节 终止字节
# OSC: ESC ] … BEL 或 ST
# DCS/APC/PM/SOS: ESC P|_|^|X … ST
# 其余双字节转义（ESC 加一个字符）
_SEQUENCE = re.compile(
    r"\x1b\[[0-9;:?<=>]*[ -/]*[@-~]"        # CSI
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"    # OSC
    r"|\x1b[P_^X][^\x07\x1b]*(?:\x1b\\|\x07)"  # DCS / APC / PM / SOS（APC 也允许 BEL 结尾）
    r"|\x1b[@-Z\\-_]"                        # 其他单字节转义
)

# SGR 是唯一需要"记住并重放"的序列；其他转义（光标移动等）不会被组件吐出。
_SGR = re.compile(r"\x1b\[[0-9;:]*m")

_ZERO_WIDTH_CATEGORIES = {"Mn", "Me", "Cf"}


def char_width(char: str) -> int:
    """单个字符占几列。"""
    if not char:
        return 0
    if char == "\t":
        return 3  # 与 console.display_width 的老约定一致
    code = ord(char)
    if code < 32 or 0x7F <= code < 0xA0:
        return 0
    if unicodedata.combining(char):
        return 0
    if unicodedata.category(char) in _ZERO_WIDTH_CATEGORIES:
        return 0
    return 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1


def iter_tokens(text: str):
    """把文本切成 ("ansi", 序列) / ("char", 字符) 两种 token，按原序。"""
    pos = 0
    length = len(text)
    while pos < length:
        if text[pos] == "\x1b":
            match = _SEQUENCE.match(text, pos)
            if match:
                yield "ansi", match.group()
                pos = match.end()
                continue
            # 不认识的裸 ESC：当零宽丢弃，免得把后续字符算进宽度
            yield "ansi", text[pos]
            pos += 1
            continue
        yield "char", text[pos]
        pos += 1


def visible_width(text: str) -> int:
    """忽略转义序列后的显示列数。"""
    width = 0
    for kind, value in iter_tokens(text):
        if kind == "char":
            width += char_width(value)
    return width


def strip_ansi(text: str) -> str:
    """去掉所有转义序列，只留可见字符。复制到剪贴板时用。"""
    return "".join(value for kind, value in iter_tokens(text) if kind == "char")


def active_sgr(text: str) -> str:
    """返回这段话结束时**仍然生效**的 SGR 序列（拼回一个前缀）。

    用于“把一行切成几段再拼回去”的场合：切出来的段自己不会闭合样式，直接相邻拼接
    会让左边段的属性（比如 `\\x1b[2m`）漏进右边段，于是浮窗/浮层里的字莫名其妙变深。
    正确做法是：`左段 + RESET + 中段 + RESET + active_sgr(左段) + 右段`。
    """
    active: list[str] = []
    for kind, value in iter_tokens(text):
        if kind != "ansi" or not _SGR.fullmatch(value):
            continue
        if value in ("\x1b[0m", "\x1b[m"):
            active.clear()
        else:
            active.append(value)
    return "".join(active)


def truncate(text: str, width: int, ellipsis: str = "") -> str:
    """按显示列截断，保留沿途的转义序列；末尾补一个复位。

    超宽且给了 `ellipsis` 时，最后一个可见字符换成省略号（占 1 列）。
    """
    if width <= 0:
        return ""
    if visible_width(text) <= width:
        return text

    budget = width - (visible_width(ellipsis) if ellipsis else 0)
    out: list[str] = []
    used = 0
    for kind, value in iter_tokens(text):
        if kind == "ansi":
            if used <= budget:
                out.append(value)
            continue
        char_w = char_width(value)
        if used + char_w > budget:
            break
        out.append(value)
        used += char_w
    if ellipsis:
        out.append(ellipsis)
    return "".join(out) + RESET


def pad(text: str, width: int) -> str:
    """补空格到恰好 width 列（不截断；调用方负责先 truncate）。"""
    return text + " " * max(0, width - visible_width(text))


def slice_cells(text: str, low: int, high: int) -> str:
    """取**与列区间 `[low, high)` 有重叠**的字符（按显示列，包含孨跨边界的双宽字）。

    与 `slice_columns` 的区别（后者严格不越界，用于排版）：这里用的是“重叠”语义。
    为什么：鼠标落在“中”字的右半列时，那个字占的是第 0-1 列，严格判断会把整个字
    排掉，于是“开头的字消失了”。双宽字只要被碰刄一列，就整个算被选中。
    """
    if high <= low:
        return ""
    out: list[str] = []
    column = 0
    for kind, value in iter_tokens(text):
        if kind == "ansi":
            if low <= column < high:
                out.append(value)
            continue
        char_w = char_width(value)
        if column >= high:
            break
        if column + char_w > low:
            out.append(value)
        column += char_w
    return "".join(out)


def slice_columns(text: str, start: int, length: int) -> str:
    """取 [start, start+length) 这些列的内容，保留其中的转义序列。"""
    if length <= 0:
        return ""
    end = start + length
    out: list[str] = []
    column = 0
    for kind, value in iter_tokens(text):
        if kind == "ansi":
            if start <= column < end:
                out.append(value)
            continue
        char_w = char_width(value)
        if column >= end:
            break
        if column >= start and column + char_w <= end:
            out.append(value)
        column += char_w
    return "".join(out)


def cover_columns(text: str, start: int, patch: str) -> str:
    """把 `patch` 盖在 `text` 从第 `start` 列起的区域上，返回整行。

    **`patch` 的起始列恒等于 `start`**：边界上被切开、只露出半格的双宽字整个隐藏成
    空格。早先直接用严格切片拼三段，被丢掉的半格会让 `patch` 整体左移一格——表现
    就是“提示框前面是全角字时位置乱跳”。pi-tui 同样是隐藏而不是挤出格子。

    `patch` 前后各自 RESET 隔断，左边段的样式（比如 DIM 提示）不会漏进 `patch`，
    而 `patch` 之后又用 `active_sgr` 把左边段的样式接回去。
    """
    start = max(0, start)
    patch_width = visible_width(patch)
    if patch_width <= 0:
        return text
    end = start + patch_width
    left = pad(slice_columns(text, 0, start), start)
    right = slice_columns(text, end, max(0, visible_width(text) - end))
    # 右边界上被切开的双宽字：它落在 end 之后的那半格也得留成空格，否则后面整段左移
    lead = straddle_gap(text, end)
    return f"{left}{RESET}{patch}{RESET}{active_sgr(left)}{lead}{right}"


def straddle_gap(text: str, boundary: int) -> str:
    """`boundary` 处被切开、又不想让它显示出来的双宽字，需要补的空格。

    严格切片（`slice_columns`）会把跨边界的双宽字整个丢掉：丢掉的是**整字**，
    但行宽只少了边界之后那半格，于是后面的文字全部左移。谁把一段文本从中间切开、
    再用 `slice_columns` 拼回去，谁就要在这里补空隙（`cover_columns` 与
    `panel.composite` 都是这个用法）。
    """
    column = 0
    for kind, value in iter_tokens(text):
        if kind == "ansi":
            continue
        char_w = char_width(value)
        if column >= boundary:
            return ""
        if column + char_w > boundary:
            return " " * (column + char_w - boundary)
        column += char_w
    return ""


def wrap(text: str, width: int) -> list[str]:
    """按显示列折行。中文逐字断，西文优先在空格处断。

    每行都是“自包含”的：换行处重放当前 SGR 前缀，**且样式跨过原文里的 `\\n` 继续生效**。
    后者很容易漏——按 `\\n` 分段时若每段重新开一份样式状态，第二段就拿不到第一段的
    `\\x1b[2m`，终端会用默认色渲染（“思考内容换行后变成白色”就是这么来的）。
    """
    if width <= 0:
        return [""]
    lines: list[str] = []
    active: list[str] = []  # 跨段延续的 SGR 状态
    for paragraph in text.split("\n"):
        lines.extend(_wrap_one(paragraph, width, active))
    return lines or [""]


def _sync_active(text: str, active: list[str]) -> None:
    """把一段文本里的 SGR 序列叠到 `active` 上（只追踪状态，不产出文本）。"""
    for kind, value in iter_tokens(text):
        if kind != "ansi" or not _SGR.fullmatch(value):
            continue
        if value in ("\x1b[0m", "\x1b[m"):
            active.clear()
        else:
            active.append(value)


def _wrap_one(text: str, width: int, active: list[str]) -> list[str]:
    """折一段（不含 `\\n`）。`active` 进来带着上一段的样式，出去时更新为本段末尾的样式。"""
    prefix = "".join(active)
    if visible_width(text) <= width:
        # 快速路径也必须更新样式状态，否则下一段就拿不到本段的 DIM 等属性
        _sync_active(text, active)
        return [prefix + text] if text else [""]

    lines: list[str] = []
    line: list[str] = [prefix] if prefix else []   # 当前行的 token（含 ANSI）
    used = 0
    has_content = False
    run_start: int | None = None    # 当前连续西文单词在 line 里的起点

    for kind, value in iter_tokens(text):
        if kind == "ansi":
            line.append(value)
            if _SGR.fullmatch(value):
                if value in ("\x1b[0m", "\x1b[m"):
                    active.clear()
                else:
                    active.append(value)
            continue

        has_content = True
        char_w = char_width(value)
        if used + char_w > width and used > 0:
            # 只有“断点刚好落在一个西文单词里”时才回退到词首；中文逐字断。
            # 另外要求断出来的头行不能太短，否则 “[回答] ” 这种前缀会单独成行。
            head_end: int | None = None
            if run_start is not None and value.isascii() and value.isalnum():
                if visible_width("".join(line[:run_start])) >= width // 2:
                    head_end = run_start
            if head_end is None:
                lines.append("".join(line))
                line = ["".join(active)] if active else []
                used = 0
                run_start = None
            else:
                tail = line[head_end:]
                lines.append("".join(line[:head_end]))
                prefix_count = 1 if active else 0
                line = (["".join(active)] if active else []) + tail
                used = visible_width("".join(tail))
                # 尾段以同一个西文单词开头，所以它是新的 run 起点
                run_start = prefix_count if tail else None

        line.append(value)
        used += char_w
        if value.isascii() and value.isalnum():
            if run_start is None:
                run_start = len(line) - 1
        else:
            run_start = None

    if has_content:
        lines.append("".join(line))
    return lines or [""]
