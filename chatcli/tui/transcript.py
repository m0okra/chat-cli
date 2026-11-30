# -*- coding: utf-8 -*-
"""转录区：消息条目模型 + 按宽度重排 + 增量重建。

## 为什么不是"一个 list[str] 攒到底"

滚动和 resize 都要求"整段文本按当前宽度重排"。如果每帧把所有消息重排一遍，一部长对话
会直接把帧率打死；如果只存**已经换好行**的字符串，resize 之后换行位置就永远错了。

所以按"条目"缓存：每条消息记住自己 `(width, lines)`。宽度不变时 `render()` 直接返回
上次的结果；流式只有最后一条会变，重建也只从最后一条开始，前面全部复用。

## 三种条目

- `MessageEntry`  用户/助手消息。可原地追加（流式），带思考内容与"生成中"光标
- `BlockEntry`    一次性多行块（/help、/params、/system、历史回放）。存**原始串**，
                  渲染时才折行，所以 resize 后依然正确
- `NoticeEntry`   单行提示（导出成功、报错、中断），一行内折行

## 消息之间的空行

开一条新消息时，如果上一行还不是空的，就先插一个空行（见 `Transcript._needs_gap`）。
**只对消息生效**：统计行（`  · 4.1s | …`）、`[已中断]` / `[错误]` 这些 notice 必须紧贴
它所属的那一轮，给它们也插空行会把一轮对话拆成互不相干的段落。空行算进该条目的
span，所以 resize 时跟着重建、也能被鼠标选区选中并复制。

`[思考]` 与 `[回答]` 之间**不插空行**：它们是同一次输入的两个产物，隔开就像两段话了。

## 连续换行

消息渲染前会把每个字段（用户正文、思考、回答）里连续的 `\n` 收缩成一个。这是纯显示层
变换：受 `config.MERGE_CONSECUTIVE_NEWLINES` 控制（默认开，关掉则与旧行为逐字节一致），
会话存档、`/export` 和发给模型的上下文都保留原文。

## 可复制的段落

双击复制要拿**原文**，而不是屏上的样子（不 merge、不折行、不带 ANSI、不带 `▍`）。所以
`MessageEntry` 保留 `reasoning` / `answer` 两份原文，并在渲染时记下思考段占了几行：
`copy_segment(offset)` 就能回答「这一行属于思考还是回答」，只给出那一段的原文。
问题不算在消息里：空行、`BlockEntry`、`NoticeEntry` 一律不可复制。

## 重放也是条目

`replay_entries()` 把 `chatcli.transcript.branch_items()` 的中性结构变成条目：user 与
assistant 正文变 `MessageEntry`，统计行 / `[已中断]` 变 `NoticeEntry`，`[错误]` 变带尾随
空行的彩色块（错误行在旧排版里是「不前置空行、只后置一个」）。这样 `/resume`、启动时
`-s` 恢复、`/tree` 切分支之后的历史，和刚聊出来的消息享有同样的选中与双击复制能力
（以前整段历史是一个 `BlockEntry`）。

## 与 plain 模式的对应关系

plain 后端把这些直接 `print` 出去；TUI 后端画在屏幕上。**同一条调用**在两种后端下
语义一致，这是 `ui.py` 那层抽象的全部意义。
"""

from __future__ import annotations

from dataclasses import dataclass

from .. import config, console, render
from ..transcript import (
    EMPTY_ANSWER_TEXT,
    INTERRUPTED_TEXT,
    ErrorItem,
    HeadItem,
    ReplayItem,
    UserItem,
)
from .text import RESET, strip_ansi, wrap

STREAM_CURSOR = "▍"


