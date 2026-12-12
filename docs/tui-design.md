# pi 风格 TUI 改造 · 设计文档

> 状态：**全部里程碑完成**（M0 实测 → M1 抽象层 → M2 渲染 → M3 输入/编辑器 → M4 鼠标选区
> → M5 浮层与 `/tree` → M6 收尾）。174 个用例全绿，`ruff check` 干净。
> 新增 `chatcli/ui.py` + `chatcli/tui/`（11 个模块、约 2500 行）与 4 个测试文件；
> 改造 9 个存量模块。
> 本文只记录**决策与理由**，实现细节写在代码的模块 docstring 里（和仓库现有风格一致）。
> 变更任何一条已定决策前，先改这份文档。

---

## 为什么要做

现在的界面是「`print()` 直写 stdout + `input()` 单行读取」的 REPL：

- 终端持有 scrollback，程序看不到也管不了已经滚出去的内容
- 输入只有一行，粘一段多行文本会当场失控
- `/tree` 靠「打印编号表 + 手打编号」选择
- 没有任何鼠标交互，复制要走终端原生选区

目标是把它做成 pi-tui 那种「应用自持视口」的界面，但**不引入任何第三方依赖**：渲染器、输入解析、编辑器、鼠标、剪贴板全部自研。

---

## 0. 环境基线（已实测，不是假设）

| 项 | 值 | 影响 |
|---|---|---|
| 终端 | Windows Terminal（`WT_SESSION` 存在，父进程链到 `WindowsTerminal`） | 可按「VT 输入模式 + SGR 鼠标」设计 |
| 键盘 | WT 不支持 Kitty 键盘协议 | `Shift+Enter` 拿不到，换行用 `Ctrl+J` / `Alt+Enter` |
| resize | Windows 无 `SIGWINCH` | 每帧 `os.get_terminal_size()` 轮询 |
| Python | 3.12.2 全局环境，无任何 TUI 库 | 全自研；不执行 `pip install` |
| 存量 | `chatcli/` 88 处 `print(`、3 处 `input(`、90 个 unittest | 这是迁移账单 |

---

## 1. 总体架构

```
main.py ── 分发 /命令 ──► ui.py (UI Protocol)
                              ├── PlainUI   print() / input()，喂测试与非 TTY
                              └── TuiUI     全屏渲染
                                    └── tui/
                                        input.py      读线程 → 事件队列
                                        editor.py     多行编辑器（T2 档）
                                        transcript.py 条目模型 + 渲染缓存 + 选区 + 按行定段
                                        panel.py      浮层列表（/tree、/resume 共用）
                                        clipboard.py  ctypes 读写剪贴板
                                        screen.py     屏幕缓冲 + 行差分 + 光标
                                        app.py        帧循环 / 焦点 / 布局 / 浮层合成 / 双击命中
```

**渲染策略**：不做通用组件树。屏幕是写死的四段垂直切分（transcript / 输入区 / 状态行 / 浮层），
`Component` 级别的抽象只保留到「有个 `render(width) -> list[str]`」为止，不实现 flexbox。

**线程模型**：网络在 worker 线程产出 chunk → 队列；主线程 16ms 一帧，
`drain 输入 → 消费 chunk → 差分绘制`。中断 = `threading.Event` + `response.close()`。
`session.append_*` 与文件写入**永远在主线程**，worker 只产文本。

**缓存单位是「消息」而不是「整段」**：每条消息缓存 `(width, lines)`；流式时只让最后一条失效；
滚动位移不触发任何重排（纯切片）。

**滚动条列永远预留**：转录区排版宽度恒为 `width - 1`。滚动条按需出现，但排版宽度不能跟着变，
否则一出现滚动条就要全量重排，还会因为“先按 80 列折行、再截到 79 列”而每行丢最后一个字。
轨道是细的 `│`，滑块默认 `┃`；鼠标悬停在滚动条上时只把滑块换成整格 `█`（视觉变粗），
轨道不变。滚动条与底部跳转提示都叠一层 DIM。

---

## 2. 屏幕布局

```
┌ transcript（吃剩余高度，可滚动，最右 1 列为滚动条）┐
│ …                                                │
│ ↓ 点击移动至最下 · Ctrl+End  ← 滚离底部时出现在最后一行
├──────────────────────────────────────────────────┤
│ ── ⠋ 思考中 ───────────────────────────────────  │
│ > 输入区（1..min(10, H×30%) 行）                  │
│ ────────────────────────────────────────────────  │
│ 状态行（1 行，屏幕最后一行，DIM）                  │
└──────────────────────────────────────────────────┘
+ /tree 浮层：width=min(100,W-4)，height=min(20,H-4)，居中
```

上边框平时是纯 `─`（有隐藏行时是居中的 `↑ N more`）；生成中变成
`── ⠋ 思考中 ────`，见 2.1。

状态行放在**输入区下方**而不是上方：它是一行读一眼就够的常量信息，贴在屏幕上沿会
把「刚说出口的话」和「正要打的字」隔开；放最底下一行则整块退成页脚。

状态行内容：左 `模型 · 思考开/关`／中 `上下文 12 条 / 3.4k 字`（关掉思考展示时追加 `不显示思考`）／
右 3 秒 flash（`已复制 128 字`）；编辑模式下右侧**常驻** `编辑模式`，
提交结果（`编辑成功` / `消息未改变` / `消息不能为空`）用同一个 3 秒 flash 覆盖它。
窄屏时按 左→中→右 顺序丢弃。

