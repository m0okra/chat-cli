# -*- coding: utf-8 -*-
"""会话内的命令分发：把 REPL 读到的 `/命令 参数` 变成对 ChatState 的操作。

`ChatState` 存在的唯一理由：`/new` `/clone` `/resume` 要换掉当前会话，`/tree` 要产出待
重发的 pending 内容，`/edit` 要在两次按键事件（Enter 提交 / Esc 取消）之间记住编辑目标，
这些可变状态必须跨越「循环」与「分发」两处，塞进对象比 `global` 或元组往返干净。
"""

from __future__ import annotations

from dataclasses import dataclass

from . import config, console, presets, prompts, ui
from .edit import EditTarget, begin_edit
from .export import write_branch_markdown
from .sessions import Session, SessionError, pick_session
from .transcript import announce_resumed, print_session_info
from .tree import NO_BRANCH, handle_tree

HELP_TEXT = """\
/exit            退出
/tree [u]        会话树：↑↓ 选择、Enter 确认、u 只看 user、Esc 关闭（也可 /tree <编号> 直接跳）
/edit [编号]     编辑历史消息（仅全屏 TUI）：选中后改完 Enter 提交，Esc 取消
/edit-prompt     编辑本会话存档的系统提示词（仅全屏 TUI）：Enter 提交，Esc 取消
/export          把当前分支的对话导出成 md（正文，不含思考）
/new             新开一个会话（当前会话保留，可 /resume 找回）
/clone           把当前分支复制成新会话（原会话保留）
/set-prompt [文件名] 换提示词并整份复制成新会话（原会话保留）；不带参数时在浮窗里选
/resume          列出已保存会话并切换
/session         显示当前会话信息
/system          显示本会话存档的系统提示词
/params          显示当前 preset（协议/模型/密钥状态/生效采样与会被丢弃的键）
/preset [文件名] 切换模型预设；不带参数时在浮窗里选（TUI；行模式必须给文件名）
/think on|off    开关思考模式（会话级，随会话存档）
/show-reasoning  是否显示思考内容 on|off（仅本进程，不随会话存档）
/help            显示本帮助
"""

# 输入区 `/` 补全用的命令表（与 HELP_TEXT 保持一致，只多不少）
COMMAND_HINTS: list[tuple[str, str]] = [
    ("/exit", "退出"),
    ("/tree", "会话树：上下选择、u 只看 user、Esc 关闭"),
    ("/edit", "编辑历史消息（仅 TUI）"),
    ("/edit-prompt", "编辑本会话存档的系统提示词（仅 TUI）"),
    ("/export", "导出当前分支为 md"),
    ("/new", "新开会话"),
    ("/clone", "复制当前分支为新会话"),
    ("/set-prompt", "换提示词并复制为新会话（无参时浮窗选择）"),
    ("/resume", "列出已保存会话并切换"),
    ("/session", "当前会话信息"),
    ("/system", "显示存档的系统提示词"),
    ("/params", "当前 preset 与生效采样"),
    ("/preset", "切换模型预设（Ctrl+P 轮换）"),
    ("/think", "开关思考模式 on|off"),
    ("/show-reasoning", "显示/隐藏思考内容 on|off"),
    ("/help", "显示帮助"),
]


@dataclass
class ChatState:
    """REPL 的可变状态：当前会话、待分叉点、是否继续运行。

    `branch_pending` + `pending_parent` 只由 `/tree` 选中 user 节点时设置：发送下一条
    消息前先把 leaf 指过去，这样新消息就会成为那条老消息的兄弟。它刻意不是“模式”：
    不换提示符、不改变命令集，也不需要在取消时回滚什么。

    为什么需要一个独立布尔：分叉到“空起点”时父节点就是 `None`，光看 `pending_parent`
    区分不了“没有分叉”和“分叉到空起点”。

    `edit_target` 只在 `/edit` 进入预览后、提交或取消之前有值；它带着恢复所需的旧 leaf
    与旧 pending 状态，所以 `main` 收到 Esc/Enter 时不需要再去推算该回哪里。
    """

    session: Session
    pending_parent: str | None = None
    branch_pending: bool = False
    edit_target: EditTarget | None = None
    running: bool = True


