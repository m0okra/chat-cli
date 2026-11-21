# -*- coding: utf-8 -*-
"""剪贴板：Windows 上走 ctypes 的 CF_UNICODETEXT。

不用 OSC 52 的理由见 docs/tui-design.md 第 6 节：WT 上能不能写是版本相关，写完读不回来、
无法验证、有长度上限、过 conpty 还可能被截断。ctypes 方案零依赖、即时、可读可写。

## 两个必须守住的坑

1. **DLL 对象必须缓存。** `ctypes.WinDLL("kernel32")` 每次调用都返回**新对象**，而
   `argtypes` / `restype` 是挂在对象上的。若每次重新 new 再"只在第一次设置签名"，
   第二次调用时 `GlobalLock.restype` 会退回默认的 `c_int`，64 位指针被截断成 32 位，
   `wstring_at` 直接 access violation（实测会崩进程）。
2. **绝不抛异常。** 剪贴板被别的进程占用、没有剪贴板、指针异常……最坏情况是粘贴没反应，
   不该让整个界面崩掉。所有入口都吞异常，用 None / False 表示失败。
3. **写入后不要立即回读。** `SetClipboardData` + `CloseClipboard` 之后，同一进程立刻
   `GetClipboardData` 会拿到 None（实测约 50ms 后才可见，外部程序如 PowerShell 一直是正常的）。
   Windows 的剪贴板广播是异步的，所以“写完马上验证”这种测试不能写，业务上也不需要。
"""

from __future__ import annotations

import ctypes
import os

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

# (kernel32, user32) 缓存：见模块 docstring 第 1 条
_API: tuple | None = None


def _api() -> tuple | None:
    global _API
    if _API is not None:
        return _API
    if os.name != "nt":
        _API = ()
        return None
    try:
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k32.GlobalAlloc.restype = wintypes.HANDLE
        k32.GlobalLock.argtypes = [wintypes.HANDLE]
        k32.GlobalLock.restype = ctypes.c_void_p
        k32.GlobalUnlock.argtypes = [wintypes.HANDLE]
        k32.GlobalUnlock.restype = wintypes.BOOL
        k32.GlobalFree.argtypes = [wintypes.HANDLE]
        k32.GlobalFree.restype = wintypes.HANDLE
        u32.OpenClipboard.argtypes = [wintypes.HWND]
        u32.OpenClipboard.restype = wintypes.BOOL
        u32.CloseClipboard.restype = wintypes.BOOL
        u32.EmptyClipboard.restype = wintypes.BOOL
        u32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        u32.IsClipboardFormatAvailable.restype = wintypes.BOOL
        u32.GetClipboardData.argtypes = [wintypes.UINT]
        u32.GetClipboardData.restype = wintypes.HANDLE
        u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        u32.SetClipboardData.restype = wintypes.HANDLE
        _API = (k32, u32)
        return _API
    except Exception:
        _API = ()
        return None


def read_text() -> str | None:
    api = _api()
    if not api:
        return None
    k32, u32 = api
    try:
        if not u32.OpenClipboard(None):
            return None
        try:
            if not u32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                return None
            handle = u32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return None
            pointer = k32.GlobalLock(handle)
            if not pointer:
                return None
            try:
                return ctypes.wstring_at(pointer)
            finally:
                k32.GlobalUnlock(handle)
        finally:
            u32.CloseClipboard()
    except Exception:
        return None


def write_text(text: str) -> bool:
    api = _api()
    if not api:
        return False
    k32, u32 = api
    data = text.encode("utf-16-le") + b"\x00\x00"
    try:
        if not u32.OpenClipboard(None):
            return False
        handle = None
        try:
            if not u32.EmptyClipboard():
                return False
            handle = k32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not handle:
                return False
            pointer = k32.GlobalLock(handle)
            if not pointer:
                return False
            try:
                ctypes.memmove(pointer, data, len(data))
            finally:
                k32.GlobalUnlock(handle)
            # SetClipboardData 成功后所有权归系统，不能再 GlobalFree
            if not u32.SetClipboardData(CF_UNICODETEXT, handle):
                return False
            handle = None
            return True
        finally:
            if handle:
                k32.GlobalFree(handle)
            u32.CloseClipboard()
    except Exception:
        return False