class Entry:
    """转录区的一行/一段。子类只需实现 `_render`。

    `gap_before` 表示「渲染时如果上一行不是空的，就先补一个空行」：消息条目恒为 True，
    notice / block 一律不前置空行（统计行必须紧贴它描述的那条回答）。
    空行算进本条目的 span，所以 resize 时跟着重建、也能被鼠标选区选中并复制。
    """

    gap_before = False

    def __init__(self) -> None:
        self._cache_width: int | None = None
        self._cache_lines: list[str] | None = None

    def invalidate(self) -> None:
        self._cache_lines = None
        self._cache_width = None

    def render(self, width: int) -> list[str]:
        if self._cache_lines is not None and self._cache_width == width:
            return self._cache_lines
        lines = self._render(max(1, width))
        self._cache_width = width
        self._cache_lines = lines
        return lines

    def _render(self, width: int) -> list[str]:  # pragma: no cover - 抽象
        raise NotImplementedError

    def copy_segment(self, offset: int, width: int) -> tuple[str, str] | None:
        """按条目内行号（不含前插的空行）取 (段名, 原文)。不可复制的条目返回 None。"""
        return None

    def part_offset(self, part: str, width: int) -> int | None:
        """某段第一行在条目内的偏移；这段没显示（或不属于本条目）则 None。"""
        return None


class MessageEntry(Entry):
    """一条对话消息。流式期间反复 `append()`。

    `placeholder` 给重放里「正文为空」的 assistant 用：屏上画 `[回答] （空，未进入上下文）`，
    但复制拿到的仍是空串——那行字不是原文。`trim_trailing` 也只在重放时打开：重放是
    「显示存档」，与 plain 回放的 `rstrip("\\n")` 一致；复制依然取原文，不裁。
    """

    gap_before = True

    def __init__(
        self,
        role: str,
        *,
        placeholder: str | None = None,
        trim_trailing: bool = False,
    ) -> None:
        super().__init__()
        self.role = role
        self.reasoning: list[str] = []
        self.answer: list[str] = []
        self.streaming = True
        self.placeholder = placeholder
        self.trim_trailing = trim_trailing
        self._reasoning_height = 0   # 渲染时填充：思考段占了几行

    # -- 内容 ----------------------------------------------------------
    def append(self, text: str, reasoning: bool = False) -> None:
        if not text:
            return
        (self.reasoning if reasoning else self.answer).append(text)
        self.invalidate()

    def finish(self) -> None:
        if not self.streaming:
            return
        self.streaming = False
        self.invalidate()

    @property
    def text(self) -> str:
        return "".join(self.answer)

    def _render(self, width: int) -> list[str]:
        prefix = console.colorize("你 > ", console.GREEN) if self.role == "user" else console.colorize("[回答] ", console.GREEN)
        body = "".join(self.answer)
        if self.trim_trailing:
            body = body.rstrip("\n")
        body = render.merge_consecutive_newlines(body)
        if not body and self.placeholder is not None:
            lines = wrap(prefix + console.colorize(self.placeholder, console.DIM), width)
        else:
            if self.streaming and self.role != "user":
                body += STREAM_CURSOR
            lines = wrap(prefix + body, width)

        reasoning = "".join(self.reasoning)
        self._reasoning_height = 0
        head_lines: list[str] = []
        if reasoning and config.SHOW_REASONING:
            reasoning = render.merge_consecutive_newlines(reasoning)
            head = console.colorize("[思考] ", console.YELLOW) + console.colorize(reasoning, console.DIM)
            # 不额外插空行：思考和回答是同一次输入的两个产物，隔开就成两段话了
            head_lines = wrap(head, width)
            self._reasoning_height = len(head_lines)

        # 还没收到正文就不画空的 `[回答] ▍`：行模式的前缀本来就是惰性打的
        # （`_PlainMessage._answer_started`），两个后端在这里对齐。它还会在
        # “等待”切到“思考”的一瞬间闪一下（思考一到，那行就被挤到下面然后消失），
        # 而这段时间的存活信号已经由输入框上边框的「等待中/思考中」承担。
        # 隐藏思考时同样什么都不画：转圈仍在转，且与行模式行为一致。
        if self.role != "user" and not self.answer and self.placeholder is None:
            return head_lines
        return head_lines + lines

    # -- 复制 ----------------------------------------------------------
    def copy_segment(self, offset: int, width: int) -> tuple[str, str] | None:
        """思考段只给思考、回答段只给回答，都取原文（不 merge、不裁尾、不带 ▍）。"""
        self.render(width)   # 拿到当前宽度下的分段高度
        if offset < 0 or offset >= len(self._cache_lines or []):
            return None
        if offset < self._reasoning_height:
            return "reasoning", "".join(self.reasoning)
        return ("user" if self.role == "user" else "answer"), "".join(self.answer)

    def part_offset(self, part: str, width: int) -> int | None:
        self.render(width)
        if part == "reasoning":
            return 0 if self._reasoning_height > 0 else None
        if part in {"answer", "user"}:
            return self._reasoning_height
        return None


