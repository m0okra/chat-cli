# 多协议适配（OpenAI / Anthropic / Gemini）

## 1. 范围

同一套 CLI、TUI、会话文件与命令，可跑四种协议：

| `provider`（preset 字段） | 协议 | 端点（相对 `base_url`） |
|---|---|---|
| `openai`（缺省） | OpenAI chat-completions（含 llama.cpp 方言） | `/chat/completions` |
| `anthropic` | Anthropic messages | `/messages` |
| `gemini` | Gemini generateContent | `/models/{model}:streamGenerateContent?alt=sse` |
| `gemini-interactions` | Gemini Interactions API（无状态） | `/interactions` |

非目标：重试与回退、工具调用、多模态输入、思考内容回传服务端。
会话中途切 preset 可以顺便换协议（历史只是纯文本），但不做"同一轮内混协议"。

## 2. 选择方式

- `provider` / `base_url` / `api_key` / `model` 全部来自 `presets/<name>.json`。
  没有环境变量、没有硬编码密钥，也没有 `--provider` 启动参数。
- 启动时用 `-m/--model-preset` 选文件（缺省取文件名升序第一个）；会话内 `/preset`
  切换、TUI 下 `Ctrl+P` 轮换。切 preset 可以在会话中途生效——历史与协议无关。
- 恢复已有会话时 `-m` 被忽略（打印提示），preset 以会话记录的文件名为准。
- 非法 `provider` 在加载 preset 时就报错并列出可用项，而不是等到拼请求时 `KeyError`。

## 3. 服务端三要素

- `base_url` 是**带版本段**的 API 根（如 `.../v1`），原样使用，只去掉尾部多余的 `/`；
  适配器只追加版本段之后的路径。
- `api_key` 由 preset 提供，四家共用，不做 provider 专属字段、不做回退。空字符串是
  **合法值**（本地 llama.cpp），此时鉴权头照发（值为空），与本项目改造前的行为一致。
- 鉴权头各发原生的，没有风格开关：

| provider | 头 |
|---|---|
| `openai` | `Authorization: Bearer <key>` |
| `anthropic` | `x-api-key: <key>` + `anthropic-version: 2023-06-01` |
| `gemini` / `gemini-interactions` | `x-goog-api-key: <key>` |

## 4. 思考（不互相推导，用哪个改哪个）

preset 里只写**当前协议自己的那个键**（写别的协议的会被警告并忽略）：

| preset 字段 | 归属 | 下发方式 |
|---|---|---|
| `thinking.effort` | OpenAI | **思考开启且**非 `null` 时 `reasoning_effort` |
| `thinking.off` | OpenAI | 关思考时：`effort_none`（缺省）发 `"none"` / `omit` 不发 / `unsupported` 不发 + UI 提示 |
| `thinking.budget` | Anthropic | `thinking: {type:"enabled", budget_tokens: N}` |
| `thinking.level` | Gemini / Interactions | `thinkingConfig.thinkingLevel` / `generation_config.thinking_level`（小写） |

省略时的兜底值在 `config.DEFAULT_THINKING_*`（effort `high` / budget `4096` / level `MEDIUM`）。
DeepSeek 官方文档：思考默认开启、`reasoning_effort` 未指定时默认 `high`，支持
`low`/`high`/`max`（`minimal`→`low`，`medium`/`xhigh`→`high`）。

- `thinking.enabled` 只是该文件的**初值**：启动、`/preset`、Ctrl+P 切文件时用它重置
  **会话级**运行时开关；`/think on|off` 改运行时值，并随会话存档（`setting` 记录）。
- 关掉思考时的线形状由 `thinking.off` 决定，不能写死：`effort_none`（缺省，发
  `reasoning_effort:"none"`，DeepSeek 官方）、`omit`（什么都不发，llama.cpp 系）、
  `unsupported`（上游强制思考，线形状同 omit，由 UI 告知关不掉，如 MiniMax-M3.1-Flash）。
  上游之间互斥，官方结论与实测表见 `docs/model-presets.md`。
- 思考关闭时不发对应字段。
- Anthropic 思考开启时**不发** `temperature` / `top_p` / `top_k`（协议不兼容）。
- Gemini 4 代只认 `thinkingLevel`，`thinkingBudget` 会 400，所以不提供预算写法；
  `OFF` 在 4 代上关不掉思考，`/think off` 的实际含义是"不显示"。

## 5. 采样参数

适配器各有一张转换表，表外的键**静默丢弃**；`/params` 会列出当前协议实际发送的键，
并在被丢弃的键后面标 `（丢弃）`。preset 加载时会提前警告（不阻断）。

