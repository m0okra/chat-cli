# -*- coding: utf-8 -*-
"""历史回放与会话摘要：继续/切换会话时让人看清当前分支上有什么。

重放的**装配**（哪些记录、什么顺序、统计行文案）只做一次，产物是一串中性 `ReplayItem`：
plain 由 `branch_text()` 渲染成一段文本，TUI 由 `chatcli/tui/transcript.py` 变成条目。
条目化的好处不只是好看：重放出来的消息因此和实时消息一样能被选中、双击复制。
"""

from __future__ import annotations

from dataclasses import dataclass

from . import config, console, presets, render, ui
from .session_info import (
    context_info,
    count_branches,
    prompt_status,
    session_tokens,
)
from .sessions import Session, fmt_iso
from .turn import stats_text


# ---------------------------------------------------------------- 中性结构
#
# 这里只存**原文与已定型的短行**：不存颜色、不预先折行、不合并换行。整形属于渲染方，
# 两边（plain 的 `branch_text`、TUI 的条目）各自按同一套规则做，由等价测试锁死。


@dataclass(frozen=True)
class HeadItem:
    """抬头：标题行 + 分隔线，已经是成品文本（含 ANSI）。"""

    lines: tuple[str, ...]


@dataclass(frozen=True)
class UserItem:
    """一条 user 消息。`content` 是存档原文，不裁剪、不合并空行。"""

    id: str
    content: str


@dataclass(frozen=True)
class AssistantItem:
    """一条 assistant 消息。正文与统计行都是未着色的原文。"""

    id: str
    reasoning: str
    content: str
    stats: str        # 统计行纯文本；空串表示这轮没有可说的
    interrupted: bool


@dataclass(frozen=True)
class ErrorItem:
    """一条 type=error 的记录（调用失败）。"""

    id: str
    text: str


ReplayItem = HeadItem | UserItem | AssistantItem | ErrorItem

# 两种后端共用的两段固定文案：重放里「正文为空」的占位与中断提示。
# 放在这里而不是各自硬编码，否则 TUI 与 plain 的措辞会悄悄分叉。
EMPTY_ANSWER_TEXT = "（空，未进入上下文）"
INTERRUPTED_TEXT = "[已中断] 该轮已从上下文回退，记录仅存档（/tree 可找回）"


def _assistant_item(entry_id: str, message: dict) -> AssistantItem:
    """把一条 assistant 记录整理成 item。

    字数统计用**裁掉尾部换行后**的正文长度，与旧版逐字节一致：存档里常见的尾随 `\\n`
    不该算进「回答了多少字」（原文本身仍然原样留在 `content` 里，供复制用）。
    """
    reasoning = message.get("reasoning") or ""
    content = message.get("content") or ""
    timings = message.get("timings") or {}
    stats = stats_text(
        {
            "elapsed": timings.get("elapsed"),
            "ttft": timings.get("ttft"),
            "reasoning_chars": len(reasoning),
            "answer_chars": len(content.rstrip("\n")),
            "usage": message.get("usage") or {},
        }
    ) or ""
    return AssistantItem(entry_id, reasoning, content, stats, bool(message.get("status")))


def branch_items(session: Session, last: int = 0) -> list[ReplayItem] | None:
    """把当前分支拆成可逐条渲染的中性结构；当前分支还没有消息时返回 None。

    这里刻意**不算 focus**：调用方按 `id` 自己找条目，再决定对齐 `你 > ` 还是 `[回答]`
    （assistant 要先跳过它前面可能存在的 `[思考]`）。
    """
    rows = [
        entry for entry in session.path_entries()
        if entry.get("type") in {"message", "error"}
    ]

    if last > 0:
        rows = rows[-last:]
    if not rows:
        return None

    context_count, context_chars = context_info(session)
    title = "历史记录（当前分支" + (f"，最近 {len(rows)} 条" if last > 0 else "") + "）"
    items: list[ReplayItem] = [
        HeadItem(
            (
                console.colorize(
                    f"{title} · 上下文 {context_count} 条 / {context_chars} 字", console.CYAN
                ),
                console.colorize("─" * 60, console.DIM),
            )
        )
    ]
    for entry in rows:
        entry_id = str(entry.get("id", ""))
        if entry.get("type") == "error":
            items.append(ErrorItem(entry_id, str(entry.get("message") or "")))
            continue
        message = entry.get("message") or {}
        if message.get("role") == "user":
            items.append(UserItem(entry_id, message.get("content") or ""))
            continue
        items.append(_assistant_item(entry_id, message))
    return items


def _turn_parts(item: AssistantItem) -> tuple[list[str], int]:
    """把一条 assistant item 拆成可进转录区的行，并返回 `[回答]` 所在行号。

    思考与回答在显示前合并连续换行（受 `config.MERGE_CONSECUTIVE_NEWLINES` 控制），
    但统计行里的字数仍按存档原文计算。回答行号用于 `/edit` 成功后把视口对准
    真正被改动的正文，而不是它前面的旧思考。
    """
    content = item.content.rstrip("\n")
    lines: list[str] = []
    if item.reasoning and config.SHOW_REASONING:
        lines.append(
            console.colorize("[思考] ", console.YELLOW)
            + console.colorize(render.merge_consecutive_newlines(item.reasoning), console.DIM)
        )
    answer_index = len(lines)
    if content:
        lines.append(
            console.colorize("[回答] ", console.GREEN)
            + render.merge_consecutive_newlines(content)
        )
    else:
        lines.append(
            console.colorize("[回答] ", console.GREEN) + console.colorize(EMPTY_ANSWER_TEXT, console.DIM)
        )
    if item.stats:
        lines.append(console.colorize(item.stats, console.CYAN))
    if item.interrupted:
        lines.append(console.colorize(INTERRUPTED_TEXT, console.RED))
    return lines, answer_index