class BlockEntry(Entry):
    """一次性多行块。`text` 可含 ANSI，**不要**预先折行。"""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text

    def _render(self, width: int) -> list[str]:
        return [line + RESET for line in wrap(self.text, width)] or [""]


class NoticeEntry(Entry):
    """一行提示，超宽就折行。"""

    def __init__(self, text: str, color: str = console.DIM) -> None:
        super().__init__()
        self.text = text
        self.color = color

    def _render(self, width: int) -> list[str]:
        return [line + RESET for line in wrap(console.colorize(self.text, self.color), width)] or [""]


class Transcript:
    """条目列表 + 扁平行缓存。

    `_lines` 是全部条目渲染结果的拼接；`_spans[i]` 是第 i 个条目在 `_lines` 里的
    `(start, end, lead)`：`lead` 是前面自动插进去的 0/1 个空行，算在本条目里。
    条目变化时只从它开始重建，前面的行原样复用。
    """

    def __init__(self) -> None:
        self.entries: list[Entry] = []
        self._lines: list[str] = []
        self._spans: list[tuple[int, int, int]] = []
        self._width: int | None = None
        self._dirty_from = 0

    # -- 写入 ----------------------------------------------------------
    def add(self, entry: Entry) -> Entry:
        self.entries.append(entry)
        self._touch(len(self.entries) - 1)
        return entry

    def touch(self, entry: Entry | None = None) -> None:
        """条目内容变了，请重建它之后的行。不传则重建最后一条。"""
        index = len(self.entries) - 1 if entry is None else self.entries.index(entry)
        self._touch(index)

    def _touch(self, index: int) -> None:
        if index < 0:
            return
        self._dirty_from = min(self._dirty_from, index)

    def clear(self) -> None:
        self.entries = []
        self._lines = []
        self._spans = []
        self._dirty_from = 0

    def set_entries(self, entries: list[Entry]) -> None:
        """整块替换条目（编辑模式 Esc 恢复快照用）。重建缓存，不改条目自身缓存。"""
        self.entries = list(entries)
        self._lines = []
        self._spans = []
        self._width = None
        self._dirty_from = 0

    def invalidate_all(self) -> None:
        """全局显示开关变了（`/show-reasoning`）：所有条目的渲染缓存作废、全量重建。

        条目内容（`MessageEntry` 的 reasoning/answer）原样保留，所以关 → 开能把之前
        隐藏的思考原处恢复出来；条目个数与滚动位置不受影响（越界由 `App` 自行夹紧）。
        """
        for entry in self.entries:
            entry.invalidate()
        self._dirty_from = 0

    # -- 读取 ----------------------------------------------------------
    def _ensure(self, width: int) -> None:
        if self._width != width:
            self._width = width
            self._lines = []
            self._spans = []
            self._dirty_from = 0
        if self._dirty_from >= len(self.entries):
            return
        start = self._spans[self._dirty_from][0] if self._dirty_from < len(self._spans) else len(self._lines)
        del self._lines[start:]
        del self._spans[self._dirty_from :]
        for entry in self.entries[self._dirty_from :]:
            begin = len(self._lines)
            lead = 1 if self._needs_gap(entry) else 0
            if lead:
                self._lines.append("")
            self._lines.extend(entry.render(width))
            self._spans.append((begin, len(self._lines), lead))
        self._dirty_from = len(self.entries)

    def _needs_gap(self, entry: Entry) -> bool:
        """这条条目前面要不要空一行。

        由条目自己用 `gap_before` 声明（消息恒要、notice/block 不要），渲染器不靠 `isinstance`
        猜。“上一行已经是空的”就不重复插：头部块本来就自带一个空行，而回放文本每条回答
        后面已经有一个空行。

        空行归入新条目的 span（而不是上一条的）：这样重建时从这条目开始删，空行跟着走。
        """
        if not entry.gap_before or not self._lines:
            return False
        return bool(strip_ansi(self._lines[-1]).strip())

    def height(self, width: int) -> int:
        self._ensure(width)
        return len(self._lines)

    def window(self, width: int, top: int, count: int) -> list[str]:
        """取 [top, top+count) 这些行。只有这一段会被真正画出来。"""
        self._ensure(width)
        if count <= 0:
            return []
        start = max(0, min(top, len(self._lines)))
        return self._lines[start : start + count]

    def all_lines(self, width: int) -> list[str]:
        """整段文本（退出时写回主屏、复制全篇时用）。"""
        self._ensure(width)
        return list(self._lines)

    # -- 按行定段 ------------------------------------------------------
    def copy_at(self, line: int, width: int) -> tuple[str, str] | None:
        """绝对行号 → (段名, 原文)；落在空行/块/提示上返回 None。"""
        self._ensure(width)
        for index, (begin, end, lead) in enumerate(self._spans):
            if begin <= line < end:
                return self.entries[index].copy_segment(line - begin - lead, width)
        return None

    def line_of_part(self, entry: Entry, part: str, width: int) -> int | None:
        """某条目某段第一行的绝对行号（重放后把视口对准 `[回答]` 用）。"""
        self._ensure(width)
        try:
            index = self.entries.index(entry)
        except ValueError:
            return None
        offset = entry.part_offset(part, width)
        if offset is None:
            return None
        begin, _end, lead = self._spans[index]
        return begin + lead + offset