def switch_preset(state: ChatState, name: str) -> bool:
    """显式切换 preset（`/preset`）：立即生效并写进会话。失败时保持原样。"""
    try:
        preset = presets.activate(name)
    except presets.PresetError as exc:
        ui.current().notice(f"[无法切换] {exc}", console.RED)
        return False
    presets.persist(state.session)
    ui.current().notice(
        f"[已切换预设] {presets.summary()} · {presets.compact_sampling(preset.sampling)}",
        console.CYAN,
    )
    return True


def rotate_preset() -> bool:
    """Ctrl+P 轮换：只改运行时（dirty），等下一条消息落盘时再写进会话。

    不往转录区打 notice——那会在一堆轮换里堆满屏幕；反馈走状态行右侧的 flash（
    plain 后端的 flash 会退化成 notice，但 Ctrl+P 本来只在 TUI 里存在）。
    """
    result = presets.rotate()
    if result is None:
        ui.current().flash("没有可用的预设文件")
        return False
    preset, skipped = result
    skipped_text = f"（跳过 {skipped} 个无效）" if skipped else ""
    ui.current().flash(f"预设 {preset.name}{skipped_text}")
    return True


def apply_think(state: ChatState, mode: str) -> None:
    """`/think on|off`：会话级开关，显式命令→立即写进会话。"""
    if mode not in {"on", "off"}:
        ui.current().notice(
            f"[用法] /think on|off　当前：{'on' if presets.thinking() else 'off'}",
            console.CYAN,
        )
        return
    presets.set_thinking(mode == "on")
    presets.persist(state.session)
    ui.current().notice(
        f"[思考模式] {'开' if presets.thinking() else '关'}", console.CYAN
    )
    if mode == "off" and presets.current().thinking["off"] == "unsupported":
        ui.current().notice(
            "[提示] 该上游强制思考，无法关闭；要更快请把本预设的 thinking.effort 调低",
            console.YELLOW,
        )


def apply_show_reasoning(mode: str) -> None:
    """`/show-reasoning on|off`：纯显示开关，进程内生效，不写进会话。

    思考本身照常请求、照常存档，统计行里的「思考 N 字」也不变——要改的是请求参数，
    用 `/think`。plain 下已打印的内容收不回来，只影响之后的输出与回放。
    """
    if mode not in {"on", "off"}:
        ui.current().notice(
            f"[用法] /show-reasoning on|off　当前："
            f"{'on' if config.SHOW_REASONING else 'off'}",
            console.CYAN,
        )
        return
    _set_show_reasoning(mode == "on")
    if config.SHOW_REASONING:
        ui.current().notice("[思考展示] 开", console.CYAN)
    else:
        ui.current().notice(
            "[思考展示] 关（思考仍会生成并存档，只是不再显示）", console.CYAN
        )


def _set_show_reasoning(enabled: bool) -> None:
    """改全局显示开关并立刻重绘（命令与 Ctrl+R 共用的那一步）。"""
    config.set_show_reasoning(enabled)
    ui.current().refresh_transcript()


def toggle_show_reasoning() -> None:
    """Ctrl+R：翻转思考显示。反馈只走状态行 flash，不与 Ctrl+P 的 notice 堆叠。"""
    _set_show_reasoning(not config.SHOW_REASONING)
    ui.current().flash("不显示思考" if not config.SHOW_REASONING else "显示思考")