**"生成中"不再写在状态行**：它搬到输入框的上边框（见下面的 2.1）。两处同时说同一件事
是重复，而且右格会被 flash 顶掉（`_compose_status` 里 flash 直接覆盖 right），生成中来一条
`已复制 128 字` 就看不到忙不忙了。上边框那行**恒在**，不会因窄屏被丢弃。

**只有左+中走 DIM**（`\x1b[2m`），右侧那格保持默认亮度：右格是整行里唯一会变的
（flash），压暗它等于把反馈藏起来；左+中是常量，压暗才让整行退到背景里。
左边距 0 格，与转录区正文对齐。

矮终端下的牺牲顺序不变：转录区至少 1 行、状态行恒占 1 行，**输入区先被压缩**。

### 2.1 输入框上边框的活动指示

生成中把阶段与转圈拼进**上边框**（下边框永远不动），移植自 pi 的
`CustomEditor.renderTopBorder()` + `StatusIndicator.renderInBorder()`：

```
── ⠋ 思考中 ────────────────────────────
```

- **三档阶段**（`tui/activity.py`）：`等待中 → 思考中 → 回答中`。`等待中` 从
  `set_busy(True)` 持续到第一个 chunk —— 慢模型/长思考的首字可能十几秒，而这时
  "到底在思考还是没思考"未知，标"思考中"是撒谎。思考块推「思考中」、正文块推
  「回答中」。
- **只进不退**：阶段取 rank 最大值。上游会在正文之后再补一段思考（interleaved
  thinking / 思考块回放），按"最后一块是什么"标会中途跳回「思考中」。
- **相位按整轮计时**：切阶段只换文字，转圈接着转（不回第 0 帧）——pi 的 `Loader`
  对象整轮存活，`setMessage()` 不动 `currentFrame`。帧表 `⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏`，
  80ms 一帧，与 pi 一致；braille 在 Windows Terminal 上是单宽字。
- **颜色**：转圈与文字**整段 `\x1b[36m`**（CYAN），`─` 不着色。写死不跟
  `console.colorize` 走，理由同 `app._dim()`：那个在非 tty（含黄金画面测试）下会
  吞掉转义。
- **与 `/show-reasoning` 无关**：隐藏思考只是不画，思考照常发生、阶段照常推进。
- **中断**不额外加档：Ctrl+C 后标签保持原样，`set_busy(False)` 时一并清掉
  （`正在中断…` 走状态行 flash）。

**排版规则**（照搬 pi，含它的取舍）：

1. 状态贴左端，`── ` + 状态 + 一个空格 + 补满 `─`；
2. 有 `↑ N more` 时把它**居中**在状态右边的剩余段里；空闲时同样居中（与 pi 的
   `createScrollBorder` 一致，以前是贴左端）；
3. 挤不下先**丢掉文字、只留转圈**（`renderSpinnerInBorder`），即 overflow 提示优先；
   再窄退成 `── ` + 状态 + 补满；再窄连 `── ` 都丢掉，只剩转圈。
   30 列左右就会出现"只剩 `⠋` + `↑ N more`"，20 列则连 `↑ N more` 一起丢——
   这是 pi 的原始行为，不是 bug。

与 pi 的一处偏离：pi 先用 `width - 5` 把状态文字**截断**再拼，这里改成"整段放得下就
用整段，否则退成转圈"——汉字被从字中间切开比丢掉整段更难看。

**重绘**：转圈不动内容，所以 `App.dirty` 额外包含"dock 的动画帧号变了"（dock 的
`animation_frame()` 是可选方法，App 用 `getattr` 探测）。判据用**帧号**而不是"距上次
重绘满 80ms"：既不重复 80ms 这个常数，也不会画出重复/跳帧的字形。`Editor` 的时钟可
注入，黄金画面测试拿到的是确定的帧号，不靠 `sleep` 撞时间窗。

消息之间（`你 > …` 与 `[回答] …`、回答与下一条提问）留**一个空行**：开新消息时若上一行
还不是空的就补一行。统计行、`[已中断]` / `[错误]` 这类 notice 不前插空行，必须紧贴它所属
的那一轮，否则一轮对话会被拆成互不相干的段落。**`[思考]` 与 `[回答]` 之间不空行**——
两者是同一次输入的两个产物，隔开就像两段话了。plain 模式与历史回放共用同一套排版。

**正文还没到就不画 `[回答] ▍`**（连“等待中”那段也算）：屏幕上依次只有 `你 > …` →
`[思考] …` → 第一个正文 chunk 才出现 `[回答] …▍`，与行模式一致（那边的 `[回答] `
前缀本来就是惰性打的，等第一个正文 chunk 才打）。否则它会在“等待”切到“思考”的
一瞬间闪一下。隐藏思考时同样什么都不画，这段时间的存活信号只看输入框上边框的转圈
（见 2.1）。报错/空回答的一轮也不会留一行空的 `[回答] `；重放里的空回答靠
`placeholder` 占位，不受影响。

消息正文、思考、回答在渲染前会把连续的 `\n` 收缩成一个（`config.MERGE_CONSECUTIVE_NEWLINES`，
默认开；关掉则与旧行为逐字节一致）。这是纯显示层变换：会话 JSONL、`/export`、发给模型
的上下文都保留原文；plain 流式还要跨 chunk 识别连续换行。`/help`、`/system` 这类
Block 与 notice 不做合并。

