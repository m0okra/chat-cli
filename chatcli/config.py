# -*- coding: utf-8 -*-
"""全局配置：服务端地址/密钥/模型、路径、各处的上限。

路径常量必须由使用方用 `config.SYSTEM_PROMPT_FILE` / `config.SESSIONS_DIR` 这种
属性访问读取，不要 `from .config import SESSIONS_DIR`——名字一旦被拷贝成局部引用，
之后再改 config 上的值（测试就是这么干的）代码读到的仍是旧值。
改提示词文件走 `set_system_prompt_file()`，别在别处直接赋值，否则漏改的地方会读旧值。
"""

from __future__ import annotations

import os
from pathlib import Path

# ---------------------------------------------------------------- 协议 / 服务端
# 协议只在启动时定：CHAT_PROVIDER 决定 api 走哪套适配器，不作会话内切换、
# 不随会话存档恢复（会话文件里只有纯文本和 id/parentId 树，与协议无关）。
# 取值见 chatcli/providers/ 的注册表。
PROVIDER = os.environ.get("CHAT_PROVIDER") or "openai"
# 三项都可用环境变量覆盖内联默认值（优先级：环境变量 > 内联默认值；空字符串等同未设置）
# BASE_URL 是**带版本段**的 API 根（如 .../v1），适配器只追加版本段之后的路径。
BASE_URL = os.environ.get("CHAT_BASE_URL") or "http://127.0.0.1:8080/v1"
API_KEY = os.environ.get("CHAT_API_KEY") or ""
MODEL = os.environ.get("CHAT_MODEL") or "deepseek-flash"

REQUEST_TIMEOUT = (15, 300)  # (连接, 读取) 秒

# ---------------------------------------------------------------- 路径
# 仓库根目录（chatcli/ 的上一层），prompt.md 与 sessions/ 都在那里
ROOT_DIR = Path(__file__).resolve().parent.parent
# 默认提示词文件；`-p/--prompt-file` 会经 set_system_prompt_file() 覆盖本进程的值
SYSTEM_PROMPT_FILE = ROOT_DIR / "prompt.md"
SESSIONS_DIR = ROOT_DIR / "sessions"
# /export 的落点：与 sessions/ 并列，整目录已纳入 .gitignore
EXPORTS_DIR = ROOT_DIR / "exports"
SESSION_VERSION = 1

# ---------------------------------------------------------------- 生成
MAX_TOKENS = 8192
# 思考强度按协议各有一个常量，用哪个改哪个，互不推导：
THINKING_EFFORT = None      # OpenAI reasoning_effort（"low" / "high" / "max"），None = 不干预
THINKING_BUDGET = 4096      # Anthropic thinking.budget_tokens，思考开启时原样下发
THINKING_LEVEL = "MEDIUM"   # Gemini thinkingLevel / Interactions thinking_level（原样下发）
SHOW_REASONING = True       # 是否打印思考过程（含 /resume 与 /history 的回放）
MERGE_CONSECUTIVE_NEWLINES = True   # 渲染消息时把连续的 \n 收缩成一个（不改存档/导出）


def set_system_prompt_file(path: str | Path) -> Path:
    """换掉本进程使用的系统提示词文件（-p/--prompt-file）。

    只改常量、不读文件：读取与校验仍归 load_system_prompt()，这样 /new 与
    prompt_status() 都会自动跟着新路径走。路径按当前工作目录解析并展开 `~`。
    """
    global SYSTEM_PROMPT_FILE
    SYSTEM_PROMPT_FILE = Path(path).expanduser().resolve()
    return SYSTEM_PROMPT_FILE


def load_system_prompt() -> str:
    if not SYSTEM_PROMPT_FILE.is_file():
        raise SystemExit(f"找不到系统提示词文件：{SYSTEM_PROMPT_FILE}")
    text = SYSTEM_PROMPT_FILE.read_text(encoding="utf-8").strip()
    if not text:
        raise SystemExit(f"系统提示词文件是空的：{SYSTEM_PROMPT_FILE}")
    return text
