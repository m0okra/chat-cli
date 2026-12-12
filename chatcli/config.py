# -*- coding: utf-8 -*-
"""全局配置：路径、上限、以及 preset 文件省略某键时的兜底值。

网关、密钥、模型名、思考强度和采样表**不再是代码常量**：它们属于
`presets/*.json`（加载与校验见 `chatcli/presets.py`）。本文件只保留两类东西：

- 与运行环境绑定的路径/版本（提示词文件、sessions/、exports/、presets/）；
- 兜底缺省值：preset 文件里省掉某个键时用它，**不是**一套可切换的预设表。

路径常量必须由使用方用 `config.SYSTEM_PROMPT_FILE` / `config.SESSIONS_DIR` 这种
属性访问读取，不要 `from .config import SESSIONS_DIR`——名字一旦被拷贝成局部引用，
之后再改 config 上的值（测试就是这么干的）代码读到的仍是旧值。
改提示词文件走 `set_system_prompt_file()`，别在别处直接赋值，否则漏改的地方会读旧值。
"""

from __future__ import annotations

from pathlib import Path

REQUEST_TIMEOUT = (15, 300)  # (连接, 读取) 秒

# ---------------------------------------------------------------- 路径
# 仓库根目录（chatcli/ 的上一层），prompt.md 与 sessions/ 都在那里
ROOT_DIR = Path(__file__).resolve().parent.parent
# 默认提示词文件；`-p/--prompt-file` 会经 set_system_prompt_file() 覆盖本进程的值
DEFAULT_PROMPT_FILE = ROOT_DIR / "prompt.md"
SYSTEM_PROMPT_FILE = DEFAULT_PROMPT_FILE
SESSIONS_DIR = ROOT_DIR / "sessions"
# /export 的落点：与 sessions/ 并列，整目录已纳入 .gitignore
EXPORTS_DIR = ROOT_DIR / "exports"
# `-m/--model-preset` 与 `/preset` 只认这个目录下的 json 文件
PRESETS_DIR = ROOT_DIR / "presets"
# `-p/--prompt-file` 与 `/set-prompt` 只认这个目录下的 md 文件（外加 DEFAULT_PROMPT_FILE）
PROMPTS_DIR = ROOT_DIR / "prompts"
# 目录为空时自动生成的文件名（恢复会话时改用会话里记录的那个名字）
DEFAULT_PRESET_NAME = "default.json"
PRESETS_GITIGNORE = "*\n!.gitignore\n"
SESSION_VERSION = 2   # v2：header 记 model_preset/thinking，参数快照不再随消息存档

# ---------------------------------------------------------------- preset 缺省值
# preset 里省略对应键时使用；显式写空字符串是合法值（本地部署可以不填 key）。
DEFAULT_PROVIDER = "openai"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_MAX_TOKENS = 8192
# 思考强度按协议各有一个常量，用哪个改哪个，互不推导：
DEFAULT_THINKING_ENABLED = True
DEFAULT_THINKING_EFFORT = "high"    # OpenAI reasoning_effort；DeepSeek 官方文档的默认强度就是 high
# （官方：思考模式默认开启，effort 未指定时为 high，支持 low / high / max；
#  minimal → low，medium / xhigh → high 是为兼容旧客户端做的映射）
DEFAULT_THINKING_BUDGET = 4096      # Anthropic thinking.budget_tokens，思考开启时原样下发
DEFAULT_THINKING_LEVEL = "MEDIUM"   # Gemini thinkingLevel / Interactions thinking_level（原样下发）
# 采样参数的兜底值。字段名：llama.cpp server 认 repeat_penalty；写 repetition_penalty 会被
# **静默忽略**（已实测：未知字段不报错、不生效），所以这里统一用 repeat_penalty。
DEFAULT_SAMPLING: dict[str, float] = {
    "temperature": 1.0,
    "top_p": 0.95,
    "top_k": 20,
    "min_p": 0.0,
    "presence_penalty": 1.5,
    "repeat_penalty": 1.0,
}

# ---------------------------------------------------------------- 显示
# 是否显示思考内容（流式与 /resume、/tree 的回放）。纯显示层开关：思考照常请求、
# 照常存档，统计行里的「思考 N 字」也不变。--hide-reasoning 与 /show-reasoning 改它，
# 只在本进程生效，不写进会话文件。改值走 set_show_reasoning()，别在别处直接赋值。
SHOW_REASONING = True
MERGE_CONSECUTIVE_NEWLINES = True   # 渲染消息时把连续的 \n 收缩成一个（不改存档/导出）


def set_show_reasoning(enabled: bool) -> None:
    """切换思考内容的显示（`--hide-reasoning` / `/show-reasoning`）。

    只影响显示，不影响请求参数与存档；进程内全局，重启回到默认 True。
    """
    global SHOW_REASONING
    SHOW_REASONING = bool(enabled)


def set_system_prompt_file(path: str | Path) -> Path:
    """换掉本进程使用的系统提示词文件（`-p/--prompt-file` 与 `/set-prompt`）。

    只改常量、不读文件：读取与校验仍归 read_system_prompt_file()，这样 /new 与
    prompt_status() 都会自动跟着新路径走。路径按当前工作目录解析并展开 `~`。
    """
    global SYSTEM_PROMPT_FILE
    SYSTEM_PROMPT_FILE = Path(path).expanduser().resolve()
    return SYSTEM_PROMPT_FILE


def read_system_prompt_file(path: str | Path) -> str:
    """读取并校验一份提示词文件（`-p` 与 `/set-prompt` 共用同一套报错文案）。

    返回的是已 strip 的正文——会话 header 存的也是这个版本，所以 `/set-prompt`
    可以直接拿它和存档比对“提示词有没有变”。
    """
    target = Path(path).expanduser().resolve()
    if not target.is_file():
        raise SystemExit(f"找不到系统提示词文件：{target}")
    try:
        text = target.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SystemExit(f"读取系统提示词文件失败：{target}：{exc}") from exc
    if not text:
        raise SystemExit(f"系统提示词文件是空的：{target}")
    return text


def load_system_prompt() -> str:
    return read_system_prompt_file(SYSTEM_PROMPT_FILE)
