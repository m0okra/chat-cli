# -*- coding: utf-8 -*-
"""渲染期文本整形：把消息里连续的换行收缩成一个。

只作用于「往屏幕上画」的那一步：会话文件、`/export`、发给模型的上下文都保持原文。
开关是 `config.MERGE_CONSECUTIVE_NEWLINES`，默认开；关掉时本模块的函数原样返回，
调用方不需要自己写分支。
"""

from __future__ import annotations

import re

from . import config

_NEWLINE_RUN = re.compile(r"\n{2,}")


def merge_consecutive_newlines(text: str) -> str:
    """把连续的 `\\n` 收缩成一个（开关关时原样返回）。

    只认相邻的 `\\n`：`"a\\n \\nb"` 中间有空格，不算连续。首尾的连续换行同样收缩，
    不做额外的 rstrip —— 末尾有没有空行仍由原文决定。
    """
    if not config.MERGE_CONSECUTIVE_NEWLINES:
        return text
    return _NEWLINE_RUN.sub("\n", text)


class StreamingNewlineMerger:
    """把增量 chunk 逐块整形，供 plain 模式的流式打印使用。

    除了块内的连续换行，还要处理**跨块**的连续换行：上一块已经以 `\\n` 收尾时，
    本块开头无论来几个 `\\n` 都属于同一段连续换行，全部吞掉。非换行字符不缓冲，
    到了就输出，所以流式手感不变。

    思考与回答各用**独立实例**：两者在屏幕上隔着 `[思考]` / `[回答]` 前缀，
    不应该把一边的尾部换行和另一边的头部换行算成一段。
    """

    def __init__(self) -> None:
        self._at_newline = False

    def feed(self, text: str) -> str:
        """返回这一块里该真正打印的文本（可能为空串）。"""
        if not config.MERGE_CONSECUTIVE_NEWLINES or not text:
            return text
        if self._at_newline:
            text = text.lstrip("\n")
            if not text:
                return ""
        text = _NEWLINE_RUN.sub("\n", text)
        self._at_newline = text.endswith("\n")
        return text
