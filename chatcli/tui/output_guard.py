# -*- coding: utf-8 -*-
"""TUI 独占备用屏幕时，拦截后台线程直接写 stdout/stderr 的输出。

全屏 TUI 自己管理光标与重绘。Web 服务、日志库或未捕获异常一旦直接
``print``，就会把字打到输入框所在的行，整块界面随即错位。这里把非终端
输出收集成完整行，转成 TUI 的 notice 条目；真正的终端控制序列由
``ProcessTerminal.write()`` 经 ``write_terminal()`` 绕过拦截。

只在 ``run_tui()`` 的生命周期内安装，恢复时换成原来的流对象。
"""

from __future__ import annotations

import sys
import threading
from typing import TextIO

from .. import console


class _GuardedStream:
    """代理原流：TUI 终端写入走原流，其余写入交给 guard 收集。"""

    def __init__(self, target: TextIO, guard: "BackgroundOutputGuard", name: str) -> None:
        self._target = target
        self._guard = guard
        self._name = name

    # -- 终端自己的输出：必须原样到达备用屏幕 --------------------------
    def write_terminal(self, data: str) -> int:
        return self._target.write(data)

    def flush_terminal(self) -> None:
        self._target.flush()

    # -- 普通输出：不会碰到终端，改做通知 ------------------------------
    def write(self, data) -> int:
        if not data:
            return 0
        self._guard.feed(self._name, data)
        return len(data)

    def flush(self) -> None:
        # 不主动冲掉半行：print(..., end="") 的片段可能在下一段才成行。
        return None

    # 其余能力（encoding / isatty / fileno / reconfigure ...）全部委托，
    # 否则 console.colorize、Windows 控制台探测等会误判。
    def __getattr__(self, name: str):
        return getattr(self._target, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    @property
    def original(self) -> TextIO:
        return self._target


class BackgroundOutputGuard:
    """把被拦截的输出按行转成 ``notice``。"""

    def __init__(self, sink, *, prefix: str = "[后台] ", limit: int = 4000) -> None:
        self.sink = sink
        self.prefix = prefix
        self.limit = limit
        self._buffers: dict[str, str] = {}
        self._lock = threading.Lock()
        self._installed = False
        self._saved_stdout: TextIO | None = None
        self._saved_stderr: TextIO | None = None
        self._stdout: _GuardedStream | None = None
        self._stderr: _GuardedStream | None = None

    def install(self) -> None:
        if self._installed:
            return
        self._saved_stdout, self._saved_stderr = sys.stdout, sys.stderr
        self._stdout = _GuardedStream(sys.stdout, self, "stdout")
        self._stderr = _GuardedStream(sys.stderr, self, "stderr")
        sys.stdout, sys.stderr = self._stdout, self._stderr
        self._installed = True

    def restore(self) -> None:
        if not self._installed:
            return
        self.flush()
        # 只在当前流仍是我们自己的代理时恢复，避免覆盖测试的 redirect_stdout。
        if sys.stdout is self._stdout and self._saved_stdout is not None:
            sys.stdout = self._saved_stdout
        if sys.stderr is self._stderr and self._saved_stderr is not None:
            sys.stderr = self._saved_stderr
        self._installed = False

    def feed(self, stream: str, data) -> None:
        if isinstance(data, (bytes, bytearray)):
            data = bytes(data).decode("utf-8", "replace")
        if not isinstance(data, str) or not data:
            return
        ready: list[str] = []
        with self._lock:
            buffer = self._buffers.get(stream, "") + data
            pieces = buffer.split("\n")
            self._buffers[stream] = pieces.pop()
            for line in pieces:
                line = line.rstrip("\r").rstrip()
                if line:
                    ready.append(line)
            # 没有换行的超长内容（进度条、异常堆栈）也要及时露出，不能永远压着。
            if len(self._buffers[stream]) > self.limit:
                ready.append(self._buffers[stream][: self.limit] + "…")
                self._buffers[stream] = ""
        for line in ready:
            self._emit(line)

    def flush(self) -> None:
        ready: list[str] = []
        with self._lock:
            for stream, buffer in self._buffers.items():
                text = buffer.strip()
                if text:
                    ready.append(f"{stream}: {text[: self.limit]}")
            self._buffers.clear()
        for line in ready:
            self._emit(line)

    def _emit(self, line: str) -> None:
        try:
            self.sink.notice(self.prefix + line, console.DIM)
        except Exception:
            # 通知通道自身出错时绝不能再次写终端，否则会递归污染屏幕。
            pass
