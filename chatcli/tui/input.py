# -*- coding: utf-8 -*-
"""输入层：读线程 + 转义序列切分 + 按键分类。

## 为什么要单独一个线程

Windows 上 `stdin` 不能被 `select()`，`msvcrt.kbhit()` 又只在按键时可靠、拿不到鼠标与
粘贴。所以只能：一个线程阻塞在 `os.read(0, n)`，把字节丢进队列，主线程按帧 drain。
好处是流式回答期间界面依然能响应按键与滚动。

## 为什么要自己切分序列

`os.read` 返回的是**任意长度的字节块**：`\\x1b[<35;20;5m` 可能被拆成三段到货。
所以这里维护一个缓冲，按 CSI / SS3 / OSC / APC / 裸 ESC 的规则找出**完整**的序列，
不完整的留在缓冲里等下一块。裸 ESC 有 10ms 超时（SSH 下可以用环境变量调大），
否则单独按 Esc 永远等不到后续字节。

**连着的两个 ESC 必须拆开算**（`\\x1b\\x1b[<35;61;31M` = 用户按 Esc + 鼠标移动）。
按「ESC + 单字符 = Alt+key」把它们并成一个事件，第二个 ESC 被吃掉后剩下的
`[<35;61;31M` 就变成“正文”被插进输入区——实测过：按住 Esc 拖鼠标，输入区里会多出这串字。
所以只把前一个 ESC 当按键吐出去，后一个重新参与切分。

**控制字节同理，必须各自成一个事件**。`classify()` 只认得单字节控制码，把
`\\x7f\\x7f`（长按退格）或 `\\r\\r`（连按回车）打包成一个 `Key`，它就会返回 `text`
而把控制码插进正文；更坑的是这些字符 `char_width=0`，屏幕上完全看不见。所以
“连续可打印字符聚成一个事件”只对**可打印**字符生效。

**UTF-8 也要跨块解码**：一次 `read` 的上限是 4096 字节，一块切在多字节字符中间时
逐块 `bytes.decode("utf-8", "replace")` 会把它变成两个 `�`（大段粘贴最容易碰到），
所以这里挂一个增量解码器。

## 坐标约定

SGR 鼠标给的坐标是 **1-based**（探针实测），这里统一减 1 变成 0-based，与渲染层一致。
"""

from __future__ import annotations

import codecs
import os
import threading
import time
from dataclasses import dataclass
from queue import Empty, Queue

ESC_TIMEOUT_SECONDS = float(os.environ.get("PI_TUI_ESC_TIMEOUT", "0.01"))


@dataclass(frozen=True)
class Key:
    data: str


@dataclass(frozen=True)
class Paste:
    text: str


@dataclass(frozen=True)
class Mouse:
    kind: str     # press | release | drag | move | wheel
    button: int   # 0 左 / 1 中 / 2 右 / 3 无按键（move）；64 滚轮上 / 65 滚轮下
    x: int
    y: int


Event = Key | Paste | Mouse


# ---------------------------------------------------------------- 按键分类

_CONTROL = {
    "\x01": "ctrl+a",
    "\x02": "ctrl+b",
    "\x03": "ctrl+c",
    "\x04": "ctrl+d",
    "\x05": "ctrl+e",
    "\x06": "ctrl+f",
    "\x07": "ctrl+g",
    "\x08": "backspace",
    "\x09": "tab",
    "\x0a": "ctrl+j",
    "\x0b": "ctrl+k",
    "\x0c": "ctrl+l",
    "\x0e": "ctrl+n",
    "\x10": "ctrl+p",
    "\x12": "ctrl+r",
    "\x15": "ctrl+u",
    "\x17": "ctrl+w",
    "\x1a": "ctrl+z",
    "\r": "enter",
    "\x7f": "backspace",
}

