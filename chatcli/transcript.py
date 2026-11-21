# -*- coding: utf-8 -*-
"""历史回放与会话摘要：继续/切换会话时让人看清当前分支上有什么。"""

from __future__ import annotations

from . import config, console, render, sampling, ui
from .session_info import (
    context_info,
    count_branches,
    last_sampling,
    prompt_status,
    restore_sampling,
    session_tokens,
)
from .sessions import Session, fmt_iso
from .turn import stats_text


def _replayed_turn_parts(message: dict) -> tuple[list[str], int]:
    """把一条 assistant 消息拆成可进转录区的行，并返回 `[回答]` 所在行号。

    思考与回答在显示前合并连续换行（受 `config.MERGE_CONSECUTIVE_NEWLINES` 控制），
    但统计行里的字数仍按存档原文计算。回答行号用于 `/edit` 成功后把视口对准
    真正被改动的正文，而不是它前面的旧思考。
    """
    content = (message.get("content") or "").rstrip("\n")
    reasoning = message.get("reasoning") or ""
    lines: list[str] = []
    if reasoning and config.SHOW_REASONING:
        lines.append(
            console.colorize("[思考] ", console.YELLOW)
            + console.colorize(render.merge_consecutive_newlines(reasoning), console.DIM)
        )
    answer_index = len(lines)
    if content:
        lines.append(
            console.colorize("[回答] ", console.GREEN)
            + render.merge_consecutive_newlines(content)
        )
    else:
        lines.append(
            console.colorize("[回答] ", console.GREEN) + console.colorize("（空，未进入上下文）", console.DIM)
        )
    timings = message.get("timings") or {}
    stats = stats_text(
        {
            "elapsed": timings.get("elapsed"),
            "ttft": timings.get("ttft"),
            "reasoning_chars": len(reasoning),
            "answer_chars": len(content),
            "usage": message.get("usage") or {},
        }
    )
    if stats:
        lines.append(console.colorize(stats, console.CYAN))
    if message.get("status"):
        lines.append(console.colorize("[已中断] 该轮已从上下文回退，记录仅存档（/tree 可找回）", console.RED))
    return lines, answer_index


def _replayed_turn_text(message: dict) -> str:
    """把一条 assistant 消息（含统计行）拼成可直接进转录区的文本。"""
    return "\n".join(_replayed_turn_parts(message)[0])


def _print_replayed_turn(message: dict) -> None:
    """回放一条 assistant 消息（单条）。"""
    ui.current().block(_replayed_turn_text(message))


def branch_text(
    session: Session, last: int = 0, focus_id: str | None = None
) -> tuple[str, int | None] | None:
    """生成当前分支的回放文本，并返回 focus 消息在文本里的行号。

    focus 行号按**未折行的文本行**计算；调用方渲染时用同一套 `wrap()` 逐行累计，
    就能把某条消息定位到屏幕顶部。assistant 的 focus 对准 `[回答]` 行，而不是
    前面可能保留的旧 [`[思考]`]。

    返回 None 表示当前分支还没有消息。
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
    lines = [
        console.colorize(f"{title} · 上下文 {context_count} 条 / {context_chars} 字", console.CYAN),
        console.colorize("─" * 60, console.DIM),
    ]
    focus_line: int | None = None

    def gap() -> None:
        """消息之间留一个空行。与 TUI 实时排版同一套规则：上一行已经是空的不重复插。"""
        if lines and lines[-1] != "":
            lines.append("")

    for entry in rows:
        entry_id = str(entry.get("id", ""))
        if entry.get("type") == "error":
            if entry_id == focus_id:
                focus_line = len(lines)
            body = str(entry.get("message") or "")
            lines.append(console.colorize("[错误] ", console.RED) + console.colorize(body, console.RED))
            lines.append("")
            continue

        message = entry.get("message") or {}
        if message.get("role") == "user":
            content = render.merge_consecutive_newlines(
                (message.get("content") or "").rstrip("\n")
            )
            gap()
            if entry_id == focus_id:
                focus_line = len(lines)
            lines.append(console.colorize("你 > ", console.GREEN) + content)
            continue

        gap()
        parts, answer_index = _replayed_turn_parts(message)
        if entry_id == focus_id:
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


def _sampling_line() -> str:
    return (
        f"预设 {sampling.current_preset()} · 思考 {'开' if sampling.thinking() else '关'} · "
        + sampling.compact_sampling(sampling.active())
    )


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
    lines.append(console.colorize(f"采样 {_sampling_line()}", console.CYAN))
    ui.current().block("\n".join(lines))


def announce_resumed(session: Session) -> None:
    """继续/切换会话后的开场：恢复采样设置、会话摘要、历史正文。"""
    snapshot = restore_sampling(session)
    if snapshot:
        ui.current().notice(f"已恢复上次设置：{_sampling_line()}", console.CYAN)
    print_session_brief(session, False)
    print_transcript(session)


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
    lines.append(f"  协议    {config.PROVIDER} · 模型 {config.MODEL}")
    lines.append(
        f"  消息    {total_messages} 条（上下文 {context_count} 条 / {context_chars} 字）"
        f" · 分支 {count_branches(session)}"
    )
    if prompt_tokens or completion_tokens or total_tokens:
        lines.append(f"  tokens  {prompt_tokens}+{completion_tokens}={total_tokens}")
    lines.append(f"  提示词  存档 {len(session.system_prompt)} 字 · {prompt_status(session)}")

    snapshot = last_sampling(session)
    if snapshot:
        thinking = snapshot.get("thinking", True)
        effective = snapshot.get("effective") or {}
        lines.append(
            f"  上次采样 预设 {snapshot.get('preset')} · 思考 {'开' if thinking else '关'}"
            + (f" · {sampling.compact_sampling(effective)}" if effective else "")
        )
    ui.current().block("\n".join(lines))
