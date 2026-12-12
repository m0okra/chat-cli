#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""流式对话 CLI（带会话树）—— 入口与主循环。

- 全部模型配置来自 `presets/<name>.json`（base_url / api_key / 协议 / 模型 / max_tokens /
  思考强度 / 采样）：`-m/--model-preset` 选文件，不给就用文件名升序第一个；会话内
  `/preset` 切换、TUI 下 Ctrl+P 轮换。`presets/` 为空时自动生成一份 `default.json`
  （恢复会话时改用会话里记录的文件名）然后退出，等用户填 api_key / base_url。
- 系统提示词默认来自同目录 prompt.md（-p/--prompt-file 换成 prompts/ 下的另一个文件名）；新会话
  把它存档进会话文件，继续会话时从存档重放；会话内 `/set-prompt` 换掉存档、整份复制成新会话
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
- WebUI：仅 --webui 开启，默认监听 127.0.0.1:8765（--webui-host/--webui-port 可改）；
  TUI 与网页共用 SessionController，
  网页动作排入主线程队列，流式增量经 SSE 广播；--plain 时 stdin 由后台线程读取，
  stdin EOF 不会结束进程。Web 服务日志不会直接写终端，而是变成 TUI 通知。
- /export 把当前分支的对话（正文，不含思考）导出成 exports/<会话文件主干>.md
- 命令：/exit /tree /edit /edit-prompt /export /new /clone /set-prompt /resume /session /system /params
  /preset /think /show-reasoning /help
