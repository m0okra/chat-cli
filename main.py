#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""流式对话 CLI（带会话树）—— 入口与主循环。

- 系统提示词默认来自同目录 prompt.md（可用 -p/--prompt-file 换成别的文件）；新会话把它
  存档进会话文件，继续会话时从存档重放
- 协议由 CHAT_PROVIDER 选择（openai / anthropic / gemini / gemini-interactions），
  进程级生效、不随会话恢复；切换协议只需换环境变量后重启，仍可用 -s 接回原会话
- 会话保存在 sessions/*.jsonl（pi 风格的 id/parentId 树），每条记录立即 append
- 启动：默认新开；--continue 继续最近一次；--resume 列表选择；--session 前缀打开；
  -p 换提示词文件（只在真的新建会话时生效，恢复已有会话时提示并忽略）
- 会话内：/tree 打开会话树（上下选择、u 只看 user、Esc 开关）；选中 user 消息会把原文
  放进输入区，**发送时**才从它的父节点分叉；/edit 在 TUI 里直接编辑历史消息并复制新分支
- 界面：终端是 TTY 时进全屏（自持视口、滚动条、鼠标选区、右键粘贴）；非 TTY 或 --plain
  自动降级为逐行打印的行模式（也是全部单元测试走的路）
- /export 把当前分支的对话（正文，不含思考）导出成 exports/<会话文件主干>.md
- 采样参数（temperature/top_p/top_k/min_p/presence_penalty/repeat_penalty）默认取
  Qwen3.5-9B 官方推荐值，可用 /params 查看、/set 现场调、/preset 换预设、/reset 还原
- 命令：/exit /tree /edit /export /new /clone /resume /session /system /params /set /preset /reset /think /help
- 退出（/exit、Ctrl+C、EOF）时提示 `-s <id>`，方便下次继续本会话（未落盘则不打）
"""

from __future__ import annotations

import argparse
import sys

from chatcli import api, config, console, edit, sampling, ui
from chatcli.commands import COMMAND_HINTS, ChatState, dispatch
from chatcli.session_info import context_info
from chatcli.sessions import (
    Session,
    SessionError,
    find_session_by_prefix,
    latest_session_path,
    load_session,
    pick_session,
)
from chatcli.transcript import announce_resumed, print_resume_hint, print_session_brief
from chatcli.turn import begin_turn, do_turn, finish_turn, run_turn
from chatcli.tui.adapter import stdin_is_tty


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="流式对话 CLI（带会话树、会话保存/继续）",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("-c", "--continue", dest="cont", action="store_true",
                       help="继续本目录下最近一次会话")
    group.add_argument("-r", "--resume", action="store_true",
                       help="列出已保存会话并选择一个继续")
    group.add_argument("-s", "--session", metavar="PREFIX",
                       help="按文件名或会话 id 前缀打开会话")
    parser.add_argument(
        "-p", "--prompt-file", metavar="PATH",
        help="新会话使用的系统提示词文件（默认 prompt.md，相对当前目录解析）；"
             "与 --continue/--resume/--session 同用时，若真的恢复了已有会话则提示并忽略",
    )
    parser.add_argument(
        "--plain", action="store_true",
        help="强制使用行模式（默认：终端是 TTY 时进入全屏界面，否自动降级为行模式）",
    )
    return parser.parse_args(argv)


def apply_prompt_file(args: argparse.Namespace) -> None:
    """新建会话前应用 -p；没给就什么都不做（沿用默认 prompt.md）。"""
    if args.prompt_file:
        config.set_system_prompt_file(args.prompt_file)


def note_prompt_file_ignored(args: argparse.Namespace) -> None:
    """恢复已有会话时 -p 不生效（提示词来自会话存档），提示一行。"""
    if args.prompt_file:
        print(
            console.colorize(
                f"[提示] 继续会话时系统提示词来自会话存档，-p {args.prompt_file} 已忽略",
                console.YELLOW,
            )
        )


def acquire_session(args: argparse.Namespace) -> tuple[Session | None, bool]:
    """返回 (session, is_new)；None 表示用户在 --resume 里取消。"""
    if args.session:
        try:
            path = find_session_by_prefix(args.session)
            session = load_session(path)
        except SessionError as exc:
            print(console.colorize(f"[错误] {exc}", console.RED), file=sys.stderr)
            raise SystemExit(1)
        note_prompt_file_ignored(args)
        return session, False

    if args.cont:
        path = latest_session_path()
        if path is None:
            print(console.colorize("[提示] 还没有已保存的会话，已新开一个", console.YELLOW))
            apply_prompt_file(args)
            return Session.create(config.load_system_prompt()), True
        try:
            session = load_session(path)
        except SessionError as exc:
            print(console.colorize(f"[错误] {exc}", console.RED), file=sys.stderr)
            raise SystemExit(1)
        note_prompt_file_ignored(args)
        return session, False

    if args.resume:
        session = pick_session(None)
        if session is None:
            print(console.colorize("[已取消]", console.CYAN))
            return None, False
        note_prompt_file_ignored(args)
        return session, False

    apply_prompt_file(args)
    return Session.create(config.load_system_prompt()), True


def print_header(session, is_new: bool) -> None:
    """两种模式共用的进场信息（走 ui，所以进 transcript 或 stdout 都行）。"""
    ui.current().notice(f"{config.PROVIDER} · 模型 {config.MODEL}  ·  {config.BASE_URL}", console.CYAN)
    # 操作提示紧跟在模型行后面，属于页面顶部的进场信息；
    # 不能放到历史回放之后，否则长会话一启动就把它压在屏幕最底下。
    ui.current().notice("输入内容回车发送；/tree 会话树，/edit 编辑历史，/resume 切换会话，/help 帮助", console.CYAN)
    if is_new:
        print_session_brief(session, True)
    else:
        announce_resumed(session)
    ui.current().block("")


def apply_branch(state: ChatState) -> None:
    """发送前把 `/tree` 记下的分叉点落成真正的 leaf。

    选择动作本身不写 jsonl（否则取消就要再写一条回去），真正分叉发生在这里 ——
    不管消息是原样重发还是改写后发出，位置都一样。
    """
    if not state.branch_pending:
        return
    parent = state.pending_parent
    state.pending_parent = None
    state.branch_pending = False
    try:
        state.session.set_leaf(parent)
    except SessionError as exc:
        ui.current().notice(f"[无法定位] {exc}", console.RED)


def run_plain(state: ChatState) -> None:
    """行模式：`input()` + 逐行打印。也是非 TTY、--plain、全部单元测试走的路。"""
    while state.running:
        prefill = ui.current().consume_prefill()
        try:
            user_input = input(console.colorize("你 > ", console.GREEN)).strip()
        except (KeyboardInterrupt, EOFError):
            print()
            break

        if not user_input and prefill is not None:
            user_input = prefill.strip()

        if not user_input:
            continue

        if not user_input.startswith("/"):
            apply_branch(state)
            try:
                do_turn(state.session, user_input)
            except Exception as exc:
                ui.current().notice(f"[错误] {exc}", console.RED)
            ui.current().block("")
            continue

        parts = user_input.split(maxsplit=1)
        cmd = parts[0]
        arg = parts[1].strip() if len(parts) > 1 else ""
        state = dispatch(state, cmd, arg)


def run_tui(state: ChatState) -> None:
    """全屏模式：帧循环 + 网络在 worker 线程 + 落盘留在主线程。"""
    from queue import Empty, Queue
    import threading

    from chatcli.tui import adapter as tui_adapter
    from chatcli.tui.adapter import Exit, Interrupt, Submit, ToggleTree, CancelEdit, EditSubmit
    from chatcli.tui.editor import Completion
    from chatcli.tui.app import StatusInfo

    results: Queue = Queue()
    cancel = threading.Event()

    def status() -> StatusInfo:
        thinking = "思考开" if sampling.thinking() else "思考关"
        current = state.session
        count, chars = context_info(current)
        return StatusInfo(
            left=f"{config.MODEL} · {thinking}",
            middle=f"上下文 {count} 条 / {chars} 字",
            right="生成中…" if tui.busy else "",
        )

    tui = tui_adapter.TuiUI(
        commands=[Completion(name, desc) for name, desc in COMMAND_HINTS],
        status_provider=status,
    )
    ui.set_current(tui)
    tui.start()
    try:
        print_header(state.session, False)

        def start_turn(text: str) -> None:
            # /new、/clone、/resume 会换掉 state.session；必须用切换后的会话，
            # 否则提示词、上下文和落盘目标全都还停在旧会话上。
            current = state.session
            parent, user_entry, messages = begin_turn(current, text)
            tui.message("user", text)
            tui.set_busy(True)
            cancel.clear()
            api.set_cancel(cancel)

            def worker() -> None:
                # 会话引用跟着结果走：即使中途切了会话，也不能把这一轮写进新会话
                results.put((current, parent, user_entry, run_turn(messages)))

            threading.Thread(target=worker, name="turn", daemon=True).start()

        def handle(event) -> None:
            nonlocal state
            if isinstance(event, Interrupt):
                cancel.set()
                tui.flash("正在中断…")
                return
            if isinstance(event, Exit):
                state.running = False
                tui.quit()
                return
            if isinstance(event, CancelEdit):
                target = state.edit_target
                state.edit_target = None
                if target is not None:
                    edit.cancel_edit(state.session, target)
                    state.pending_parent = target.previous_pending_parent
                    state.branch_pending = target.previous_branch_pending
                tui.restore_view()
                return
            if isinstance(event, EditSubmit):
                target = state.edit_target
                if target is None:
                    return
                text = edit.normalize_text(event.text)
                if edit.is_blank(text):
                    tui.flash("消息不能为空")
                    return
                if not edit.is_changed(target.content, text):
                    tui.flash("消息未改变")
                    return
                try:
                    result = edit.apply_edit(state.session, target, text)
                except Exception as exc:
                    tui.notice(f"[错误] {exc}", console.RED)
                    return
                state.edit_target = None
                state.pending_parent = None
                state.branch_pending = False
                tui.end_edit()
                tui.discard_view()
                tui.show_branch(state.session, focus_id=result.new_entry_id)
                tui.flash("编辑成功")
                return
            if isinstance(event, ToggleTree):
                # Esc = 开关会话树。走的就是 /tree 那条路（浮层在 choose() 里阻塞）
                try:
                    state = dispatch(state, "/tree", "")
                except Exception as exc:
                    tui.notice(f"[错误] {exc}", console.RED)
                return
            if isinstance(event, Submit):
                text = event.text
                if tui.busy:
                    tui.flash("正在生成中，等本轮结束或按 Ctrl+C 中断")
                    return
                if text.startswith("/"):
                    parts = text.split(maxsplit=1)
                    cmd = parts[0]
                    arg = parts[1].strip() if len(parts) > 1 else ""
                    try:
                        state = dispatch(state, cmd, arg)
                    except NotImplementedError as exc:
                        tui.notice(f"[提示] {exc}", console.YELLOW)
                    except Exception as exc:
                        tui.notice(f"[错误] {exc}", console.RED)
                    if not state.running:
                        tui.quit()
                    return
                try:
                    apply_branch(state)
                    start_turn(text)
                except Exception as exc:
                    tui.notice(f"[错误] {exc}", console.RED)

        def on_tick() -> None:
            nonlocal state
            while True:
                try:
                    session, parent, user_entry, result = results.get_nowait()
                except Empty:
                    return
                try:
                    finish_turn(session, parent, user_entry, result)
                except Exception as exc:
                    tui.notice(f"[错误] {exc}", console.RED)
                tui.set_busy(False)

        tui.run(handle, on_tick=on_tick)
    finally:
        api.set_cancel(None)
        print_resume_hint(state.session)
        tui.stop()


def main(argv: list[str] | None = None) -> int:
    console.setup()
    args = parse_args(argv)

    # 协议名是拼请求前唯一的硬前提：非法值在这里报出可用列表，而不是等到发请求时 KeyError
    try:
        api.active_provider()
    except RuntimeError as exc:
        print(console.colorize(f"[错误] {exc}", console.RED), file=sys.stderr)
        return 1

    session, is_new = acquire_session(args)
    if session is None:
        return 0

    state = ChatState(session)
    use_tui = not args.plain and stdin_is_tty()

    if use_tui:
        run_tui(state)
        return 0

    print_header(state.session, is_new)
    run_plain(state)
    print_resume_hint(state.session)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