滚动离底部时，转录区最后一行会盖上 `↓ 点击移动至最下 · Ctrl+End`（点击 = 回底部，
样式是 DIM + 反显）。
`_jump_rect` 就是它的可点区）。它用**列级覆盖**（`text.cover_columns`）画：位置只由
排版宽度和标记宽度决定，边界上被切开的双宽字整个隐藏成空格而不是被挤出格子——
否则前面是全角字时标记会整体左移一格。

---

## 3. 键位总表

| 键 | 行为 |
|---|---|
| **Esc** | ① 树开着→关树 ② 编辑模式→退出编辑并恢复进入前的分支/画面 ③ 生成中→中断本轮 ④ 否则→开树 |
| **Ctrl+C** | ① 编辑模式→清空输入框（留在编辑模式） ② 生成中→中断 ③ 输入框有内容→清空 ④ 空→立即退出（+ resume hint） |
| **Ctrl+D** | 编辑模式→前向删除（永不退出）；普通模式输入空→退出，有内容→前向删除 |
| **Ctrl+P** | 按文件名升序轮换模型预设（浮层/编辑模式/生成中不生效）。只改运行时，下一条消息落盘时才写进会话；反馈只看状态行右侧的 flash，不往转录区打 notice |
| **Ctrl+R** | 显示/隐藏思考内容（纯显示开关：不改请求与存档；浮层/编辑模式/生成中不生效）。反馈看状态行 flash，状态行中段追加 `不显示思考` |
| **Enter** | 发送（树开着时=确认选择；编辑模式=提交编辑） |
| **Ctrl+J / Alt+Enter** | 换行 |
| **Ctrl+End** | 滚到底并恢复 follow |
| PgUp / PgDn / Ctrl+Home | 滚动 |
| 输入区 | ↑↓ 历史（多行时光标优先移动，首行再按才翻历史）、Ctrl+A/E/U/K/W、Ctrl+←/→ 按词移动、Tab 补全 |
| 树面板 | ↑↓ / PgUp / PgDn / Home / End / Enter / Esc，`u` 切换 user-only |
| 预设面板（`/preset`） | ↑↓ / PgUp / PgDn / Home / End / Enter / Esc；行 = 文件名 / 模型 / 思考初值 |
| 提示词编辑模式（`/edit-prompt`） | 与 `/edit` 同一套：Enter 提交、Ctrl+J / Alt+Enter 换行、Ctrl+C 清空、Esc 取消。区别只在 Esc **不恢复画面**（提示词没被预览过）与状态行文案 `编辑提示词` |

`Esc` 用「优先级阶梯」而不是「看状态猜」，保证任何时刻按 Esc 的结果唯一。
代价：**生成中不能开树**（要开先 Ctrl+C 掐掉）。
---

## 4. 数据模型与双后端

transcript 条目只有三种：

```
Message(role, text, streaming)   用户/助手消息。可原地更新（流式）、按宽度重排
Block(text)                      一次性多行块。存**未经换行的原始串**，渲染时才重排
Notice(text, color)              单行提示
```

`UI` 接口（命令层唯一出口）：

```python
message(role, text) -> handle            # handle.append(chunk) 流式更新
block(text)                              # /help /params /system /export 结果
notice(text, color=DIM)                  # [已导出] / 报错 / 中断提示
flash(text)                              # 状态行右侧 3 秒反馈（plain 退化为 notice）
choose(title, rows, initial_key=None) -> key | None   # /tree、/resume、/edit
set_input(text)                          # /tree 预填
clear_transcript()                       # 切分支后重建
# 编辑模式（只有 TUI 实现）
supports_edit() -> bool
save_view() / restore_view() / discard_view()   # Esc 恢复画面
show_branch(session, focus_id=None)             # 清空重放并把某条消息滚到顶部
begin_edit(text, kind="message") / end_edit()    # 亮蓝边框 + 常驻状态提示；kind="prompt" 是 /edit-prompt
```

**plain 后端的等价规则**（关键）：`set_input` 只记录，下一轮 `input()` 拿到空字符串就用记录值、
拿到非空就用输入。这与旧 `pending` 状态机的语义**完全等价**（"空回车原样重发 / 有内容改写"），
所以树相关的两个测试连改都不用改。

非 TTY（管道、重定向、CI）或 `--plain` 时自动走 PlainUI。

**两个实现约定**（M1 定下的，后续不要破坏）：

1. **`stderr` 仍归 `print(file=sys.stderr)`**：它只服务于“UI 还没起来”的场景（参数错误、会话文件损坏警告）。
   全屏模式下往 stdout 写字会直接污染画面，所以诊断信息只能走 stderr。
2. **`choose()` 返回 key 而不是下标**：`/tree` 的选择单位是节点 id（行文本里的 `[12]`），
   `/resume` 的选择单位是会话序号。两者都能与行文本一一对应，用 key 才能让 plain 后端
   保持“手打编号”的原语义，而 TUI 后端只需返回高亮行的 key。

---

## 5. `/tree` 规格

- 浮层 + 上下选择；默认列全部节点，`u` 在两模式间切换；保留 `[id]` 前缀（对照 jsonl 的唯一线索）；
  选中行反显；`●/○` 只表示“是否在活动路径上”，当前节点用 `◉` 标出，行尾不再缀
  `← 当前`；打开时把当前节点尽量垂直居中，靠近首尾时贴边。`/edit` 的树面板同此处理
