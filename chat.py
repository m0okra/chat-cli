#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""deepseek-flash 流式对话 CLI（带会话树）。

- 系统提示词来自同目录 prompt.md；新会话把它存档进会话文件，继续会话时从存档重放
- 会话保存在 sessions/*.jsonl（pi 风格的 id/parentId 树），每条记录立即 append
- 启动：默认新开；--continue 继续最近一次；--resume 列表选择；--session 前缀打开
- 会话内：/tree 查看树并切换分支；选中 user 消息可原样重发或改写后分叉；/history 回放当前分支历史
- 采样参数（temperature/top_p/top_k/min_p/presence_penalty/repeat_penalty）默认取
  Qwen3.5-9B 官方推荐值，可用 /params 查看、/set 现场调、/preset 换预设、/reset 还原
- 命令：/exit /tree /history /new /resume /session /system /params /set /preset /reset /think /help
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import unicodedata
import uuid
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import requests

# ---------------------------------------------------------------- 配置（来自 pi agent 的 models.json）
BASE_URL = "http://127.0.0.1:8080/v1"
API_KEY = ""
MODEL = "Qwen3.5-9B"

SYSTEM_PROMPT_FILE = Path(__file__).resolve().with_name("prompt.md")
SESSIONS_DIR = Path(__file__).resolve().with_name("sessions")
SESSION_VERSION = 1

MAX_TOKENS = 8192
THINKING_EFFORT = None      # 该模型支持 "low" / "high" / "max"，None = 不干预
SHOW_REASONING = True       # 是否打印思考过程
TRANSCRIPT_LIMIT = 400      # 回放历史时每条消息最多打印的字数（/history full 可看全文）

# ---------------------------------------------------------------- 采样参数（sampling）
# 默认值来自 Qwen3.5-9B 官方模型卡（HuggingFace）与 Unsloth 的本地部署文档。
# 注意字段名：llama.cpp server 认 repeat_penalty；写 repetition_penalty 会被**静默忽略**
# （已实测：未知字段不报错、不生效），所以这里统一用 repeat_penalty。
SAMPLING_PRESETS: dict[str, dict[str, float]] = {
    # 思考模式 · 通用任务（默认）
    "think": {
        "temperature": 1.0,
        "top_p": 0.95,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 1.5,
        "repeat_penalty": 1.0,
    },
    # 思考模式 · 精确编码 / WebDev
    "think-code": {
        "temperature": 0.6,
        "top_p": 0.95,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 0.0,
        "repeat_penalty": 1.0,
    },
    # 非思考模式 · 通用任务
    "instruct": {
        "temperature": 0.7,
        "top_p": 0.8,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 1.5,
        "repeat_penalty": 1.0,
    },
    # 非思考模式 · 推理任务
    "instruct-reason": {
        "temperature": 1.0,
        "top_p": 1.0,
        "top_k": 40,
        "min_p": 0.0,
        "presence_penalty": 2.0,
        "repeat_penalty": 1.0,
    },
}

SAMPLING_PRESET = "think"    # 当前预设
SAMPLING_OVERRIDES: dict[str, float] = {}  # /set 覆盖；会随下一次回答存档，继续会话时恢复
ENABLE_THINKING = True       # 思考模式开关（下发 chat_template_kwargs.enable_thinking）

# /set 允许改的键：Qwen 推荐的六个 + llama.cpp 特有的防复读/采样开关
SAMPLER_KEYS: set[str] = {
    "temperature", "top_p", "top_k", "min_p", "typical_p", "presence_penalty",
    "frequency_penalty", "repeat_penalty", "repeat_last_n", "seed",
    "dry_multiplier", "dry_base", "dry_allowed_length", "dry_penalty_last_n",
    "xtc_probability", "xtc_threshold",
}
INT_SAMPLER_KEYS: set[str] = {
    "top_k", "repeat_last_n", "seed", "dry_allowed_length", "dry_penalty_last_n",
}
SHORT_NAMES = {"temperature": "temp"}

REQUEST_TIMEOUT = (15, 300)  # (连接, 读取) 秒

# ---------------------------------------------------------------- 终端样式
DIM = "\033[2m"
CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
RESET = "\033[0m"


def _setup_console() -> None:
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


def _colorize(text: str, color: str) -> str:
    if not sys.stdout.isatty():
        return text
    return f"{color}{text}{RESET}"


def _display_width(text: str) -> int:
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
    return text + " " * max(0, width - _display_width(text))


def load_system_prompt() -> str:
    if not SYSTEM_PROMPT_FILE.is_file():
        raise SystemExit(f"找不到系统提示词文件：{SYSTEM_PROMPT_FILE}")
    text = SYSTEM_PROMPT_FILE.read_text(encoding="utf-8").strip()
    if not text:
        raise SystemExit(f"系统提示词文件是空的：{SYSTEM_PROMPT_FILE}")
    return text


def active_sampling() -> dict[str, float]:
    """当前生效的采样参数 = 预设 + /set 覆盖。请求前实时计算，改完立刻生效。"""
    params = dict(SAMPLING_PRESETS[SAMPLING_PRESET])
    params.update(SAMPLING_OVERRIDES)
    return params


def sampling_snapshot() -> dict:
    return {
        "preset": SAMPLING_PRESET,
        "overrides": dict(SAMPLING_OVERRIDES),
        "effective": active_sampling(),
        "thinking": ENABLE_THINKING,
    }


def fmt_value(key: str, value: float) -> str:
    if key in INT_SAMPLER_KEYS:
        return str(int(value))
    return f"{value:g}"


def compact_sampling(params: dict[str, float]) -> str:
    """压成一行展示，如 temp=1 top_p=0.95 top_k=20 …"""
    return " ".join(
        f"{SHORT_NAMES.get(k, k)}={fmt_value(k, v)}" for k, v in params.items()
    )


def build_payload(messages: list[dict]) -> dict:
    payload: dict = {
        "model": MODEL,
        "messages": messages,
        "stream": True,
        "max_tokens": MAX_TOKENS,
        "chat_template_kwargs": {"enable_thinking": ENABLE_THINKING},
    }
    payload.update({k: v for k, v in active_sampling().items() if v is not None})
    if THINKING_EFFORT:
        payload["reasoning_effort"] = THINKING_EFFORT
    return payload


def stream_chat(messages: list[dict]):
    """向服务端发起流式请求，逐块 yield (kind, text)。

    kind: "reasoning" | "content" | "usage" | "finish"
    """
    payload = build_payload(messages)

    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }

    with requests.post(
        f"{BASE_URL}/chat/completions",
        headers=headers,
        json=payload,
        stream=True,
        timeout=REQUEST_TIMEOUT,
    ) as resp:
        if resp.status_code >= 400:
            body = resp.text[:2000]
            raise RuntimeError(f"HTTP {resp.status_code}: {body}")

        for raw in resp.iter_lines(decode_unicode=False):
            if not raw:
                continue
            line = raw.decode("utf-8", errors="replace").strip()
            if line.startswith(":"):          # 心跳/注释行，如 ": heartbeat"
                continue
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break

            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue

            if isinstance(chunk.get("error"), dict):
                err = chunk["error"]
                raise RuntimeError(f"服务端错误 {err.get('code')}: {err.get('message')}")

            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if reasoning:
                    yield "reasoning", reasoning
                content = delta.get("content")
                if content:
                    yield "content", content
                if choice.get("finish_reason"):
                    yield "finish", choice["finish_reason"]

            if chunk.get("usage"):
                yield "usage", chunk["usage"]


def run_turn(messages: list[dict]) -> dict:
    """跑一轮对话：边流式打印边收集完整回复。

    返回 dict：answer / reasoning / usage / stop / interrupted / error /
    elapsed / ttft / reasoning_chars / answer_chars。
    中断和异常都收进返回值，保留已生成的部分，交给调用方决定如何落盘。
    """
    parts: list[str] = []
    reasoning_parts: list[str] = []
    usage: dict = {}
    stop = None
    interrupted = False
    error: Exception | None = None
    reasoning_chars = 0
    in_reasoning = False
    answer_started = False
    t0 = time.perf_counter()
    ttft = None

    try:
        for kind, value in stream_chat(messages):
            if kind == "reasoning":
                if ttft is None:
                    ttft = time.perf_counter() - t0
                reasoning_chars += len(value)
                reasoning_parts.append(value)
                if not SHOW_REASONING:
                    continue
                if not in_reasoning:
                    in_reasoning = True
                    print(_colorize("[思考] ", YELLOW), end="", flush=True)
                print(_colorize(value, DIM), end="", flush=True)
            elif kind == "content":
                if ttft is None:
                    ttft = time.perf_counter() - t0
                if in_reasoning:
                    print()
                    in_reasoning = False
                if not answer_started:
                    answer_started = True
                    print(_colorize("[回答] ", GREEN), end="", flush=True)
                parts.append(value)
                print(value, end="", flush=True)
            elif kind == "usage":
                usage = value
            elif kind == "finish":
                stop = value
    except KeyboardInterrupt:
        interrupted = True
    except Exception as exc:  # 网络/服务端错误
        error = exc
    finally:
        if in_reasoning or answer_started:
            print(flush=True)

    answer = "".join(parts)
    return {
        "answer": answer,
        "reasoning": "".join(reasoning_parts),
        "usage": usage,
        "stop": stop,
        "interrupted": interrupted,
        "error": error,
        "elapsed": time.perf_counter() - t0,
        "ttft": ttft,
        "reasoning_chars": reasoning_chars,
        "answer_chars": len(answer),
    }


def print_params() -> None:
    """打印当前采样参数，带 * 的是 /set 覆盖过的。"""
    print(_colorize(f"预设 {SAMPLING_PRESET} · 思考模式 {'开' if ENABLE_THINKING else '关'}", CYAN))
    for key, value in active_sampling().items():
        mark = " *" if key in SAMPLING_OVERRIDES else "  "
        print(f"  {SHORT_NAMES.get(key, key):<16}{fmt_value(key, value):>10}{mark}")
    if SAMPLING_OVERRIDES:
        print(_colorize("  (* = /set 覆盖，/reset 还原预设)", CYAN))


def apply_set(args_text: str) -> None:
    """处理 /set key=value …，直接改运行中的采样参数。"""
    tokens = args_text.replace("，", " ").replace(",", " ").split()
    if not tokens:
        print(_colorize("用法：/set 键=值 [键=值 …]　例：/set temperature=0.8 presence_penalty=1.8", CYAN))
        print(_colorize("可调键：" + " ".join(sorted(SAMPLER_KEYS)), CYAN))
        return

    updates: dict[str, float] = {}
    errors: list[str] = []
    for token in tokens:
        key, sep, raw = token.partition("=")
        key, raw = key.strip(), raw.strip()
        if not sep:
            errors.append(f"{token}（缺少 =）")
            continue
        if key not in SAMPLER_KEYS:
            errors.append(f"{key}（未知参数）")
            continue
        try:
            value = float(raw)
        except ValueError:
            errors.append(f"{key}={raw}（不是数字）")
            continue
        if key in INT_SAMPLER_KEYS:
            if value != int(value):
                errors.append(f"{key}={raw}（必须是整数）")
                continue
            value = float(int(value))
        updates[key] = value

    if updates:
        SAMPLING_OVERRIDES.update(updates)
        print(_colorize("已调整：" + " ".join(f"{k}={fmt_value(k, v)}" for k, v in updates.items()), CYAN))
        print(_colorize("当前生效：" + compact_sampling(active_sampling()), CYAN))
    for err in errors:
        print(_colorize(f"[忽略] {err}", RED))


def apply_preset(name: str) -> None:
    """切换预设，同时清空 /set 覆盖。"""
    global SAMPLING_PRESET
    if name not in SAMPLING_PRESETS:
        print(_colorize(f"[未知预设] {name}，可用：{'、'.join(SAMPLING_PRESETS)}", RED))
        return
    SAMPLING_PRESET = name
    SAMPLING_OVERRIDES.clear()
    print(_colorize(f"[已切换预设] {name}：{compact_sampling(active_sampling())}", CYAN))
    want_thinking = not name.startswith("instruct")
    if want_thinking != ENABLE_THINKING:
        print(
            _colorize(
                f"  提示：该预设通常配合思考模式{'开' if want_thinking else '关'}使用，"
                f"当前为{'开' if ENABLE_THINKING else '关'}，可用 /think {'on' if want_thinking else 'off'} 切换",
                YELLOW,
            )
        )


def apply_think(mode: str) -> None:
    global ENABLE_THINKING
    if mode not in {"on", "off"}:
        print(_colorize(f"[用法] /think on|off　当前：{'on' if ENABLE_THINKING else 'off'}", CYAN))
        return
    ENABLE_THINKING = mode == "on"
    print(_colorize(f"[思考模式] {'开' if ENABLE_THINKING else '关'}", CYAN))


def print_stats(result: dict) -> None:
    bits = []
    if result.get("elapsed") is not None:
        bits.append(f"{result['elapsed']:.1f}s")
    if result.get("ttft") is not None:
        bits.append(f"首字 {result['ttft']:.2f}s")
    if result.get("reasoning_chars"):
        bits.append(f"思考 {result['reasoning_chars']} 字")
    if result.get("answer_chars"):
        bits.append(f"回答 {result['answer_chars']} 字")
    usage = result.get("usage") or {}
    if usage:
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        total = usage.get("total_tokens")
        if prompt_tokens is not None and completion_tokens is not None:
            bits.append(f"tokens {prompt_tokens}+{completion_tokens}={total}")
    if bits:
        print(_colorize("  · " + " | ".join(bits), CYAN))


# ---------------------------------------------------------------- 会话存储


class SessionError(Exception):
    """会话文件无法读取/写入时抛出。"""


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _parse_dt(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _fmt_iso(value) -> str:
    dt = _parse_dt(value)
    return dt.strftime("%Y-%m-%d %H:%M") if dt else str(value or "")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def summarize_error(exc: Exception) -> str:
    text = " ".join(str(exc).split())
    return text[:200] + ("…" if len(text) > 200 else "")


class Session:
    """一条会话 = 一个 JSONL 文件；entries 通过 id/parentId 组成树。"""

    def __init__(self, header: dict, entries: list[dict], path: Path | None = None):
        self.header = header
        self.entries = entries
        self.path = path
        self.by_id: dict[str, dict] = {e["id"]: e for e in entries}
        numeric = [int(e["id"]) for e in entries if str(e.get("id", "")).isdigit()]
        self.next_seq = (max(numeric) if numeric else 0) + 1
        self.leaf: str | None = None

    # -- 基本属性 ------------------------------------------------------
    @property
    def id(self) -> str:
        return str(self.header.get("id", ""))

    @property
    def system_prompt(self) -> str:
        return str(self.header.get("system_prompt", ""))

    @classmethod
    def create(cls, system_prompt: str) -> "Session":
        header = {
            "type": "session",
            "version": SESSION_VERSION,
            "id": uuid.uuid4().hex[:8],
            "timestamp": _now_iso(),
            "model": MODEL,
            "system_prompt": system_prompt,
            "system_prompt_sha256": _sha256(system_prompt),
            "system_prompt_chars": len(system_prompt),
        }
        return cls(header, [], None)

    # -- 写入 ----------------------------------------------------------
    def ensure_file(self) -> None:
        """惰性创建文件：直到第一条记录才把 header 写盘。"""
        if self.path is not None:
            return
        try:
            SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SessionError(f"无法创建会话目录 {SESSIONS_DIR}：{exc}") from exc

        created = _parse_dt(self.header.get("timestamp")) or datetime.now()
        base = f"{created.strftime('%Y%m%d-%H%M%S')}_{self.id}"
        path = SESSIONS_DIR / f"{base}.jsonl"
        suffix = 2
        while path.exists():
            path = SESSIONS_DIR / f"{base}-{suffix}.jsonl"
            suffix += 1
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(self.header, ensure_ascii=False) + "\n")
                fh.flush()
        except OSError as exc:
            raise SessionError(f"无法创建会话文件 {path}：{exc}") from exc
        self.path = path

    def _new_entry(self, entry_type: str, **fields) -> dict:
        entry = {"type": entry_type, "id": str(self.next_seq), "timestamp": _now_iso()}
        self.next_seq += 1
        entry.update(fields)
        return entry

    def _write(self, entry: dict) -> None:
        self.ensure_file()
        assert self.path is not None
        try:
            with open(self.path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                fh.flush()
        except OSError as exc:
            raise SessionError(f"写入会话失败 {self.path}：{exc}") from exc
        self.entries.append(entry)
        self.by_id[entry["id"]] = entry

    def append_message(self, role: str, content: str, **extra) -> dict:
        message = {"role": role, "content": content}
        message.update(extra)
        entry = self._new_entry("message", parentId=self.leaf, message=message)
        self._write(entry)
        self.leaf = entry["id"]
        return entry

    def append_error(self, message: str, parent_id: str | None) -> dict:
        entry = self._new_entry("error", parentId=parent_id, message=message)
        self._write(entry)
        return entry

    def set_leaf(self, target_id: str | None) -> None:
        if target_id is not None and target_id not in self.by_id:
            raise SessionError(f"目标节点不存在：{target_id}")
        if target_id == self.leaf:
            return
        entry = self._new_entry("leaf", parentId=self.leaf, targetId=target_id)
        self._write(entry)
        self.leaf = target_id

    # -- 读取 ----------------------------------------------------------
    def path_entries(self) -> list[dict]:
        """从当前 leaf 回溯到根，返回根→叶顺序的 entry 列表。"""
        if self.leaf is None:
            return []
        path: list[dict] = []
        seen: set[str] = set()
        current = self.by_id.get(self.leaf)
        while current is not None and current["id"] not in seen:
            seen.add(current["id"])
            path.append(current)
            parent_id = current.get("parentId")
            current = self.by_id.get(parent_id) if parent_id else None
        path.reverse()
        return path

    def active_ids(self) -> set[str]:
        return {
            e["id"] for e in self.path_entries()
            if e.get("type") == "message"
        }

    def context_messages(self) -> list[dict]:
        """当前分支上真正发给模型的消息（不含 system）。"""
        messages: list[dict] = []
        for entry in self.path_entries():
            if entry.get("type") != "message":
                continue
            message = entry.get("message") or {}
            if message.get("role") == "assistant" and message.get("status"):
                continue  # 中断/异常记录只存档，不回传
            content = message.get("content") or ""
            if not content:
                continue
            messages.append({"role": message.get("role"), "content": content})
        return messages


def _session_files() -> list[Path]:
    if not SESSIONS_DIR.is_dir():
        return []
    try:
        files = [p for p in SESSIONS_DIR.glob("*.jsonl") if p.is_file()]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return []
    return files


def latest_session_path() -> Path | None:
    files = _session_files()
    return files[0] if files else None


def load_session(path: Path) -> Session:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SessionError(f"读取会话失败 {path}：{exc}") from exc

    header: dict | None = None
    raw_entries: list[dict] = []
    skipped = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            skipped += 1
            continue
        if not isinstance(obj, dict):
            skipped += 1
            continue
        if header is None:
            if obj.get("type") != "session":
                raise SessionError("会话头缺失或损坏（首行不是 session）")
            header = obj
            continue
        raw_entries.append(obj)

    if header is None:
        raise SessionError("空文件或缺少会话头")

    version = header.get("version", 1)
    if version != SESSION_VERSION:
        raise SessionError(f"不支持的会话版本 {version}（本程序支持 {SESSION_VERSION}）")
    if not str(header.get("id", "")).strip():
        raise SessionError("会话头缺少 id")
    if not _parse_dt(header.get("timestamp")):
        raise SessionError("会话头缺少合法的 timestamp")
    if not isinstance(header.get("system_prompt"), str) or not header["system_prompt"].strip():
        raise SessionError("会话头缺少 system_prompt（本版本的会话必须存档系统提示词）")

    entries: list[dict] = []
    seen: set[str] = set()
    for entry in raw_entries:
        entry_id = entry.get("id")
        if not isinstance(entry_id, str) or not entry_id:
            skipped += 1
            continue
        if entry_id in seen:
            skipped += 1
            continue
        if entry.get("type") not in {"message", "error", "leaf"}:
            continue
        seen.add(entry_id)
        entries.append(entry)

    if skipped:
        print(
            _colorize(f"[警告] {path.name} 有 {skipped} 行/条记录无法解析，已跳过", YELLOW),
            file=sys.stderr,
        )

    session = Session(header, entries, path)

    leaf: str | None = None
    for entry in entries:
        if entry.get("type") == "leaf":
            leaf = entry.get("targetId")
        elif entry.get("type") == "message":
            leaf = entry["id"]  # 追加消息时 leaf 总是指向最新的消息
    if leaf is not None and leaf not in session.by_id:
        print(
            _colorize(f"[警告] {path.name} 的 leaf 指向不存在的节点 {leaf}，已回到空起点", YELLOW),
            file=sys.stderr,
        )
        leaf = None
    session.leaf = leaf
    return session


def _session_meta(path: Path) -> dict | None:
    """轻量读取：给 /resume 列表用，不构造完整 Session。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            first = fh.readline()
            try:
                header = json.loads(first)
            except json.JSONDecodeError:
                return None
            if not isinstance(header, dict) or header.get("type") != "session":
                return None
            if not isinstance(header.get("system_prompt"), str):
                return None
            messages = 0
            tokens = 0
            first_user = ""
            for line in fh:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict) or entry.get("type") != "message":
                    continue
                messages += 1
                message = entry.get("message") or {}
                if message.get("role") == "user" and not first_user:
                    first_user = str(message.get("content") or "")
                usage = message.get("usage") or {}
                tokens += int(usage.get("total_tokens") or 0)
        mtime = datetime.fromtimestamp(path.stat().st_mtime)
    except (OSError, ValueError):
        return None
    return {
        "path": path,
        "header": header,
        "messages": messages,
        "tokens": tokens,
        "first_user": first_user,
        "mtime": mtime,
    }


def find_session_by_prefix(value: str) -> Path:
    value = value.strip()
    if not value:
        raise SessionError("--session 需要一个文件名或会话 id 前缀")
    direct = Path(value)
    if direct.is_file():
        return direct

    matches: dict[str, Path] = {}
    for path in _session_files():
        session_id = path.stem.rsplit("_", 1)[-1]
        if path.name == value or path.name.startswith(value) or session_id.startswith(value):
            matches[str(path)] = path

    if len(matches) == 1:
        return next(iter(matches.values()))
    if len(matches) > 1:
        listing = "\n".join(f"  {p.name}" for p in list(matches.values())[:10])
        raise SessionError(f"前缀 {value!r} 命中多个会话：\n{listing}")
    raise SessionError(f"找不到会话：{value!r}（{SESSIONS_DIR} 下没有匹配的文件或 id）")


def pick_session(current: Session | None = None) -> Session | None:
    metas = [m for m in (_session_meta(p) for p in _session_files()) if m]
    if not metas:
        print(_colorize("[提示] 没有可用的已保存会话", CYAN))
        return None

    print(_colorize("已保存的会话（按最后修改倒序）：", CYAN))
    for index, meta in enumerate(metas, 1):
        marker = "  ←当前" if current is not None and current.path == meta["path"] else ""
        preview = truncate_display(meta["first_user"] or "(无用户消息)", 36)
        print(
            f"  {index:>2}  {meta['mtime'].strftime('%Y-%m-%d %H:%M')}  "
            f"{meta['messages']:>3} 条  {meta['tokens']:>6} tok  {preview}{marker}"
        )

    try:
        choice = input(_colorize("选择会话编号（回车取消）> ", CYAN)).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if not choice:
        return None
    if not choice.isdigit() or not 1 <= int(choice) <= len(metas):
        print(_colorize(f"[无效编号] {choice}", RED))
        return None
    try:
        return load_session(metas[int(choice) - 1]["path"])
    except SessionError as exc:
        print(_colorize(f"[无法打开] {exc}", RED))
        return None


def prompt_status(session: Session) -> str:
    try:
        if not SYSTEM_PROMPT_FILE.is_file():
            return "prompt.md 不存在（使用存档版本）"
        current = SYSTEM_PROMPT_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return "prompt.md 读取失败（使用存档版本）"
    if _sha256(current) == session.header.get("system_prompt_sha256"):
        return "与当前 prompt.md 一致"
    return "与当前 prompt.md 不一致（本会话仍使用存档版本）"


def restore_sampling(session: Session) -> dict | None:
    """从当前分支上最后一条正常 assistant 恢复预设/覆盖/思考开关。"""
    global SAMPLING_PRESET, ENABLE_THINKING
    for entry in reversed(session.path_entries()):
        if entry.get("type") != "message":
            continue
        message = entry.get("message") or {}
        if message.get("role") != "assistant" or message.get("status"):
            continue
        snapshot = message.get("sampling")
        if not isinstance(snapshot, dict):
            continue
        preset = snapshot.get("preset")
        if preset not in SAMPLING_PRESETS:
            return None
        overrides = snapshot.get("overrides")
        if not isinstance(overrides, dict):
            overrides = {}
        SAMPLING_PRESET = preset
        SAMPLING_OVERRIDES.clear()
        for key, value in overrides.items():
            if key in SAMPLER_KEYS:
                try:
                    SAMPLING_OVERRIDES[key] = float(value)
                except (TypeError, ValueError):
                    continue
        thinking = snapshot.get("thinking")
        if isinstance(thinking, bool):
            ENABLE_THINKING = thinking
        return snapshot
    return None


def context_info(session: Session) -> tuple[int, int]:
    messages = session.context_messages()
    return len(messages), sum(len(m.get("content") or "") for m in messages)


def session_tokens(session: Session) -> tuple[int, int, int]:
    prompt_tokens = completion_tokens = total_tokens = 0
    for entry in session.entries:
        if entry.get("type") != "message":
            continue
        message = entry.get("message") or {}
        if message.get("role") != "assistant":
            continue
        usage = message.get("usage") or {}
        prompt_tokens += int(usage.get("prompt_tokens") or 0)
        completion_tokens += int(usage.get("completion_tokens") or 0)
        total_tokens += int(usage.get("total_tokens") or 0)
    return prompt_tokens, completion_tokens, total_tokens


def count_branches(session: Session) -> int:
    messages = [e for e in session.entries if e.get("type") == "message"]
    has_child = {
        e.get("parentId") for e in messages
        if e.get("parentId") is not None
    }
    return sum(1 for e in messages if e["id"] not in has_child)


def last_sampling(session: Session) -> dict | None:
    for entry in reversed(session.path_entries()):
        if entry.get("type") != "message":
            continue
        message = entry.get("message") or {}
        if message.get("role") == "assistant" and not message.get("status"):
            snapshot = message.get("sampling")
            if isinstance(snapshot, dict):
                return snapshot
    return None


# ---------------------------------------------------------------- 会话树渲染


def _entry_sort_key(entry: dict):
    entry_id = str(entry.get("id", ""))
    return int(entry_id) if entry_id.isdigit() else 0


def build_tree(session: Session, user_only: bool = False):
    """返回 (nodes, children, roots)；user_only 时把树折叠成只看 user 消息。"""
    nodes = [e for e in session.entries if e.get("type") in {"message", "error"}]
    nodes.sort(key=_entry_sort_key)

    if not user_only:
        ids = {e["id"] for e in nodes}
        children: dict[str, list[dict]] = defaultdict(list)
        roots: list[dict] = []
        for node in nodes:
            parent = node.get("parentId")
            if parent in ids:
                children[parent].append(node)
            else:
                roots.append(node)
        return nodes, dict(children), roots

    users = [
        e for e in nodes
        if e.get("type") == "message" and (e.get("message") or {}).get("role") == "user"
    ]
    user_ids = {e["id"] for e in users}
    parent_of: dict[str, str | None] = {}
    for user in users:
        parent = user.get("parentId")
        seen: set[str] = set()
        while parent is not None and parent not in user_ids and parent not in seen:
            seen.add(parent)
            ancestor = session.by_id.get(parent)
            parent = ancestor.get("parentId") if ancestor else None
        parent_of[user["id"]] = parent if parent in user_ids else None

    children = defaultdict(list)
    roots = []
    for user in users:
        parent = parent_of[user["id"]]
        if parent is None:
            roots.append(user)
        else:
            children[parent].append(user)
    return users, dict(children), roots


def _format_node(session: Session, entry: dict, active: set[str]) -> str:
    if entry.get("type") == "error":
        mark = "⚠"
        tag = "error"
        text = entry.get("message") or ""
        suffix = ""
        color = RED
    else:
        message = entry.get("message") or {}
        role = message.get("role")
        content = message.get("content") or ""
        status = message.get("status")
        if role == "user":
            mark = "●" if entry["id"] in active else "○"
            tag = "user"
            text = content
            suffix = ""
            color = CYAN if entry["id"] in active else DIM
        elif status == "interrupted":
            mark = "⏸"
            tag = "assistant⏸"
            text = content or "(无内容)"
            suffix = f" · {len(content)} 字"
            color = YELLOW
        else:
            mark = "●" if entry["id"] in active else "○"
            tag = "assistant"
            text = content or "(空)"
            suffix = f" · {len(content)} 字"
            total = (message.get("usage") or {}).get("total_tokens")
            if total:
                suffix += f" · {total} tok"
            color = CYAN if entry["id"] in active else DIM

    line = f"{mark} [{entry['id']}] {pad_display(tag, 10)} {truncate_display(text, 50)}{suffix}"
    if entry["id"] == session.leaf:
        line += "  ← 当前"
    return _colorize(line, color)


def _walk_tree(entry, prefix, is_last, is_root, children, session, active, out):
    connector = "" if is_root else ("└─ " if is_last else "├─ ")
    out.append(prefix + connector + _format_node(session, entry, active))
    kids = children.get(entry["id"], [])
    next_prefix = prefix if is_root else prefix + ("   " if is_last else "│  ")
    for index, kid in enumerate(kids):
        _walk_tree(kid, next_prefix, index == len(kids) - 1, False, children, session, active, out)


def print_tree(session: Session, user_only: bool = False) -> None:
    context_count, context_chars = context_info(session)
    leaf_label = f"#{session.leaf}" if session.leaf else "空起点"
    title = "会话树" + ("（仅 user 消息）" if user_only else "")
    print(
        _colorize(
            f"{title} · {count_branches(session)} 个分支 · 当前 {leaf_label} · "
            f"上下文 {context_count} 条 / {context_chars} 字",
            CYAN,
        )
    )

    mark = "●" if session.leaf is None else "○"
    line = f"{mark} [0] {pad_display('空起点', 10)}── 仅系统提示词 ──"
    if session.leaf is None:
        line += "  ← 当前"
    print(_colorize(line, CYAN if session.leaf is None else DIM))

    _, children, roots = build_tree(session, user_only=user_only)
    active = session.active_ids()
    lines: list[str] = []
    for index, root in enumerate(roots):
        if index:
            lines.append("")
        _walk_tree(root, "", True, True, children, session, active, lines)
    for line in lines:
        print(line)


def _node_label(node_id: str | None) -> str:
    return f"#{node_id}" if node_id is not None else "空起点"


def _print_switch(session: Session) -> None:
    count, chars = context_info(session)
    print(_colorize(f"已切到 {_node_label(session.leaf)} · 上下文 {count} 条 / {chars} 字", CYAN))


def _begin_user_edit(session: Session, entry: dict, old_leaf: str | None) -> dict | None:
    parent_id = entry.get("parentId")
    try:
        session.set_leaf(parent_id)
    except SessionError as exc:
        print(_colorize(f"[无法定位] {exc}", RED))
        return None
    content = (entry.get("message") or {}).get("content") or ""
    print(_colorize(f"[重发] #{entry['id']} 原文（定位到 {_node_label(parent_id)} 之后）：", CYAN))
    print(content)
    print(_colorize("回车 = 原样重发；输入新内容 = 替换后重发；/cancel = 取消", CYAN))
    return {"text": content, "old_leaf": old_leaf}


def _redirect_to_parent(session: Session, entry: dict, old_leaf: str | None) -> dict | None:
    parent_id = entry.get("parentId")
    parent = session.by_id.get(parent_id) if parent_id else None
    if parent is not None and parent.get("type") == "message" and (parent.get("message") or {}).get("role") == "user":
        return _begin_user_edit(session, parent, old_leaf)
    try:
        session.set_leaf(parent_id if parent_id in session.by_id else None)
    except SessionError as exc:
        print(_colorize(f"[无法定位] {exc}", RED))
        return None
    _print_switch(session)
    return None


def _apply_selection(session: Session, raw: str) -> dict | None:
    if not raw.isdigit():
        print(_colorize(f"[无效编号] {raw}", RED))
        return None
    old_leaf = session.leaf
    if raw == "0":
        session.set_leaf(None)
        _print_switch(session)
        return None

    entry = session.by_id.get(raw)
    if entry is None or entry.get("type") not in {"message", "error"}:
        print(_colorize(f"[未知节点] #{raw}", RED))
        return None

    if entry.get("type") == "error":
        print(_colorize(f"[提示] #{raw} 是错误记录，转入其父 user 节点的重发流程", YELLOW))
        return _redirect_to_parent(session, entry, old_leaf)

    message = entry.get("message") or {}
    role = message.get("role")
    status = message.get("status")
    content = message.get("content") or ""
    if role == "assistant" and (status or not content):
        kind = "中断" if status else "空"
        print(_colorize(f"[提示] #{raw} 是{kind}记录，转入其父 user 节点的重发流程", YELLOW))
        return _redirect_to_parent(session, entry, old_leaf)

    if role == "user":
        return _begin_user_edit(session, entry, old_leaf)

    session.set_leaf(entry["id"])
    _print_switch(session)
    return None


def handle_tree(session: Session, arg: str) -> dict | None:
    if arg and arg.lower() not in {"u", "user"}:
        return _apply_selection(session, arg)

    print_tree(session, user_only=bool(arg))
    try:
        choice = input(_colorize("输入编号切换，回车取消 > ", CYAN)).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if not choice:
        return None
    return _apply_selection(session, choice)


# ---------------------------------------------------------------- 会话信息 / 启动


def _clip_block(text: str, limit: int) -> str:
    """按字数截断正文，limit <= 0 表示不截断。"""
    if limit <= 0 or len(text) <= limit:
        return text
    return f"{text[:limit]}…（原文共 {len(text)} 字，已截断；/history full 查看全文）"


def _print_replayed_turn(message: dict, limit: int) -> None:
    """按正常对话的样式回放一条 assistant 消息：思考占位 + [回答] + 统计行。"""
    content = (message.get("content") or "").rstrip("\n")
    reasoning = message.get("reasoning") or ""

    if reasoning:
        print(
            _colorize("[思考] ", YELLOW)
            + _colorize(f"（思考 {len(reasoning)} 字，已省略）", DIM)
        )
    if content:
        print(_colorize("[回答] ", GREEN) + _clip_block(content, limit))
    else:
        print(_colorize("[回答] ", GREEN) + _colorize("（空，未进入上下文）", DIM))

    timings = message.get("timings") or {}
    print_stats(
        {
            "elapsed": timings.get("elapsed"),
            "ttft": timings.get("ttft"),
            "reasoning_chars": len(reasoning),
            "answer_chars": len(content),
            "usage": message.get("usage") or {},
        }
    )
    if message.get("status"):
        print(_colorize("[已中断] 该轮已从上下文回退，记录仅存档（/tree 可找回）", RED))


def print_transcript(session: Session, full: bool = False, last: int = 0) -> None:
    """把当前分支上的历史消息按正常对话的样式回放，用于继续/切换会话时看清上下文。

    full=True 打印完整正文；last>0 只回放最近 last 条（正文仍按默认长度截断）。
    """
    rows = [
        entry for entry in session.path_entries()
        if entry.get("type") in {"message", "error"}
    ]

    if last > 0:
        rows = rows[-last:]
    if not rows:
        print(_colorize("[历史] 当前分支还没有消息", CYAN))
        return

    context_count, context_chars = context_info(session)
    title = "历史记录（当前分支" + (f"，最近 {len(rows)} 条" if last > 0 else "") + "）"
    print(_colorize(f"{title} · 上下文 {context_count} 条 / {context_chars} 字", CYAN))
    print(_colorize("─" * 60, DIM))

    limit = 0 if full else TRANSCRIPT_LIMIT
    for entry in rows:
        if entry.get("type") == "error":
            body = _clip_block(str(entry.get("message") or ""), limit)
            print(_colorize("[错误] ", RED) + _colorize(body, RED))
            print()
            continue

        message = entry.get("message") or {}
        if message.get("role") == "user":
            content = (message.get("content") or "").rstrip("\n")
            print(_colorize("你 > ", GREEN) + _clip_block(content, limit))
            continue

        _print_replayed_turn(message, limit)
        print()


def print_session_brief(session: Session, is_new: bool) -> None:
    if is_new:
        print(
            _colorize(
                f"会话 新会话 {session.id}（尚未保存） · 提示词存档 {len(session.system_prompt)} 字",
                CYAN,
            )
        )
    else:
        name = session.path.name if session.path else "未保存"
        print(
            _colorize(
                f"会话 {session.id} · {_fmt_iso(session.header.get('timestamp'))} · {name}",
                CYAN,
            )
        )
        print(
            _colorize(
                f"提示词 存档 {len(session.system_prompt)} 字 · {prompt_status(session)}",
                CYAN,
            )
        )
    print(
        _colorize(
            f"采样 预设 {SAMPLING_PRESET} · 思考 {'开' if ENABLE_THINKING else '关'} · "
            + compact_sampling(active_sampling()),
            CYAN,
        )
    )


def announce_resumed(session: Session) -> None:
    """继续/切换会话后的开场：恢复采样设置、会话摘要、历史正文。"""
    snapshot = restore_sampling(session)
    if snapshot:
        print(
            _colorize(
                f"已恢复上次设置：预设 {SAMPLING_PRESET} · 思考 {'开' if ENABLE_THINKING else '关'} · "
                + compact_sampling(active_sampling()),
                CYAN,
            )
        )
    print_session_brief(session, False)
    print_transcript(session)


def print_session_info(session: Session) -> None:
    context_count, context_chars = context_info(session)
    total_messages = sum(1 for e in session.entries if e.get("type") == "message")
    prompt_tokens, completion_tokens, total_tokens = session_tokens(session)

    print(_colorize("会话信息", CYAN))
    print(f"  id      {session.id}")
    print(f"  创建    {_fmt_iso(session.header.get('timestamp'))}")
    print(f"  文件    {session.path if session.path else '(未保存：还没有消息)'}")
    print(
        f"  消息    {total_messages} 条（上下文 {context_count} 条 / {context_chars} 字）"
        f" · 分支 {count_branches(session)}"
    )
    if prompt_tokens or completion_tokens or total_tokens:
        print(f"  tokens  {prompt_tokens}+{completion_tokens}={total_tokens}")
    print(f"  提示词  存档 {len(session.system_prompt)} 字 · {prompt_status(session)}")
    print(f"  模型    {session.header.get('model')}（当前 {MODEL}）")

    snapshot = last_sampling(session)
    if snapshot:
        thinking = snapshot.get("thinking", True)
        effective = snapshot.get("effective") or {}
        print(
            f"  上次采样 预设 {snapshot.get('preset')} · 思考 {'开' if thinking else '关'}"
            + (f" · {compact_sampling(effective)}" if effective else "")
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="chat.py",
        description="deepseek-flash 流式对话 CLI（带会话树、会话保存/继续）",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("-c", "--continue", dest="cont", action="store_true",
                       help="继续本目录下最近一次会话")
    group.add_argument("-r", "--resume", action="store_true",
                       help="列出已保存会话并选择一个继续")
    group.add_argument("-s", "--session", metavar="PREFIX",
                       help="按文件名或会话 id 前缀打开会话")
    return parser.parse_args(argv)


def acquire_session(args: argparse.Namespace) -> tuple[Session | None, bool]:
    """返回 (session, is_new)；None 表示用户在 --resume 里取消。"""
    if args.session:
        try:
            path = find_session_by_prefix(args.session)
            return load_session(path), False
        except SessionError as exc:
            print(_colorize(f"[错误] {exc}", RED), file=sys.stderr)
            raise SystemExit(1)

    if args.cont:
        path = latest_session_path()
        if path is None:
            print(_colorize("[提示] 还没有已保存的会话，已新开一个", YELLOW))
            return Session.create(load_system_prompt()), True
        try:
            return load_session(path), False
        except SessionError as exc:
            print(_colorize(f"[错误] {exc}", RED), file=sys.stderr)
            raise SystemExit(1)

    if args.resume:
        session = pick_session(None)
        if session is None:
            print(_colorize("[已取消]", CYAN))
            return None, False
        return session, False

    return Session.create(load_system_prompt()), True


def assistant_extra(result: dict, status: str | None = None) -> dict:
    extra = {
        "timings": {
            "elapsed": round(result["elapsed"], 3),
            "ttft": None if result["ttft"] is None else round(result["ttft"], 3),
        },
        "model": MODEL,
        "sampling": sampling_snapshot(),
    }
    if result.get("reasoning"):
        extra["reasoning"] = result["reasoning"]
    if result.get("usage"):
        extra["usage"] = result["usage"]
    if result.get("stop"):
        extra["stop"] = result["stop"]
    if status:
        extra["status"] = status
    return extra


def do_turn(session: Session, text: str) -> None:
    parent = session.leaf
    user_entry = session.append_message("user", text)
    messages = [{"role": "system", "content": session.system_prompt}] + session.context_messages()
    result = run_turn(messages)

    if result.get("error") is not None:
        summary = summarize_error(result["error"])
        session.append_error(summary, user_entry["id"])
        session.set_leaf(parent)
        print(_colorize(f"[错误] {result['error']}", RED))
        print(_colorize(f"[已回退] 定位到 {_node_label(parent)}，错误摘要已存档", CYAN))
        return

    if result["interrupted"]:
        session.append_message(
            "assistant",
            result["answer"],
            **assistant_extra(result, status="interrupted"),
        )
        session.set_leaf(parent)
        print(
            _colorize(
                f"[已中断] 本轮回退到 {_node_label(parent)}，记录保留在树中（/tree 可找回）",
                RED,
            )
        )
        return

    if not result["answer"]:
        message = f"模型返回空回答（stop={result.get('stop') or '未知'}）"
        session.append_error(message, user_entry["id"])
        session.set_leaf(parent)
        print(_colorize(f"[错误] {message}", RED))
        return

    session.append_message("assistant", result["answer"], **assistant_extra(result))
    print_stats(result)


HELP_TEXT = """\
/exit            退出
/tree [u|编号]   显示会话树并切换分支（u = 只看 user 消息）
/history [N|full] 回放当前分支的历史消息（full = 不截断，N = 只看最近 N 条）
/new             新开一个会话（当前会话保留，可 /resume 找回）
/resume          列出已保存会话并切换
/session         显示当前会话信息
/system          显示本会话存档的系统提示词
/params          显示当前采样参数（* = 被 /set 覆盖）
/set k=v [k=v…]  现场改采样参数，如 /set presence_penalty=1.8 temperature=0.9
/preset [名字]   列出/切换采样预设（think / think-code / instruct / instruct-reason）
/reset           清掉 /set 覆盖，回到预设值
/think on|off    开关思考模式（切换思考/非思考）
/cancel          仅在“重发/替换”流程中有效，取消并恢复原位置
/help            显示本帮助

注意：/set 的调整会随下一次回答存档，继续会话时自动恢复。不要用两个进程写同一会话。
"""


def main(argv: list[str] | None = None) -> int:
    _setup_console()
    args = parse_args(argv)

    session, is_new = acquire_session(args)
    if session is None:
        return 0

    print(_colorize(f"模型 {MODEL}  ·  {BASE_URL}", CYAN))
    if is_new:
        print_session_brief(session, True)
    else:
        announce_resumed(session)
    print(_colorize("输入内容回车发送；/tree 会话树，/history 历史，/resume 切换会话，/help 帮助", CYAN))
    print()

    pending: dict | None = None

    while True:
        label = "你(重发) > " if pending is not None else "你 > "
        try:
            user_input = input(_colorize(label, GREEN)).strip()
        except KeyboardInterrupt:
            if pending is not None:
                session.set_leaf(pending["old_leaf"])
                pending = None
                print(_colorize("\n[已取消重发]", CYAN))
                continue
            print()
            return 0
        except EOFError:
            print()
            return 0

        if pending is not None:
            if user_input == "/cancel":
                session.set_leaf(pending["old_leaf"])
                pending = None
                print(_colorize("[已取消重发]", CYAN))
                continue
            text = pending["text"] if not user_input else user_input
            pending = None
            try:
                do_turn(session, text)
            except Exception as exc:
                print(_colorize(f"[错误] {exc}", RED))
            print()
            continue

        if not user_input:
            continue

        if not user_input.startswith("/"):
            try:
                do_turn(session, user_input)
            except Exception as exc:
                print(_colorize(f"[错误] {exc}", RED))
            print()
            continue

        parts = user_input.split(maxsplit=1)
        cmd = parts[0]
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in {"/exit", "/quit", "/q"}:
            return 0
        if cmd == "/help":
            print(HELP_TEXT.rstrip())
            continue
        if cmd == "/new":
            try:
                new_session = Session.create(load_system_prompt())
            except SystemExit as exc:
                print(_colorize(f"[无法新建] {exc}", RED))
                continue
            session = new_session
            pending = None
            print(
                _colorize(
                    f"[新会话] {session.id}（尚未保存） · 预设 {SAMPLING_PRESET} · "
                    f"思考 {'开' if ENABLE_THINKING else '关'}",
                    CYAN,
                )
            )
            continue
        if cmd == "/resume":
            picked = pick_session(session)
            if picked is None:
                continue
            session = picked
            pending = None
            announce_resumed(session)
            continue
        if cmd == "/history":
            if arg == "full":
                print_transcript(session, full=True)
            elif not arg:
                print_transcript(session)
            elif arg.isdigit():
                print_transcript(session, last=int(arg))
            else:
                print(_colorize(f"[用法] /history [N|full]　收到 {arg!r}", CYAN))
            continue
        if cmd == "/session":
            print_session_info(session)
            continue
        if cmd == "/system":
            print(session.system_prompt)
            continue
        if cmd == "/params":
            print_params()
            continue
        if cmd == "/set":
            apply_set(arg)
            continue
        if cmd == "/preset":
            if arg:
                apply_preset(arg)
            else:
                print(_colorize("预设：", CYAN))
                for key, params in SAMPLING_PRESETS.items():
                    flag = " ←当前" if key == SAMPLING_PRESET else ""
                    print(f"  {key:<16}{compact_sampling(params)}{flag}")
            continue
        if cmd == "/reset":
            SAMPLING_OVERRIDES.clear()
            print(_colorize(f"[已还原预设] {SAMPLING_PRESET}：{compact_sampling(active_sampling())}", CYAN))
            continue
        if cmd == "/think":
            apply_think(arg)
            continue
        if cmd == "/tree":
            pending = handle_tree(session, arg)
            continue
        if cmd == "/cancel":
            print(_colorize("[提示] 当前没有待取消的重发流程", CYAN))
            continue

        print(_colorize(f"[未知命令] {cmd}（/help 查看可用命令）", RED))


if __name__ == "__main__":
    raise SystemExit(main())