_CSI = {
    "\x1b[A": "up",
    "\x1b[B": "down",
    "\x1b[C": "right",
    "\x1b[D": "left",
    "\x1b[H": "home",
    "\x1b[F": "end",
    "\x1b[1~": "home",
    "\x1b[4~": "end",
    "\x1b[7~": "home",
    "\x1b[8~": "end",
    "\x1b[3~": "delete",
    "\x1b[5~": "pgup",
    "\x1b[6~": "pgdn",
    "\x1b[Z": "shift+tab",
    "\x1b[1;5A": "ctrl+up",
    "\x1b[1;5B": "ctrl+down",
    "\x1b[1;5C": "ctrl+right",
    "\x1b[1;5D": "ctrl+left",
    "\x1b[1;5H": "ctrl+home",
    "\x1b[1;5F": "ctrl+end",
    "\x1b[1;2C": "shift+right",
    "\x1b[1;2D": "shift+left",
    "\x1b\r": "alt+enter",
    "\x1b[13;2u": "shift+enter",
}

PASTE_START = "\x1b[200~"
PASTE_END = "\x1b[201~"


def _is_control(char: str) -> bool:
    """ASCII 控制字符（含 DEL）。空串返回 False。

    这类字节**必须单独成一个事件**：`classify()` 只认得单字节的控制码，
    `"\\x7f\\x7f"` 打包成一个 `Key` 就会被判成 `text` 整段插进输入区。
    """
    return bool(char) and (char < " " or char == "\x7f")


def classify(data: str) -> str:
    """把一个完整序列翻译成按键名；普通文字返回 "text"。"""
    if data == "\x1b":
        return "esc"
    if data in _CONTROL:
        return _CONTROL[data]
    if data in _CSI:
        return _CSI[data]
    if data.startswith("\x1b"):
        return "unknown"
    if _is_control(data[:1]):
        # 没登记过的控制码（Ctrl+V 的 0x16 之类）：宁可不做事，也绝不能当正文插进输入区
        return "unknown"
    return "text"


def is_text(data: str) -> bool:
    return classify(data) == "text"


# ---------------------------------------------------------------- 切分

_MOUSE_SGR = None


def _parse_mouse(seq: str) -> Mouse | None:
    global _MOUSE_SGR
    if _MOUSE_SGR is None:
        import re

        _MOUSE_SGR = re.compile(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])")
    match = _MOUSE_SGR.fullmatch(seq)
    if not match:
        return None
    code = int(match.group(1))
    x = int(match.group(2)) - 1
    y = int(match.group(3)) - 1
    final = match.group(4)
    base = code & 3
    if code & 64:  # 滚轮
        return Mouse("wheel", 64 + base, x, y)
    if code & 32:  # 移动：低两位为 3 表示没有按键（悬停）
        return Mouse("move", base, x, y) if base == 3 else Mouse("drag", base, x, y)
    return Mouse("release" if final == "m" else "press", base, x, y)


def split_sequences(buffer: str) -> tuple[list[Event], str]:
    """把缓冲切成完整事件，返回 (事件列表, 剩余不完整部分)。"""
    events: list[Event] = []
    index = 0
    length = len(buffer)
    while index < length:
        if buffer.startswith(PASTE_START, index):
            end = buffer.find(PASTE_END, index + len(PASTE_START))
            if end == -1:
                return events, buffer[index:]
            events.append(Paste(buffer[index + len(PASTE_START) : end]))
            index = end + len(PASTE_END)
            continue

        char = buffer[index]
        if char != "\x1b":
            if _is_control(char):
                # 控制字节（\r / \x7f / \x03 …）自己成一个事件：与相邻的字符合并的话，
                # classify() 就认不出来，最终会被当 text 插进正文（而且它 char_width=0，
                # 屏幕上完全看不见）。`\x7f\x7f` 长按退格、`\r\r` 连按回车都是这条。
                events.append(Key(char))
                index += 1
                continue
            # 连续的可打印字符（含中文）作为一个事件，避免逐字入队
            end = index + 1
            while end < length and buffer[end] != "\x1b" and not _is_control(buffer[end]):
                end += 1
            events.append(Key(buffer[index:end]))
            index = end
            continue

        if index + 1 >= length:
            return events, buffer[index:]  # 裸 ESC，等超时
        kind = buffer[index + 1]
        if kind == "[":
            end = index + 2
            while end < length and not ("@" <= buffer[end] <= "~"):
                end += 1
            if end >= length:
                return events, buffer[index:]
            seq = buffer[index : end + 1]
            if seq.startswith("\x1b[<"):
                mouse = _parse_mouse(seq)
                if mouse is not None:
                    events.append(mouse)
            else:
                events.append(Key(seq))
            index = end + 1
            continue
        if kind == "O":
            if index + 2 >= length:
                return events, buffer[index:]
            events.append(Key(buffer[index : index + 3]))
            index += 3
            continue
        if kind in "_^]X":
            # OSC / APC / PM / SOS：以 BEL 或 ST 结束
            end = index + 2
            while end < length:
                if buffer[end] == "\x07":
                    end += 1
                    break
                if buffer[end] == "\x1b" and end + 1 < length and buffer[end + 1] == "\\":
                    end += 2
                    break
                end += 1
            else:
                return events, buffer[index:]
            index = end
            continue
        if kind == "\x1b":
            # 连着的两个 ESC：前一个是用户按的 Esc（或上一批留下的裸 ESC），后一个可能是
            # 下一个序列的开头。**不能**当「ESC + 单字符 = Alt+key」把两个一起吞掉：
            # `\x1b\x1b[<35;61;31M`（按 Esc 的同时动鼠标）会被切成 esc + 正文
            # `[<35;61;31M`，然后在输入区里凭空打出这串字。所以只吐第一个 ESC，
            # 让第二个自己重新参与切分（它要么开一个新序列，要么变成 buf 里的裸 ESC）。
            events.append(Key("\x1b"))
            index += 1
            continue
        # ESC + 单字符 = Alt+key
        events.append(Key(buffer[index : index + 2]))
        index += 2
    return events, ""


