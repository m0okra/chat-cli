#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""流式对话 CLI（带会话树）—— 入口与主循环。

- 全部模型配置来自 `presets/<name>.json`（base_url / api_key / 协议 / 模型 / max_tokens /
  思考强度 / 采样）：`-m/--model-preset` 选文件，不给就用文件名升序第一个；会话内
  `/preset` 切换、TUI 下 Ctrl+P 轮换。`presets/` 为空时自动生成一份 `default.json`
  （恢复会话时改用会话里记录的文件名）然后退出，等用户填 api_key / base_url。
- 系统提示词默认来自同目录 prompt.md（可用 -p/--prompt-file 换成别的文件）；新会话把它
  存档进会话文件，继续会话时从存档重放；会话内 `/set-prompt` 换掉存档、整份复制成新会话
- 思考开关是**会话级运行时状态**：切 preset 时按文件里的 enabled 重置，`/think` 改它，
  随会话存档并在 resume 时恢复
- 思考内容的**显示**是进程级开关：`--hide-reasoning` 定初值，`/show-reasoning on|off`
  或 TUI 的 Ctrl+R 改它；只影响流式与回放的输出，请求、存档、统计行都不变，也不写进会话
- 会话保存在 sessions/*.jsonl（pi 风格的 id/parentId 树，version 2），每条记录立即 append；
  会话只存 preset 文件名与 thinking，不存具体参数
- 启动：默认新开；--continue 继续最近一次；--resume 列表选择；--session 前缀打开；
  -p 换提示词文件、-m 换模型预设（都只在真的新建会话时生效，恢复已有会话时提示并忽略）
- 会话内：/tree 打开会话树（上下选择、u 只看 user、Esc 开关）；选中 user 消息会把原文
  放进输入区，**发送时**才从它的父节点分叉；/edit 在 TUI 里直接编辑历史消息并复制新分支
- 界面：终端是 TTY 时进全屏（自持视口、滚动条、鼠标选区、右键粘贴）；非 TTY 或 --plain
  自动降级为逐行打印的行模式（也是全部单元测试走的路）
- /export 把当前分支的对话（正文，不含思考）导出成 exports/<会话文件主干>.md
- 命令：/exit /tree /edit /export /new /clone /set-prompt /resume /session /system /params
  /preset /think /show-reasoning /help
- 退出（/exit、Ctrl+C、EOF）时提示 `-s <id>`，方便下次继续本会话（未落盘则不打）
"""

from __future__ import annotations

import argparse
import sys

from chatcli import api, config, console, edit, presets, ui
from chatcli.commands import (
    COMMAND_HINTS,
    ChatState,
    dispatch,
    rotate_preset,
    toggle_show_reasoning,
)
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
        "-m", "--model-preset", metavar="NAME",
        help="新会话使用的模型预设（presets/ 下的文件名，可省 .json；默认按文件名升序取第一个）；"
             "与 --continue/--resume/--session 同用时，若真的恢复了已有会话则提示并忽略",
    )
    parser.add_argument(
        "-p", "--prompt-file", metavar="PATH",
        help="新会话使用的系统提示词文件（默认 prompt.md，相对当前目录解析）；"
             "与 --continue/--resume/--session 同用时，若真的恢复了已有会话则提示并忽略",
    )
    parser.add_argument(
        "--hide-reasoning", action="store_true",
        help="不显示思考内容（只影响显示：思考照常请求并存档；会话内可用 /show-reasoning on 打开）",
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


def apply_display_flags(args: argparse.Namespace) -> None:
    """应用 --hide-reasoning。必须在任何回放之前调，否则启动时历史里的 [思考] 还会打出来。"""
    if args.hide_reasoning:
        config.set_show_reasoning(False)


def note_prompt_file_ignored(args: argparse.Namespace) -> None:
    """恢复已有会话时 -p 不生效（提示词来自会话存档），提示一行。"""
    if args.prompt_file:
        print(
            console.colorize(
                f"[提示] 继续会话时系统提示词来自会话存档，-p {args.prompt_file} 已忽略",
                console.YELLOW,
            )
        )


def note_model_preset_ignored(args: argparse.Namespace) -> None:
    """恢复已有会话时 -m 不生效（preset 来自会话存档），提示一行。"""
    if args.model_preset:
        print(
            console.colorize(
                f"[提示] 继续会话时模型预设来自会话存档，-m {args.model_preset} 已忽略"
                "（会话内可用 /preset 切换）",
                console.YELLOW,
            )
        )


def print_header(session, is_new: bool) -> None:
    """两种模式共用的进场信息（走 ui，所以进 transcript 或 stdout 都行）。

    顶部只放固定标题：具体配置（preset / 模型 / base_url）在下面的会话摘要里
    已经有一行，`/params` 才是看细节的地方，进场时不重复。
    """
    ui.current().notice("流式对话 CLI", console.CYAN)
    # 操作提示紧跟在标题后面，属于页面顶部的进场信息；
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


def run_tui(state: ChatState, is_new: bool = False) -> None:
    """全屏模式：帧循环 + 网络在 worker 线程 + 落盘留在主线程。"""
    from queue import Empty, Queue
    import threading

    from chatcli.tui import adapter as tui_adapter
    from chatcli.tui.adapter import (
        CancelEdit,
        EditSubmit,
        Exit,
        Interrupt,
        RotatePreset,
        Submit,
        ToggleReasoning,
        ToggleTree,
    )
    from chatcli.tui.editor import Completion
    from chatcli.tui.app import StatusInfo

    results: Queue = Queue()
    cancel = threading.Event()

    def status() -> StatusInfo:
        thinking = "思考开" if presets.thinking() else "思考关"
        # 关掉思考展示时补在中段末尾：左栏宽度不变，反复切换不会把上下文前后的位置挪动
        display = "" if config.SHOW_REASONING else " 不显示思考"
        current = state.session
        count, chars = context_info(current)
        return StatusInfo(
            left=f"{presets.current().model} · {thinking}",
            middle=f"上下文 {count} 条 / {chars} 字{display}",
            right="生成中…" if tui.busy else "",
        )

    tui = tui_adapter.TuiUI(
        commands=[Completion(name, desc) for name, desc in COMMAND_HINTS],
        status_provider=status,
    )
    ui.set_current(tui)
    tui.start()
    try:
        print_header(state.session, is_new)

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
            if isinstance(event, RotatePreset):
                # 与 /preset 一致：生成中不允许换配置，避免"命令被拒、快捷键却生效"的割裂
                if tui.busy:
                    tui.flash("正在生成中，等本轮结束再切预设")
                    return
                rotate_preset()
                return
            if isinstance(event, ToggleReasoning):
                # 与 /show-reasoning 一致：同样在生成中拒绝，保持快捷键与命令同语义
                if tui.busy:
                    tui.flash("正在生成中，等本轮结束再切换思考显示")
                    return
                toggle_show_reasoning()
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


# ---------------------------------------------------------------- 启动流程


def _fail(message: str) -> int:
    print(console.colorize(f"[错误] {message}", console.RED), file=sys.stderr)
    return 1


def _bootstrap_preset(name: str, hint: str = "") -> int:
    """presets/ 空目录的引导：生成一份待填文件，提示后退出（不带着空配置进 REPL）。"""
    try:
        path = presets.write_default(name)
    except presets.PresetError as exc:
        return _fail(f"无法生成预设文件：{exc}")
    print(console.colorize(f"[提示] presets/ 里没有可用的预设，已生成 {path}", console.YELLOW))
    print(console.colorize('       请填写 "api_key" 与 "base_url"（其余字段可删可留），然后重新启动', console.YELLOW))
    if hint:
        print(console.colorize(f"       {hint}", console.YELLOW))
    return 1


def _activate_for_new_session(args: argparse.Namespace) -> int:
    """新会话：先定 preset（空目录先生成文件），再建会话。"""
    names = presets.list_names()

    if not names:
        hint = f"没有找到 -m {args.model_preset}" if args.model_preset else ""
        return _bootstrap_preset(config.DEFAULT_PRESET_NAME, hint)

    name = args.model_preset or names[0]
    try:
        presets.activate(name)
    except presets.PresetError as exc:
        return _fail(f"无法加载预设：{exc}")
    return 0


def acquire_session(args: argparse.Namespace) -> tuple[Session | None, bool]:
    """返回 (session, is_new)。

    `session is None` 表示用户取消或还没有任何已保存会话（这时 is_new=True，由调用方
    先定 preset、再建会话）。已有会话在返回前已经完成 preset 恢复（失败则抛 SystemExit）。
    """
    if args.session:
        try:
            path = find_session_by_prefix(args.session)
            session = load_session(path)
        except SessionError as exc:
            print(console.colorize(f"[错误] {exc}", console.RED), file=sys.stderr)
            raise SystemExit(1)
        note_prompt_file_ignored(args)
        note_model_preset_ignored(args)
        _restore_session_preset(session)
        return session, False

    if args.cont:
        path = latest_session_path()
        if path is None:
            print(console.colorize("[提示] 还没有已保存的会话，已新开一个", console.YELLOW))
            return None, True
        try:
            session = load_session(path)
        except SessionError as exc:
            print(console.colorize(f"[错误] {exc}", console.RED), file=sys.stderr)
            raise SystemExit(1)
        note_prompt_file_ignored(args)
        note_model_preset_ignored(args)
        _restore_session_preset(session)
        return session, False

    if args.resume:
        session = pick_session(None)
        if session is None:
            print(console.colorize("[已取消]", console.CYAN))
            return None, False
        note_prompt_file_ignored(args)
        note_model_preset_ignored(args)
        _restore_session_preset(session)
        return session, False

    return None, True


def _restore_session_preset(session: Session) -> None:
    """已有会话：按 header/setting 记录恢复 preset 与思考开关。

    空目录时按会话记录的文件名生成待填文件——不生成 default.json，否则用户填完
    还得再改一次文件名。
    """
    try:
        presets.use_for_session(session)
    except presets.PresetBootstrap as exc:
        print(console.colorize(f"[提示] {exc}", console.YELLOW))
        print(console.colorize("       填好后重新启动即可继续本会话", console.YELLOW))
        raise SystemExit(1)
    except presets.PresetError as exc:
        print(console.colorize(f"[错误] {exc}", console.RED), file=sys.stderr)
        raise SystemExit(1)


def main(argv: list[str] | None = None) -> int:
    console.setup()
    args = parse_args(argv)
    apply_display_flags(args)

    try:
        presets.ensure_dir()
    except presets.PresetError as exc:
        return _fail(str(exc))

    try:
        session, is_new = acquire_session(args)
    except SystemExit as exc:
        # 会话层用 SystemExit 表达"致命错误"，这里统一折成退出码
        return int(exc.code or 1)
    if session is None and not is_new:
        return 0   # --resume 里取消了

    if is_new:
        apply_prompt_file(args)
        # 空目录引导失败时直接退出；成功才建会话
        failed = _activate_for_new_session(args)
        if failed:
            return failed
        try:
            session = Session.create(
                config.load_system_prompt(),
                model_preset=presets.current_name(),
                thinking=presets.thinking(),
            )
        except SystemExit as exc:
            return _fail(str(exc))

    assert session is not None
    state = ChatState(session)
    use_tui = not args.plain and stdin_is_tty()

    if use_tui:
        run_tui(state, is_new)
        return 0

    print_header(state.session, is_new)
    run_plain(state)
    print_resume_hint(state.session)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
