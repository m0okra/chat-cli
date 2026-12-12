# -*- coding: utf-8 -*-
"""`TuiUI`：把 `UI` 协议接到全屏界面上，并持有帧循环。

## 线程边界（重要）

- **网络**在 worker 线程里跑（`turn.run_turn`），只通过 `message().append()` 往转录区塞字。
  `message()` 拿锁后改条目并 `request_render()`，主线程下一帧就能看到。
- **会话落盘**永远在主线程：worker 只把结果丢进队列，主线程 `finish_turn()` 才写 jsonl。
  这样 `/tree` 之类读会话的操作不会被并发的写打断。
- **按键**由读线程塞进队列，主线程 drain。所以流式回答期间界面依然能滚动、能中断。

## 为什么不是"UI 直接调用 do_turn"

那样 UI 就得知道会话、采样、提示词、回退规则。反过来，让 `main.py` 通过
`run(handler)` 拿事件、自己决定做什么，UI 就只负责"显示 + 收集按键"。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable

from .. import console
from ..transcript import branch_items
from .app import App, StatusInfo
from .editor import Completion, Editor
from .input import InputReader, Key, Mouse, Paste, classify
from .panel import Panel
from .terminal import ProcessTerminal, Terminal
from .transcript import BlockEntry, MessageEntry, NoticeEntry, Transcript, replay_entries
from .output_guard import BackgroundOutputGuard
from . import clipboard

import os

# 双击判定：两次左键按下落在**同一行**、间隔不超过这个跨度，就算双击。
# 取 Windows 默认的双击间隔；不做选词，所以列位置不参与判定（复制的是整段）。
DOUBLE_CLICK_SECONDS = 0.5


# ---------------------------------------------------------------- 高层事件


@dataclass(frozen=True)
class Submit:
    text: str


@dataclass(frozen=True)
class Interrupt:
    """Ctrl+C / 生成中按 Esc。"""


@dataclass(frozen=True)
class Exit:
    """Ctrl+C（输入为空）/ Ctrl+D（输入为空）—— 与旧行为一致：立即退出。"""


@dataclass(frozen=True)
class ToggleTree:
    """Esc（既不在生成中、树也没开着）。"""


@dataclass(frozen=True)
class RotatePreset:
    """Ctrl+P：按文件名开序轮换模型预设（仅 TUI）。"""


@dataclass(frozen=True)
class ToggleReasoning:
    """Ctrl+R：显示/隐藏思考内容（仅 TUI，纯显示开关）。"""


@dataclass(frozen=True)
class EditSubmit:
    """编辑模式里按 Enter 提交的被改文本。"""

    text: str


@dataclass(frozen=True)
class CancelEdit:
    """编辑模式里按 Esc：退出模式、清空输入，并恢复进入前的分支/画面。"""


@dataclass(frozen=True)
class PromptEditSubmit:
    """`/edit-prompt` 编辑模式里按 Enter 提交的提示词全文。"""

    text: str


@dataclass(frozen=True)
class CancelPromptEdit:
    """`/edit-prompt` 编辑模式里按 Esc：只退出模式（提示词没被预览过，无需恢复画面）。"""


HighLevel = (
    Submit
    | Interrupt
    | Exit
    | ToggleTree
    | RotatePreset
    | ToggleReasoning
    | EditSubmit
    | CancelEdit
    | PromptEditSubmit
    | CancelPromptEdit
)


@dataclass
class _ViewSnapshot:
    """编辑预览前的转录区与滚动位置快照。"""

    entries: list
    top: int
    follow: bool
    sel_area: str
    sel_anchor: tuple[int, int] | None
    sel_focus: tuple[int, int] | None


class _TuiMessage:
    """流式句柄。每次 append 都拿锁、标脏、请求重绘。"""

    def __init__(self, ui: "TuiUI", entry: MessageEntry) -> None:
        self._ui = ui
        self._entry = entry

    def append(self, text: str, reasoning: bool = False) -> None:
        if not text:
            return
        with self._ui.lock:
            self._entry.append(text, reasoning)
            self._ui.transcript.touch(self._entry)
            # 输入框上边框的阶段指示：思考块→思考中，正文块→回答中（只进不退）
            self._ui.editor.advance_activity(reasoning)
        self._ui.app.request_render()

    def end(self) -> None:
        with self._ui.lock:
            self._entry.finish()
            self._ui.transcript.touch(self._entry)
        self._ui.app.request_render()


class TuiUI:
    """实现 `chatcli.ui.UI` 的全屏后端。"""

    def __init__(
        self,
        terminal: Terminal | None = None,
        *,
        commands: list[Completion] | None = None,
        status_provider: Callable[[], StatusInfo] | None = None,
        tick_seconds: float = 1 / 60,
    ) -> None:
        self.terminal = terminal or ProcessTerminal()
        self.transcript = Transcript()
        self.editor = Editor(commands=commands, rows_provider=lambda: self.terminal.rows)
        self.app = App(self.terminal, self.transcript, self.editor, tick_seconds=tick_seconds)
        self.reader = InputReader()
        self.lock = threading.RLock()
        self.running = True   # UI 是否“活着”；quit()/stop() 置 False
        self.status_provider = status_provider or (lambda: StatusInfo())
        self._handler: Callable[[HighLevel], None] | None = None
        self._busy = False          # 正在生成回答
        self._panel: Panel | None = None
        self._gesture: str | None = None   # scrollbar | selection | None
        self._scroll_remainder = 0.0
        self._last_autoscroll = 0.0
        self._last_press: tuple[float, int] | None = None   # (时刻, 转录区绝对行)，双击用
        self.edit_mode = False
        self.edit_kind = "message"   # message | prompt
        self._saved_view: _ViewSnapshot | None = None
        # 当前帧产生的高层事件；主循环在处理帧内下一项输入前可检查。
        self.pending_events: list = []

    # -- 生命周期 ------------------------------------------------------
    def start(self) -> None:
        self.terminal.start()
        self.reader.start()
        self.app.request_render()

    def stop(self) -> None:
        self.running = False
        width = max(1, self.terminal.columns)
        text = "\n".join(self.transcript.all_lines(max(1, width - 1)))
        self.reader.stop()
        self.terminal.stop(restore_screen_text=text + "\n" if text else None)

    def request_render(self) -> None:
        self.app.request_render()

    # -- 主循环 --------------------------------------------------------
    def run(self, handler: Callable[[HighLevel], None], on_tick: Callable[[], None] | None = None) -> None:
        self._handler = handler
        self.running = True
        # 备用屏幕由 TUI 独占：Web 服务/日志/未捕获异常直接 print 会把
        # 输入框顶掉。所有非终端输出都收集成 notice。
        output_guard = BackgroundOutputGuard(self)
        output_guard.install()
        try:
            self._loop(on_tick)
        finally:
            output_guard.restore()

    def _loop(self, on_tick: Callable[[], None] | None = None) -> None:
        last = time.monotonic()
        while self.running:
            started = time.monotonic()
            if on_tick is not None:
                on_tick()
            self._pump_input(on_tick)
            # 帧末处理 worker 完成与浮层打开期间暂存的 Web 动作。
            if on_tick is not None:
                on_tick()
            # 窗口尺寸变了要主动重绘：Windows 没有 SIGWINCH，只能每帧问一次
            if tuple(self.terminal.size()) != (self.app.screen.width, self.app.screen.height):
                self.app.request_render()
            self.app.status = self._status()
            # 拖选到顶部/底部边缘时持续自动滚
            if self.app.sel_drag_edge != 0 and started - self._last_autoscroll >= 0.06:
                self.app.tick_autoscroll()
                self._last_autoscroll = started
            due = self._frame_due(started - last >= 0.2)
            last = started
            if due:
                self.app.render_frame()
            elapsed = time.monotonic() - started
            time.sleep(max(0.0, self.app.tick_seconds - elapsed) if due else 0.01)

    def quit(self) -> None:
        self.running = False

    def _frame_due(self, force: bool) -> bool:
        if force:
            return True
        return self.app.dirty or self.app.flash_active()

    def _pump_input(self, on_tick: Callable[[], None] | None = None) -> None:
        for event in self.reader.poll():
            self.pending_events.clear()
            try:
                self._handle_event(event)
            except Exception as exc:  # 一个按键处理出错不该让整个会话挂掉
                self.notice(f"[界面错误] {exc!r}", console.RED)
            if on_tick is not None and self.pending_events:
                on_tick()

    def _handle_event(self, event) -> None:
        handler = self._handler
        if handler is None:
            return
        self.pending_events.append(event)
        if self._panel is not None:
            # 浮层开着：键全归浮层，其它事件丢弃（不留给编辑器）
            if isinstance(event, Key):
                name = classify(event.data)
                # 单个可打印字符（如 `/tree` 里的 `u`）要按原字符匹配 extra_keys，
                # 否则 classify 一律返回 "text"，浮层就永远等不到那个键。
                if name == "text" and event.data in self._panel.extra_keys:
                    name = event.data
                self._panel.handle(name)
                self.app.request_render()
            return
        if isinstance(event, Paste):
            self.editor.paste(event.text)
            self.app.request_render()
            return
        if isinstance(event, Mouse):
            self._handle_mouse(event)
            return
        if not isinstance(event, Key):
            return

        name = classify(event.data)
        if self.edit_mode:
            prompting = self.edit_kind == "prompt"
            if name == "esc":
                self._leave_edit_mode()
                handler(CancelPromptEdit() if prompting else CancelEdit())
                return
            if name == "ctrl+c":
                self.editor.clear()
                self.app.request_render()
                return
            if name == "enter":
                text = self.editor.submit_text()
                handler(PromptEditSubmit(text) if prompting else EditSubmit(text))
                return
            if name == "ctrl+d" and not self.editor.text:
                return   # 编辑模式不退出程序；空输入时也不做事
        if name == "ctrl+c":
            if self._busy:
                handler(Interrupt())
            elif self.editor.text:
                self.editor.clear()
                self.app.request_render()
            else:
                handler(Exit())
            return
        if name == "ctrl+d" and not self.editor.text:
            handler(Exit())
            return
        if name == "esc":
            if self._busy:
                handler(Interrupt())
            else:
                handler(ToggleTree())
            return
        if name in {"ctrl+end"}:
            self.app.scroll_to_bottom()
            return
        if name in {"ctrl+home"}:
            self.app.scroll_to_top()
            return
        if name in {"pgup", "pgdn"}:
            self.app.scroll_page(1 if name == "pgdn" else -1)
            return

        if name == "ctrl+p" and not self.edit_mode:
            # 轮换模型预设：只改运行时，落盘要等下一条消息（见 presets.persist_if_dirty）
            handler(RotatePreset())
            return

        if name == "ctrl+r" and not self.edit_mode:
            # 纯显示开关：不动请求/会话，由上层决定是否受生成中限制
            handler(ToggleReasoning())
            return

        result = self.editor.handle(event.data)
        if result == "submit":
            text = self.editor.submit_text().strip()
            self.editor.clear()
            if text:
                self.editor.remember(text)
                handler(Submit(text))
            self.app.request_render()
        elif result == "changed":
            self.app.request_render()

    def _handle_mouse(self, event: Mouse) -> None:
        app = self.app
        width = app.screen.width
        transcript_h = app.transcript_height()
        if event.kind == "move":
            app.update_scrollbar_hover(event.x, event.y)
            return
        if event.kind != "drag":
            # 拖动中不重新判定：拖滑块时指针会离开滚动条列，但滑块应保持激活
            app.update_scrollbar_hover(event.x, event.y)
        on_scrollbar = event.x >= width - 1 and app.scrollbar_geometry() is not None

        if event.kind == "wheel":
            # 滚轮 3 行/格；上滚离开底部跟随，下滚到底自动恢复
            direction = -1 if event.button == 64 else 1
            app.scroll_by(direction * 3)
            return

        if event.kind == "press" and event.button == 2:
            # 右键粘贴：鼠标上报一开，Windows Terminal 自己就不处理右键了
            try:
                text = clipboard.read_text()
            except Exception:  # 剪贴板里的意外不该把界面搞崩
                text = None
            if text:
                self.editor.paste(text)
                app.request_render()
            else:
                self.flash("剪贴板里没有文本")
            return

        if event.kind == "press" and event.button == 0:
            if on_scrollbar:
                self._last_press = None   # 落在非正文行：双击计时作废
                app.scrollbar_press(event.y)
                self._gesture = "scrollbar"
            elif app.jump_label_hit(event.y, event.x):
                # 点 “↓ 点击移动至最下 · Ctrl+End” = 回到底部并恢复跟随
                self._last_press = None
                app.scroll_to_bottom()
                self._gesture = None
            elif event.y < transcript_h:
                if self._double_click(event.y):
                    return
                app.begin_selection(event.y, event.x)
                self._gesture = "selection"
            elif event.y < app.screen.height - 1:
                # 输入区紧贴转录区（屏幕最后一行是状态行，不可选）
                self._last_press = None
                app.begin_selection(event.y - transcript_h, event.x, area="dock")
                self._gesture = "selection"
            return

        if event.kind == "drag":
            self._last_press = None   # 拖过就不是双击了
            # 按手势决定，而不是看当前指针在哪列：拖滚动条时指针会离开滚动条列，
            # 那时候绝不能把它当成“拖选”，否则拖滑块会意外选中文字。
            if self._gesture == "scrollbar":
                app.scrollbar_drag(event.y)
            elif self._gesture == "selection":
                if app.sel_area == "dock":
                    app.update_selection(event.y - transcript_h, event.x, in_transcript=False)
                else:
                    app.update_selection(event.y, event.x)
            return

        if event.kind == "release" and event.button == 0:
            if self._gesture == "selection" and app.sel_anchor is not None:
                text = app.end_selection()
                if text:
                    try:
                        ok = clipboard.write_text(text)
                    except Exception:
                        ok = False
                    count = len(text)
                    self.flash(f"已复制 {count} 字" if ok else f"已选中 {count} 字（写剪贴板失败）")
                app.request_render()
            app.scrollbar_release()
            app.update_scrollbar_hover(event.x, event.y)
            self._gesture = None
            return

    # -- 双击复制 ------------------------------------------------------
    def _double_click(self, row: int) -> bool:
        """转录区里的左键按下：同一行、间隔 ≤ `DOUBLE_CLICK_SECONDS` → 复制那一段。

        返回 True 表示这一下被双击吃掉了（不再开选区）。计时器在复制后清零，所以三连击
        按“新的一对的第一下”算，不会连着复制两次。
        """
        now = time.monotonic()
        line = self.app.top + row
        last = self._last_press
        self._last_press = (now, line)
        if last is None or last[1] != line or now - last[0] > DOUBLE_CLICK_SECONDS:
            return False
        self._last_press = None
        self._gesture = None
        self.app.clear_selection()   # 第一下按下留下的空选区
        self._copy_row(row)
        return True

    def _copy_row(self, row: int) -> None:
        """复制 row 所在的那一段**原文**；不是消息正文（空行/统计行/提示）就静默不回应。"""
        target = self.app.copy_at_row(row)
        if target is None:
            return
        _part, text = target
        if not text:
            # 重放里正文为空的 assistant 显示的是占位文案，那不是原文
            self.flash("该消息没有正文")
            return
        try:
            ok = clipboard.write_text(text)
        except Exception:   # 剪贴板里的意外不该把界面搞崩
            ok = False
        count = len(text)
        self.flash(f"已复制 {count} 字" if ok else f"已复制 {count} 字（写剪贴板失败）")

    # -- UI 协议 -------------------------------------------------------
    def message(self, role: str, text: str = ""):
        entry = MessageEntry(role)
        if text:
            # 带了完整内容才是一次性消息；否则留在 streaming 状态，等 end() 收尾，
            # 中间才能看到末尾的 ▍ 光标
            entry.append(text)
            entry.finish()
        with self.lock:
            self.transcript.add(entry)
        self.app.request_render()
        return _TuiMessage(self, entry)

    def streaming_message(self):
        """控制器创建一个同时发往 TUI 与 SSE 的流式消息条目。"""
        return self.message("assistant")

    def block(self, text: str) -> None:
        with self.lock:
            self.transcript.add(BlockEntry(text))
        self.app.request_render()

    def notice(self, text: str, color: str = console.DIM) -> None:
        with self.lock:
            self.transcript.add(NoticeEntry(text, color))
        self.app.request_render()

    def choose(
        self,
        title: str,
        rows,
        prompt: str,
        extra_keys: dict[str, str] | None = None,
        hint: str | None = None,
        initial_key: str | None = None,
    ) -> str | None:
        """阻塞式浮层选择。

        为什么能阻塞：调用它的是**主线程**里的命令分发（`dispatch -> handle_tree`），
        而主循环此时正停在这个调用里。所以我们在这里开一个嵌套小循环自己泵输入、
        自己渲染，退出时把控制权还给外层的 `run()`。这样 `tree.py` / `sessions.py`
        里那句 `ui.choose(...)` 依旧是同步调用，一行都不用改。
        """
        panel = Panel(str(title), list(rows), prompt, extra_keys, hint, initial_key)
        with self.lock:
            self._panel = panel
        self.app.panel = panel
        self.app.request_render()
        while not panel.done and self.running:
            self._pump_input()
            # 浮层选择期间不重入 Web 动作；它们留在外层主循环处理。
            self.app.status = self._status()
            self.app.render_frame()
            time.sleep(self.app.tick_seconds)
        with self.lock:
            self._panel = None
        self.app.panel = None
        self.app.request_render()
        return None if panel.cancelled else panel.result

    def set_input(self, text: str) -> None:
        self.editor.set_text(text)
        self.app.request_render()

    # -- 编辑模式 ------------------------------------------------------
    def supports_edit(self) -> bool:
        return True

    def save_view(self) -> None:
        app = self.app
        self._saved_view = _ViewSnapshot(
            entries=list(self.transcript.entries),
            top=app.top,
            follow=app.follow,
            sel_area=app.sel_area,
            sel_anchor=app.sel_anchor,
            sel_focus=app.sel_focus,
        )

    def restore_view(self) -> None:
        snapshot = self._saved_view
        self._saved_view = None
        if snapshot is None:
            self.app.request_render()
            return
        with self.lock:
            self.transcript.set_entries(snapshot.entries)
        app = self.app
        app.top = snapshot.top
        app.follow = snapshot.follow
        app.sel_area = snapshot.sel_area
        app.sel_anchor = snapshot.sel_anchor
        app.sel_focus = snapshot.sel_focus
        app.sel_drag_edge = 0
        app._scrollbar_drag = False
        app.request_render()

    def discard_view(self) -> None:
        self._saved_view = None

    def show_branch(self, session, focus_id: str | None = None) -> None:
        """清空后重放分支（`/edit` 预览与提交用）。"""
        with self.lock:
            self.transcript.clear()
        self.app.clear_selection()
        self._last_press = None
        self.replay_branch(session, focus_id)

    def replay_branch(self, session, focus_id: str | None = None) -> None:
        """把当前分支**追加**进转录区：启动恢复、`/resume`、`/tree` 切分支。

        重放走 `branch_items()` + `replay_entries()`：历史消息与刚聊出来的消息一样是
        `MessageEntry`，所以照样能选段、能双击复制。focus 定位不再「数文本行」，而是问
        转录区「那一段的第一行在第几行」——思考折行、前插空行都算在它自己头上。
        """
        items = branch_items(session)
        view = replay_entries(items or [])
        width = max(1, self.app._body_width())
        with self.lock:
            for entry in view.entries:
                self.transcript.add(entry)
        anchor = view.anchors.get(focus_id) if focus_id else None
        if items is None:
            self.notice("[历史] 当前分支还没有消息", console.CYAN)
        elif anchor is None:
            self.app.scroll_to_bottom()
        else:
            entry, part = anchor
            line = self.transcript.line_of_part(entry, part, width)
            self.app.scroll_to_line(line or 0)
        self.app.request_render()

    def begin_edit(self, text: str, kind: str = "message") -> None:
        self.edit_mode = True
        self.edit_kind = kind
        self.editor.set_text(text)
        self.editor.set_editing(True)
        self.editor.set_completion_enabled(False)
        self.app.request_render()

    def _leave_edit_mode(self) -> None:
        self.edit_mode = False
        self.edit_kind = "message"
        self.editor.set_editing(False)
        self.editor.set_completion_enabled(True)
        self.editor.clear()
        self.app.request_render()

    def end_edit(self) -> None:
        self._leave_edit_mode()

    def _status(self) -> StatusInfo:
        status = self.status_provider()
        if self.edit_mode:
            # 不能原地改 status_provider 返回的对象：测试里它可能被复用
            label = "编辑提示词" if self.edit_kind == "prompt" else "编辑模式"
            status = StatusInfo(left=status.left, middle=status.middle, right=label)
        return status

    def consume_prefill(self) -> str | None:
        # TUI 下预填就是真的写在编辑器里；主循环下一次拿到的输入已经带着它
        return None

    def clear_transcript(self) -> bool:
        with self.lock:
            self.transcript.clear()
        self.app.clear_selection()
        self._last_press = None
        self.app.scroll_to_bottom()
        self.app.request_render()
        return True

    def refresh_transcript(self) -> None:
        """显示开关变了：只作废渲染缓存并重绘，不清条目、不动选区。"""
        with self.lock:
            self.transcript.invalidate_all()
        self.app.request_render()

    def request_exit(self, text: str) -> None:
        self.notice(text, console.CYAN)

    # -- 供 main.py 使用 ----------------------------------------------
    def set_busy(self, busy: bool) -> None:
        """生成开关。也是上边框活动指示的生命周期：开→建，关→清。

        阶段推进不在这里，在 `_TuiMessage.append()`（那里才看得到 chunk 是思考还是
        正文）；这里只管出生与销毁，所以“等待中”会持续到第一个 chunk 到货。
        """
        self._busy = busy
        if busy:
            self.editor.start_activity()
        else:
            self.editor.stop_activity()
        self.app.request_render()

    def flash(self, text: str) -> None:
        self.app.flash(text)

    @property
    def busy(self) -> bool:
        return self._busy

    def scroll_to_bottom(self) -> None:
        self.app.scroll_to_bottom()


def stdin_is_tty() -> bool:
    if os.environ.get("PI_TUI_PLAIN"):
        return False
    try:
        return os.isatty(0) and os.isatty(1)
    except OSError:
        return False
