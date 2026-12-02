# -*- coding: utf-8 -*-
"""一轮对话：流式请求 → 边打边收 → 落盘或回退。

`run_turn` 刻意不拆成「打印器 + 收集器」：中断/异常分支的时序很细（已生成的
半截回答要保留，键盘中断和网络错误要走不同落盘路径），拆开只会增加出错面。
"""

from __future__ import annotations

import time

from . import api, console, presets, ui
from .sessions import Session, node_label


def summarize_error(exc: Exception) -> str:
    text = " ".join(str(exc).split())
    return text[:200] + ("…" if len(text) > 200 else "")


def run_turn(messages: list[dict], *, handle=None) -> dict:
    """跑一轮对话：边流式打印边收集完整回复。

    返回 dict：answer / reasoning / usage / stop / interrupted / error /
    elapsed / ttft / reasoning_chars / answer_chars。
    中断和异常都收进返回值，保留已生成的部分，交给调用方决定如何落盘。
    ``handle`` 可注入一个同时面向终端与事件总线的 UI 消息句柄；未传时
    保持原来的单 UI 行为，已有 plain/TUI 调用方与测试无需改动。
    """
    parts: list[str] = []
    reasoning_parts: list[str] = []
    usage: dict = {}
    stop = None
    interrupted = False
    error: Exception | None = None
    reasoning_chars = 0
    t0 = time.perf_counter()
    ttft = None
    handle = handle if handle is not None else ui.current().message("assistant")

    try:
        # 必须经 api.stream_chat 取（测试会替换 api.stream_chat）
        for kind, value in api.stream_chat(messages):
            if kind == "reasoning":
                if ttft is None:
                    ttft = time.perf_counter() - t0
                reasoning_chars += len(value)
                reasoning_parts.append(value)
                # 始终交给界面：显示不显示由 UI 层按 config.SHOW_REASONING 决定，
                # 这样 TUI 里打开开关能原地恢复之前隐藏的思考（落盘也不受影响）。
                handle.append(value, reasoning=True)
            elif kind == "content":
                if ttft is None:
                    ttft = time.perf_counter() - t0
                parts.append(value)
                handle.append(value)
            elif kind == "usage":
                usage = value
            elif kind == "finish":
                stop = value
    except KeyboardInterrupt:
        interrupted = True
    except api.ApiCancelled:
        interrupted = True
    except Exception as exc:  # 网络/服务端错误
        error = exc
    finally:
        handle.end()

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


def stats_text(result: dict) -> str | None:
    """把统计拼成一行；没有可说的就返回 None。"""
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
    return "  · " + " | ".join(bits) if bits else None


def print_stats(result: dict) -> None:
    text = stats_text(result)
    if text:
        ui.current().notice(text, console.CYAN)


def assistant_extra(result: dict, status: str | None = None) -> dict:
    extra = {
        "timings": {
            "elapsed": round(result["elapsed"], 3),
            "ttft": None if result["ttft"] is None else round(result["ttft"], 3),
        },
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


def begin_turn(session: Session, text: str) -> tuple[str | None, dict, list[dict]]:
    """把用户消息落盘并拼好请求。返回 (parent, user_entry, messages)。

    必须在**主线程**调 —— 它会写 jsonl。网络部分（`run_turn`）可以拿到 worker 线程里跑，
    但结果必须回到主线程交给 `finish_turn()`，否则 `/tree` 可能在写一半时读到会话。

    Ctrl+P 的预设轮换只改了运行时状态（`presets.is_dirty()`），到这一轮真正落盘时
    才写进会话：先追加 setting，再写 user 消息，两者描述同一轮的状态。
    """
    presets.persist_if_dirty(session)
    parent = session.leaf
    user_entry = session.append_message("user", text)
    messages = [{"role": "system", "content": session.system_prompt}] + session.context_messages()
    return parent, user_entry, messages


def finish_turn(session: Session, parent: str | None, user_entry: dict, result: dict) -> None:
    """把一轮结果落盘并打印提示。必须在主线程调。"""
    if result.get("error") is not None:
        summary = summarize_error(result["error"])
        session.append_error(summary, user_entry["id"])
        session.set_leaf(parent)
        ui.current().notice(f"[错误] {result['error']}", console.RED)
        ui.current().notice(f"[已回退] 定位到 {node_label(parent)}，错误摘要已存档", console.CYAN)
        return

    if result["interrupted"]:
        session.append_message(
            "assistant",
            result["answer"],
            **assistant_extra(result, status="interrupted"),
        )
        session.set_leaf(parent)
        ui.current().notice(
            f"[已中断] 本轮回退到 {node_label(parent)}，记录保留在树中（/tree 可找回）",
            console.RED,
        )
        return

    if not result["answer"]:
        message = f"模型返回空回答（stop={result.get('stop') or '未知'}）"
        session.append_error(message, user_entry["id"])
        session.set_leaf(parent)
        ui.current().notice(f"[错误] {message}", console.RED)
        return

    session.append_message("assistant", result["answer"], **assistant_extra(result))
    print_stats(result)


def do_turn(session: Session, text: str) -> None:
    """plain 模式的一轮：同步跑完（网络 + 落盘都在当前线程）。"""
    parent, user_entry, messages = begin_turn(session, text)
    finish_turn(session, parent, user_entry, run_turn(messages))
