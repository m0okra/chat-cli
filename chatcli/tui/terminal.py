# -*- coding: utf-8 -*-
"""终端抽象：真终端（Windows 控制台）与假终端（测试用行缓冲模拟器）。

`Terminal` 只暴露渲染层需要的那几个动作。输入不在这里：M3 会另写一个读线程，
把字节喂给事件队列。这样 `Screen` 完全不需要知道键盘的存在，也就完全可测。

## Windows 上的三个坑

1. **没有 SIGWINCH**：resize 只能每帧问一次 `os.get_terminal_size()`。
2. **要让控制台发 VT 序列**，必须 `SetConsoleMode(ENABLE_VIRTUAL_TERMINAL_INPUT)`，
   而且要在关掉行输入/回显之后设（否则前者被覆盖）。探针已确认这在 Windows Terminal
   上生效。
3. **模式设置可能失败**（并发进程抢控制台、被重定向、沙箱里跑）。所有 NOMODE 操作
   都吞掉异常，让程序退化成"能渲染但按键可能不对"，而不是启动即崩。
"""

from __future__ import annotations

import os
import shutil
import sys
from typing import Protocol

from .text import char_width

ALT_SCREEN_ON = "\x1b[?1049h"
ALT_SCREEN_OFF = "\x1b[?1049l"
SYNC_ON = "\x1b[?2026h"
SYNC_OFF = "\x1b[?2026l"
CURSOR_HIDE = "\x1b[?25l"
CURSOR_SHOW = "\x1b[?25h"
# 1003 = 任意鼠标移动都上报（悬停需要）；滚动条只用 1002 收不到“没按键的移动”
MOUSE_ON = "\x1b[?1000h\x1b[?1002h\x1b[?1003h\x1b[?1006h"
MOUSE_OFF = "\x1b[?1006l\x1b[?1003l\x1b[?1002l\x1b[?1000l"
PASTE_ON = "\x1b[?2004h"
PASTE_OFF = "\x1b[?2004l"


class Terminal(Protocol):
    @property
    def columns(self) -> int: ...

    @property
    def rows(self) -> int: ...

    def size(self) -> tuple[int, int]:
        """(columns, rows)。每帧调用一次，用来发现 resize。"""

    def start(self) -> None:
        """进备用屏、开鼠标与粘贴上报、隐藏光标。"""

    def stop(self, *, restore_screen_text: str | None = None) -> None:
        """退出备用屏并恢复控制台模式；`restore_screen_text` 会写回主屏。"""

    def write(self, data: str) -> None: ...

    def flush(self) -> None: ...


# ---------------------------------------------------------------- 真终端