def set_prompt(state: ChatState, arg: str) -> ChatState:
    """`/set-prompt [文件名]`：整份复制当前会话，只把系统提示词换成目标文件。

    不带参数时在浮窗里选（行模式打印可用列表）；带参数时只认 `prompts/` 下的文件名
    （外加根目录默认 `prompt.md`），与 `/preset` 一样不接受路径。

    与 `/clone` 的区别：不是“活动分支的新副本”，而是“同一棵树换个提示词”——所有
    分支、消息 id、leaf/setting 记录都原样复制，只有 id/时间戳/提示词变。提示词没变
    时只把当前提示词文件指过去，不建会话（否则误触一次就在 sessions/ 里留一份快照）。

    切换前先把新会话建好，失败时连 `config.SYSTEM_PROMPT_FILE` 都不动：命令要么整个
    生效（新会话 + 新提示词文件），要么什么都不改。
    """
    if not arg:
        if ui.is_plain():
            lines = [
                console.colorize("/set-prompt <文件名>（行模式不支持选择浮窗）", console.CYAN),
                console.colorize("可用提示词：", console.CYAN),
            ]
            lines.extend(text for _key, text in prompts.popup_rows())
            ui.current().block("\n".join(lines))
            return state
        choice = ui.current().choose(
            prompts.popup_title(),
            prompts.popup_rows(),
            "选择提示词（回车取消）> ",
            hint="选择一个提示词文件",
        )
        if not choice:
            return state
        arg = choice
    try:
        path = prompts.find_path(arg)
        prompt = config.read_system_prompt_file(path)
    except (prompts.PromptError, SystemExit) as exc:
        ui.current().notice(f"[无法更换] {exc}", console.RED)
        return state

    if prompt == state.session.system_prompt:
        config.set_system_prompt_file(path)
        ui.current().notice(
            f"[提示词未改变] {config.SYSTEM_PROMPT_FILE.name} 与会话存档一致，未创建新会话",
            console.CYAN,
        )
        return state

    source_id = state.session.id
    try:
        forked = Session.clone_with_prompt(
            state.session,
            system_prompt=prompt,
            model_preset=presets.current_name(),
            thinking=presets.thinking(),
        )
    except SessionError as exc:
        ui.current().notice(f"[无法更换] {exc}", console.RED)
        return state

    config.set_system_prompt_file(path)
    state.session = forked
    # 旧会话的节点 id 在新会话里虽然都还在，但待分叉点/编辑目标描述的是旧会话的操作，
    # 留着只会让人以为下一条消息会分叉到别处。
    state.pending_parent = None
    state.branch_pending = False
    state.edit_target = None
    presets.mark_clean()
    count = sum(1 for entry in forked.entries if entry.get("type") == "message")
    where = forked.path.name if forked.path else "尚未保存"
    ui.current().notice(
        f"[已更换提示词] 新会话 {forked.id} ← {source_id} · "
        f"{config.SYSTEM_PROMPT_FILE.name} · 存档 {len(prompt)} 字 · {count} 条 · {where}",
        console.CYAN,
    )
    return state


