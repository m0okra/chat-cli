# -*- coding: utf-8 -*-
"""界面抽象层：命令层只通过这里说话，不再直接 `print()`。

两种后端：

- `PlainUI` —— 就是 `print()` / `input()`。喂单元测试、管道、重定向、`--plain`。
- `TuiUI`（在 `tui/` 下）—— 全屏渲染，应用自持视口。

## 为什么用模块级"当前 UI"而不是层层传参

`tree.py`、`presets.py`、`sessions.py` 这些深调用点都要往外吐字。把 ui 塞进每个函数签名
会污染整条调用链（`dispatch -> handle_tree -> _apply_selection -> ...`），而本仓库已经有
`config` / `sampling` 这类模块级全局状态，风格一致。切后端只调一次 `set_current()`。

## message() 在 plain 下为什么可能什么都不打印

plain 模式里用户敲的字由终端自己回显，程序再从 print 一遍就重复了。所以
`PlainUI.message("user", ...)` 是空操作，而 TUI 后端会真的插入一条用户消息。
"在屏幕上有这行字"是后端的事，不是调用方的事。
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from . import config, console, render

if TYPE_CHECKING:
    from .sessions import Session


@runtime_checkable
class MessageHandle(Protocol):
    """一条正在生成的消息。流式时反复 `append()`，收尾调一次 `end()`。"""

    def append(self, text: str, reasoning: bool = False) -> None:
        """追加一段增量文本。reasoning=True 表示这是思考内容。"""

    def end(self) -> None:
        """本轮结束。后端据此收尾（plain 补一个换行，TUI 收起流式光标）。"""


@runtime_checkable
class UI(Protocol):
    """命令层能用的全部界面能力。

    编辑模式那六个方法只在 TUI 里有真实实现；`PlainUI` 全部返回“不支持/空操作”，
    因为行模式的转录区就是已经滚过的 stdout，既清不掉也做不了亮蓝边框。
    """

    def message(self, role: str, text: str = "") -> MessageHandle:
        """开一条消息。role 取 "user" / "assistant"。"""

    def block(self, text: str) -> None:
        """追加一段一次性多行文本（可含 ANSI）。**不要**预先按宽度换行，渲染方负责重排。"""

    def notice(self, text: str, color: str = console.DIM) -> None:
        """追加一行提示（导出成功、报错、中断……）。"""

    def flash(self, text: str) -> None:
        """在状态行右侧短暂显示一条反馈（plain 下退化为 notice）。"""

    def choose(
        self,
        title: str,
        rows: Sequence[tuple[str, str]],
        prompt: str,
        extra_keys: dict[str, str] | None = None,
        hint: str | None = None,
        initial_key: str | None = None,
    ) -> str | None:
        """在若干行里选一个。rows 是 (key, 已排好的文本行)，返回被选中的 key；取消返回 None。

        用 key 而不是下标，是因为 `/tree` 的选择单位是**节点 id**（行文本里的 `[12]`），
        而 `/resume` 的选择单位是会话序号——两者都能表达或与行文本一一对应。

        `extra_keys` 是“按这个键也当作一个结果返回”的映射，`/tree` 用它实现 `u` 切换。

        `prompt` 是 plain 后端的输入提示（那里真的能打字）；TUI 浮层不能输入，
        所以另给一条只描述键位的 `hint`，不传就退回搬 `prompt`。

        `initial_key` 是浮层打开时要选中（并尽量垂直居中）的行；`/tree` 与 `/edit`
        用它对准当前 leaf。plain 后端忽略它：那里是靠手打编号，没有视口可以居中。
        """


    def set_input(self, text: str) -> None:
        """把文本放进输入区（`/tree` 预填）。plain 后端记为"下一次输入的默认值"。"""

    def consume_prefill(self) -> str | None:
        """取走上一次 `set_input()` 的值（取完就清）。

        plain 后端靠它实现"空回车 = 用预填内容"；TUI 后端返回 None，因为文字
        已经在编辑器里，主循环下一次拿到的就是完整输入。
        """

    def clear_transcript(self) -> bool:
        """清空并重建转录区。返回 True 表示真的清空了（调用方据此决定要不要重放历史）。

        plain 后端的转录区就是已经滚过去的 stdout，清不掉也不需要清 —— 返回 False，
        于是 `/resume` 之类在行模式下依旧是“追加打印”，行为和改造前一致。
        """

    def refresh_transcript(self) -> None:
        """按当前的全局显示开关重绘转录区（`/show-reasoning`）。

        与 `clear_transcript()` 的区别：不清条目、不动滚动位置，只作废渲染缓存。
        plain 后端是空操作：已经滚过去的 `[思考]` 收不回来，只影响之后的输出。
        """

    def request_exit(self, text: str) -> None:
        """请求退出程序，`text` 是给 `choose()` 的默认动作之类的一次性说明。"""

    # -- 编辑模式（仅 TUI 有真实实现） --------------------------------

    def supports_edit(self) -> bool:
        """当前后端是否支持 `/edit` 的编辑模式。"""

    def save_view(self) -> None:
        """进入编辑前保存当前转录区与滚动位置（Esc 恢复用）。"""

    def restore_view(self) -> None:
        """恢复 `save_view()` 保存的画面。"""

    def discard_view(self) -> None:
        """编辑成功，丢弃保存的画面。"""

    def show_branch(self, session: "Session", focus_id: str | None = None) -> None:
        """清空并重放当前分支；`focus_id` 的消息会尽量滚到转录区顶部。"""

    def replay_branch(self, session: "Session", focus_id: str | None = None) -> None:
        """把当前分支**追加**进转录区（不清空）：启动恢复、`/resume`、`/tree` 切分支。

        不叫 `show_branch` 是因为后者在 TUI 下会先清屏（`/edit` 预览需要）；两者都走
        同一套重放装配，所以 TUI 里历史消息和刚聊出来的消息一样能选段、能双击复制。
        """

    def begin_edit(self, text: str, kind: str = "message") -> None:
        """进入编辑模式：预填文本、亮蓝边框、状态行常驻「编辑模式」。

        `kind` 区分编辑对象：`"message"` 是 `/edit` 的历史消息，`"prompt"` 是
        `/edit-prompt` 的系统提示词（状态行文案与提交事件都跟着变）。
        """

    def end_edit(self) -> None:
        """退出编辑模式并清空输入框。"""


# ---------------------------------------------------------------- plain 后端


class _PlainMessage:
    """把 `[思考] …[回答] …` 这段流式打印原样复刻出来。

    前缀是**惰性**打的：思考先到就打 `[思考] `，正文先到就打 `[回答] `。
    排版与 TUI 对齐（`tui/transcript.py` 的 `_needs_gap`）：消息前空一行；
    而思考切正文只换行不空行——两者是同一次输入的两个产物，隔开就像两段话了。
    前缀仍然只在真的有内容时才打，所以空/报错的一轮不会在屏幕上留下多余的空白。

    显示前会按 `config.MERGE_CONSECUTIVE_NEWLINES` 合并连续换行：思考与回答各走一条
    独立的 `StreamingNewlineMerger`，跨 chunk 的连续 `\n` 也能被识别；落盘用的原文
    不经过这里，所以存档不受影响。

    思考段受 `config.SHOW_REASONING` 控制：关闭时整段不打印，正文前也不空行。
    这是界面层的显示判断，`run_turn` 始终把思考交给 handle（TUI 要留着原文回看）。
    """

    def __init__(self, role: str) -> None:
        self.role = role
        self._in_reasoning = False
        self._answer_started = False
        self._started = False
        self.ended = False
        # 前缀把两者隔开了，跨字段的换行不该算成一段
        self._reasoning_merger = render.StreamingNewlineMerger()
        self._answer_merger = render.StreamingNewlineMerger()

    def _begin(self) -> None:
        """整条消息的第一段之前空一行。只做一次。"""
        if self._started:
            return
        self._started = True
        print()

    def append(self, text: str, reasoning: bool = False) -> None:
        if not text:
            return
        if reasoning:
            # 是否显示思考在这里拦：`run_turn` 只负责收集，显示归界面层。
            # TUI 的对应判断在 `MessageEntry._render`（它要保留原文以便回看）。
            if not config.SHOW_REASONING:
                return
            text = self._reasoning_merger.feed(text)
            if not text:
                return
            if not self._in_reasoning:
                self._in_reasoning = True
                self._begin()
                print(console.colorize("[思考] ", console.YELLOW), end="", flush=True)
            print(console.colorize(text, console.DIM), end="", flush=True)
            return
        text = self._answer_merger.feed(text)
        if not text:
            return
        if self._in_reasoning:
            print()   # 收尾思考那一行（不额外空行：思考与回答属于同一次输出）
            self._in_reasoning = False
        if not self._answer_started:
            self._answer_started = True
            self._begin()
            print(console.colorize("[回答] ", console.GREEN), end="", flush=True)
        print(text, end="", flush=True)

    def end(self) -> None:
        if self.ended:
            return
        self.ended = True
        if self._in_reasoning or self._answer_started:
            print(flush=True)


class PlainUI:
    """`print()` / `input()` 后端。所有输出与原实现逐字节一致。"""

    def __init__(self) -> None:
        self._pending_input: str | None = None

    # -- 输出 ----------------------------------------------------------
    def message(self, role: str, text: str = "") -> MessageHandle:
        handle = _PlainMessage(role)
        if text:
            handle.append(text, reasoning=False)
        return handle

    def block(self, text: str) -> None:
        print(text)

    def notice(self, text: str, color: str = console.DIM) -> None:
        print(console.colorize(text, color))

    def flash(self, text: str) -> None:
        self.notice(text, console.CYAN)

    # -- 交互 ----------------------------------------------------------
    def choose(
        self,
        title: str,
        rows: Sequence[tuple[str, str]],
        prompt: str,
        extra_keys: dict[str, str] | None = None,
        hint: str | None = None,
        initial_key: str | None = None,
    ) -> str | None:
        # hint 只服务于 TUI 浮层；plain 这里真的能打字，用 prompt 就行。
        # initial_key 同样只服务于浮层视口：行模式靠手打编号，没有“居中”可谈。
        if title:
            print(title)
        keys = set()
        for key, text in rows:
            keys.add(key)
            print(text)
        try:
            raw = input(console.colorize(prompt, console.CYAN)).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if not raw:
            return None
        if extra_keys and raw in extra_keys:
            return extra_keys[raw]
        if raw in keys:
            return raw
        self.notice(f"[无效编号] {raw}", console.RED)
        return None

    def set_input(self, text: str) -> None:
        """没有"预填"这回事，只能记成下一轮 `input()` 的默认值。

        主循环读到空字符串时用这个值 —— 正好等于老代码里"空回车 = 原样重发"的语义。
        """
        self._pending_input = text

    def take_pending_input(self) -> str | None:
        text = self._pending_input
        self._pending_input = None
        return text

    def consume_prefill(self) -> str | None:
        return self.take_pending_input()

    def clear_transcript(self) -> bool:
        """plain 下转录区就是滚过去的 stdout，清不掉也不需要清。"""
        return False

    def refresh_transcript(self) -> None:
        """plain 下已经打印的 `[思考]` 收不回来；之后的流式与回放会按新开关走。"""

    def request_exit(self, text: str) -> None:
        self.notice(text, console.CYAN)

    # -- 编辑模式：plain 不支持 ----------------------------------------
    def supports_edit(self) -> bool:
        return False

    def save_view(self) -> None:
        pass

    def restore_view(self) -> None:
        pass

    def discard_view(self) -> None:
        pass

    def show_branch(self, session: "Session", focus_id: str | None = None) -> None:
        from .transcript import print_transcript

        print_transcript(session)

    def replay_branch(self, session: "Session", focus_id: str | None = None) -> None:
        # plain 没有自持视口：清不清空都一样，直接把历史打出来
        from .transcript import print_transcript

        print_transcript(session)

    def begin_edit(self, text: str, kind: str = "message") -> None:
        pass

    def end_edit(self) -> None:
        pass


# ---------------------------------------------------------------- 当前后端

_current: UI = PlainUI()


def current() -> UI:
    return _current


def set_current(ui: UI) -> None:
    global _current
    _current = ui


def is_plain() -> bool:
    return isinstance(_current, PlainUI) or not sys.stdout.isatty()
