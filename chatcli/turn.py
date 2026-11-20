# -*- coding: utf-8 -*-
"""一轮对话：流式请求 → 边打边收 → 落盘或回退。

`run_turn` 刻意不拆成「打印器 + 收集器」：中断/异常分支的时序很细（已生成的
半截回答要保留，键盘中断和网络错误要走不同落盘路径），拆开只会增加出错面。
"""

from __future__ import annotations

import time

from . import api, config, console, sampling
from .sessions import Session, node_label


def summarize_error(exc: Exception) -> str:
    text = " ".join(str(exc).split())
    return text[:200] + ("…" if len(text) > 200 else "")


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
        # 必须经 api.stream_chat 取（测试会替换 api.stream_chat）
        for kind, value in api.stream_chat(messages):
            if kind == "reasoning":
                if ttft is None:
                    ttft = time.perf_counter() - t0
                reasoning_chars += len(value)
                reasoning_parts.append(value)
                if not config.SHOW_REASONING:
                    continue
                if not in_reasoning:
                    in_reasoning = True
                    print(console.colorize("[思考] ", console.YELLOW), end="", flush=True)
                print(console.colorize(value, console.DIM), end="", flush=True)
            elif kind == "content":
                if ttft is None:
                    ttft = time.perf_counter() - t0
                if in_reasoning:
                    print()
                    in_reasoning = False
                if not answer_started:
                    answer_started = True
                    print(console.colorize("[回答] ", console.GREEN), end="", flush=True)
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
        print(console.colorize("  · " + " | ".join(bits), console.CYAN))


def assistant_extra(result: dict, status: str | None = None) -> dict:
    extra = {
        "timings": {
            "elapsed": round(result["elapsed"], 3),
            "ttft": None if result["ttft"] is None else round(result["ttft"], 3),
        },
        "model": config.MODEL,
        "sampling": sampling.snapshot(),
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
        print(console.colorize(f"[错误] {result['error']}", console.RED))
        print(console.colorize(f"[已回退] 定位到 {node_label(parent)}，错误摘要已存档", console.CYAN))
        return

    if result["interrupted"]:
        session.append_message(
            "assistant",
            result["answer"],
            **assistant_extra(result, status="interrupted"),
        )
        session.set_leaf(parent)
        print(
            console.colorize(
                f"[已中断] 本轮回退到 {node_label(parent)}，记录保留在树中（/tree 可找回）",
                console.RED,
            )
        )
        return

    if not result["answer"]:
        message = f"模型返回空回答（stop={result.get('stop') or '未知'}）"
        session.append_error(message, user_entry["id"])
        session.set_leaf(parent)
        print(console.colorize(f"[错误] {message}", console.RED))
        return

    session.append_message("assistant", result["answer"], **assistant_extra(result))
    print_stats(result)
