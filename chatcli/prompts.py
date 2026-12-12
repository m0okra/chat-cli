# -*- coding: utf-8 -*-
"""提示词库：`prompts/<name>.md` 的名字解析与选择列表。

这里只管「名字 ↔ 文件」：读正文与校验归 `config.read_system_prompt_file()`，换提示词
（整棵树复制成新会话）归 `commands.set_prompt()` 与 `control.SessionController._set_prompt()`。

与 `chatcli/presets.py` 的区别是**没有运行时状态**：当前提示词文件就是
`config.SYSTEM_PROMPT_FILE` 这个进程内指针，会话 header 只存正文，不记文件名。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import config, console


class PromptError(Exception):
    """提示词不可用（名字非法/文件不存在）。`reason` 是一句短说明。"""

    def __init__(self, name: str, reason: str) -> None:
        self.name = name
        self.reason = reason
        super().__init__(f"{name}: {reason}" if name else reason)


def prompts_dir() -> Path:
    return config.PROMPTS_DIR


def prompt_files() -> list[Path]:
    """可选的提示词文件：`prompts/*.md` 加根目录默认 `prompt.md`，按文件名 casefold 升序。

    默认文件与 `prompts/` 里的同名时以 `prompts/` 里的为准——目录是用户主动维护的，
    根目录那份只是没指定 `-p` 时的兜底。
    """
    directory = prompts_dir()
    files: list[Path] = []
    if directory.is_dir():
        try:
            files = [path for path in directory.glob("*.md") if path.is_file()]
        except OSError:
            files = []
    default = config.DEFAULT_PROMPT_FILE
    if default.is_file() and not any(
        path.name.casefold() == default.name.casefold() for path in files
    ):
        files.append(default)
    files.sort(key=lambda path: (path.name.casefold(), path.name))
    return files


def list_names() -> list[str]:
    return [path.name for path in prompt_files()]


def normalize_name(value: str) -> str:
    """把用户输入变成 `name.md`；带路径/盘符的一律拒绝（只认目录下的文件名）。"""
    text = str(value).strip()
    if not text:
        raise PromptError("", "需要一个提示词文件名")
    if any(sep in text for sep in ("/", "\\", ":")) or text in {".", ".."}:
        raise PromptError(text, "提示词只认 prompts/ 下的文件名，不能带路径")
    if not text.casefold().endswith(".md"):
        text += ".md"
    if text.casefold() == ".md":
        raise PromptError(value, "文件名不能只有扩展名")
    return text


def find_path(arg: str) -> Path:
    """按名字找文件（大小写不敏感，Windows 友好）；找不到时报出可用列表。"""
    name = normalize_name(arg)
    wanted = name.casefold()
    for path in prompt_files():
        if path.name.casefold() == wanted:
            return path
    available = "、".join(list_names()) or "（空）"
    raise PromptError(name, f"文件不存在。可用：{available}")


def entries() -> list[dict[str, Any]]:
    """每份提示词的摘要：`{name, chars, valid, error?}`，坏文件也列出并带原因。

    浮窗与 WebUI 列表共用这一份读盘结果，坏文件不抛——选择列表要能显示"这个不能用"。
    """
    found: list[dict[str, Any]] = []
    for path in prompt_files():
        try:
            text = config.read_system_prompt_file(path)
        except SystemExit as exc:  # 缺文件/读不了/空文件：统一文案在这里被收成一行原因
            found.append({"name": path.name, "chars": 0, "valid": False, "error": str(exc)})
            continue
        found.append({"name": path.name, "chars": len(text), "valid": True})
    return found


def _pad(text: str, width: int) -> str:
    return console.pad_display(console.truncate_display(text, width), width)


def popup_rows() -> list[tuple[str, str]]:
    """浮窗行：文件名 / 字数；坏文件标出原因，当前的那个标「当前」。"""
    current = config.SYSTEM_PROMPT_FILE.name.casefold()
    rows: list[tuple[str, str]] = []
    for item in entries():
        name = item["name"]
        if not item["valid"]:
            reason = console.truncate_display(item["error"], 46)
            rows.append((name, f"  {_pad(name, 24)}  {console.colorize(f'[无效: {reason}]', console.RED)}"))
            continue
        mark = "（当前）" if name.casefold() == current else ""
        rows.append((name, f"  {_pad(name, 24)}  {item['chars']} 字{mark}"))
    return rows


def popup_title() -> str:
    return f"提示词（按文件名升序）· 当前 {config.SYSTEM_PROMPT_FILE.name}"