- `/resume` 列表同样不再追加行尾 `←当前`：当前会话整行用标题同色的 `CYAN` 标出
- **user 选中**：原文预填进输入区（光标在末尾）；界面清空并重放到它的父节点
  （正常就是这条 user 前面的 assistant）。父节点只通过 `preview_leaf` 写**内存**，
  不产生 leaf 记录；按 Enter 发送时新 user 的 `parentId` 记录分叉点
- **assistant 选中**：立即 `set_leaf(entry)` + 重建 transcript + 滚到底
- **error / 中断 / 空回答**：保留 redirect 到父 user 的重发流程，但**行尾标注**
  `（→ 回退到父 user）`，让"选了 A 却跳到 B"可见
- **`[0]` 空起点**：`set_leaf(None)`
- **边框与脚栏**：标题左对齐、`xx/xx` 右对齐；两者都**左右各留一格空格**，空格之外是
  连续的填充，所以标题离转角恒为 2 列：`┌─ 会话树 · 3 个分支 ──────┐`、
  `└─ ↑↓ Enter Esc · u 只看 user ──── 3/8 ─┘`。
  脚栏不复用 plain 的输入提示（那里写着“输入编号切换”，可浮层根本不能输入），
  由调用方用 `hint=` 单独给键位说明：`/tree` 是 `u 只看 user`，`/edit` 是
  `选择一个可编辑的消息`，`/resume` 是 `选择一个要切换的会话`。

树形排布逻辑（`tree.py` 的 `_layout`/`_prefix`）保持不变，已有 5 个测试保护。

**连带拆除**：`ChatState.pending`、`/cancel` 命令、`你(重发) >` 提示符、`old_leaf` 记账。
理由：老 `pending` 是个隐式模式（提示符、命令集都变了），而它存在的唯一原因就是
`set_leaf` 提前改了状态、必须留一条撤销路径。把 `set_leaf` 推迟到发送那一刻，这些同时消失，
且 jsonl 里不再出现「改过去又改回来」的两条垃圾 leaf 记录。

**实际落地的形式**：`ChatState` 只剩两个字段 `pending_parent` + `branch_pending`，
`apply_branch()` 在发送前一刻调 `set_leaf`。user 选中已经用 `preview_leaf` 把内存 leaf
挪到父节点，所以这一步通常是 no-op；真正记录分叉的是新 user 消息的 `parentId`。
为什么要独立布尔：分叉到“空起点”时父节点就是 `None`，光看 `pending_parent`
区分不了“没有分叉”和“分叉到空起点”（`tree.NO_BRANCH` 哨兵就是干这个的）。

**浮层怎么做到“同步调用”**：`TuiUI.choose()` 在调用线程里开一个**嵌套小循环**自己泵输入、
自己渲染，所以 `tree.py` / `sessions.py` 里那句 `ui.choose(...)` 一行都不用改。
面板画在屏幕缓冲上（不参与四段布局），关掉后底下的内容原样不动。

---

## 5.1 `/edit` 规格

目标：改一条历史消息，**不改写原记录**，而是复制出一条新分支，旧线随时能从 `/tree` 找回。

**选择**：`/edit` 开 `/tree` 同一张完整树面板（含 `[0]` 与 error 行），`/edit <id>` 直接定位。
只有 `type=message` 且角色是 user/assistant 的节点可编辑；`[0]`、error 行提示不可编辑并重开面板。
中断/空回答的 assistant 可编辑（改完就是普通 assistant 节点）。不做 `u` 只看 user 的开关。

**预览**（不写 JSONL）：选出节点 N 后按下面的规则定末端 T，`preview_leaf(T)`，清空并重放到 T，
把 N 的第一行顶到转录区顶部，N 的 `content` 预填进输入框（assistant 只填正文，`reasoning` 不进输入框）。
Esc 时只把内存 leaf 挪回进入前的值，并把快照里的条目/滚动位置粘贴回去——文件从来没动过。

**末端 T 的选法**：当前 `leaf` 在 N 的子树里 → T = 当前 `leaf`；否则 T = N 子树里原始 id 最大的叶子；
N 没有后代 → T = N。这样“编辑不在当前线上的节点”也有唯一答案。

**落盘**（`Session.fork_with_edit()`）：

- N' 与 N **共享祖先**（`parentId` 不变），正文是新文本，带 `edited: true` + `edited_from: 原 id`；
- assistant 保留原 `reasoning`，其余生成元数据（`timings/usage/stop/model/sampling/status`）**不复制**
  ——旧统计冒充手工文本比缺字段更误导；
- N 的**整个后代子树**（message/error，不含 leaf 记录）被复制，只重映射 `id`/`parentId`，
  `timestamp` 等字段原样保留；新 id 沿用全局递增序列；
- 新 `leaf` = T 的克隆；`leaf` 记录一条指向它，旧记录与旧子树完全不动；
- 多条记录一次追加写入，写完才更新内存，避免界面看到半截分支。

**提交与反馈**：输入严格逐字符比较（只统一 `\r\n` → `\n`）。
空白 → flash `消息不能为空`；没变 → flash `消息未改变`；两者都留在编辑模式、保留输入。
变了 → 退出编辑模式、清空输入、丢弃快照、重放到新分支并把 N' 的 `[回答]` 行（assistant）/
`你 >` 行（user）顶到转录区顶部，flash `编辑成功`。`/tree` 的待分叉点同时清掉。

**视觉**：输入区上下边框整条 `\x1b[94m`（含 `↑ N more` 标签），正文与光标样式不变；
状态行右侧常驻 `编辑模式`。

