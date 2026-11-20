# -*- coding: utf-8 -*-
"""会话内的命令分发：把 REPL 读到的 `/命令 参数` 变成对 ChatState 的操作。

`ChatState` 存在的唯一理由：`/new` `/clone` `/resume` 要换掉当前会话，`/tree` 要产出待
重发的 pending 内容，这两个可变状态必须跨越「循环」与「分发」两处，塞进对象比
`global` 或元组往返干净。
"""

from __future__ import annotations

from dataclasses import dataclass

from . import config, console, sampling
from .export import write_branch_markdown
from .sessions import Session, SessionError, pick_session
from .transcript import announce_resumed, print_session_info, print_transcript
from .tree import handle_tree

HELP_TEXT = """\
/exit            退出
/tree [u|编号]   显示会话树并切换分支（u = 只看 user 消息）
/history [N]     回放当前分支的历史消息（正文与思考全量，N = 只看最近 N 条）
/export          把当前分支的对话导出成 md（正文，不含思考）
/new             新开一个会话（当前会话保留，可 /resume 找回）
/clone           把当前分支复制成新会话（原会话保留）
/resume          列出已保存会话并切换
/session         显示当前会话信息
/system          显示本会话存档的系统提示词
/params          显示当前采样参数（* = 被 /set 覆盖）
/set k=v [k=v…]  现场改采样参数，如 /set presence_penalty=1.8 temperature=0.9
/preset [名字]   列出/切换采样预设（think / think-code / instruct / instruct-reason）
/reset           清掉 /set 覆盖，回到预设值
/think on|off    开关思考模式（切换思考/非思考）
/cancel          仅在“重发/替换”流程中有效，取消并恢复原位置
/help            显示本帮助

注意：/set 的调整会随下一次回答存档，继续会话时自动恢复。不要用两个进程写同一会话。
"""


@dataclass
class ChatState:
    """REPL 的可变状态：当前会话、待重发内容、是否继续运行。"""

    session: Session
    pending: dict | None = None
    running: bool = True


def dispatch(state: ChatState, cmd: str, arg: str) -> ChatState:
    """处理一个 `/命令`；不认识的命令只打一行提示。"""
    if cmd in {"/exit", "/quit", "/q"}:
        state.running = False
        return state

    if cmd == "/help":
        print(HELP_TEXT.rstrip())
        return state

    if cmd == "/new":
        try:
            new_session = Session.create(config.load_system_prompt())
        except SystemExit as exc:
            print(console.colorize(f"[无法新建] {exc}", console.RED))
            return state
        state.session = new_session
        state.pending = None
        print(
            console.colorize(
                f"[新会话] {new_session.id}（尚未保存） · 预设 {sampling.current_preset()} · "
                f"思考 {'开' if sampling.thinking() else '关'}",
                console.CYAN,
            )
        )
        return state

    if cmd == "/clone":
        if arg:
            print(
                console.colorize(
                    f"[用法] /clone 不接受参数：复制当前整条活动分支到新会话　收到 {arg!r}",
                    console.CYAN,
                )
            )
            return state
        try:
            cloned = Session.clone_branch(state.session)
        except SessionError as exc:
            print(console.colorize(f"[无法克隆] {exc}", console.RED))
            return state
        source_id = state.session.id
        state.session = cloned
        state.pending = None
        name = cloned.path.name if cloned.path else "未保存"
        print(
            console.colorize(
                f"[已克隆] {cloned.id} ← {source_id} · {len(cloned.entries)} 条 · {name}",
                console.CYAN,
            )
        )
        return state

    if cmd == "/resume":
        picked = pick_session(state.session)
        if picked is None:
            return state
        state.session = picked
        state.pending = None
        announce_resumed(state.session)
        return state

    if cmd == "/history":
        if not arg:
            print_transcript(state.session)
        elif arg.isdigit():
            print_transcript(state.session, last=int(arg))
        else:
            print(console.colorize(f"[用法] /history [N]（正文与思考总是全量）　收到 {arg!r}", console.CYAN))
        return state

    if cmd == "/export":
        if arg:
            print(console.colorize(f"[用法] /export 不接受参数　收到 {arg!r}", console.CYAN))
            return state
        try:
            path, count = write_branch_markdown(state.session)
        except SessionError as exc:
            print(console.colorize(f"[无法导出] {exc}", console.RED))
            return state
        print(console.colorize(f"[已导出] {count} 条消息 · {path}", console.CYAN))
        return state

    if cmd == "/session":
        print_session_info(state.session)
        return state

    if cmd == "/system":
        print(state.session.system_prompt)
        return state

    if cmd == "/params":
        sampling.print_params()
        return state

    if cmd == "/set":
        sampling.apply_set(arg)
        return state

    if cmd == "/preset":
        if arg:
            sampling.apply_preset(arg)
        else:
            print(console.colorize("预设：", console.CYAN))
            for key, params in sampling.SAMPLING_PRESETS.items():
                flag = " ←当前" if key == sampling.current_preset() else ""
                print(f"  {key:<16}{sampling.compact_sampling(params)}{flag}")
        return state

    if cmd == "/reset":
        sampling.clear_overrides()
        print(
            console.colorize(
                f"[已还原预设] {sampling.current_preset()}："
                f"{sampling.compact_sampling(sampling.active())}",
                console.CYAN,
            )
        )
        return state

    if cmd == "/think":
        sampling.apply_think(arg)
        return state

    if cmd == "/tree":
        state.pending = handle_tree(state.session, arg)
        return state

    if cmd == "/cancel":
        print(console.colorize("[提示] 当前没有待取消的重发流程", console.CYAN))
        return state

    print(console.colorize(f"[未知命令] {cmd}（/help 查看可用命令）", console.RED))
    return state
