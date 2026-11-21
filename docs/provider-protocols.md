# 多协议适配（OpenAI / Anthropic / Gemini）

## 1. 范围

同一套 CLI、TUI、会话文件与命令，可跑四种协议：

| `CHAT_PROVIDER` | 协议 | 端点（相对 `CHAT_BASE_URL`） |
|---|---|---|
| `openai`（默认） | OpenAI chat-completions（含 llama.cpp 方言） | `/chat/completions` |
| `anthropic` | Anthropic messages | `/messages` |
| `gemini` | Gemini generateContent | `/models/{model}:streamGenerateContent?alt=sse` |
| `gemini-interactions` | Gemini Interactions API（无状态） | `/interactions` |

非目标：重试与回退、工具调用、多模态输入、会话内切换 provider、思考内容回传服务端、
会话格式变更。

## 2. 选择方式

- 只有环境变量 `CHAT_PROVIDER`，缺省 `openai`。**没有** `--provider` 启动参数
  （和 `CHAT_BASE_URL` / `CHAT_API_KEY` / `CHAT_MODEL` 一致，都只走环境变量）。
- 进程级生效，不随会话存档恢复。切换协议 = 换环境变量后重启，仍可用 `-s <id>` 接回
  原会话：会话里只有纯文本与 `id/parentId` 树，与协议无关。
- 非法值在启动时列出可用项并退出 1。
- `assistant_extra` 记录 `provider`（与 `model` 并列），只用于 `/session` 展示与排查。

## 3. 服务端三要素

- `BASE_URL` 是**带版本段**的 API 根（如 `.../v1`），原样使用，只去掉尾部多余的 `/`；
  适配器只追加版本段之后的路径。四家默认共用 `http://127.0.0.1:8080/v1`。
- 密钥只有 `CHAT_API_KEY`，四家共用，不做 provider 专属变量、不做回退。
- 鉴权头各发原生的，没有风格开关：

| provider | 头 |
|---|---|
| `openai` | `Authorization: Bearer <key>` |
| `anthropic` | `x-api-key: <key>` + `anthropic-version: 2023-06-01` |
| `gemini` / `gemini-interactions` | `x-goog-api-key: <key>` |

## 4. 思考（不互相推导，用哪个改哪个）

| 常量 | 归属 | 下发方式 |
|---|---|---|
| `THINKING_EFFORT` | OpenAI | 非 `None` 时 `reasoning_effort` |
| `THINKING_BUDGET = 4096` | Anthropic | `thinking: {type:"enabled", budget_tokens: 4096}` |
| `THINKING_LEVEL = "MEDIUM"` | Gemini / Interactions | `thinkingConfig.thinkingLevel` / `generation_config.thinking_level`（小写） |

- 思考开启（`/think on`）时按上表下发；关闭时不发对应字段。
- Anthropic 思考开启时**不发** `temperature` / `top_p` / `top_k`（协议不兼容）。
- Gemini 4 代只认 `thinkingLevel`，`thinkingBudget` 会 400，所以不提供预算写法；
  `OFF` 在 4 代上关不掉思考，`/think off` 的实际含义是"不显示"。

## 5. 采样参数

适配器各有一张转换表，表外的键**静默丢弃**；`/params` 顶部会列出当前协议实际发送的键。

| 内部键 | openai | anthropic | gemini | interactions |
|---|---|---|---|---|
| `temperature` | ✅ | ✅ | `temperature` | `temperature` |
| `top_p` | ✅ | ✅ | `topP` | `top_p` |
| `top_k` | ✅ | ✅ | `topK`（int） | `top_k`（int） |
| `presence_penalty` | ✅ | ❌ | `presencePenalty` | `presence_penalty` |
| `frequency_penalty` | ✅ | ❌ | `frequencyPenalty` | `frequency_penalty` |
| `seed` | ✅ | ❌ | `seed`（int） | `seed`（int） |
| `min_p` / `repeat_penalty` / `typical_p` / `dry_*` / `xtc_*` | ✅ | ❌ | ❌ | ❌ |

`MAX_TOKENS` → `max_tokens` / `max_tokens` / `maxOutputTokens` / `max_output_tokens`。
预设在 `/set` 里仍然可以随便改，只是发不出去的键不会生效。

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
  __init__.py   注册表、按 config.PROVIDER 取、sampling_keys()
api.py          门面：组装 Context、发请求、把响应交给适配器；取消信号仍在这里
```

适配器只读 `Context`，不 import `config` / `sampling`，所以离线测试喂一个对象就能跑。

## 9. 测试

- `test/test_providers.py`：每家的 URL / 头 / 请求体、SSE 事件序列（思考、usage、
  finish、错误）、连续同角色合并、采样裁剪、注册表、门面分发与 HTTP 错误。
- 现有 CLI / TUI 测试不改，全部照跑（它们替换的是 `api.stream_chat`）。

## 10. 已知风险

- Interactions 的字段位置与事件名目前只有官方文档可依；等网关接上 Google 后可能
  需要改一两行。
- 当前网关未接 Google，`gemini` / `gemini-interactions` 现在实际调用会失败。
- 网关若不接受原生鉴权头，会直接 401——这是显式失败，不做隐藏回退。