**键位**：Enter 提交（不发送新消息，`/` 开头也当普通文本），Esc 退出并清空，Ctrl+C 清除，
Ctrl+D 不退出程序；`/` 命令 Tab 补全在编辑模式下关闭，其余编辑器键、粘贴、滚动、
鼠标选区与复制全部照旧。

**plain 模式**：`/edit` 只提示 `/edit 仅在全屏 TUI 下可用`，不开面板、不碰会话。

---

## 5.2 `/edit-prompt` 规格

目标：改**本会话存档**的系统提示词，下一轮请求即生效。**不**写回 `prompts/` 源文件、
**不**新建会话、**不**动 `config.SYSTEM_PROMPT_FILE`——要换文件请用 `/set-prompt`。

**进入**：`/edit-prompt`（不接受参数，带参数只提示用法）把当前 `session.system_prompt`
预填进输入区并进入编辑模式。不开面板、不预览、不动 leaf/pending：提示词不是转录区的东西，
没有"进入前的画面"要恢复。

**键位与视觉**：与 `/edit` 同一套——Enter 提交、Ctrl+J / Alt+Enter 换行、Ctrl+C 清空、
Esc 取消并清空输入、Ctrl+D 不退出；`/` 补全关闭，其余编辑器键/粘贴/滚动/鼠标照旧。
输入区亮蓝边框，状态行右侧常驻 `编辑提示词`（`/edit` 是 `编辑模式`）。编辑区高度不变
（`min(10, 30% 屏高)`）。

**落盘**（`Session.append_prompt()`）：

- 提交文本先 `strip()`（与读提示词文件、`prompt_status()` 同口径），空白直接拒绝；
- 未落盘的会话只改内存 header（不为一条记录提前建文件）；
- 已落盘的会话追加一条**只带 `system_prompt`** 的 `setting` 记录，文件首行一个字节都不动。
  不能顺带写 `model_preset` / `thinking`——载入时缺字段沿用上一个值，带上反而把会话状态打回默认值；
- 内存 header 的 `system_prompt_sha256` / `system_prompt_chars` 一律重算，不信任记录里的值。

**载入**：`load_session()` 按文件顺序把 `setting` 叠加到内存 header，提示词记录同此处理
（只认非空字符串）。所以 `Session.system_prompt`、`turn.py` 拼请求、`control.snapshot()`、
`session_info.prompt_status()` 全部自动看到新值，读取路径不需要额外改动。

**克隆语义**：

- `clone_branch()`（`/clone`）只复制活动分支的记录，header 直接取 `source.system_prompt`
  ——克隆出来的会话用的就是当前生效的那份提示词；
- `clone_with_prompt()`（`/set-prompt`）复制整棵树时**丢掉提示词 setting 记录**。否则副本重载时
  源会话最后一次编辑的内容会叠加到 header 上，把刚设定的新提示词覆盖回去，`/set-prompt` 静默失效。
  副本以自己的 header 为准。

**提交与反馈**：空白 → flash `提示词不能为空`；与当前存档逐字符相同（只统一 `\r\n` → `\n`）
→ flash `提示词未改变`；两者都**留在编辑模式**、保留输入。变了 → 追加记录、退出编辑模式、
清空输入，flash `提示词已更新 · N 字`。失败原因由控制层自己 flash（终端不消费
`operation_result` 事件），成功只广播 `settings_changed`（带 `system_prompt_chars`），不重画转录区。

**plain 模式**：`/edit-prompt` 只提示 `/edit-prompt 仅在全屏 TUI 下可用`，不碰会话。

---

## 6. 鼠标与剪贴板

开启 `\x1b[?1000h \x1b[?1002h \x1b[?1003h \x1b[?1006h`。`1003` 让**没有按键的鼠标移动**也上报，
滚动条悬停（`┃ → █`）靠它；`1002` 保留给不支持 all-motion 的终端兜底。
**副作用必须认清**：开启后 WT 自己的右键粘贴和拖选复制全部失效，事件都转给我们；
唯一逃生口是 `Shift+拖`（WT 绕过鼠标上报做原生选区），这不需要我们做任何事。

| 操作 | 行为 |
|---|---|
| 左键拖选 | 字符级选区（**不做**双击选词） |
| 松开鼠标 | 立即复制，剥掉 ANSI 与滚动条列，状态行 flash `已复制 N 字` |
| **双击消息** | 只复制被点中那一段：双击思考只给思考，双击回答只给回答，双击用户发言只给用户正文 |
| 双击其他东西 | 统计行、`[已中断]`、`[错误]`、空行、标题分隔线、输入区、状态行：**静默不回应**（不 flash、不写剪贴板） |
| ~~Ctrl+Shift+C~~ | **做不了**：WT 在 legacy 键盘模式下把它发成 `0x03`，与 Ctrl+C 无法区分。松开即复制已经覆盖了这个需求 |
| 右键 | 读剪贴板 → 走 bracketed paste 同一路径（>10 行照样折叠成 `[paste #N +M lines]`） |
| 滚轮 | 3 行/格 |
| 悬停滚动条 | 滑块由 `┃` 变整格 `█`（视觉变粗），轨道与正文宽度都不变 |
| 拖动滚动条 | 按比例滚动；点轨道翻页 |
| 拖到边缘 | 60ms timer 持续自动滚 |

双击的判定与内容口径：