def dispatch(state: ChatState, cmd: str, arg: str) -> ChatState:
    """处理一个 `/命令`；不认识的命令只打一行提示。"""
    if cmd in {"/exit", "/quit", "/q"}:
        state.running = False
        return state

    if cmd == "/help":
        ui.current().block(HELP_TEXT.rstrip())
        return state

    if cmd == "/new":
        try:
            new_session = Session.create(
                config.load_system_prompt(),
                model_preset=presets.current_name(),
                thinking=presets.thinking(),
            )
        except SystemExit as exc:
            ui.current().notice(f"[无法新建] {exc}", console.RED)
            return state
        state.session = new_session
        # 换会话必须把待分叉点一并清掉：旧会话的节点 id 在新会话里可能根本不存在
        state.pending_parent = None
        state.branch_pending = False
        state.edit_target = None
        presets.mark_clean()
        ui.current().clear_transcript()
        ui.current().notice(
            f"[新会话] {new_session.id}（尚未保存） · {presets.summary()}",
            console.CYAN,
        )
        return state

    if cmd == "/clone":
        if arg:
            ui.current().notice(
                f"[用法] /clone 不接受参数：复制当前整条活动分支到新会话　收到 {arg!r}", console.CYAN
            )
            return state
        try:
            cloned = Session.clone_branch(
                state.session,
                model_preset=presets.current_name(),
                thinking=presets.thinking(),
            )
        except SessionError as exc:
            ui.current().notice(f"[无法克隆] {exc}", console.RED)
            return state
        source_id = state.session.id
        state.session = cloned
        state.pending_parent = None
        state.branch_pending = False
        state.edit_target = None
        presets.mark_clean()
        # 先清空（TUI）再决定要不要重放：plain 下 clear_transcript() 返回 False，
        # 历史本来就在屏幕上，只需补一行摘要。
        if ui.current().clear_transcript():
            # 清空后如果不重放，屏幕上就只剩摘要——克隆出的是**已有完整分支**的会话，
            # 而不是空会话，整条主线必须像 /resume 一样重建出来。
            # 摘要放在重放**之后**：重放会把视口滚到底，先打的那一行会被长分支顶出屏幕。
            ui.current().replay_branch(cloned)
        name = cloned.path.name if cloned.path else "未保存"
        ui.current().notice(
            f"[已克隆] {cloned.id} ← {source_id} · {len(cloned.entries)} 条 · {name}", console.CYAN
        )
        return state

    if cmd == "/set-prompt":
        return set_prompt(state, arg)

    if cmd == "/resume":
        picked = pick_session(state.session)
        if picked is None:
            return state
        # 先恢复 preset（失败就留在原会话），再真的切过去
        try:
            presets.use_for_session(picked)
        except presets.PresetBootstrap as exc:
            ui.current().notice(f"[无法恢复] {exc}", console.RED)
            return state
        except presets.PresetError as exc:
            ui.current().notice(f"[无法恢复] {exc}", console.RED)
            return state
        state.session = picked
        state.pending_parent = None
        state.branch_pending = False
        state.edit_target = None
        ui.current().clear_transcript()
        announce_resumed(state.session)
        return state

    if cmd == "/export":
        if arg:
            ui.current().notice(f"[用法] /export 不接受参数　收到 {arg!r}", console.CYAN)
            return state
        try:
            path, count = write_branch_markdown(state.session)
        except SessionError as exc:
            ui.current().notice(f"[无法导出] {exc}", console.RED)
            return state
        ui.current().notice(f"[已导出] {count} 条消息 · {path}", console.CYAN)
        return state

    if cmd == "/session":
        print_session_info(state.session)
        return state

    if cmd == "/system":
        ui.current().block(state.session.system_prompt)
        return state

    if cmd == "/params":
        presets.print_params()
        return state

    if cmd == "/preset":
        if arg:
            switch_preset(state, arg)
            return state
        if ui.is_plain():
            lines = [
                console.colorize("/preset <文件名>（行模式不支持选择浮窗）", console.CYAN),
                console.colorize("可用预设：", console.CYAN),
            ]
            lines.extend(text for _key, text in presets.popup_rows())
            ui.current().block("\n".join(lines))
            return state
        choice = ui.current().choose(
            presets.popup_title(),
            presets.popup_rows(),
            "选择预设（回车取消）> ",
            hint="选择一个预设（Ctrl+P 轮换）",
        )
        if choice:
            switch_preset(state, choice)
        return state

    if cmd == "/think":
        apply_think(state, arg)
        return state

    if cmd == "/show-reasoning":
        apply_show_reasoning(arg)
        return state

    if cmd == "/edit":
        target = begin_edit(state.session, arg)
        if target is not None:
            target.previous_pending_parent = state.pending_parent
            target.previous_branch_pending = state.branch_pending
            state.edit_target = target
            state.pending_parent = None
            state.branch_pending = False
        return state

    if cmd == "/edit-prompt":
        if arg:
            ui.current().notice(
                f"[用法] /edit-prompt 不接受参数：改的是本会话存档的提示词　收到 {arg!r}",
                console.CYAN,
            )
            return state
        if not ui.current().supports_edit():
            ui.current().notice(
                "[提示] /edit-prompt 仅在全屏 TUI 下可用（--plain 或非 TTY 时不可用）",
                console.YELLOW,
            )
            return state
        # 只进编辑模式：不写盘、不动 leaf/pending，提交时再与当前存档比较。
        ui.current().begin_edit(state.session.system_prompt, kind="prompt")
        return state

    if cmd == "/tree":
        parent = handle_tree(state.session, arg)
        state.branch_pending = parent is not NO_BRANCH
        state.pending_parent = None if parent is NO_BRANCH else parent  # type: ignore[assignment]
        return state

    ui.current().notice(f"[未知命令] {cmd}（/help 查看可用命令）", console.RED)
    return state