def branch_text(
    session: Session, last: int = 0, focus_id: str | None = None
) -> tuple[str, int | None] | None:
    """把 `branch_items()` 的结果渲染成 plain 模式的一段文本。

    返回 (文本, focus 行号)；None 表示当前分支还没有消息。focus 行号按**未折行的文本行**
    计算；调用方渲染时用同一套 `wrap()` 逐行累计，就能把某条消息定位到屏幕顶部。
    assistant 的 focus 对准 `[回答]` 行，而不是前面可能保留的旧 `[思考]`。
    """
    items = branch_items(session, last=last)
    if items is None:
        return None

    lines: list[str] = []
    focus_line: int | None = None

    def gap() -> None:
        """消息之间留一个空行。与 TUI 实时排版同一套规则：上一行已经是空的不重复插。"""
        if lines and lines[-1] != "":
            lines.append("")

    for item in items:
        if isinstance(item, HeadItem):
            lines.extend(item.lines)
            continue
        if isinstance(item, ErrorItem):
            if item.id == focus_id:
                focus_line = len(lines)
            lines.append(
                console.colorize("[错误] ", console.RED) + console.colorize(item.text, console.RED)
            )
            lines.append("")
            continue
        gap()
        if isinstance(item, UserItem):
            if item.id == focus_id:
                focus_line = len(lines)
            content = render.merge_consecutive_newlines(item.content.rstrip("\n"))
            lines.append(console.colorize("你 > ", console.GREEN) + content)
            continue
        parts, answer_index = _turn_parts(item)
        if item.id == focus_id:
            focus_line = len(lines) + answer_index
        lines.extend(parts)
        lines.append("")
    return "\n".join(lines), focus_line


def print_transcript(session: Session, last: int = 0) -> None:
    """把当前分支上的历史消息按正常对话的样式回放，用于继续/切换会话时看清上下文。

    正文与思考都按存档全量打印（思考受 config.SHOW_REASONING 控制）；显示前会按
    `config.MERGE_CONSECUTIVE_NEWLINES` 合并连续换行，存档原文不受影响。
    last>0 只回放最近 last 条。
    """
    built = branch_text(session, last=last)
    if built is None:
        ui.current().notice("[历史] 当前分支还没有消息", console.CYAN)
        return
    ui.current().block(built[0])


def print_session_brief(session: Session, is_new: bool) -> None:
    lines: list[str] = []
    if is_new:
        lines.append(
            console.colorize(
                f"会话 新会话 {session.id}（尚未保存） · 提示词存档 {len(session.system_prompt)} 字",
                console.CYAN,
            )
        )
    else:
        name = session.path.name if session.path else "未保存"
        lines.append(
            console.colorize(
                f"会话 {session.id} · {fmt_iso(session.header.get('timestamp'))} · {name}",
                console.CYAN,
            )
        )
        lines.append(
            console.colorize(
                f"提示词 存档 {len(session.system_prompt)} 字 · {prompt_status(session)}",
                console.CYAN,
            )
        )
    lines.append(console.colorize(presets.summary(), console.CYAN))
    ui.current().block("\n".join(lines))


def announce_resumed(session: Session) -> None:
    """继续/切换会话后的开场：会话摘要 + 历史正文。

    运行时状态的恢复（preset 文件 + 思考开关）由调用方先做（`presets.use_for_session`），
    因为失败时应该留在原会话/不启动，而不是先切过去再报错。恢复结果不再单独提一行：
    下面的摘要里已经有一条 `预设 … · 思考 …`，重复三遍会把进场信息撑爆。

    历史正文走 `UI.replay_branch()` 而不直接打 `print_transcript()`：TUI 下要把它变成
    真正的消息条目，否则恢复会话后满屏历史都无法选段、无法双击复制。
    """
    print_session_brief(session, False)
    ui.current().replay_branch(session)


def print_resume_hint(session: Session) -> None:
    """退出时提示如何恢复当前会话。

    只给参数、不给解释器/脚本路径（那取决于用户怎么启动）；会话还没落盘时
    `-s` 必然找不到，所以静默。
    """
    if session.path is None:
        return
    ui.current().notice(
        console.colorize("[继续本会话] ", console.CYAN)
        + console.colorize("在启动参数后加上", console.DIM)
        + console.colorize(f" -s {session.id}", console.CYAN)
    )


def print_session_info(session: Session) -> None:
    context_count, context_chars = context_info(session)
    total_messages = sum(1 for e in session.entries if e.get("type") == "message")
    prompt_tokens, completion_tokens, total_tokens = session_tokens(session)

    lines = [console.colorize("会话信息", console.CYAN)]
    lines.append(f"  id      {session.id}")
    parent_id = session.header.get("parent_session")
    if parent_id:
        lines.append(f"  来自    {parent_id}")
    lines.append(f"  创建    {fmt_iso(session.header.get('timestamp'))}")
    lines.append(f"  文件    {session.path if session.path else '(未保存：还没有消息)'}")
    lines.append(
        f"  预设    {session.model_preset or '(未记录)'} · "
        f"思考 {'开' if session.thinking else '关'}"
    )
    try:
        lines.append(f"  当前    {presets.summary()}")
    except RuntimeError:
        pass
    lines.append(
        f"  消息    {total_messages} 条（上下文 {context_count} 条 / {context_chars} 字）"
        f" · 分支 {count_branches(session)}"
    )
    if prompt_tokens or completion_tokens or total_tokens:
        lines.append(f"  tokens  {prompt_tokens}+{completion_tokens}={total_tokens}")
    lines.append(f"  提示词  存档 {len(session.system_prompt)} 字 · {prompt_status(session)}")
    ui.current().block("\n".join(lines))