- **两次按下落在同一行**（列不参与，因为复制单位是整段）、间隔 ≤ 500ms、在**第二次按下**时复制；
  拖动会作废计时（拖过就不算双击），复制后计时器清零，所以三连击按“新的一对”算。
- 复制的是**原文**：不合并连续空行、不折行、不带 ANSI、不带流式 `▍`、**也不裁尾**，开头的
  `你 > ` / `[思考] ` / `[回答] ` 一律不包含。写剪贴板失败时 flash `已复制 N 字（写剪贴板失败）`。
- 正文为空的 assistant（重放里的占位文案 `（空，未进入上下文）`）不写剪贴板，flash `该消息没有正文`。
- 不做高亮：拖选的“看得见选了什么”由选区承担，双击的语义本身自解释。

双击能生效的前提是那一行属于 `MessageEntry`。所以重放必须条目化：`/resume`、`/clone`、启动时 `-c/-r/-s` 恢复、
`/tree` 切分支、`/edit` 提交后的历史不再是**一个** `BlockEntry`，而是 `branch_items()` +
`replay_entries()` 造出来的 user/assistant 消息条目（统计行、`[已中断]` 变 `NoticeEntry`，
`[错误]` 变带尾随空行的彩色块）。UI 层因此有两个入口：`show_branch()`（先清空，`/edit` 用）
与 `replay_branch()`（追加，启动恢复 / `/resume` / `/tree` 切分支用）；plain 后端两者都退化成
一次 `print_transcript()`。
`test_tui_input.py::ReplayParityTests` 常驻断言「条目渲染 == plain 的 `branch_text()` 渲染」，
两边的排版与前缀不会悄悄分叉。

选区的实现要点：坐标是**转录区绝对行列**（列按显示列），高亮用 `slice_cells` 取“起始列落在区间内”的字符，
所以双宽字符不会被排除在选意外（鼠标拖到“中”上就要整个“中”被选中）。高亮前先 `strip_ansi`：
行内自带的 `\x1b[0m` 会把反显一起复位——和浮层选中行是同一个坑。

剪贴板一律走 `ctypes`（`CF_UNICODETEXT`），不用 OSC 52：OSC 52 在 WT 上能不能写是版本相关，
写完读不回来、无法验证、有长度上限、过 conpty 还可能被截断。

**SGR 鼠标的三条实测约定**（Windows Terminal 真机实测，不要凭记忆写）：

1. 坐标是 **1-based**：`\x1b[<0;45;26M` 是第 45 列第 26 行，用前必须 `-1`。
2. 松开发小写 `m`，且**带原按键号**：`\x1b[<2;45;26m` 才是右键松开。
3. 滚轮是按键 64/65 加 `M`，**没有松开事件**；`?1003h` 下悬停会产生 `\x1b[<35;…M`（低两位 3 = 无按键移动），
   解析成 `move` 只用于滚动条悬停，不参与选区。

---

## 7. 删除 / 改写清单

| 项 | 处理 |
|---|---|
| `ChatState.pending`、`/cancel`、`你(重发) >` | 删除 |
| `/history` | **删除**（老代码残留：当年 `/resume` 不重放历史才需要它手动看）。`print_transcript()` 保留，`announce_resumed()` 还在用 |
| `test_tree_user_cancel_restores_leaf` | 改语义：选中 user 只做内存预览，不写 leaf 记录 |
| `test_help` | 去掉 `/history`、`/cancel` 两行 |
| `HistoryReplayTests` 里 4 个直接打 `/history` 的用例 | 删除 |
| `main.py` 的 `while input()` | 换成分发到 `PlainUI` / `TuiUI` |

---

## 8. 明确不做

ASCII logo · markdown 渲染 · 思考折叠 · `@` 文件补全 · 图片/附件 · 主题系统 ·
Kitty 协议协商 · OSC 52 兜底 · 跨会话输入历史持久化 · 顶部标题栏 · 输入框来源标注 ·
双击选词（双击只用于**整段复制**，不扩到词） · 树面板增量过滤

---

## 9. 里程碑

| 阶段 | 内容 | 验收 |
|---|---|---|
| **M0** | 控制台能力探针：VT 输入模式、ALT screen、鼠标上报、WT 版本 | 确认 SGR 鼠标 / bracketed paste / `Ctrl+End`(`\x1b[1;5F`) 可达。**不过就回来改方案** |
| M1 | `ui.py` + `PlainUI`，88 处 print 全套改造 | 现有 90 个测试全绿，界面一行没变 |
| M2 | `screen.py` + `app.py` + transcript 渲染 + 帧循环 + 状态行 | 静态画面正确，滚动/差分正确 |
| M3 | `editor.py`（T2）+ 输入队列 + 流式 `message.append` | 能真正对话，Ctrl+C 中断可用 || M4 | 鼠标选区、滚动条、Ctrl+End、剪贴板 | 需求 2、3 达成 |
| M5 | `panel.py` + `/tree` 新语义 + `/resume` 共用 | 需求 4、5 达成 |
| M6 | 退出重打 transcript、`FakeTerminal` 黄金测试、`--plain` | 收尾 |

**验证手段**：`FakeTerminal`（`write()` 收集、尺寸固定、预置按键字节流）+ 6~8 个黄金场景测试
（初始布局、流式追加、滚到顶/底、滚动条出现、树浮层开关、选中 user 预填、Ctrl+End 回底、
窄屏 CJK 换行）。只断言"第 N 行含什么 / 总行数 / 光标行列"，不做逐像素快照。

---

