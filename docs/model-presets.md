# 模型预设（`presets/*.json`）

一个 preset 文件 = 一次完整的运行配置：往哪发（`base_url` / `api_key` / `provider`）、
用哪个模型、多少 token、思考强度、采样分布。**代码里没有任何"预设名 → 参数"的表**，
只有"文件里省略某键时用什么兜底"的缺省值。

文件落在仓库根的 `presets/`，`presets/.gitignore` 忽略整目录（`*` + `!.gitignore`），
所以密钥不会进 git。目录或该文件缺失时程序会自动补上。

## 1. 字段

```json
{
  "api_key": "",
  "base_url": "https://gateway.example/v1",
  "provider": "openai",
  "model": "deepseek-flash",
  "max_tokens": 8192,
  "thinking": {"enabled": true, "effort": "high", "off": "omit"},
  "sampling": {
    "temperature": 1.0, "top_p": 0.95, "top_k": 20,
    "min_p": 0.0, "presence_penalty": 1.5, "repeat_penalty": 1.0
  }
}
```

| 键 | 必填 | 缺省 | 说明 |
|---|---|---|---|
| `api_key` | ✅（键必须在场） | — | 值可为空字符串（本地 llama.cpp）；空值时鉴权头照发（值为空） |
| `base_url` | ✅（键必须在场） | — | 带版本段的 API 根（`.../v1`），适配器只追加其后的路径 |
| `provider` | | `openai` | 必须是 `openai` / `anthropic` / `gemini` / `gemini-interactions` 之一 |
| `model` | | `deepseek-flash` | 线上协议都要求这个字段，可以是空串（由服务端决定） |
| `max_tokens` | | `8192` | 正整数 |
| `thinking` | | `{"enabled": true, "effort": "high", "off": "omit"}` | 见下 |
| `sampling` | | 见上的六项 | **逐键回落**：写一半合法 |

"结构严格、值宽松"：未知字段 / 类型不符 / 数字写成字符串 → 加载即报错（防拼写错误），
但字符串值允许为空。

## 2. `thinking`

| preset 字段 | 归属协议 | 下发 |
|---|---|---|
| `enabled` | 全部 | 只作为**初值**（见第 4 节） |
| `effort` | `openai` | `reasoning_effort`，`null` = 不干预 |
| `budget` | `anthropic` | `thinking.budget_tokens`（正整数） |
| `level` | `gemini` / `gemini-interactions` | `thinkingLevel` / `thinking_level` |
| `off` | `openai` | 关思考时的方言，见下表 |

只写当前协议自己那个键：写别的协议的键 → 警告并忽略；拼错的键 → 报错。
兜底值在 `chatcli/config.py` 的 `DEFAULT_THINKING_*`。

DeepSeek 官方（api-docs.deepseek.com）：思考模式**默认开启**，`reasoning_effort` 未指定时
默认 **`high`**，支持 `low` / `high` / `max`（`minimal`→`low`、`medium`/`xhigh`→`high`
是为兼容旧客户端）。所以 `effort` 的缺省值取 `high`；写 `null` 表示"不干预、交给服务端默认"。

### `thinking.off`：关思考的方言（必须由文件声明）

同一个网关上的上游对"关思考"的语法是互斥的，实测（2026-11，同一网关）：

| 关思考时发出 | DeepSeek | MiniMax |
|---|---|---|
| 什么都不发（`omit`） | ❌ 仍思考（服务端默认 high） | ✅ 不思考 |
| `reasoning_effort: "none"`（`effort_none`） | ✅ 不思考 | ❌ 反而思考 |
| `thinking: {"type": "disabled"}` | ✅ 不思考 | ❌ 仍思考 |

`chat_template_kwargs.enable_thinking` 对两家**都不起作用**（只对 llama.cpp 系有效），所以它
不是开关，真正的开关是 `off`：

