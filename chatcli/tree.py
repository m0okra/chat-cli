# -*- coding: utf-8 -*-
"""会话树：把 id/parentId 结构画成树，并处理 /tree 的编号选择与重发流程。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from . import console
from .session_info import context_info, count_branches
from .sessions import Session, SessionError, node_label


def _entry_sort_key(entry: dict):
    entry_id = str(entry.get("id", ""))
    return int(entry_id) if entry_id.isdigit() else 0


def build_tree(session: Session, user_only: bool = False):
    """返回 (nodes, children, roots)；user_only 时把树折叠成只看 user 消息。"""
    nodes = [e for e in session.entries if e.get("type") in {"message", "error"}]
    nodes.sort(key=_entry_sort_key)

    if not user_only:
        ids = {e["id"] for e in nodes}
        children: dict[str, list[dict]] = defaultdict(list)
        roots: list[dict] = []
        for node in nodes:
            parent = node.get("parentId")
            if parent in ids:
                children[parent].append(node)
            else:
                roots.append(node)
        return nodes, dict(children), roots

    users = [
        e for e in nodes
        if e.get("type") == "message" and (e.get("message") or {}).get("role") == "user"
    ]
    user_ids = {e["id"] for e in users}
    parent_of: dict[str, str | None] = {}
    for user in users:
        parent = user.get("parentId")
        seen: set[str] = set()
        while parent is not None and parent not in user_ids and parent not in seen:
            seen.add(parent)
            ancestor = session.by_id.get(parent)
            parent = ancestor.get("parentId") if ancestor else None
        parent_of[user["id"]] = parent if parent in user_ids else None

    children = defaultdict(list)
    roots = []
    for user in users:
        parent = parent_of[user["id"]]
        if parent is None:
            roots.append(user)
        else:
            children[parent].append(user)
    return users, dict(children), roots


def _format_node(session: Session, entry: dict, active: set[str]) -> str:
    if entry.get("type") == "error":
        mark = "⚠"
        tag = "error"
        text = entry.get("message") or ""
        suffix = ""
        color = console.RED
    else:
        message = entry.get("message") or {}
        role = message.get("role")
        content = message.get("content") or ""
        status = message.get("status")
        if role == "user":
            mark = "●" if entry["id"] in active else "○"
            tag = "user"
            text = content
            suffix = ""
            color = console.CYAN if entry["id"] in active else console.DIM
        elif status == "interrupted":
            mark = "⏸"
            tag = "assistant⏸"
            text = content or "(无内容)"
            suffix = f" · {len(content)} 字"
            color = console.YELLOW
        else:
            mark = "●" if entry["id"] in active else "○"
            tag = "assistant"
            text = content or "(空)"
            suffix = f" · {len(content)} 字"
            total = (message.get("usage") or {}).get("total_tokens")
            if total:
                suffix += f" · {total} tok"
            color = console.CYAN if entry["id"] in active else console.DIM

    line = f"{mark} [{entry['id']}] {console.pad_display(tag, 10)} {console.truncate_display(text, 50)}{suffix}"
    if entry["id"] == session.leaf:
        line += "  ← 当前"
    return console.colorize(line, color)


# ---------------------------------------------------------------- 排布
#
# 缩进只表示分叉：单链原地不动，只有「父节点有多个孩子」才多占一格并画
# ├─ / └─；更上层分叉留下的竖线（gutter）决定下面每一行画不画 │。骨架取自
# pi 的 TreeList，省掉了它「分叉节点的独生子再缩一层」的额外规则。
# 用显式栈而不是递归：长链不再受递归深度限制。


@dataclass
class _Frame:
    """树里的一行：画哪个节点，以及它的缩进与连接符。"""

    entry: dict
    indent: int               # 占几格 3 列宽的前缀
    connector: bool           # 自己画不画 ├─ / └─（父节点有多个孩子时才画）
    is_last: bool             # 在兄弟里是不是最后一个（决定 └─ 还是 ├─）
    gutters: dict[int, bool]  # 更上层分叉留下的竖线：层号 -> 是否继续


def _layout(roots: list[dict], children: dict[str, list[dict]]) -> list[_Frame]:
    multiple_roots = len(roots) > 1
    root_indent = 1 if multiple_roots else 0
    stack: list[_Frame] = [
        _Frame(root, root_indent, multiple_roots, index == len(roots) - 1, {})
        for index, root in enumerate(roots)
    ][::-1]
    rows: list[_Frame] = []
    while stack:
        frame = stack.pop()
        rows.append(frame)
        kids = children.get(frame.entry["id"], [])
        branched = len(kids) > 1
        child_indent = frame.indent + 1 if branched else frame.indent
        child_gutters = frame.gutters
        if frame.connector:
            child_gutters = {**frame.gutters, frame.indent - 1: not frame.is_last}
        for index in range(len(kids) - 1, -1, -1):
            stack.append(
                _Frame(kids[index], child_indent, branched, index == len(kids) - 1, child_gutters)
            )
    return rows


def _prefix(frame: _Frame) -> str:
    """把 indent/connector/gutters 展开成每格 3 列的前缀。"""
    cells: list[str] = []
    connector_cell = frame.indent - 1 if frame.connector else -1
    for level in range(frame.indent):
        if level in frame.gutters:
            cells.append("│" if frame.gutters[level] else " ")
            cells.append("  ")
        elif level == connector_cell:
            cells.append("└" if frame.is_last else "├")
            cells.append("─ ")
        else:
            cells.append("   ")
    return "".join(cells)


def tree_lines(session: Session, user_only: bool = False) -> list[str]:
    """把会话树渲染成文本行（含空起点那一行，不含标题）。

    空起点是真实可选的起点（/tree 0），所以单独画一行；它下面挂着所有根消息，
    有多个根时这些根才画 ├─ / └─。
    """
    _, children, roots = build_tree(session, user_only=user_only)
    active = session.active_ids()

    mark = "●" if session.leaf is None else "○"
    line = f"{mark} [0] {console.pad_display('空起点', 10)}── 仅系统提示词 ──"
    if session.leaf is None:
        line += "  ← 当前"
    lines = [console.colorize(line, console.CYAN if session.leaf is None else console.DIM)]

    for frame in _layout(roots, children):
        prefix = _prefix(frame)
        if prefix:
            prefix = console.colorize(prefix, console.DIM)
        lines.append(prefix + _format_node(session, frame.entry, active))
    return lines


def print_tree(session: Session, user_only: bool = False) -> None:
    context_count, context_chars = context_info(session)
    leaf_label = f"#{session.leaf}" if session.leaf else "空起点"
    title = "会话树" + ("（仅 user 消息）" if user_only else "")
    print(
        console.colorize(
            f"{title} · {count_branches(session)} 个分支 · 当前 {leaf_label} · "
            f"上下文 {context_count} 条 / {context_chars} 字",
            console.CYAN,
        )
    )
    for line in tree_lines(session, user_only=user_only):
        print(line)


def _print_switch(session: Session) -> None:
    count, chars = context_info(session)
    print(console.colorize(f"已切到 {node_label(session.leaf)} · 上下文 {count} 条 / {chars} 字", console.CYAN))


def _begin_user_edit(session: Session, entry: dict, old_leaf: str | None) -> dict | None:
    parent_id = entry.get("parentId")
    try:
        session.set_leaf(parent_id)
    except SessionError as exc:
        print(console.colorize(f"[无法定位] {exc}", console.RED))
        return None
    content = (entry.get("message") or {}).get("content") or ""
    print(console.colorize(f"[重发] #{entry['id']} 原文（定位到 {node_label(parent_id)} 之后）：", console.CYAN))
    print(content)
    print(console.colorize("回车 = 原样重发；输入新内容 = 替换后重发；/cancel = 取消", console.CYAN))
    return {"text": content, "old_leaf": old_leaf}


def _redirect_to_parent(session: Session, entry: dict, old_leaf: str | None) -> dict | None:
    parent_id = entry.get("parentId")
    parent = session.by_id.get(parent_id) if parent_id else None
    if parent is not None and parent.get("type") == "message" and (parent.get("message") or {}).get("role") == "user":
        return _begin_user_edit(session, parent, old_leaf)
    try:
        session.set_leaf(parent_id if parent_id in session.by_id else None)
    except SessionError as exc:
        print(console.colorize(f"[无法定位] {exc}", console.RED))
        return None
    _print_switch(session)
    return None


def _apply_selection(session: Session, raw: str) -> dict | None:
    if not raw.isdigit():
        print(console.colorize(f"[无效编号] {raw}", console.RED))
        return None
    old_leaf = session.leaf
    if raw == "0":
        session.set_leaf(None)
        _print_switch(session)
        return None

    entry = session.by_id.get(raw)
    if entry is None or entry.get("type") not in {"message", "error"}:
        print(console.colorize(f"[未知节点] #{raw}", console.RED))
        return None

    if entry.get("type") == "error":
        print(console.colorize(f"[提示] #{raw} 是错误记录，转入其父 user 节点的重发流程", console.YELLOW))
        return _redirect_to_parent(session, entry, old_leaf)

    message = entry.get("message") or {}
    role = message.get("role")
    status = message.get("status")
    content = message.get("content") or ""
    if role == "assistant" and (status or not content):
        kind = "中断" if status else "空"
        print(console.colorize(f"[提示] #{raw} 是{kind}记录，转入其父 user 节点的重发流程", console.YELLOW))
        return _redirect_to_parent(session, entry, old_leaf)

    if role == "user":
        return _begin_user_edit(session, entry, old_leaf)

    session.set_leaf(entry["id"])
    _print_switch(session)
    return None


def handle_tree(session: Session, arg: str) -> dict | None:
    if arg and arg.lower() not in {"u", "user"}:
        return _apply_selection(session, arg)

    print_tree(session, user_only=bool(arg))
    try:
        choice = input(console.colorize("输入编号切换，回车取消 > ", console.CYAN)).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if not choice:
        return None
    return _apply_selection(session, choice)
