#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""流式对话 CLI（带会话树）—— 入口与主循环。

- 系统提示词默认来自同目录 prompt.md（可用 -p/--prompt-file 换成别的文件）；新会话把它
  存档进会话文件，继续会话时从存档重放
- 会话保存在 sessions/*.jsonl（pi 风格的 id/parentId 树），每条记录立即 append
- 启动：默认新开；--continue 继续最近一次；--resume 列表选择；--session 前缀打开；
  -p 换提示词文件（只在真的新建会话时生效，恢复已有会话时提示并忽略）
- 会话内：/tree 查看树并切换分支；选中 user 消息可原样重发或改写后分叉；/history 回放当前分支历史
- /export 把当前分支的对话（正文，不含思考）导出成 exports/<会话文件主干>.md
- 采样参数（temperature/top_p/top_k/min_p/presence_penalty/repeat_penalty）默认取
  Qwen3.5-9B 官方推荐值，可用 /params 查看、/set 现场调、/preset 换预设、/reset 还原
- 命令：/exit /tree /history /export /new /clone /resume /session /system /params /set /preset /reset /think /help
- 退出（/exit、Ctrl+C、EOF）时提示 `-s <id>`，方便下次继续本会话（未落盘则不打）
"""

from __future__ import annotations

import argparse
import sys

from chatcli import config, console
from chatcli.commands import ChatState, dispatch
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


def main(argv: list[str] | None = None) -> int:
    console.setup()
    args = parse_args(argv)

    session, is_new = acquire_session(args)
    if session is None:
        return 0

    print(console.colorize(f"模型 {config.MODEL}  ·  {config.BASE_URL}", console.CYAN))
    if is_new:
        print_session_brief(session, True)
    else:
        announce_resumed(session)
    print(console.colorize("输入内容回车发送；/tree 会话树，/resume 切换会话，/help 帮助", console.CYAN))
    print()

    state = ChatState(session)

    while state.running:
        label = "你(重发) > " if state.pending is not None else "你 > "
        try:
            user_input = input(console.colorize(label, console.GREEN)).strip()
        except KeyboardInterrupt:
            if state.pending is not None:
                state.session.set_leaf(state.pending["old_leaf"])
                state.pending = None
                print(console.colorize("\n[已取消重发]", console.CYAN))
                continue
            print()
            break
        except EOFError:
            print()
            break

        if state.pending is not None:
            if user_input == "/cancel":
                state.session.set_leaf(state.pending["old_leaf"])
                state.pending = None
                print(console.colorize("[已取消重发]", console.CYAN))
                continue
            text = state.pending["text"] if not user_input else user_input
            state.pending = None
            try:
                do_turn(state.session, text)
            except Exception as exc:
                print(console.colorize(f"[错误] {exc}", console.RED))
            print()
            continue

        if not user_input:
            continue

        if not user_input.startswith("/"):
            try:
                do_turn(state.session, user_input)
            except Exception as exc:
                print(console.colorize(f"[错误] {exc}", console.RED))
            print()
            continue

        parts = user_input.split(maxsplit=1)
        cmd = parts[0]
        arg = parts[1].strip() if len(parts) > 1 else ""
        state = dispatch(state, cmd, arg)

    print_resume_hint(state.session)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