# ---------------------------------------------------------------- 读线程


class InputReader:
    """后台读 stdin，按帧由主线程 `poll()` 取事件。"""

    def __init__(self, fd: int = 0) -> None:
        self.fd = fd
        self._queue: Queue[Event] = Queue()
        self._lock = threading.Lock()
        self._buffer = ""
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._esc_timer: threading.Timer | None = None
        self.read_errors = 0
        # 跨 read 块的 UTF-8 增量解码：一个 3 字节汉字被 4096 的边界切开时，逐块 decode
        # 会把它变成两个 �（大段粘贴最容易踩到）
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")

    # -- 生命周期 ------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._decoder.reset()
        self._thread = threading.Thread(target=self._run, name="tui-input", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._esc_timer is not None:
            self._esc_timer.cancel()
            self._esc_timer = None
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=0.5)

    # -- 取事件 --------------------------------------------------------
    def poll(self) -> list[Event]:
        items: list[Event] = []
        while True:
            try:
                items.append(self._queue.get_nowait())
            except Empty:
                return items

    # -- 内部 ----------------------------------------------------------
    def _decode(self, chunk: bytes) -> str:
        """跨块解码：返回本块能凑成的完整字符（可能为空，表示还差尾巴）。"""
        return self._decoder.decode(chunk)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                chunk = os.read(self.fd, 4096)
            except OSError:
                self.read_errors += 1
                time.sleep(0.05)
                continue
            if not chunk:
                time.sleep(0.02)
                continue
            text = self._decode(chunk)
            if not text:
                # 这一块只是某个多字节字符的前半截：先存进解码器，等下一块
                continue
            with self._lock:
                self._buffer += text
                events, remainder = split_sequences(self._buffer)
                self._buffer = remainder
                self._schedule_esc_timer_locked()
            for event in events:
                self._queue.put(event)

    def _schedule_esc_timer_locked(self) -> None:
        if self._buffer not in ("\x1b",):
            if self._esc_timer is not None:
                self._esc_timer.cancel()
                self._esc_timer = None
            return
        if self._esc_timer is not None:
            return

        def flush() -> None:
            with self._lock:
                self._esc_timer = None
                if self._buffer == "\x1b":
                    self._buffer = ""
                    self._queue.put(Key("\x1b"))

        self._esc_timer = threading.Timer(ESC_TIMEOUT_SECONDS, flush)
        self._esc_timer.daemon = True
        self._esc_timer.start()

    # -- 测试用 --------------------------------------------------------
    def feed(self, text: str) -> list[Event]:
        """不走 fd，直接把字节喂进来（单元测试用）。"""
        with self._lock:
            self._buffer += text
            events, remainder = split_sequences(self._buffer)
            self._buffer = remainder
        return events