- `"off": "omit"`（缺省）—— MiniMax / llama.cpp 系；
- `"off": "effort_none"` —— DeepSeek 系（官方规定思考默认开启，且不认 `enable_thinking`）。

## 3. `sampling`

- 只有三个协议认识过的键才允许写进文件（`chatcli/providers/base.py` 的三张表）；
  任何协议都不认识的键直接报错。
- 当前协议会丢弃的键 → 加载时一行警告，值仍保留在文件里，`/params` 里标 `（丢弃）`。
- `top_k` / `seed` / `repeat_last_n` / `dry_allowed_length` / `dry_penalty_last_n` 必须是整数。

## 4. 运行时的思考开关

`thinking.enabled` 是**文件建议的初值**，当前生效的开关是会话级状态：

- 启动、`/preset`、`Ctrl+P` 切文件 → 用该文件的 `enabled` 重置运行时开关；
- `/think on|off` → 只改运行时值；关掉时的线形状由 `thinking.off` 决定（见下）；
- resume → 以**会话记录**的值为准（preset 初值不再生效）。

## 5. 寻址

`-m/--model-preset` 与 `/preset` 只认 `presets/` 下的文件名：

- `deepseek` 与 `deepseek.json` 等价（自动补扩展名），大小写不敏感匹配；
- 不允许路径分隔符、`~`、盘符、子目录；
- 会话里存的就是这个裸文件名（`"model_preset": "deepseek.json"`），resume 时按
  `config.PRESETS_DIR / name` 解析，换 cwd 启动也不影响。

## 6. 切换与落盘

| 动作 | 生效范围 | 写进会话 |
|---|---|---|
| 启动（新会话 / `-m` / 默认第一个） | 运行时 | 写 header（会话第一次落盘时） |
| `/preset <name>` | 运行时 | **立即**追加 `setting` 记录（会话还没落盘则改 header 初值） |
| `Ctrl+P` | 运行时 | 置 `dirty`，**下一条消息落盘时**才追加 `setting` |
| `/think on\|off` | 运行时 | 立即追加 `setting`（未落盘同样改 header 初值） |
| resume | 按会话记录恢复 | 不写 |

所以"Ctrl+P 转了两圈但没发消息"在会话文件里不会留下任何记录；下次 resume 回到上次
真正用过的配置。`/preset` 是显式意图，立刻落盘。

## 7. 可用性策略

| 场景 | 行为 |
|---|---|
| `presets/` 为空（新会话） | 生成 `default.json`（`api_key`/`base_url` 为空）→ 提示手动填写 → 退出码 1 |
| `presets/` 为空（恢复会话） | 按会话记录的**那个文件名**生成（不是 `default.json`）→ 提示 → 退出码 1 |
| 新会话加载的 preset 坏了 | 硬报错并给出文件名 + 原因，不带着空配置进 REPL |
| resume 时记录的 preset 坏了 | 警告 → 用文件名升序第一个可用文件临时顶替（**不写回**会话）→ 用户自己 `/preset` |
| 会话内 `/preset` 选了坏文件 | 提示原因，当前配置保持不变 |
| `Ctrl+P` 轮到坏文件 | 跳过，flash 里说明跳过了几个 |
| 浮窗列表 | 坏文件照样列出，行尾 `[无效: 原因]`；Enter 只报错、不关浮层 |

每轮请求前都会重读当前 preset 文件，所以改完 key / 采样不需要重启；`thinking` 例外
（它是会话级运行时值，重读文件不会改它）。

## 8. 会话文件 v2 与迁移

会话头只记 `model_preset` + `thinking`，中途变更追加 `setting` 记录；assistant 消息里
不再有 `sampling` / `model` / `provider`。v1 文件不兼容，用一次性脚本升级：

```
python scripts/migrate_sessions_v1_to_v2.py --api-key <key> --base-url <url>
```

脚本会先写 `*.jsonl.v1.bak` 备份，再就地升级，并可重复运行（v2 文件直接跳过）。
