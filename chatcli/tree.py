# -*- coding: utf-8 -*-
"""会话树：把 id/parentId 结构画成树，并处理 /tree 的编号选择与重发流程。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from . import console, ui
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
        mark = "!"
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
            mark = "◌"
            tag = "assistant"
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

    if entry["id"] == session.leaf:
        # 当前节点用圆环标出；行尾不再缀“← 当前”，长会话里那个标记太容易漏看
        mark = "◉"
    line = f"{mark} [{entry['id']}] {console.pad_display(tag, 10)} {console.truncate_display(text, 50)}{suffix}"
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


def tree_rows(session: Session, user_only: bool = False) -> list[tuple[str, str]]:
    """把会话树渲染成 (key, 文本行) 列表。key 就是节点 id（空起点用 "0"）。

    空起点是真实可选的起点（/tree 0），所以单独一行；它下面挂着所有根消息，
    有多个根时这些根才画 ├─ / └─。
    """
    _, children, roots = build_tree(session, user_only=user_only)
    active = session.active_ids()

    mark = "◉" if session.leaf is None else "○"
    line = f"{mark} [0] {console.pad_display('空起点', 10)}── 仅系统提示词 ──"
    rows: list[tuple[str, str]] = [
        ("0", console.colorize(line, console.CYAN if session.leaf is None else console.DIM))
    ]

    for frame in _layout(roots, children):
        prefix = _prefix(frame)
        if prefix:
            prefix = console.colorize(prefix, console.DIM)
        rows.append((str(frame.entry["id"]), prefix + _format_node(session, frame.entry, active)))
    return rows


def tree_lines(session: Session, user_only: bool = False) -> list[str]:
    """只要文本行（测试与纯文本展示用）。"""
    return [text for _, text in tree_rows(session, user_only=user_only)]


def current_key(session: Session, user_only: bool = False) -> str:
    """浮层打开时要居中的那一行的 key（必须与 tree_rows 的 key 对齐）。

    普通模式就是当前 leaf，空起点用 "0"。user-only 树里没有 assistant 行，
    而 `/tree` 的 leaf 经常是 assistant，所以从活动分支末尾往回找最近的一条
    user 消息；连一条都没有就回到空起点。
    """
    if not user_only:
        return str(session.leaf) if session.leaf is not None else "0"
    for entry in reversed(session.path_entries()):
        if entry.get("type") != "message":
            continue
        if (entry.get("message") or {}).get("role") == "user":
            return str(entry["id"])
    return "0"


def tree_title(session: Session, user_only: bool = False) -> str:
    context_count, context_chars = context_info(session)
    leaf_label = f"#{session.leaf}" if session.leaf else "空起点"
    title = "会话树" + ("（仅 user 消息）" if user_only else "")
    return console.colorize(
        f"{title} · {count_branches(session)} 个分支 · 当前 {leaf_label} · "
        f"上下文 {context_count} 条 / {context_chars} 字",
        console.CYAN,
    )


def _show_branch(session: Session, notice: str | None = None) -> None:
    """清空并重放当前分支；plain 没有可回退的转录区，只打一行提示。

    TUI 下 notice 会被 clear_transcript 一起清掉，所以这里先清再决定要不要提示，
    避免往旧转录区里塞一行马上又消失的字。
    """
    if ui.current().clear_transcript():
        ui.current().replay_branch(session)
    elif notice:
        ui.current().notice(notice, console.CYAN)


def _print_switch(session: Session) -> None:
    count, chars = context_info(session)
    _show_branch(
        session,
        f"已切到 {node_label(session.leaf)} · 上下文 {count} 条 / {chars} 字",
    )


def _begin_user_edit(session: Session, entry: dict) -> str | None | object:
    """把这条 user 消息的原文放进输入区，并把界面预览到它的父节点。

    预览只改**内存**里的 leaf（`preview_leaf`），不写 JSONL：选择动作本身不改会话
    文件，真正分叉要等发送；新 user 消息的 parentId 会记录分叉点。
    TUI 下会清空并重放到父节点（正常情况就是这条 user 前面的 assistant），
    plain 下没有可回退的转录区，只保留一行 ``[已定位]`` 提示。
    """
    parent_id = entry.get("parentId")
    try:
        session.preview_leaf(parent_id)
    except SessionError as exc:
        ui.current().notice(f"[无法定位] {exc}", console.RED)
        return NO_BRANCH
    content = (entry.get("message") or {}).get("content") or ""
    ui.current().set_input(content)
    _show_branch(
        session,
        f"[已定位] #{entry['id']} 原文已放入输入区；"
        f"发送后从 {node_label(parent_id)} 分叉",
    )
    return parent_id


def _redirect_to_parent(session: Session, entry: dict) -> str | None | object:
    parent_id = entry.get("parentId")
    parent = session.by_id.get(parent_id) if parent_id else None
    if parent is not None and parent.get("type") == "message" and (parent.get("message") or {}).get("role") == "user":
        return _begin_user_edit(session, parent)
    try:
        session.set_leaf(parent_id if parent_id in session.by_id else None)
    except SessionError as exc:
        ui.current().notice(f"[无法定位] {exc}", console.RED)
        return NO_BRANCH
    _print_switch(session)
    return NO_BRANCH


def _apply_selection(session: Session, raw: str) -> str | None | object:
    """处理一个选中的 key。返回分叉点 / None（从空起点）/ NO_BRANCH（无需分叉）。"""
    if not raw.isdigit():
        ui.current().notice(f"[无效编号] {raw}", console.RED)
        return NO_BRANCH
    if raw == "0":
        session.set_leaf(None)
        _print_switch(session)
        return NO_BRANCH

    entry = session.by_id.get(raw)
    if entry is None or entry.get("type") not in {"message", "error"}:
        ui.current().notice(f"[未知节点] #{raw}", console.RED)
        return NO_BRANCH

    if entry.get("type") == "error":
        ui.current().notice(f"[提示] #{raw} 是错误记录（→ 回退到父 user）", console.YELLOW)
        return _redirect_to_parent(session, entry)

    message = entry.get("message") or {}
    role = message.get("role")
    status = message.get("status")
    content = message.get("content") or ""
    if role == "assistant" and (status or not content):
        kind = "中断" if status else "空"
        ui.current().notice(f"[提示] #{raw} 是{kind}记录（→ 回退到父 user）", console.YELLOW)
        return _redirect_to_parent(session, entry)

    if role == "user":
        return _begin_user_edit(session, entry)

    session.set_leaf(entry["id"])
    _print_switch(session)
    return NO_BRANCH


TOGGLE_USER_ONLY = "__toggle_user__"
# handle_tree 的返回值多一个哨兵："不需要分叉"。不能用 None 表达，
# 因为 None 同时是“分叉到空起点”的父节点 id。
NO_BRANCH: object = object()
TREE_PROMPT = "输入编号切换，u 只看 user，回车取消 > "
# 浮层里不能输编号（那是 plain 后端的交互），脚栏只留 TUI 真能按的键
TREE_HINT = "u 只看 user"


def handle_tree(session: Session, arg: str) -> str | None | object:
    """打开树面板或按参数直接跳转。返回值：父节点 id / None（从空起点分叉）/ NO_BRANCH。"""
    if arg and arg.lower() not in {"u", "user"}:
        return _apply_selection(session, arg)

    user_only = bool(arg)
    while True:
        rows = tree_rows(session, user_only=user_only)
        choice = ui.current().choose(
            tree_title(session, user_only),
            rows,
            TREE_PROMPT,
            {"u": TOGGLE_USER_ONLY},
            hint=TREE_HINT,
            initial_key=current_key(session, user_only),
        )
        if choice is None:
            return NO_BRANCH
        if choice == TOGGLE_USER_ONLY:
            user_only = not user_only
            continue
        return _apply_selection(session, choice)