- 退出（/exit、Ctrl+C、EOF）时提示 `-s <id>`，方便下次继续本会话（未落盘则不打）
"""

from __future__ import annotations

import argparse
import ipaddress
import re
import sys

from chatcli import api, config, console, presets, prompts, ui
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
from chatcli.turn import do_turn
from chatcli.tui.adapter import stdin_is_tty


_HOSTNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,251}[A-Za-z0-9])?")


def _webui_host(parser: argparse.ArgumentParser, raw: str) -> str:
    """校验 --webui-host：只收主机名或 IP，端口走 --webui-port。"""
    value = raw.strip()
    if not value:
        parser.error("--webui-host 不能为空")
    if "://" in value or "/" in value:
        parser.error("--webui-host 只接受主机名或 IP，不要带协议或路径")
    try:
        ipaddress.ip_address(value)
        return value
    except ValueError:
        pass
    if ":" in value:
        parser.error("--webui-host 不接受端口；端口请用 --webui-port")
    if not _HOSTNAME.fullmatch(value):
        parser.error("--webui-host 不是合法的主机名或 IP")
    return value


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
        "-p", "--prompt-file", metavar="NAME",
        help="新会话使用的系统提示词（prompts/ 下的文件名，可省 .md；默认 prompt.md）；"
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
    parser.add_argument(
        "--webui", action="store_true",
        help="同时启动 WebUI 网页（默认 http://127.0.0.1:8765）",
    )
    parser.add_argument(
        "--webui-host", metavar="HOST",
        help="WebUI 监听地址（默认 127.0.0.1；0.0.0.0 监听所有网卡；只能与 --webui 同用）",
    )
    parser.add_argument(
        "--webui-port", type=int, metavar="PORT",
        help="WebUI 监听端口（1-65535，只能与 --webui 同用）",
    )
    args = parser.parse_args(argv)
    if args.webui_host is not None:
        if not args.webui:
            parser.error("--webui-host 只能与 --webui 一起使用")
        args.webui_host = _webui_host(parser, args.webui_host)
    if args.webui_port is not None and not args.webui:
        parser.error("--webui-port 只能与 --webui 一起使用")
    if args.webui_port is not None and not 1 <= args.webui_port <= 65535:
        parser.error("--webui-port 必须在 1 到 65535 之间")
    return args


def apply_prompt_file(args: argparse.Namespace) -> None:
    """新建会话前应用 -p（prompts/ 下的文件名）；没给就什么都不做（沿用默认 prompt.md）。

    名字解析失败按致命错误处理：启动阶段就把错报出来，而不是等建会话时才炸。
    """
    if not args.prompt_file:
        return
    try:
        config.set_system_prompt_file(prompts.find_path(args.prompt_file))
    except prompts.PromptError as exc:
        raise SystemExit(f"无法加载提示词：{exc}") from exc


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


def run_plain_web(controller) -> None:
    """开启 Web 的 plain 模式：stdin 由后台线程读取，主线程持续泵控制器。

    阻塞式 ``input()`` 会让浏览器发来的动作排在队列里无人执行，所以这里
    只让读线程负责收行；动作执行与落盘仍留在主线程。
    """
    import queue
    import sys
    import threading
    import time

    from chatcli.control import Action

    lines: queue.Queue[str | None] = queue.Queue()

    def reader() -> None:
        try:
            while True:
                line = sys.stdin.readline()
                if line == "":
                    break
                lines.put(line.rstrip("\r\n"))
        finally:
            lines.put(None)

    threading.Thread(target=reader, name="stdin-reader", daemon=True).start()
    prompt_shown = False
    last_event = controller.bus.sequence
    try:
        while controller.state.running:
            controller.pump()
            # 任何后台输出（Web 通知/流式）都会推进事件序号：旧提示已被打断。
            if controller.bus.sequence != last_event:
                last_event = controller.bus.sequence
                prompt_shown = False
            if controller.busy:
                time.sleep(0.01)
                continue
            try:
                user_input = lines.get_nowait()
            except queue.Empty:
                if not prompt_shown:
                    print(console.colorize("你 > ", console.GREEN), end="", flush=True)
                    prompt_shown = True
                time.sleep(0.02)
                continue
            prompt_shown = False
            if user_input is None:
                print()
                break
            text = user_input.strip()
            if not text:
                text = (ui.current().consume_prefill() or "").strip()
            if text:
                controller.submit(Action("send", {"text": text}, "terminal", async_request=True))
    except KeyboardInterrupt:
        print()
    controller.pump()


def run_web_only(controller) -> None:
    """非 TTY：WebUI 是唯一交互前端，stdin EOF 不结束应用。"""
    import time
    try:
        while controller.state.running:
            controller.pump()
            time.sleep(0.02)
    except KeyboardInterrupt:
        pass
    controller.pump()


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


def run_tui(state: ChatState, is_new: bool = False, controller=None) -> None:
    """全屏模式：终端事件与 Web 动作统一进入主线程控制器。"""
    from chatcli.control import Action, SessionController
    from chatcli.tui import adapter as tui_adapter
    from chatcli.tui.adapter import (
        CancelEdit, EditSubmit, Exit, Interrupt, RotatePreset, Submit,
        ToggleReasoning, ToggleTree, CancelPromptEdit, PromptEditSubmit,
    )
    from chatcli.tui.editor import Completion
    from chatcli.tui.app import StatusInfo

    controller = controller or SessionController(state)
    state = controller.state

    def status() -> StatusInfo:
        thinking = "思考开" if presets.thinking() else "思考关"
        display = "" if config.SHOW_REASONING else " 不显示思考"
        count, chars = context_info(controller.state.session)
        return StatusInfo(
            left=f"{presets.current().model} · {thinking}",
            middle=f"上下文 {count} 条 / {chars} 字{display}",
        )

    tui = tui_adapter.TuiUI(
        commands=[Completion(name, desc) for name, desc in COMMAND_HINTS],
        status_provider=status,
    )
    controller.bind_terminal_tui(tui)
    ui.set_current(tui)
    tui.start()

    def handle(event) -> None:
        if isinstance(event, Interrupt):
            if controller.busy:
                controller.submit(Action("interrupt", client_id="terminal", async_request=True))
                tui.flash("正在中断…")
            return
        name, payload = None, {}
        if isinstance(event, Exit):
            name = "exit"
        elif isinstance(event, RotatePreset):
            name = "rotate_preset"
        elif isinstance(event, ToggleReasoning):
            name = "show_reasoning"
        elif isinstance(event, CancelEdit):
            name = "edit_cancel"
        elif isinstance(event, EditSubmit):
            # 终端编辑在主线程内立即执行；提交带当前版本，供控制器做一次
            # 与 Web 动作相同的陈旧性校验（若队列前面已有 Web 变更会被拒）。
            name, payload = "edit_commit", {"text": event.text, "base_version": controller.version}
        elif isinstance(event, PromptEditSubmit):
            name, payload = "prompt_edit_commit", {"text": event.text, "base_version": controller.version}
        elif isinstance(event, CancelPromptEdit):
            # 适配层按下 Esc 时已经退出编辑模式并清空输入；没有分支预览要恢复，
            # 所以这里不需要任何控制层动作。
            return
        elif isinstance(event, ToggleTree):
            name, payload = "command", {"text": "/tree"}
        elif isinstance(event, Submit):
            name, payload = "send", {"text": event.text}
        if name is not None:
            result = controller.submit(Action(name, payload, "terminal", async_request=True))
            # handler 正在主线程的 TUI 输入循环中运行。立即执行终端动作，
            # 保证 /edit 产生的 edit_target 在同一输入事件的后续按键前可见。
            controller.pump()
            if not result.ok:
                tui.flash(result.message)

    def on_tick() -> None:
        controller.pump()
        if tui.busy != controller.busy:
            tui.set_busy(controller.busy)
        if not controller.state.running:
            tui.quit()

    try:
        print_header(controller.state.session, is_new)
        if controller.web_url:
            ui.current().notice(f"[WebUI] {controller.web_url}", console.CYAN)
        tui.run(handle, on_tick=on_tick)
    finally:
        controller.stop()
        api.set_cancel(None)
        print_resume_hint(controller.state.session)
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
        try:
            apply_prompt_file(args)
        except SystemExit as exc:
            return _fail(str(exc))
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
    controller = None
    web_server = None
    if args.webui:
        # Flask 只在显式开启 WebUI 时导入；默认 CLI 不加载 Web 依赖。
        try:
            from chatcli.control import SessionController
            from chatcli.web.server import WebServer
            controller = SessionController(state)
            web_server = WebServer(
                controller, port=args.webui_port or 8765, host=args.webui_host or "127.0.0.1"
            )
            web_server.start()
        except Exception as exc:
            return _fail(f"WebUI 启动失败：{exc}")
        print(console.colorize(f"[WebUI] {web_server.url}", console.CYAN), flush=True)
        if not web_server.loopback:
            print(console.colorize(
                f"[WebUI] 已绑定 {web_server.host}（非回环，局域网可达）；无身份认证，只在可信网络使用",
                console.YELLOW,
            ), flush=True)

    try:
        if use_tui:
            run_tui(state, is_new, controller=controller)
            return 0

        print_header(state.session, is_new)
        if controller is not None:
            if stdin_is_tty():
                run_plain_web(controller)
            else:
                print(console.colorize("[提示] 非交互终端：请使用 WebUI，stdin EOF 不会退出。", console.CYAN))
                run_web_only(controller)
            controller.stop()
        else:
            run_plain(state)
        print_resume_hint(state.session)
        return 0
    finally:
        if web_server is not None:
            web_server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
