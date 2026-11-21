# -*- coding: utf-8 -*-
"""采样参数：预设表 + 运行时状态 + /params /set /preset /think 的实现。

状态（当前预设、/set 覆盖、思考开关）只在这个模块里被赋值，其他模块一律走
本模块的函数读：`active()` / `thinking()` / `current_preset()` / `snapshot()`。
这样以后要把状态换成对象或加缓存，只改这一个文件。
"""

from __future__ import annotations

from . import config, console, ui
from .providers.base import LLAMA_CPP_SAMPLING_KEYS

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

_PRESET = "think"            # 当前预设
_OVERRIDES: dict[str, float] = {}  # /set 覆盖；会随下一次回答存档，继续会话时恢复
_ENABLE_THINKING = True      # 思考模式开关（下发 chat_template_kwargs.enable_thinking）

# /set 允许改的键：Qwen 推荐的六个 + llama.cpp 特有的防复读/采样开关。
# 与 openai 适配器实际发送的键是同一份，避免 /set 能改、请求却不带的漂移。
SAMPLER_KEYS: set[str] = set(LLAMA_CPP_SAMPLING_KEYS)
INT_SAMPLER_KEYS: set[str] = {
    "top_k", "repeat_last_n", "seed", "dry_allowed_length", "dry_penalty_last_n",
}
SHORT_NAMES = {"temperature": "temp"}


# ---------------------------------------------------------------- 状态读写


def current_preset() -> str:
    return _PRESET


def overrides() -> dict[str, float]:
    return dict(_OVERRIDES)


def thinking() -> bool:
    return _ENABLE_THINKING


def active() -> dict[str, float]:
    """当前生效的采样参数 = 预设 + /set 覆盖。请求前实时计算，改完立刻生效。"""
    params = dict(SAMPLING_PRESETS[_PRESET])
    params.update(_OVERRIDES)
    return params


def snapshot() -> dict:
    return {
        "preset": _PRESET,
        "overrides": dict(_OVERRIDES),
        "effective": active(),
        "thinking": _ENABLE_THINKING,
    }


def set_preset(name: str) -> bool:
    """切预设并清空覆盖；名字非法时原样不动并返回 False。"""
    global _PRESET
    if name not in SAMPLING_PRESETS:
        return False
    _PRESET = name
    _OVERRIDES.clear()
    return True


def apply_overrides(updates: dict[str, float]) -> None:
    _OVERRIDES.update(updates)


def clear_overrides() -> None:
    _OVERRIDES.clear()


def set_thinking(enabled: bool) -> None:
    global _ENABLE_THINKING
    _ENABLE_THINKING = bool(enabled)


def restore(data: dict) -> bool:
    """从会话存档恢复预设/覆盖/思考开关；preset 非法时不改动任何状态并返回 False。"""
    global _PRESET, _ENABLE_THINKING
    preset = data.get("preset")
    if preset not in SAMPLING_PRESETS:
        return False
    _PRESET = preset
    _OVERRIDES.clear()
    raw = data.get("overrides")
    if isinstance(raw, dict):
        for key, value in raw.items():
            if key not in SAMPLER_KEYS:
                continue
            try:
                _OVERRIDES[key] = float(value)
            except (TypeError, ValueError):
                continue
    flag = data.get("thinking")
    if isinstance(flag, bool):
        _ENABLE_THINKING = flag
    return True


# ---------------------------------------------------------------- 展示与命令


def fmt_value(key: str, value: float) -> str:
    if key in INT_SAMPLER_KEYS:
        return str(int(value))
    return f"{value:g}"


def compact_sampling(params: dict[str, float]) -> str:
    """压成一行展示，如 temp=1 top_p=0.95 top_k=20 …"""
    return " ".join(
        f"{SHORT_NAMES.get(k, k)}={fmt_value(k, v)}" for k, v in params.items()
    )


def print_params(sent_keys: frozenset[str] | set[str] | None = None) -> None:
    """打印当前采样参数，带 * 的是 /set 覆盖过的。

    `sent_keys` 给定时先说明当前协议实际会发哪些键——其余键虽然还在预设里，
    但适配器会静默丢弃，不标出来会误以为它们生效了。
    """
    lines = [console.colorize(f"预设 {_PRESET} · 思考模式 {'开' if _ENABLE_THINKING else '关'}", console.CYAN)]
    if sent_keys is not None:
        keys = " ".join(sorted(sent_keys)) or "（无）"
        lines.insert(0, console.colorize(f"provider {config.PROVIDER} 实际发送：{keys}", console.CYAN))
    for key, value in active().items():
        mark = " *" if key in _OVERRIDES else "  "
        lines.append(f"  {SHORT_NAMES.get(key, key):<16}{fmt_value(key, value):>10}{mark}")
    if _OVERRIDES:
        lines.append(console.colorize("  (* = /set 覆盖，/reset 还原预设)", console.CYAN))
    ui.current().block("\n".join(lines))


def apply_set(args_text: str) -> None:
    """处理 /set key=value …，直接改运行中的采样参数。"""
    tokens = args_text.replace("，", " ").replace(",", " ").split()
    if not tokens:
        ui.current().block(
            console.colorize(
                "用法：/set 键=值 [键=值 …]　例：/set temperature=0.8 presence_penalty=1.8", console.CYAN
            )
            + "\n"
            + console.colorize("可调键：" + " ".join(sorted(SAMPLER_KEYS)), console.CYAN)
        )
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
        apply_overrides(updates)
        ui.current().block(
            console.colorize("已调整：" + " ".join(f"{k}={fmt_value(k, v)}" for k, v in updates.items()), console.CYAN)
            + "\n"
            + console.colorize("当前生效：" + compact_sampling(active()), console.CYAN)
        )
    for err in errors:
        ui.current().notice(f"[忽略] {err}", console.RED)


def apply_preset(name: str) -> None:
    """切换预设，同时清空 /set 覆盖。"""
    if not set_preset(name):
        ui.current().notice(f"[未知预设] {name}，可用：{'、'.join(SAMPLING_PRESETS)}", console.RED)
        return
    ui.current().notice(f"[已切换预设] {name}：{compact_sampling(active())}", console.CYAN)
    want_thinking = not name.startswith("instruct")
    if want_thinking != _ENABLE_THINKING:
        ui.current().notice(
            f"  提示：该预设通常配合思考模式{'开' if want_thinking else '关'}使用，"
            f"当前为{'开' if _ENABLE_THINKING else '关'}，可用 /think {'on' if want_thinking else 'off'} 切换",
            console.YELLOW,
        )


def apply_think(mode: str) -> None:
    if mode not in {"on", "off"}:
        ui.current().notice(f"[用法] /think on|off　当前：{'on' if _ENABLE_THINKING else 'off'}", console.CYAN)
        return
    set_thinking(mode == "on")
    ui.current().notice(f"[思考模式] {'开' if _ENABLE_THINKING else '关'}", console.CYAN)