class ProcessTerminal:
    """Windows Terminal / conhost 上的真终端。"""

    def __init__(self) -> None:
        self._saved_in: int | None = None
        self._saved_out: int | None = None
        self._started = False

    # -- 尺寸 ----------------------------------------------------------
    @property
    def columns(self) -> int:
        return self.size()[0]

    @property
    def rows(self) -> int:
        return self.size()[1]

    def size(self) -> tuple[int, int]:
        try:
            size = os.get_terminal_size()
            return max(1, size.columns), max(1, size.lines)
        except OSError:
            fallback = shutil.get_terminal_size((80, 24))
            return max(1, fallback.columns), max(1, fallback.lines)

    # -- 生命周期 ------------------------------------------------------
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._enable_raw()
        self.write(ALT_SCREEN_ON + MOUSE_ON + PASTE_ON + CURSOR_HIDE + "\x1b[2J\x1b[H")
        self.flush()

    def stop(self, *, restore_screen_text: str | None = None) -> None:
        if not self._started:
            return
        self._started = False
        self.write(MOUSE_OFF + PASTE_OFF + CURSOR_SHOW)
        if restore_screen_text is not None:
            # 先回主屏再写，这样才能进 scrollback 被翻页/原生选中
            self.write(ALT_SCREEN_OFF)
            self.write(restore_screen_text)
        else:
            self.write(ALT_SCREEN_OFF)
        self.flush()
        self._restore_modes()

    # -- 输出 ----------------------------------------------------------
    def write(self, data: str) -> None:
        try:
            # TUI 的屏幕绘制不能被 output_guard 当成“后台日志”截走。
            if hasattr(sys.stdout, "write_terminal"):
                sys.stdout.write_terminal(data)  # type: ignore[attr-defined]
            else:
                sys.stdout.write(data)
        except (UnicodeEncodeError, ValueError):
            # 终端已经没了（管道关闭/进程被回收），静默
            pass

    def flush(self) -> None:
        try:
            if hasattr(sys.stdout, "flush_terminal"):
                sys.stdout.flush_terminal()  # type: ignore[attr-defined]
            else:
                sys.stdout.flush()
        except (ValueError, OSError):
            pass

    # -- Windows 控制台模式 --------------------------------------------
    def _enable_raw(self) -> None:
        if os.name != "nt":
            self._enable_raw_posix()
            return
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetStdHandle.argtypes = [wintypes.DWORD]
            k32.GetStdHandle.restype = wintypes.HANDLE
            k32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            k32.GetConsoleMode.restype = wintypes.BOOL
            k32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            k32.SetConsoleMode.restype = wintypes.BOOL

            h_in = k32.GetStdHandle(-10)
            h_out = k32.GetStdHandle(-11)

            saved_in = wintypes.DWORD()
            if k32.GetConsoleMode(h_in, ctypes.byref(saved_in)):
                self._saved_in = saved_in.value
                # 关掉行输入(0x2)/回显(0x4)/加工(0x1)，打开 VT 输入(0x200) 与扩展标志(0x80)
                mode = (saved_in.value & ~0x0007) | 0x0200 | 0x0080
                k32.SetConsoleMode(h_in, wintypes.DWORD(mode))

            saved_out = wintypes.DWORD()
            if k32.GetConsoleMode(h_out, ctypes.byref(saved_out)):
                self._saved_out = saved_out.value
                k32.SetConsoleMode(h_out, wintypes.DWORD(saved_out.value | 0x0004))
        except Exception:
            # 拿不到控制台（被重定向、沙箱、并发进程）：退化成"能写不保证按键"
            self._saved_in = self._saved_out = None

    def _enable_raw_posix(self) -> None:
        try:
            import termios
            import tty

            fd = sys.stdin.fileno()
            self._saved_in = termios.tcgetattr(fd)  # type: ignore[assignment]
            tty.setraw(fd)
        except Exception:
            self._saved_in = None

    def _restore_modes(self) -> None:
        if os.name != "nt":
            if self._saved_in is None:
                return
            try:
                import termios

                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._saved_in)  # type: ignore[arg-type]
            except Exception:
                pass
            self._saved_in = None
            return

        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetStdHandle.argtypes = [wintypes.DWORD]
            k32.GetStdHandle.restype = wintypes.HANDLE
            k32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            if self._saved_in is not None:
                k32.SetConsoleMode(k32.GetStdHandle(-10), wintypes.DWORD(self._saved_in))
            if self._saved_out is not None:
                k32.SetConsoleMode(k32.GetStdHandle(-11), wintypes.DWORD(self._saved_out))
        except Exception:
            pass
        finally:
            self._saved_in = self._saved_out = None


# ---------------------------------------------------------------- 假终端


