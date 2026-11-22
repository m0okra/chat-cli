# -*- coding: utf-8 -*-
"""`/edit`：在 TUI 里选中一条历史消息，改完后复制出一条新分支。

这里只放**与界面无关**的部分：选哪个节点、预览到哪条线末端、文本是否真的变了、
以及调用 `Session.fork_with_edit()` 落盘。输入框、亮蓝边框、`编辑模式` 提示这些
由 `tui/adapter.py` 负责。

分支规则（与 docs/tui-design.md 一致）：

- 新节点 N' 与原节点 N 共享祖先（`parentId` 不变）；
- N 的整个后代子树被复制，只有 `id`/`parentId` 重映射；
- 新 `leaf` 优先取原活动 `leaf` 的克隆；N 不在活动分支上时取子树里最新叶子的克隆。
"""

from __future__ import annotations

from dataclasses import dataclass

from . import console, ui
from .sessions import Session, SessionError, node_label
from .tree import current_key, tree_rows

EDIT_TITLE = "编辑消息"
EDIT_PROMPT = "选择要编辑的消息，回车取消 > "
EDIT_HINT = "选择一个可编辑的消息"


@dataclass
class EditTarget:
    """一次编辑的上下文，跨 `Enter`/`Esc` 两个事件保存在 `ChatState` 里。"""

    entry_id: str
    role: str
    content: str
    tail_id: str
    previous_leaf: str | None
    previous_pending_parent: str | None = None
    previous_branch_pending: bool = False


@dataclass(frozen=True)
class EditResult:
    new_entry_id: str
    new_leaf: str


def normalize_text(text: str) -> str:
    """编辑器只产出 `\\n`；把外部原文也统一一下再做严格比较。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def is_changed(original: str, text: str) -> bool:
    return normalize_text(original) != normalize_text(text)


def is_blank(text: str) -> bool:
    return not text.strip()


def editable(entry: dict | None) -> bool:
    if entry is None or entry.get("type") != "message":
        return False
    return (entry.get("message") or {}).get("role") in {"user", "assistant"}


def _is_descendant(session: Session, ancestor_id: str, node_id: str) -> bool:
    current: str | None = node_id
    seen: set[str] = set()
    while current is not None and current not in seen:
        if current == ancestor_id:
            return True
        seen.add(current)
        entry = session.by_id.get(current)
        if entry is None:
            return False
        parent = entry.get("parentId")
        current = parent if isinstance(parent, str) and parent else None
    return False


def _children_map(session: Session) -> dict[str, list[dict]]:
    children: dict[str, list[dict]] = {}
    for entry in session.entries:
        if entry.get("type") not in {"message", "error"}:
            continue
        parent = entry.get("parentId")
        if isinstance(parent, str) and parent:
            children.setdefault(parent, []).append(entry)
    return children


def _seq(entry: dict) -> int:
    entry_id = str(entry.get("id", ""))
    return int(entry_id) if entry_id.isdigit() else 0


def tail_for(session: Session, entry_id: str) -> str:
    """算出编辑该节点后，新分支应该停在哪条线的末端（返回旧树的节点 id）。

    优先当前活动 leaf；否则取子树里 id 最大的叶子；没有后代就是节点自己。
    """
    if session.leaf is not None and _is_descendant(session, entry_id, session.leaf):
        return session.leaf

    children = _children_map(session)
    leaves: list[dict] = []
    stack = [entry_id]
    seen: set[str] = {entry_id}
    while stack:
        current = stack.pop()
        kids = children.get(current, [])
        if not kids and current != entry_id:
            entry = session.by_id.get(current)
            if entry is not None:
                leaves.append(entry)
            continue
        for child in kids:
            child_id = child.get("id")
            if not isinstance(child_id, str) or child_id in seen:
                continue
            seen.add(child_id)
            stack.append(child_id)
    if leaves:
        return max(leaves, key=_seq)["id"]
    return entry_id


def _notice_uneditable(entry: dict | None, raw: str) -> None:
    if raw == "0" or entry is None:
        ui.current().notice("[不可编辑] 空起点或未知节点", console.YELLOW)
        return
    if entry.get("type") == "error":
        ui.current().notice(f"[不可编辑] #{raw} 是错误记录", console.YELLOW)
        return
    ui.current().notice(f"[不可编辑] #{raw} 不是 user/assistant 消息", console.YELLOW)


def _resolve(session: Session, raw: str) -> dict | None:
    if not raw.isdigit():
        ui.current().notice(f"[无效编号] {raw}", console.RED)
        return None
    entry = session.by_id.get(raw)
    if not editable(entry):
        _notice_uneditable(entry, raw)
        return None
    return entry


def choose_target(session: Session, arg: str) -> dict | None:
    """解析 `/edit <id>`，或者打开完整树面板循环选择。"""
    arg = arg.strip()
    if arg:
        return _resolve(session, arg)

    title = console.colorize(
        f"{EDIT_TITLE} · 当前 {node_label(session.leaf)}", console.CYAN
    )
    while True:
        choice = ui.current().choose(
            title,
            tree_rows(session),
            EDIT_PROMPT,
            hint=EDIT_HINT,
            initial_key=current_key(session),
        )
        if choice is None:
            return None
        entry = session.by_id.get(choice)
        if editable(entry):
            return entry
        _notice_uneditable(entry, choice)


def begin_edit(session: Session, arg: str = "") -> EditTarget | None:
    """选中节点、预览分支末尾、把原文放进输入框。不写 JSONL。"""
    if not ui.current().supports_edit():
        ui.current().notice(
            "[提示] /edit 仅在全屏 TUI 下可用（--plain 或非 TTY 时不可用）",
            console.YELLOW,
        )
        return None

    entry = choose_target(session, arg)
    if entry is None:
        return None

    entry_id = str(entry["id"])
    content = (entry.get("message") or {}).get("content") or ""
    tail_id = tail_for(session, entry_id)
    target = EditTarget(
        entry_id=entry_id,
        role=(entry.get("message") or {}).get("role"),
        content=content,
        tail_id=tail_id,
        previous_leaf=session.leaf,
    )

    ui.current().save_view()
    try:
        session.preview_leaf(tail_id)
        ui.current().show_branch(session, focus_id=entry_id)
        ui.current().begin_edit(content)
    except Exception:
        # 预览失败要把会话和屏幕都退回进入编辑模式之前
        try:
            session.preview_leaf(target.previous_leaf)
        except SessionError:
            pass
        ui.current().restore_view()
        raise
    return target


def cancel_edit(session: Session, target: EditTarget) -> None:
    """Esc：只恢复内存 leaf（JSONL 里本来就没有写过任何东西）。"""
    try:
        session.preview_leaf(target.previous_leaf)
    except SessionError:
        pass


def apply_edit(session: Session, target: EditTarget, text: str) -> EditResult:
    entry = session.by_id.get(target.entry_id)
    if entry is None:
        raise SessionError(f"原节点 #{target.entry_id} 已不存在")
    new_entry, new_leaf = session.fork_with_edit(
        target.entry_id, normalize_text(text), target.tail_id
    )
    return EditResult(new_entry_id=str(new_entry["id"]), new_leaf=new_leaf)