## 11. M3 实现记录（线程与落盘边界）

```
按键：读线程 → 队列 → 主线程 _pump_input → Editor → Submit
网络：主线程 begin_turn（写 user 消息 + 拼请求）→ worker run_turn（只产出 chunk）
落盘：worker 把结果丢进队列 → 主线程 on_tick 里 finish_turn（写 assistant 消息 / 回退 leaf）
```

为什么要这么切：`/tree` 读的是会话内存状态，如果 worker 在写 jsonl 的同时用户开了树，
就可能读到半截。所以 **worker 只碰文本，不碰会话**。

中断：`api.set_cancel(Event)` + `_check_cancel()` 在 SSE 循环里检查，抛出 `ApiCancelled`，
`run_turn` 拿它当 interrupted（与 KeyboardInterrupt 同一条分支）。用模块级信号而不是参数，
是因为单元测试替换 `api.stream_chat` 用的是单参数假实现。

已知缺口（M5 补齐）：`TuiUI.choose()` 直接抛 `NotImplementedError`，所以 TUI 下 `/tree`
与 `/resume` 会提示“暂未接入”。

### 11.1 真终端验证后修掉的问题

| 现象 | 根因 | 修法 |
|---|---|---|
| 流式时看不到 `▍` | `TuiUI.message()` 无条件 `finish()`，条目一创建就不是 streaming | 只有带完整文本时才 finish |
| 流式时 Ctrl+C 无效 | 自检假流派不查取消信号；按键也没及时反馈 | 假流派每字查 `api.is_cancelled()`；按下即 flash |
| PgUp/PgDn 只滚 3 行 | 当成 `Scroll(±1)` 后被乘 3 | `App.scroll_page()`，页高 = 转录区高 − 2 |
| `/` 补全继续打字不重置 | 文本插入分支提前 return | 文本/粘贴两条路径都重置 |
| 右键只生效一次，第二次 access violation | `ctypes.WinDLL` 每次新建对象，`_ready` 标志跳过了签名设置 → `GlobalLock.restype` 退回 32 位 `c_int` | 模块级缓存 `(k32, u32)`；所有入口吞异常 |
| 拖窗口不立即重排 | 帧循环只在“脏”时重绘 | 每帧比对 `terminal.size()` |
| Esc 呼不出会话树 | `ToggleTree` 事件存在，但 main 里依旧是“暂未接入”占位 | 直接 `dispatch(state, "/tree", "")` |
| 树里选中行只反显一部分 | 行内自带的 `\x1b[0m` 把反显一起复位 | 选中行先 `strip_ansi` 再反显（选区高亮同理） |
| 选区开头/末尾的双宽字消失 | `slice_cells` 用的是“起始列在区间内”，落在双宽字右半列就丢掉整个字 | 改成**重叠**语义；高亮改成单遍走 token，不再三段拼接 |
| 高亮时选区右侧的字消失 | 同上：用 `low + 宽度(选中段)` 算后段起点，而重叠语义下选中段宽度可能大于 `high - low` | 同上 |
| 思考内容内部换行后从 DIM 变成默认色 | `wrap()` 按 `\\n` 分段时每段重新开一份样式状态，第二段拿不到第一段的 `\\x1b[2m`；而且“一行以内”的快速路径直接 return，根本没更新样式状态 | 把 `active` 提到 `wrap()` 层面跨段传递；快速路径补 `_sync_active()`。影响的不只是思考，`/resume` 回放、带颜色的多行块都一并修好 |
| 拖滚动条会选中正文 | 用“指针当前是否在滚动条列”判断手势，拖离那一列就变成拖选 | press 时记手势（`scrollbar` / `selection`），drag/release 全按手势走 |
| 输入区上下横线偶尔消失 | ① 编辑器没限制自身高度（长输入 + 补全列表）→ `App` 从**末尾**截断，正好截掉下边框；② 浮层按整屏居中，小终端 + 长树会压到状态行与输入区 | ① 编辑器限制到 `rows - 3`；② 浮层只在**转录区高度内**合成，面板高度上限 `height - 1` |
| 浮层右边界上的全角字消失、右侧文字整体左移一格 | `composite()` 用严格切片 `slice_columns()` 拼右侧背景，跨边界的双宽字被**整字**丢弃，又没补那半格；左边界靠 `before` 后面的补空格碰巧没事 | 复用 `cover_columns()` 现成的 `straddle_gap()`，在右段前补上被遮住的半格（`panel.composite` 与跳转标记同一个修法） |
| 按 Esc 同时移动鼠标时，输入区多出 `[<35;61;31M` | 切分序列时把连着的两个 ESC 当「ESC + 单字符 = Alt+key」一起吞掉，第二个 ESC 被吃掉后剩下的 `[<35;…M` 就变成“正文” | 只把前一个 ESC 当按键吐出去，后一个重新参与切分（它可能开一个新序列） |
| 长按退格/连按回车时控制码被当正文插进输入区 | 切分器只把 ESC 当事件边界，`\x7f\x7f` 这类整段并成一个 `Key`；`classify()` 只认**单字节**控制码，包装过的就落到 `text`。而控制字符 `char_width=0`，屏幕上看不见 | 控制字节各自成一个事件（“连续可打印字符聚成一个 text”只对可打印字符生效），并且 `classify()` 对没登记的控制码返回 `unknown` 而非 `text` |
| 大段粘贴在 4096 字节边界被切开时，汉字变成 `�` | 读线程逐块 `chunk.decode("utf-8", "replace")`，一块切在多字节字符中间就两边各丢一半 | `InputReader` 挂增量解码器（`codecs.getincrementaldecoder`），跨块拼完再进缓冲 |
| 重放后的视口定位在「正文自带空行」的消息之后偏高 | `show_branch` 用 `text.split("\\n")[:focus_line]` 数折行，而 `branch_text` 的每个列表元素**自身**就可能含 `\\n`（用户正文里的空行），于是少算两行 | 改成问转录区「那一段第一行在第几行」（`Transcript.line_of_part()`）——思考折行、前插空行都算在它自己头上 |