class FakeTerminal:
    """测试用的最小 VT 模拟器。

    只实现我们自己会写出的那几条序列（绝对定位、擦行、清屏、显隐光标、备用屏），
    多一个字都不支持 —— 一旦渲染器写出了别的序列，测试就会以"屏幕没变化"的形式
    立刻暴露出来，而不是悄悄放过。
    """

    def __init__(self, columns: int = 80, rows: int = 24) -> None:
        self._columns = columns
        self._rows = rows
        self.grid: list[list[str]] = [[" "] * columns for _ in range(rows)]
        self.row = 0
        self.column = 0
        self.cursor_visible = True
        self.alt_screen = False
        self.raw_writes: list[str] = []
        self.main_screen_text = ""
        self._pending = ""

    # -- 尺寸 ----------------------------------------------------------
    @property
    def columns(self) -> int:
        return self._columns

    @property
    def rows(self) -> int:
        return self._rows

    def size(self) -> tuple[int, int]:
        return self._columns, self._rows

    def resize(self, columns: int, rows: int) -> None:
        self._columns, self._rows = columns, rows
        self.grid = [[" "] * columns for _ in range(rows)]
        self.row = min(self.row, rows - 1)
        self.column = min(self.column, columns - 1)

    # -- 生命周期 ------------------------------------------------------
    def start(self) -> None:
        self.alt_screen = True
        self._clear()

    def stop(self, *, restore_screen_text: str | None = None) -> None:
        self.alt_screen = False
        if restore_screen_text is not None:
            self.main_screen_text += restore_screen_text

    # -- 输出 ----------------------------------------------------------
    def write(self, data: str) -> None:
        self.raw_writes.append(data)
        self._pending += data
        self._drain()

    def flush(self) -> None:
        pass

    # -- 断言辅助 ------------------------------------------------------
    def screen_lines(self) -> list[str]:
        """当前屏幕内容（每行去右空格）。"""
        return ["".join(row).rstrip() for row in self.grid]

    def screen_text(self) -> str:
        return "\n".join(self.screen_lines())

    def cursor_position(self) -> tuple[int, int]:
        return self.row, self.column

    # -- 迷你 VT 解析 --------------------------------------------------
    def _clear(self) -> None:
        self.grid = [[" "] * self._columns for _ in range(self._rows)]
        self.row = 0
        self.column = 0

    def _drain(self) -> None:
        text = self._pending
        self._pending = ""
        index = 0
        while index < len(text):
            char = text[index]
            if char == "\x1b":
                consumed = self._handle_escape(text, index)
                if consumed is None:
                    self._pending = text[index:]
                    return
                index += consumed
                continue
            if char == "\r":
                self.column = 0
                index += 1
                continue
            if char == "\n":
                self.row = min(self._rows - 1, self.row + 1)
                index += 1
                continue
            self._put_char(char)
            index += 1

    def _handle_escape(self, text: str, index: int) -> int | None:
        if index + 1 >= len(text):
            return None
        if text[index + 1] != "[":
            return 2
        end = index + 2
        while end < len(text) and not ("@" <= text[end] <= "~"):
            end += 1
        if end >= len(text):
            return None
        params = text[index + 2 : end]
        final = text[end]
        length = end - index + 1
        self._apply_csi(params, final)
        return length

    def _apply_csi(self, params: str, final: str) -> None:
        if final == "H":
            parts = params.split(";")
            row = int(parts[0]) - 1 if parts and parts[0].isdigit() else 0
            col = int(parts[1]) - 1 if len(parts) > 1 and parts[1].isdigit() else 0
            self.row = max(0, min(self._rows - 1, row))
            self.column = max(0, min(self._columns - 1, col))
            return
        if final == "K" and params in ("2", ""):
            self.grid[self.row] = [" "] * self._columns
            return
        if final == "J" and params in ("2", ""):
            self._clear()
            return
        if final == "h" or final == "l":
            on = final == "h"
            if "1049" in params:
                self.alt_screen = on
            elif "25" in params:
                self.cursor_visible = on
            return
        # 其他 CSI 一律忽略（故意的：见类 docstring）

    def _put_char(self, char: str) -> None:
        width = char_width(char)
        if width == 0:
            return
        # 自动折行：写满最后一列后移到下一行行首
        if self.column + width > self._columns:
            self.column = 0
            self.row = min(self._rows - 1, self.row + 1)
        self.grid[self.row][self.column] = char
        if width == 2 and self.column + 1 < self._columns:
            self.grid[self.row][self.column + 1] = ""
        self.column = min(self._columns - 1, self.column + width)
