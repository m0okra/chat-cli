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
from .app import App, StatusInfo
from .editor import Completion, Editor
from .input import InputReader, Key, Mouse, Paste, classify
from .panel import Panel
from .terminal import ProcessTerminal, Terminal
from .transcript import BlockEntry, MessageEntry, NoticeEntry, Transcript
from . import clipboard

import os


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


HighLevel = Submit | Interrupt | Exit | ToggleTree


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
        last = time.monotonic()
        while self.running:
            started = time.monotonic()
            if on_tick is not None:
                on_tick()
            self._pump_input()
            # 窗口尺寸变了要主动重绘：Windows 没有 SIGWINCH，只能每帧问一次
            if tuple(self.terminal.size()) != (self.app.screen.width, self.app.screen.height):
                self.app.request_render()
            self.app.status = self.status_provider()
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

    def _pump_input(self) -> None:
        for event in self.reader.poll():
            try:
                self._handle_event(event)
            except Exception as exc:  # 一个按键处理出错不该让整个会话挂掉
                self.notice(f"[界面错误] {exc!r}", console.RED)

    def _handle_event(self, event) -> None:
        handler = self._handler
        if handler is None:
            return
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
                app.scrollbar_press(event.y)
                self._gesture = "scrollbar"
            elif app.jump_label_hit(event.y, event.x):
                # 点 “↓ 点击移动至最下 · Ctrl+End” = 回到底部并恢复跟随
                app.scroll_to_bottom()
                self._gesture = None
            elif event.y < transcript_h:
                app.begin_selection(event.y, event.x)
                self._gesture = "selection"
            elif event.y < app.screen.height - 1:
                # 输入区紧贴转录区（屏幕最后一行是状态行，不可选）
                app.begin_selection(event.y - transcript_h, event.x, area="dock")
                self._gesture = "selection"
            return

        if event.kind == "drag":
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
    ) -> str | None:
        """阻塞式浮层选择。

        为什么能阻塞：调用它的是**主线程**里的命令分发（`dispatch -> handle_tree`），
        而主循环此时正停在这个调用里。所以我们在这里开一个嵌套小循环自己泵输入、
        自己渲染，退出时把控制权还给外层的 `run()`。这样 `tree.py` / `sessions.py`
        里那句 `ui.choose(...)` 依旧是同步调用，一行都不用改。
        """
        panel = Panel(str(title), list(rows), prompt, extra_keys)
        with self.lock:
            self._panel = panel
        self.app.panel = panel
        self.app.request_render()
        while not panel.done and self.running:
            self._pump_input()
            self.app.status = self.status_provider()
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

    def consume_prefill(self) -> str | None:
        # TUI 下预填就是真的写在编辑器里；主循环下一次拿到的输入已经带着它
        return None

    def clear_transcript(self) -> bool:
        with self.lock:
            self.transcript.clear()
        self.app.clear_selection()
        self.app.scroll_to_bottom()
        self.app.request_render()
        return True

    def request_exit(self, text: str) -> None:
        self.notice(text, console.CYAN)

    # -- 供 main.py 使用 ----------------------------------------------
    def set_busy(self, busy: bool) -> None:
        self._busy = busy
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
