# -*- coding: utf-8 -*-
"""导出当前分支的对话：只留 user/assistant 正文，写成一份 `.md`。

口径与 `Session.context_messages()` 对齐：`status` 中断记录、空回复、`error` 条目
都不出现——它们在 /tree 里也不是可续节点。导出是纯读操作，不写会话、不动 leaf。

版式固定：`[user]` / `[assistant]` 加在每段首行（续行顶格），段间恰一个空行，
文件末尾恰一个换行；落盘用 UTF-8 + `newline="\\n"`，不受 Windows 换行转换影响。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from . import config
from .sessions import Session, SessionError, parse_dt

ROLES = {"user", "assistant"}


def branch_messages(session: Session) -> list[dict]:
    """当前分支上算“对话”的消息，根→叶顺序（与 context_messages 同口径）。"""
    messages: list[dict] = []
    for entry in session.path_entries():
        if entry.get("type") != "message":
            continue
        message = entry.get("message") or {}
        if message.get("status"):
            continue
        if message.get("role") not in ROLES:
            continue
        if not message.get("content"):
            continue
        messages.append(message)
    return messages


def render_messages(messages: list[dict]) -> str:
    """段间恰一空行、段首一个标签、续行顶格、末尾恰一换行；没有消息时返回空串。"""
    if not messages:
        return ""
    body = "\n\n".join(
        f"[{message['role']}] {message['content'].rstrip()}" for message in messages
    )
    return body + "\n"


def render_branch_markdown(session: Session) -> str:
    """当前分支的导出文本（空分支返回空串）。"""
    return render_messages(branch_messages(session))


def _export_stem(session: Session) -> str:
    """文件名主干：优先沿用会话文件；未落盘时按 header 时间戳 + id 生成。"""
    if session.path is not None:
        return session.path.stem
    created = parse_dt(session.header.get("timestamp")) or datetime.now()
    return f"{created.strftime('%Y%m%d-%H%M%S')}_{session.id}"


def write_branch_markdown(session: Session) -> tuple[Path, int]:
    """把当前分支写成 `config.EXPORTS_DIR/<stem>.md`，返回 (路径, 段数)。

    空分支抛 SessionError（不建目录、不落空文件）；写盘失败也折成 SessionError，
    由命令层统一打红字，REPL 不中断。
    """
    messages = branch_messages(session)
    if not messages:
        raise SessionError("当前分支没有消息")

    exports_dir = config.EXPORTS_DIR
    path = exports_dir / f"{_export_stem(session)}.md"
    try:
        exports_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(render_messages(messages), encoding="utf-8", newline="\n")
    except OSError as exc:
        raise SessionError(f"写入 {path} 失败：{exc}") from exc
    return path, len(messages)
