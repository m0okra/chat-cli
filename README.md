<div align="center">

<h1>ChatCLI · 流式对话 CLI</h1>

带会话树、会话存档、多协议适配的终端对话工具。全屏 TUI 与 WebUI 共用同一份会话状态。

<br>

<img alt="Python" src="https://img.shields.io/badge/python-3.12-3776AB?style=flat-square&logo=python&logoColor=white">
<img alt="TUI" src="https://img.shields.io/badge/TUI-零第三方依赖-2ea44f?style=flat-square">
<img alt="Providers" src="https://img.shields.io/badge/provider-openai%20%7C%20anthropic%20%7C%20gemini-8a2be2?style=flat-square">
<img alt="Tests" src="https://img.shields.io/badge/tests-558%20passed-brightgreen?style=flat-square">
<img alt="License" src="https://img.shields.io/badge/license-MIT-blue?style=flat-square">

</div>

---

## 这是什么

一个跑在终端里的流式对话客户端，重点解决三件事：

- **对话是一棵树，不是一条线。** 任何一条历史消息都能改写、能在任意节点分叉，存档保留全部分支而不是只留最后一次。
- **配置是一份文件，不是一堆环境变量。** `presets/<name>.json` 写全「发到哪、用哪个模型、思考强度、采样分布」，会话只记文件名。
- **前端可换，会话不变。** 全屏 TUI、行模式、WebUI 三个前端操作同一个 `SessionController`，随时切。

## 特性

| | 特性 | 说明 |
| :-: | --- | --- |
| 🌳 | 会话树 | `/tree` 列出全部节点，选中 user 消息即从它的父节点分叉；`/edit` 直接改写历史并复制出新分支 |
| 💾 | 只追加存档 | `sessions/*.jsonl` 逐条 append，`id`/`parentId` 组成树；中断、报错、空回答都留痕，可回退可找回 |
| 🔌 | 四种协议 | `openai`（含 llama.cpp 方言）/ `anthropic` / `gemini` / `gemini-interactions`，会话中途切 preset 即换协议 |
| 🧠 | 思考可控 | 思考开关是会话级状态；关思考的线形状由 preset 的 `thinking.off` 声明，因为上游方言互斥 |
| 🖥️ | 自研 TUI | 渲染、输入解析、多行编辑器、SGR 鼠标、剪贴板全部自写，不引入任何 TUI 库 |
| 🌐 | WebUI | `--webui` 开启，单页应用，SSE 实时同步，会话树渲染成 git 图谱式泳道图，带夜间模式 |
| 📤 | 导出 | `/export` 把当前分支写成 `exports/<会话主干>.md`（只含正文，不含思考） |

## 快速开始

```bash
pip install requests          # flask 只在用 --webui 时需要
python main.py
```

首次启动时 `presets/` 是空的，程序会生成一份 `presets/default.json` 并提示填写后退出：

```json
{
  "api_key": "",
  "base_url": "https://gateway.example/v1",
  "provider": "openai",
  "model": "deepseek-flash",
  "max_tokens": 8192,
  "thinking": { "enabled": true, "effort": "high" },
  "sampling": { "temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0, "presence_penalty": 1.5, "repeat_penalty": 1.0 }
}
```

填好 `api_key` 与 `base_url` 再启动即可（本地 llama.cpp 的 `api_key` 留空字符串是合法值）。

> `presets/`、`prompts/`、`sessions/`、`exports/` 整目录都在 `.gitignore` 里，密钥和对话内容不会进 git。

## 启动参数

| 参数 | 作用 |
| --- | --- |
| （无） | 新开一个会话 |
| `-c` / `--continue` | 继续本目录下最近一次会话 |
| `-r` / `--resume` | 列出已保存会话并选择 |
| `-s` / `--session PREFIX` | 按文件名或会话 id 前缀打开会话 |
| `-m` / `--model-preset NAME` | 新会话使用的预设（`presets/` 下文件名，可省 `.json`；缺省取文件名升序第一个） |
| `-p` / `--prompt-file NAME` | 新会话使用的系统提示词（`prompts/` 下文件名，可省 `.md`；缺省 `prompt.md`） |
| `--hide-reasoning` | 不显示思考内容（只影响显示，思考照常请求并存档） |
| `--plain` | 强制行模式（终端非 TTY 时会自动降级） |
| `--webui` | 同时启动 WebUI，默认 `http://127.0.0.1:8765` |
| `--webui-host HOST` / `--webui-port PORT` | 改监听地址与端口，只能与 `--webui` 同用 |

`-m` / `-p` 只在**真的新建会话**时生效；恢复已有会话时提示词与 preset 来自会话存档，这两个参数会被忽略并提示。

## 会话内命令

