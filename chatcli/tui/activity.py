# -*- coding: utf-8 -*-
"""输入框上边框的活动指示：一轮对话的阶段机 + 转圈帧。

本模块**不碰终端**，只回答两个问题："现在该显示哪个词"和"该显示第几帧"。把这两样
画进边框的是 `editor.py`，什么时候重绘是 `app.py` 的事，阶段什么时候推进则由
`adapter.py` 在拿到流式 chunk 时调 `advance()`。分开写的好处是阶段推进可以脱离终端
单测（不看画面也能断言"思考之后不会退回等待"）。

移植自 pi：`pi-tui/dist/components/loader.js` 的 `Loader`（10 帧 braille、80ms 一帧、
定时器里换帧再 `requestRender`）+ `StatusIndicator.renderInBorder()`（那一行其实就是
`Loader` 渲染出来的第 2 行）。差异只有一处：pi 整轮只说一个 `Working`，这里按 chunk
的类型分成三档。

三条约定（都是刻意的，别随手改）：

- **只进不退**：`waiting → thinking → answering` 取 rank 最大值。上游会在正文之后
  再补一段思考（interleaved thinking / 思考块回放），按"最后一块是什么"标会中途跳回
  「思考中」，看起来像 bug。
- **相位按整轮计时**：阶段切换只换文字，转圈接着转，不回第 0 帧 —— pi 的 `Loader`
  对象整轮存活，`setMessage()` 只改文本、不动 `currentFrame`，照搬。
- **与 `config.SHOW_REASONING` 无关**：隐藏思考只是不画，思考照常发生、阶段照常推进。
"""

from __future__ import annotations

import time
from collections.abc import Callable

# 与 pi 的 DEFAULT_FRAMES / DEFAULT_INTERVAL_MS 逐字一致：这套 braille 在 Windows
# Terminal 上实测单宽（`text.char_width()` 也按 1 列算），不会破坏 CJK 的列对齐。
FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
INTERVAL_SECONDS = 0.08

WAITING = "waiting"
THINKING = "thinking"
ANSWERING = "answering"

# rank 就是"谁更靠后"，用来实现只进不退
_RANK = {WAITING: 0, THINKING: 1, ANSWERING: 2}
_LABELS = {WAITING: "等待中", THINKING: "思考中", ANSWERING: "回答中"}


class Activity:
    """一轮生成的活动指示：从 `set_busy(True)` 活到 `set_busy(False)`。

    `clock` 可注入（默认 `time.monotonic`），这样黄金画面测试能拿到确定的帧号，
    不必靠 `sleep` 去撞 80ms 的边界。
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self.started = clock()
        self.phase = WAITING

    # -- 阶段 ----------------------------------------------------------
    @property
    def label(self) -> str:
        return _LABELS[self.phase]

    def advance(self, reasoning: bool) -> None:
        """按刚到的 chunk 推进阶段。思考块推「思考中」，正文块推「回答中」。"""
        target = THINKING if reasoning else ANSWERING
        if _RANK[target] > _RANK[self.phase]:
            self.phase = target

    # -- 转圈 ----------------------------------------------------------
    def frame_index(self, now: float | None = None) -> int:
        """当前帧号。`now` 不给就现取时钟（测试可以传确定值）。"""
        current = self._clock() if now is None else now
        elapsed = max(0.0, current - self.started)
        return int(elapsed / INTERVAL_SECONDS) % len(FRAMES)

    def frame(self, now: float | None = None) -> str:
        return FRAMES[self.frame_index(now)]