| 内部键 | openai | anthropic | gemini | interactions |
|---|---|---|---|---|
| `temperature` | ✅ | ✅ | `temperature` | `temperature` |
| `top_p` | ✅ | ✅ | `topP` | `top_p` |
| `top_k` | ✅ | ✅ | `topK`（int） | `top_k`（int） |
| `presence_penalty` | ✅ | ❌ | `presencePenalty` | `presence_penalty` |
| `frequency_penalty` | ✅ | ❌ | `frequencyPenalty` | `frequency_penalty` |
| `seed` | ✅ | ❌ | `seed`（int） | `seed`（int） |
| `min_p` / `repeat_penalty` / `typical_p` / `dry_*` / `xtc_*` | ✅ | ❌ | ❌ | ❌ |

preset 的 `max_tokens` → `max_tokens` / `max_tokens` / `maxOutputTokens` / `max_output_tokens`。
`sampling` 里省略的键逐个回落到 `config.DEFAULT_SAMPLING`；写了当前协议不发的键不会生效，
加载时给一行警告。拼错的键（所有协议都不认识）直接报错，不静默丢弃。

## 6. 消息与系统提示词

`begin_turn` 不变，仍把 `{"role":"system"}` 放在 `messages[0]`，适配器自行拆：

- `openai`：原样发送（与改造前完全一致）。
- `anthropic`：`system` 提为顶层字符串；消息转 `content: [{type:"text", text}]`。
- `gemini`：`systemInstruction.parts`；assistant → `role:"model"`。
- `gemini-interactions`：`system_instruction` 顶层；历史转 `user_input` / `model_output`
  步骤，固定 `store: false`（服务端状态会让本地会话树的分叉对不上）。

`Session.context_messages()` 会跳过中断轮，可能产出连续 user；非 openai 适配器把连续
同角色消息合并成一条（`\n\n` 连接）。

## 7. 事件归一化

所有适配器都产出 `(kind, value)`，`turn.py` 及下游不变：

| 协议 | reasoning | content | usage | finish |
|---|---|---|---|---|
| openai | `delta.reasoning_content` / `delta.reasoning` | `delta.content` | `chunk.usage` | `choice.finish_reason` |
| anthropic | `thinking_delta` | `text_delta` | `message_start.input_tokens` + `message_delta.output_tokens` | `message_delta.delta.stop_reason` |
| gemini | `parts[].thought == true` | 其余 `parts[].text` | `usageMetadata` | `candidates[].finishReason` |
| interactions | `thought` 类 delta | text delta | `interaction.completed.usage` | interaction `status` |

- usage 统一成 `{prompt_tokens, completion_tokens, total_tokens}`（有思考 token 时附
  `reasoning_tokens`），会话存档、`/session`、`/tree`、会话列表的口径全部不变。
- stop 原样透传（`end_turn` / `STOP` / `completed` …），只用于展示和空回答提示。
- 错误统一折成 `RuntimeError`：`error` 事件、`{"error": {...}}` 响应体、HTTP ≥ 400。
- Interactions 的事件名两套都认（`step.*` / `content.*`、
  `interaction.completed` / `interaction.complete`）。

## 8. 代码位置

```
chatcli/providers/
  base.py       Context / Request、SSE 迭代、系统提示词拆分、同角色合并、采样挑选
  openai.py     原有 build_payload + 解析，一比一搬迁
  anthropic.py
  gemini.py     Gemini 与 Interactions 两个适配器
  __init__.py   注册表、按名字取、sampling_keys()
chatcli/presets.py   presets/*.json 的加载/校验/运行时状态/落盘联动
api.py          门面：从当前 preset 组装 Context、发请求、取消信号仍在这里
```

适配器只读 `Context`，不 import `config` / `presets`，所以离线测试喂一个对象就能跑。

## 9. 测试

- `test/test_providers.py`：每家的 URL / 头 / 请求体、SSE 事件序列（思考、usage、
  finish、错误）、连续同角色合并、采样裁剪、注册表、门面分发与 HTTP 错误。
- `test/test_presets.py`：preset schema、文件名规则、运行时状态/轮换、会话落盘联动。
- CLI / TUI 测试替换的是 `api.stream_chat`，不触网。

## 10. 已知风险

- Interactions 的字段位置与事件名目前只有官方文档可依；等网关接上 Google 后可能
  需要改一两行。
- 当前网关未接 Google，`gemini` / `gemini-interactions` 现在实际调用会失败。
- 网关若不接受原生鉴权头，会直接 401——这是显式失败，不做隐藏回退。