另外给输入处理加了兑错：单个事件抛异常只出一条 `[界面错误]`，不再终止进程（
这一条是 access violation 那次暴露的：一个按键 bug 不该让整个会话丢失）。

## 12. 落地结果（M6 收尾）

### 新增

| 文件 | 行数 | 职责 |
|---|---|---|
| `chatcli/ui.py` | 212 | `UI` 协议 + `PlainUI` + 当前后端注册 |
| `chatcli/tui/text.py` | 235 | 显示宽度 / 截断 / 折行 / 按列切片（`slice_cells` 重叠语义） |
| `chatcli/tui/terminal.py` | 352 | `ProcessTerminal` + `FakeTerminal`（迷你 VT 模拟器） |
| `chatcli/tui/screen.py` | 118 | 屏幕缓冲 + 行差分 + 同步输出 |
| `chatcli/tui/input.py` | 311 | 读线程 + 序列切分 + 按键分类 + SGR 鼠标 |
| `chatcli/tui/editor.py` | 438 | 多行输入区（T2 档）+ 上边框的活动指示 |
| `chatcli/tui/activity.py` | 74 | 活动指示的阶段机（等待中 → 思考中 → 回答中）与转圈帧，不碰终端 |
| `chatcli/tui/transcript.py` | 321 | 三种条目 + 按宽度重排 + 增量重建 + 按行定段（双击复制）+ 重放条目化 |
| `chatcli/tui/panel.py` | 167 | 浮层列表（`/tree`、`/edit`、`/resume`；`hint=` 给 TUI 专用键位脚栏） |
| `chatcli/tui/app.py` | 467 | 四段布局 + 帧渲染 + 滚动/滚动条/选区 + `copy_at_row()` |
| `chatcli/tui/clipboard.py` | 129 | Windows 剪贴板（ctypes） |
| `chatcli/tui/adapter.py` | 507 | `TuiUI` + 帧循环 + 阻塞式 `choose()` + 双击复制 |
| `chatcli/edit.py` | 222 | `/edit` 的选择/预览/变更判定 + `Session.fork_with_edit()` |

测试：`test_tui.py`（宽度/假终端/差分）、`test_tui_app.py`（画面黄金断言）、
`test_tui_input.py`（输入解析/编辑器/浮层/选区）、`test_tui_integration.py`（`run_tui` 端到端）、
`test_edit.py`（子树复制/叶子规则/编辑模式按键与画面）。

### 改动的存量模块

`main.py`（双路径 + `--plain` + `apply_branch` + `EditSubmit`/`CancelEdit`）、`chatcli/api.py`（取消信号）、
`chatcli/commands.py`（去 `pending`、删 `/history` `/cancel`、加 `/edit`）、`chatcli/tree.py`（预填语义 + `NO_BRANCH`）、
`chatcli/transcript.py`（`branch_items()` 中性重放结构 + `branch_text()` 渲染成文本，两种后端共用）、`chatcli/turn.py`（拆 begin/finish）、
`chatcli/sessions.py`（`fork_with_edit()`）、`chatcli/presets.py`、`chatcli/ui.py`（编辑模式方法）。

### 不再使用而删掉的

`tree.print_tree`、`text.wrap_ansi_lines`、`ChatState.pending`、`old_leaf` 记账、`/cancel`、`/history`。

### 已知限制

1. `Ctrl+Shift+C` 重新复制 —— WT legacy 键盘模式下与 `Ctrl+C` 同为 `0x03`，无法区分（已弃）。
2. 全屏模式接管了鼠标，WT 自己的拖选/右键菜单失效；`Shift+拖` 仍可绕过。
3. 备份：界面不可用时用 `--plain` 或 `PI_TUI_PLAIN=1` 回行模式。

## 13. 残留风险

1. ~~VT 输入 / SGR 鼠标 / bracketed paste 能否收到~~ **已实测通过**（M0，Windows Terminal）：
   `\x1b[1;5F`（Ctrl+End）、`\x1b[<0;45;26M`／`m`（左键）、`\x1b[<64;...M`（滚轮）、
   `\x1b[<2;...M`／`m`（右键）、`\x1b[200~…\x1b[201~`（粘贴）全部到齐。
   `?1003h` 下悬停移动会多一类 `\x1b[<35;…M`，只驱动滚动条悬停。
2. 长回答流式时「整条消息重排」的耗时：**已实测**（120×40，200 条历史）：
   稳态 4.1ms/帧、流式（末条 3400 字）4.1ms/帧、滚动 6.2ms/帧，均在 16ms 预算内。
   若后续变慢，前两个优化点是：缓存每行的 `visible_width`、只重排末条的新增段。
3. resize 后 keep-follow 的滚动位置（按"距底部偏移"保持）。
4. WT 对 `\x1b[?2026h`（同步输出）的支持：不支持只是退化，不会出错。
