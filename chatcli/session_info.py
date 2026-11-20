# -*- coding: utf-8 -*-
"""对 Session 的只读派生计算：提示词比对、采样恢复、上下文统计、分支数。

这里不打印、不写盘，只把 Session 换算成数字/字典，供 tree/transcript 使用。
"""

from __future__ import annotations

from . import config, sampling
from .sessions import Session, sha256


def prompt_status(session: Session) -> str:
    prompt_file = config.SYSTEM_PROMPT_FILE
    name = prompt_file.name  # -p 可能换成别的文件，文案跟着当前文件走
    try:
        if not prompt_file.is_file():
            return f"{name} 不存在（使用存档版本）"
        current = prompt_file.read_text(encoding="utf-8").strip()
    except OSError:
        return f"{name} 读取失败（使用存档版本）"
    if sha256(current) == session.header.get("system_prompt_sha256"):
        return f"与当前 {name} 一致"
    return f"与当前 {name} 不一致（本会话仍使用存档版本）"


def restore_sampling(session: Session) -> dict | None:
    """从当前分支上最后一条正常 assistant 恢复预设/覆盖/思考开关。"""
    for entry in reversed(session.path_entries()):
        if entry.get("type") != "message":
            continue
        message = entry.get("message") or {}
        if message.get("role") != "assistant" or message.get("status"):
            continue
        snapshot = message.get("sampling")
        if not isinstance(snapshot, dict):
            continue
        return snapshot if sampling.restore(snapshot) else None
    return None


def context_info(session: Session) -> tuple[int, int]:
    messages = session.context_messages()
    return len(messages), sum(len(m.get("content") or "") for m in messages)


def session_tokens(session: Session) -> tuple[int, int, int]:
    prompt_tokens = completion_tokens = total_tokens = 0
    for entry in session.entries:
        if entry.get("type") != "message":
            continue
        message = entry.get("message") or {}
        if message.get("role") != "assistant":
            continue
        usage = message.get("usage") or {}
        prompt_tokens += int(usage.get("prompt_tokens") or 0)
        completion_tokens += int(usage.get("completion_tokens") or 0)
        total_tokens += int(usage.get("total_tokens") or 0)
    return prompt_tokens, completion_tokens, total_tokens


def count_branches(session: Session) -> int:
    messages = [e for e in session.entries if e.get("type") == "message"]
    has_child = {
        e.get("parentId") for e in messages
        if e.get("parentId") is not None
    }
    return sum(1 for e in messages if e["id"] not in has_child)


def last_sampling(session: Session) -> dict | None:
    for entry in reversed(session.path_entries()):
        if entry.get("type") != "message":
            continue
        message = entry.get("message") or {}
        if message.get("role") == "assistant" and not message.get("status"):
            snapshot = message.get("sampling")
            if isinstance(snapshot, dict):
                return snapshot
    return None