| 命令 | 作用 |
| --- | --- |
| `/tree [u]` | 会话树：↑↓ 选择、Enter 确认、`u` 只看 user、Esc 关闭；也可 `/tree <编号>` 直接跳 |
| `/edit [编号]` | 编辑历史消息（仅全屏 TUI）：改完 Enter 提交，Esc 取消 |
| `/edit-prompt` | 编辑本会话存档的系统提示词（仅全屏 TUI） |
| `/export` | 导出当前分支为 md |
| `/new` / `/clone` | 新开会话 / 把当前分支复制成新会话（原会话保留） |
| `/set-prompt [文件名]` | 换提示词并整份复制成新会话；不带参数时在浮窗里选 |
| `/resume` / `/session` | 切换会话 / 显示当前会话信息 |
| `/system` / `/params` | 显示存档的系统提示词 / 当前 preset 真相面板（含会被丢弃的采样键） |
| `/preset [文件名]` | 切换模型预设；不带参数时浮窗选择（TUI 下 `Ctrl+P` 轮换） |
| `/think on\|off` | 开关思考模式（会话级，随会话存档） |
| `/show-reasoning on\|off` | 显示/隐藏思考内容（仅本进程，不写进会话） |
| `/exit` / `/help` | 退出 / 帮助 |

## TUI 键位

| 键 | 行为 |
| --- | --- |
| `Enter` | 发送（树开着 = 确认选择；编辑模式 = 提交编辑） |
| `Ctrl+J` / `Alt+Enter` | 换行（Windows Terminal 不支持 `Shift+Enter`） |
| `Esc` | 优先级阶梯：树开着→关树；编辑模式→退出编辑；生成中→中断；否则→开树 |
| `Ctrl+C` | 编辑模式→清空输入；生成中→中断；输入框有内容→清空；空→退出 |
| `Ctrl+P` | 按文件名升序轮换模型预设（只改运行时，下一条消息落盘时才写进会话） |
| `Ctrl+R` | 显示/隐藏思考内容 |
| `Ctrl+End` / `PgUp` / `PgDn` | 滚到底并恢复跟随 / 滚动 |
| 鼠标 | 滚轮滚动、左键拖选复制、双击复制整段、右键粘贴、拖滚动条 |

界面不可用时用 `--plain` 或环境变量 `PI_TUI_PLAIN=1` 回退到行模式。

## WebUI

```bash
python main.py --webui                          # 终端 TUI + 网页
python main.py --webui --webui-port 9000        # 指定端口
python main.py --webui --webui-host 0.0.0.0     # 局域网可达
```

- 默认只监听回环地址；端口冲突直接退出，不自动换端口。
- **没有身份认证。** 绑非回环地址等于把无鉴权控制面板暴露到局域网，只在可信网络使用。
- 三个前端共享一份状态：网页动作排入主线程队列，流式增量经 SSE 广播；HTTP 线程不持有 Session、不写 JSONL。
- 非 TTY 环境下 WebUI 是唯一交互前端，stdin EOF 不会结束进程。
- 网页里的 `/exit` 会退出整个进程；关掉标签页不影响终端。
- Flask 按需导入，普通 CLI 启动不加载 Web 依赖。

## 架构

```mermaid
flowchart LR
  subgraph 前端
    TUI["全屏 TUI<br/>chatcli/tui/"]
    PLAIN["行模式<br/>--plain / 非 TTY"]
    WEB["WebUI 单页<br/>chatcli/web/static/"]
  end
  CTRL["SessionController<br/>主线程队列 + pump()"]
  BUS["EventBus<br/>SSE 广播"]
  SESS["Session<br/>sessions/*.jsonl"]
  PRE["presets/*.json"]
  API["api.stream_chat"]
  ADP["providers/<br/>openai · anthropic · gemini"]

  TUI -->|Action| CTRL
  PLAIN -->|Action| CTRL
  WEB -->|POST /api/actions| CTRL
  CTRL --> SESS
  CTRL --> PRE
  CTRL --> API
  API --> ADP
  CTRL --> BUS
  BUS -->|GET /api/events| WEB
```

写盘只有三个入口：逐条 `append_*` / `set_leaf`、`fork_with_edit()`（`/edit` 用，纯 append）、以及克隆时的一次性整份落盘。协议适配器只读 `Context`，不 import `config` / `presets`，所以离线测试喂一个对象就能跑。

## 目录结构

```
main.py                      入口与主循环（参数解析、会话获取、三种运行模式）
chatcli/
  api.py                     门面：取当前 preset → 适配器拼请求 → requests 发流
  presets.py                 presets/*.json 的加载 / 校验 / 运行时状态 / 落盘联动
  prompts.py                 prompts/*.md 的名字解析与选择列表
  sessions.py                会话存储：JSONL v2，id/parentId 树
  commands.py                /命令 分发
  control.py                 SessionController：多前端共享状态、动作队列、事件总线
  turn.py                    一轮对话：流式 → 收集 → 落盘或回退
  tree.py / edit.py          /tree 与 /edit 的选择、预览、分叉
  export.py / render.py      导出 md / 渲染期换行整形
  providers/                 openai · anthropic · gemini(+interactions) 适配器
  tui/                       自研终端界面（渲染、输入、编辑器、浮层、剪贴板）
  web/                       Flask 薄适配层 + 静态单页
presets/ prompts/            用户配置（整目录 gitignore）
sessions/ exports/           会话存档与导出（整目录 gitignore）
scripts/                     v1 → v2 会话迁移脚本
test/                        558 个 unittest 用例
docs/                        设计文档
```