# ---------------------------------------------------------------- 重放


@dataclass(frozen=True)
class ReplayView:
    """重放产物：要进转录区的条目 + 按消息 id 定位的锚点。"""

    entries: list[Entry]
    anchors: dict[str, tuple[Entry, str]]   # id → (条目, 段名：user / answer)


def replay_entries(items: list[ReplayItem]) -> ReplayView:
    """把 `chatcli.transcript.branch_items()` 的中性结构变成转录区条目。

    为什么不让重放继续当一个大 `BlockEntry`：那样恢复会话后满屏历史都无法选段、无法双击
    复制。条目化之后，历史消息与刚聊出来的消息走同一套渲染与命中路径。

    只有 user / 思考 / 回答 是可复制的段：统计行、`[已中断]`、`[错误]` 是提示，双击不回应。
    """
    entries: list[Entry] = []
    anchors: dict[str, tuple[Entry, str]] = {}
    previous_was_assistant = False
    for item in items:
        if isinstance(item, HeadItem):
            entries.append(BlockEntry("\n".join(item.lines)))
            previous_was_assistant = False
            continue
        if isinstance(item, ErrorItem):
            # 旧排版里错误行**不前置**空行、只后置一个（`gap()` 只服务消息）。而 assistant
            # 回放在旧排版里是以空行收尾的，条目世界把空行改成了「加在下一条头上」，那条
            # 空行就丢了 —— 所以紧跟 assistant 的错误行得自己补回来。紧跟错误的不用补，
            # 上一条错误已经带了一个。
            lead = "\n" if previous_was_assistant else ""
            entries.append(
                BlockEntry(f"{lead}{console.colorize(f'[错误] {item.text}', console.RED)}\n")
            )
            previous_was_assistant = False
            continue
        if isinstance(item, UserItem):
            entry = MessageEntry("user", trim_trailing=True)
            entry.append(item.content)
            entry.finish()
            entries.append(entry)
            anchors[item.id] = (entry, "user")
            previous_was_assistant = False
            continue
        entry = MessageEntry("assistant", placeholder=EMPTY_ANSWER_TEXT, trim_trailing=True)
        if item.reasoning:
            entry.append(item.reasoning, reasoning=True)
        if item.content:
            entry.append(item.content)
        entry.finish()
        entries.append(entry)
        anchors[item.id] = (entry, "answer")
        if item.stats:
            entries.append(NoticeEntry(item.stats, console.CYAN))
        if item.interrupted:
            entries.append(NoticeEntry(INTERRUPTED_TEXT, console.RED))
        previous_was_assistant = True
    return ReplayView(entries, anchors)
