# -*- coding: utf-8 -*-
"""终端输出：ANSI 颜色、控制台初始化、按显示宽度截断/补齐（CJK 算 2 列）。"""

from __future__ import annotations

import os
import sys
import unicodedata

DIM = "\033[2m"
CYAN = "\033[36m"
BRIGHT_BLUE = "\033[94m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
RESET = "\033[0m"


def setup() -> None:
    """Windows 控制台打开 ANSI 转义 + UTF-8 输出。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if os.name == "nt":
        try:  # 打开 VT 处理，老 conhost 也能显示颜色
            import ctypes

            k = ctypes.windll.kernel32
            k.SetConsoleMode(k.GetStdHandle(-11), 7)
        except Exception:
            pass


def colorize(text: str, color: str) -> str:
    if not sys.stdout.isatty():
        return text
    return f"{color}{text}{RESET}"


def display_width(text: str) -> int:
    return sum(
        2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1 for ch in text
    )


def truncate_display(text: str, width: int = 50) -> str:
    """按终端显示宽度截断（CJK 算 2 列），超出补 …。"""
    text = " ".join(str(text).split())
    out: list[str] = []
    used = 0
    for ch in text:
        w = 2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1
        if used + w > width - 1:
            return "".join(out) + "…"
        out.append(ch)
        used += w
    return "".join(out)


def pad_display(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))