## 配置要点

**preset 的思考字段按协议各用一个键**，写别的协议的键会警告并忽略，拼错的键直接报错：

| preset 字段 | 归属协议 | 下发 |
| --- | --- | --- |
| `thinking.enabled` | 全部 | 只作初值；运行时的开关由 `/think` 改、随会话存档 |
| `thinking.effort` | `openai` | `reasoning_effort`，`null` = 不干预 |
| `thinking.budget` | `anthropic` | `thinking.budget_tokens` |
| `thinking.level` | `gemini` / `gemini-interactions` | `thinkingLevel` / `thinking_level` |
| `thinking.off` | `openai` | 关思考时的方言：`effort_none`（缺省，发 `"none"`）/ `omit`（什么都不发）/ `unsupported`（上游强制思考，UI 明确告知关不掉） |

**采样参数逐键回落**，当前协议不发的键保留在文件里但标 `（丢弃）`；所有协议都不认识的键直接报错，不静默丢弃。llama.cpp 认 `repeat_penalty`，写成 `repetition_penalty` 会被静默忽略，所以统一用前者。

<details>
<summary>各协议实际发送的采样键</summary>

| 内部键 | openai | anthropic | gemini | interactions |
| --- | --- | --- | --- | --- |
| `temperature` / `top_p` / `top_k` | ✅ | ✅ | ✅ | ✅ |
| `presence_penalty` / `frequency_penalty` / `seed` | ✅ | ❌ | ✅ | ✅ |
| `min_p` / `repeat_penalty` / `typical_p` / `dry_*` / `xtc_*` | ✅ | ❌ | ❌ | ❌ |

Anthropic 思考开启时不发 `temperature` / `top_p` / `top_k`（协议不兼容）。

</details>

**会话文件 v2**：会话头只记 `model_preset` + `thinking`，中途变更追加 `setting` 记录，header 一个字节都不改。v1 文件不兼容，用一次性脚本升级（会先写 `*.jsonl.v1.bak` 备份，可重复运行）：

```bash
python scripts/migrate_sessions_v1_to_v2.py --api-key <key> --base-url <url>
```

## 测试

```bash
python -m unittest discover -s test -t .
```

558 个用例，不触外网：模型请求全部被替换或 mock（CLI / TUI 测试替换的是 `api.stream_chat`，协议测试 mock 掉 `requests.post`）；只有 WebUI 的一个用例会在本地回环端口上真起一次服务，验证访问日志不污染终端。覆盖 preset schema 与落盘联动、四家协议的 URL / 头 / 请求体 / SSE 事件序列、TUI 画面黄金断言与输入解析、会话树分叉、WebUI 动作与版本校验。

## 文档

| 文档 | 内容 |
| --- | --- |
| [`docs/model-presets.md`](docs/model-presets.md) | preset 字段全表、思考方言的官方结论与实测、切换与落盘时机、可用性策略 |
| [`docs/provider-protocols.md`](docs/provider-protocols.md) | 四种协议的端点、鉴权头、请求体差异、事件归一化、已知风险 |
| [`docs/tui-design.md`](docs/tui-design.md) | TUI 的架构决策、键位总表、`/tree` `/edit` `/edit-prompt` 规格、实测数据与残留风险 |
| [`docs/webui-design.md`](docs/webui-design.md) | WebUI 的生命周期、共享状态与并发一致性规则、HTTP/SSE 契约、会话树泳道图 |
| [`docs/webui-theme.md`](docs/webui-theme.md) | 夜间模式与配色 token |
| [`docs/webui-typography.md`](docs/webui-typography.md) | 字号刻度与逐条映射表 |

## 已知限制

- 剪贴板走 Windows `ctypes`（`CF_UNICODETEXT`）；非 Windows 平台上复制/粘贴静默不可用。TUI 的 raw 模式有 POSIX 分支，但只在 Windows Terminal 上实测过。
- 全屏模式接管鼠标后，终端自己的拖选与右键菜单失效（`Shift+拖` 仍可绕过）。
- `Ctrl+Shift+C` 无法与 `Ctrl+C` 区分（WT legacy 键盘模式下同为 `0x03`），已弃用。
- `gemini` / `gemini-interactions` 目前只有官方文档可依，接上 Google 网关后可能需要改一两行。
- 不做重试与回退、工具调用、多模态输入、思考内容回传服务端。
- 开发与测试环境是 Python 3.12.2，更低版本未验证。

## License

[MIT](LICENSE) © 2026 Mystery Okra
