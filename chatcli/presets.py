# -*- coding: utf-8 -*-
"""模型预设：`presets/<name>.json` 的加载/校验 + 当前生效的运行时状态。

一个 preset 文件就是一次完整的运行配置：往哪发（`base_url` / `provider` / `api_key`）、
用哪个模型、多少 token、思考强度、采样分布。**没有**"预设名 → 参数表"的代码常量了。

`thinking.enabled` 只是该文件**建议的初值**：进程启动、`/preset`、Ctrl+P 切文件时用它
重置运行时开关；之后 `/think` 改的是运行时值，并归会话维护（见 `chatcli/sessions.py`
的 `setting` 记录）。这样做的原因是这两件事的生命周期不同：换网关不该顺手关掉思考，
而切整个配置文件时用户要的是一次整体替换。

状态（当前 preset、思考开关、是否待落盘）只在本模块里被赋值，其他模块一律走
`current()` / `thinking()` / `current_name()` / `is_dirty()` 读。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from . import config, console, providers, ui
from .providers.base import (
    ANTHROPIC_SAMPLING_KEYS,
    GOOGLE_SAMPLING_KEYS,
    LLAMA_CPP_SAMPLING_KEYS,
)

# 各协议的思考强度**只能**用自己那个键，互不推导；文件里写别的协议的键会被忽略。
THINKING_FILE_KEYS: dict[str, tuple[str, ...]] = {
    "openai": ("effort",),
    "anthropic": ("budget",),
    "gemini": ("level",),
    "gemini-interactions": ("level",),
}
# 关思考时怎么发。上游方言不一致，必须由文件声明（实测与官方说明见
# docs/model-presets.md）：
#   omit        —— 什么都不发（llama.cpp / 省略 effort 即不思考的上游；这也是改造前的行为）
#   effort_none —— 发 reasoning_effort:"none"（DeepSeek 官方：思考默认开启，必须显式关）
#   unsupported —— 上游强制思考（MiniMax-M3.1-Flash 官方：无法关闭），线形状同 omit，
#                  但 UI 会明确告知“关不掉”，而不是假装关掉了
# 缺省取 effort_none：默认模板就是 openai/deepseek-flash，先让“关”真的能关；
# 本地 llama.cpp 或“不发就不思考”的上游显式写 "off": "omit" 即可。
THINKING_OFF_STYLES = frozenset({"omit", "effort_none", "unsupported"})
DEFAULT_THINKING_OFF = "effort_none"
ALL_THINKING_KEYS = frozenset(
    {"enabled", "off"}.union(*THINKING_FILE_KEYS.values())
)
# 所有协议认识的采样键的并集：只有出现在这里的键才允许写进文件（防拼错）
ALL_SAMPLING_KEYS = frozenset(
    LLAMA_CPP_SAMPLING_KEYS | ANTHROPIC_SAMPLING_KEYS | GOOGLE_SAMPLING_KEYS
)
INT_SAMPLER_KEYS = frozenset(
    {"top_k", "repeat_last_n", "seed", "dry_allowed_length", "dry_penalty_last_n"}
)
SHORT_NAMES = {"temperature": "temp"}

REQUIRED_KEYS = ("api_key", "base_url")
OPTIONAL_KEYS = ("provider", "model", "max_tokens", "thinking", "sampling")

_THINKING_DEFAULTS = {
    "effort": config.DEFAULT_THINKING_EFFORT,
    "budget": config.DEFAULT_THINKING_BUDGET,
    "level": config.DEFAULT_THINKING_LEVEL,
    "off": DEFAULT_THINKING_OFF,
}


class PresetError(Exception):
    """preset 文件不可用（缺失/语法错/字段非法）。`reason` 是一句短说明。"""

    def __init__(self, name: str, reason: str) -> None:
        self.name = name
        self.reason = reason
        super().__init__(f"{name}: {reason}" if name else reason)


class PresetBootstrap(Exception):
    """presets/ 是空的：已生成一份待填写的文件，本次运行无法继续。"""

    def __init__(self, message: str, path: Path) -> None:
        self.path = path
        super().__init__(message)


@dataclass(frozen=True)
class Preset:
    """一份校验通过、缺省值已补全的 preset。"""

    name: str
    path: Path
    api_key: str
    base_url: str
    provider: str
    model: str
    max_tokens: int
    thinking: dict          # enabled / effort / budget / level（三个强度都已补全）
    sampling: dict[str, float]
    warnings: tuple[str, ...] = ()

    @property
    def thinking_enabled(self) -> bool:
        return bool(self.thinking["enabled"])


# ---------------------------------------------------------------- 文件名


def presets_dir() -> Path:
    return config.PRESETS_DIR


def ensure_dir() -> Path:
    """确保 presets/ 存在，并补一份忽略全目录的 .gitignore（防止密钥被提交）。"""
    directory = presets_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        ignore = directory / ".gitignore"
        if not ignore.exists():
            with open(ignore, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(config.PRESETS_GITIGNORE)
    except OSError as exc:
        raise PresetError("presets", f"无法创建目录 {directory}：{exc}") from exc
    return directory


def preset_files() -> list[Path]:
    """presets/ 下全部 json 文件，按文件名 casefold 升序（浮窗与 Ctrl+P 同序）。"""
    directory = presets_dir()
    if not directory.is_dir():
        return []
    try:
        files = [path for path in directory.glob("*.json") if path.is_file()]
    except OSError:
        return []
    files.sort(key=lambda path: (path.name.casefold(), path.name))
    return files


def list_names() -> list[str]:
    return [path.name for path in preset_files()]


def normalize_name(value: str) -> str:
    """把用户输入变成 `name.json`；带路径/盘符的一律拒绝（B 方案：只认目录下文件名）。"""
    text = str(value).strip()
    if not text:
        raise PresetError("", "需要一个预设文件名")
    if any(sep in text for sep in ("/", "\\", ":")) or text in {".", ".."}:
        raise PresetError(text, "预设只认 presets/ 下的文件名，不能带路径")
    if not text.casefold().endswith(".json"):
        text += ".json"
    if text.casefold() in {".json"}:
        raise PresetError(value, "文件名不能只有扩展名")
    return text


def find_path(arg: str) -> Path:
    """按名字找文件（大小写不敏感，Windows 友好）；找不到时报出可用列表。"""
    name = normalize_name(arg)
    wanted = name.casefold()
    for path in preset_files():
        if path.name.casefold() == wanted:
            return path
    available = "、".join(list_names()) or "（空）"
    raise PresetError(name, f"文件不存在。可用：{available}")


# ---------------------------------------------------------------- 解析


def _field(key: str, where: str = "") -> str:
    return f"{where}.{key}" if where else key


def _string(data: dict, key: str, default: str, name: str, where: str = "") -> str:
    if key not in data:
        return default
    value = data[key]
    if not isinstance(value, str):
        raise PresetError(name, f"{_field(key, where)} 应为字符串，实际是 {value!r}")
    return value


def _integer(
    data: dict, key: str, default: int, name: str, *, where: str = "", minimum: int | None = None
) -> int:
    if key not in data:
        return default
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise PresetError(name, f"{_field(key, where)} 应为整数，实际是 {value!r}")
    if minimum is not None and value < minimum:
        raise PresetError(name, f"{_field(key, where)} 应 ≥ {minimum}，实际是 {value}")
    return value


def _boolean(data: dict, key: str, default: bool, name: str, where: str = "") -> bool:
    if key not in data:
        return default
    value = data[key]
    if not isinstance(value, bool):
        raise PresetError(name, f"{_field(key, where)} 应为 true/false，实际是 {value!r}")
    return value


def _parse_thinking(raw, provider: str, name: str) -> tuple[dict, list[str]]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise PresetError(name, f"thinking 应为对象，实际是 {raw!r}")
    allowed = {"enabled", "off", *THINKING_FILE_KEYS[provider]}
    warnings: list[str] = []
    for key in raw:
        if key in allowed:
            continue
        if key in ALL_THINKING_KEYS:
            warnings.append(f"当前 provider {provider} 用不到 thinking.{key}，已忽略")
            continue
        raise PresetError(
            name, f"thinking 里有未知字段 {key!r}（可用：{' / '.join(sorted(allowed))}）"
        )

    values = dict(_THINKING_DEFAULTS)
    values["enabled"] = _boolean(raw, "enabled", config.DEFAULT_THINKING_ENABLED, name, "thinking")
    if "effort" in THINKING_FILE_KEYS[provider] and "effort" in raw:
        effort = raw["effort"]
        if effort is not None and not isinstance(effort, str):
            raise PresetError(name, f"thinking.effort 应为字符串或 null，实际是 {effort!r}")
        values["effort"] = effort
    if "budget" in THINKING_FILE_KEYS[provider] and "budget" in raw:
        values["budget"] = _integer(
            raw, "budget", config.DEFAULT_THINKING_BUDGET, name, where="thinking", minimum=1
        )
    if "level" in THINKING_FILE_KEYS[provider] and "level" in raw:
        values["level"] = _string(
            raw, "level", config.DEFAULT_THINKING_LEVEL, name, where="thinking"
        )
    if "off" in raw:
        off = raw["off"]
        if off not in THINKING_OFF_STYLES:
            raise PresetError(
                name,
                f"thinking.off 只能取 {' / '.join(sorted(THINKING_OFF_STYLES))}，实际是 {off!r}",
            )
        values["off"] = off
    return values, warnings


def _parse_sampling(raw, provider: str, name: str) -> tuple[dict[str, float], list[str]]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise PresetError(name, f"sampling 应为对象，实际是 {raw!r}")
    sent = providers.sampling_keys(provider)
    warnings: list[str] = []
    params: dict[str, float] = dict(config.DEFAULT_SAMPLING)
    for key, value in raw.items():
        if key not in ALL_SAMPLING_KEYS:
            raise PresetError(
                name,
                f"未知采样参数 {key!r}（可用：{' '.join(sorted(ALL_SAMPLING_KEYS))}）",
            )
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PresetError(name, f"sampling.{key} 应为数字，实际是 {value!r}")
        if key in INT_SAMPLER_KEYS and float(value) != int(value):
            raise PresetError(name, f"sampling.{key} 应为整数，实际是 {value!r}")
        if key not in sent:
            warnings.append(f"当前 provider {provider} 会丢弃采样参数 {key}")
        params[key] = float(value)
    return params, warnings


def _parse(name: str, path: Path, data) -> Preset:
    if not isinstance(data, dict):
        raise PresetError(name, "顶层必须是 JSON 对象")
    unknown = [key for key in data if key not in REQUIRED_KEYS + OPTIONAL_KEYS]
    if unknown:
        raise PresetError(name, f"未知字段 {', '.join(sorted(unknown))}")
    missing = [key for key in REQUIRED_KEYS if key not in data]
    if missing:
        raise PresetError(name, f"缺少必填键 {', '.join(missing)}")

    api_key = _string(data, "api_key", "", name)
    base_url = _string(data, "base_url", "", name)
    provider = _string(data, "provider", config.DEFAULT_PROVIDER, name)
    if provider not in providers.NAMES:
        raise PresetError(
            name, f"未知 provider {provider!r}，可用：{' / '.join(providers.NAMES)}"
        )
    model = _string(data, "model", config.DEFAULT_MODEL, name)
    max_tokens = _integer(
        data, "max_tokens", config.DEFAULT_MAX_TOKENS, name, minimum=1
    )
    thinking, think_warnings = _parse_thinking(data.get("thinking"), provider, name)
    sampling, sampling_warnings = _parse_sampling(data.get("sampling"), provider, name)
    return Preset(
        name=name,
        path=path,
        api_key=api_key,
        base_url=base_url,
        provider=provider,
        model=model,
        max_tokens=max_tokens,
        thinking=thinking,
        sampling=sampling,
        warnings=tuple(think_warnings + sampling_warnings),
    )


def load_path(path: Path) -> Preset:
    name = path.name
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PresetError(name, f"无法读取：{exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PresetError(
            name, f"JSON 语法错误（第 {exc.lineno} 行第 {exc.colno} 列）：{exc.msg}"
        ) from exc
    return _parse(name, path, data)


def load(arg: str) -> Preset:
    return load_path(find_path(arg))


# ---------------------------------------------------------------- 生成模板


def default_payload(*, api_key: str = "", base_url: str = "") -> dict:
    """新文件的模板：能直接跑起来的最小完整配置，只留 api_key / base_url 待填。

    不写的东西都是有缺省的，别把它当字段清单：
    - `thinking` 只写 openai 需要的 `enabled` + `effort`（budget/level 属于别的协议）；
    - `thinking.off` 也不写，缺省就是 effort_none，只有换成 "omit" / "unsupported" 时
      才需要手动加（见 docs/model-presets.md）；
    - `sampling` 只写常用六项，其余采样开关可以自己加。
    """
    return {
        "api_key": api_key,
        "base_url": base_url,
        "provider": config.DEFAULT_PROVIDER,
        "model": config.DEFAULT_MODEL,
        "max_tokens": config.DEFAULT_MAX_TOKENS,
        "thinking": {
            "enabled": config.DEFAULT_THINKING_ENABLED,
            "effort": config.DEFAULT_THINKING_EFFORT,
        },
        "sampling": dict(config.DEFAULT_SAMPLING),
    }


def write_default(name: str, *, api_key: str = "", base_url: str = "") -> Path:
    """在 presets/ 下生成一份待填写的文件（已存在则原样保留）。"""
    directory = ensure_dir()
    path = directory / normalize_name(name)
    if path.exists():
        return path
    payload = default_payload(api_key=api_key, base_url=base_url)
    try:
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except OSError as exc:
        raise PresetError(path.name, f"无法写入：{exc}") from exc
    return path


# ---------------------------------------------------------------- 运行时状态

_current: Preset | None = None
_thinking: bool = config.DEFAULT_THINKING_ENABLED
_dirty: bool = False   # 运行时被 Ctrl+P 改过、还没落进会话


def reset_state() -> None:
    """清空运行时状态（测试用；进程启动时本来就没有状态）。"""
    global _current, _thinking, _dirty
    _current = None
    _thinking = config.DEFAULT_THINKING_ENABLED
    _dirty = False


def current() -> Preset:
    if _current is None:
        raise RuntimeError("尚未激活任何模型预设")
    return _current


def current_name() -> str:
    return _current.name if _current is not None else ""


def thinking() -> bool:
    return _thinking


def is_dirty() -> bool:
    return _dirty


def activate(name: str, *, dirty: bool = False) -> Preset:
    """加载并切到 `name`；思考开关按该文件的初值重置。

    `dirty=True` 只给 Ctrl+P 用：状态先只留在运行时，等下一条消息落盘时再写进会话。
    """
    global _current, _thinking, _dirty
    preset = load(name)
    _current = preset
    _thinking = preset.thinking_enabled
    _dirty = dirty
    for warning in preset.warnings:
        ui.current().notice(f"[预设提示] {preset.name}：{warning}", console.YELLOW)
    return preset


def set_thinking(enabled: bool) -> None:
    global _thinking
    _thinking = bool(enabled)


def mark_clean() -> None:
    global _dirty
    _dirty = False


def first_valid() -> Preset | None:
    """按文件名顺序找第一个能加载的 preset（resume 顶替用）。"""
    for path in preset_files():
        try:
            return load_path(path)
        except PresetError:
            continue
    return None


def rotate() -> tuple[Preset, int] | None:
    """Ctrl+P：按文件名升序切到下一个可用 preset，返回 (新预设, 跳过的坏文件数)。

    注意这里**只改运行时**（dirty=True），不写会话；真正落盘要等下一条消息。
    """
    names = list_names()
    if not names:
        return None
    current_key = current_name().casefold()
    keys = [name.casefold() for name in names]
    start = keys.index(current_key) + 1 if current_key in keys else 0
    skipped = 0
    for offset in range(len(names)):
        candidate = names[(start + offset) % len(names)]
        try:
            return activate(candidate, dirty=True), skipped
        except PresetError:
            skipped += 1
    return None


# ---------------------------------------------------------------- 会话联动


def _session_preset_name(session) -> str:
    """会话里记的名字（非法/为空时退回 default.json）。"""
    recorded = str(getattr(session, "model_preset", "") or "").strip()
    if not recorded:
        return config.DEFAULT_PRESET_NAME
    try:
        return normalize_name(recorded)
    except PresetError:
        return config.DEFAULT_PRESET_NAME


def use_for_session(session) -> Preset:
    """继续会话时恢复它的 preset 与思考开关。

    思考开关以**会话记录**为准（这才是"会话级设置可重放"的意思），preset 文件里的
    enabled 只有切文件时才生效。

    目录为空时按会话记录的名字生成待填文件并抛 PresetBootstrap——不生成 default.json，
    否则用户填完还得再改一次文件名。
    """
    if not list_names():
        path = write_default(_session_preset_name(session))
        raise PresetBootstrap(
            f"presets/ 是空的，已按会话记录生成 {path.name}；填写 api_key / base_url 后重新启动",
            path,
        )

    name = _session_preset_name(session)
    try:
        preset = activate(name, dirty=False)
    except PresetError as exc:
        ui.current().notice(f"[预设失效] {exc.reason}", console.RED)
        preset = first_valid()
        if preset is None:
            raise PresetError(name, "没有可用的预设文件") from exc
        _install(preset, dirty=False)
        ui.current().notice(
            f"[临时改用] {preset.name}（不会写回会话，请用 /preset 选定）", console.YELLOW
        )

    set_thinking(bool(getattr(session, "thinking", True)))
    return preset


def _install(preset: Preset, *, dirty: bool) -> None:
    global _current, _thinking, _dirty
    _current = preset
    _thinking = preset.thinking_enabled
    _dirty = dirty
    for warning in preset.warnings:
        ui.current().notice(f"[预设提示] {preset.name}：{warning}", console.YELLOW)


def persist(session) -> bool:
    """把当前 preset / 思考开关写进会话（返回是否真的写了）。

    会话还没落盘（`session.path is None`）时不追加记录，直接改内存里的 header 初值：
    否则会出现"header 说 A、第一条 setting 说 B"的怪文件。
    """
    name = current_name()
    enabled = _thinking
    if session.path is None:
        session.set_header_state(name, enabled)
        mark_clean()
        return False
    if session.model_preset == name and session.thinking == enabled:
        mark_clean()
        return False
    session.append_setting(name, enabled)
    mark_clean()
    return True


def persist_if_dirty(session) -> bool:
    """下一条消息落盘前调用：Ctrl+P 的轮换到这里才真正写进会话。"""
    if not _dirty:
        return False
    return persist(session)


# ---------------------------------------------------------------- 展示


def fmt_value(key: str, value: float) -> str:
    if key in INT_SAMPLER_KEYS:
        return str(int(value))
    return f"{value:g}"


def compact_sampling(params: dict[str, float]) -> str:
    """压成一行展示，如 temp=1 top_p=0.95 top_k=20 …"""
    return " ".join(
        f"{SHORT_NAMES.get(key, key)}={fmt_value(key, value)}" for key, value in params.items()
    )


def strength_text(preset: Preset) -> str:
    """只显示当前协议真正用到的那一个思考强度键。"""
    key = THINKING_FILE_KEYS[preset.provider][0]
    value = preset.thinking[key]
    if value is None:
        return f"{key}=不干预"
    return f"{key}={value}"


def thinking_state_text() -> str:
    """`/params` 用：开着就是开；关着但上游强制思考时不能只写“关”。"""
    if _thinking:
        return "开"
    if _current is not None and _current.thinking.get("off") == "unsupported":
        return "关（上游不支持）"
    return "关"


def summary() -> str:
    """一行摘要：预设名 · 协议 · 模型 · 思考开关。"""
    preset = current()
    return (
        f"预设 {preset.name} · {preset.provider} · 模型 {preset.model} · "
        f"思考 {'开' if _thinking else '关'}"
    )


def _pad(text: str, width: int) -> str:
    return console.pad_display(console.truncate_display(text, width), width)


def popup_rows() -> list[tuple[str, str]]:
    """浮窗行：文件名 / 模型名 / 思考初值；坏文件也列出来，标出原因。"""
    rows: list[tuple[str, str]] = []
    for path in preset_files():
        name = path.name
        try:
            preset = load_path(path)
        except PresetError as exc:
            reason = console.truncate_display(exc.reason, 46)
            rows.append((name, f"  {_pad(name, 24)}  {console.colorize(f'[无效: {reason}]', console.RED)}"))
            continue
        rows.append(
            (
                name,
                f"  {_pad(name, 24)}  {_pad(preset.model or '(空)', 20)}  "
                f"思考 {'开' if preset.thinking_enabled else '关'}",
            )
        )
    return rows


def popup_title() -> str:
    return f"预设（按文件名升序）· 当前 {current_name() or '(未加载)'}"


def print_params() -> None:
    """`/params`：当前 preset 的真相面板（唯一能看到生效配置的地方）。"""
    preset = current()
    progress = "（未落盘，下一条消息时写入会话）" if _dirty else ""
    lines = [
        console.colorize(f"预设 {preset.name} · {preset.provider} · 模型 {preset.model} · "
                         f"思考 {thinking_state_text()}{progress}", console.CYAN)
    ]
    lines.append(f"  base_url   {preset.base_url or '(空)'}")
    key_state = f"已设置（{len(preset.api_key)} 字符）" if preset.api_key else "(空)"
    lines.append(f"  api_key    {key_state}")
    lines.append(f"  max_tokens {preset.max_tokens} · 思考强度 {strength_text(preset)}")
    if not _thinking and preset.thinking.get("off") == "unsupported":
        lines.append(
            console.colorize("  该上游强制思考，无法关闭；要更快请把本预设的 thinking.effort 调低", console.YELLOW)
        )

    sent = providers.sampling_keys(preset.provider)
    keys = " ".join(sorted(sent)) or "（无）"
    lines.append(console.colorize(f"  provider 实际发送：{keys}", console.CYAN))
    for key, value in preset.sampling.items():
        mark = "" if (not sent or key in sent) else "（丢弃）"
        lines.append(f"  {SHORT_NAMES.get(key, key):<16}{fmt_value(key, value):>10}{mark}")
    ui.current().block("\n".join(lines))
