# WebUI 字号统一方案

目标：把 `chatcli/web/static/app.css` 里 17 种零散字号收成 8 个语义刻度（其中一个带窄屏值）+ 4 个字形比例，同时消除断点内重复声明，观感基本不变。

## 一、现状盘点

`app.css` 共 96 处字号相关声明（95 处带数值 + 1 处 `font: inherit`），实际使用 17 种 px 值：

| 字号 | 10 | 11 | 12 | 13 | 14 | 15 | 16 | 17 | 18 | 19 | 20 | 21 | 23 | 24 | 27 | 32 | 40 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 次数 | 7 | 38 | 18 | 9 | 8 | 1 | 1 | 2 | 1 | 2 | 2 | 1 | 1 | 1 | 1 | 1 | 1 |

其中 10–14px 占 80 处，15px 以上 15 处，另有 1 处 `font: inherit`。四个具体问题：

1. **1px 阶梯没有角色约定。** 同一层级里 12 和 13 混用：`.button` 12 与 `.nav-action` 13 都是可点控件；`.toast` 12 与 `.modal-body` 13 都是面板正文；`.list-row-title` 13 配 `.list-row-sub` 11、`.list-row-meta` 11；`.preset-name` 13 配 `.preset-model` 12、`.preset-provider` 11。选 12 还是 13 全凭当时手感，后续加组件必然继续漂移。
2. **响应式段落重复声明同一字号。** 22 条断点字号声明里有 18 条可以删除：9 条改完 token 后与基础声明同值（其中第 1149 行 `@media (min-width: 1400px) .message-content { font-size: 14px }` 本来就是空操作），另外 9 条是 10/12/16/17/19px 的旧值或 1px 漂移，合并后与基础一致。只保留 4 条真正需要的降档。
3. **把字形尺寸当字号手调。** `.nav-action .icon` 桌面 20px、窄屏 17px；`.brand-mark` 桌面 23px、窄屏 19px；`.send-button` 箭头 17px；`.prompt-indicator` 15px。这些值都是为了"图标看起来和旁边文本协调"手工凑的，一旦改文本字号，两个断点的图标值都要重新调。
4. **字体族内联重复。** `Consolas, monospace` 在 `.message-label .node-id`、`.command-suggestion code` 各写一次；`.query-panel pre` 又抄了一遍根字体栈。

## 二、目标刻度

8 个字号 token（品牌字带一个窄屏值，实际像素值 9 个），每个只承担一种角色：

| Token | 值 | 角色 | 允许的用法 |
| --- | --- | --- | --- |
| `--text-micro` | 11px | 元信息 | 键帽、计数、状态、统计、行内小标签（`已编辑`/`生成中`）、说明文字、命令补全描述 |
| `--text-small` | 12px | 次级控件 | 按钮、Toast、命令补全行、列表副标题、时间、`保存中`、参数表 |
| `--text-control` | 13px | 主控件 / 面板正文 | 侧栏导航、弹层正文、列表标题、输入框、预设名、错误提示 |
| `--text-body` | 14px | 阅读正文 | 消息内容、输入框、欢迎页说明、顶栏会话标题 |
| `--text-brand` | 18px | 品牌字 | 仅 `.brand`；≤720px 降为 16px |
| `--text-title` | 20px | 弹层标题 | 仅 `.modal-header h2` |
| `--text-display-sm` | 28px | 窄屏展示标题 | 欢迎页 `h1`（≤720px） |
| `--text-display` | 32px | 展示标题 | 欢迎页 `h1`（>720px） |

4 个字形比例（`em`，相对所在文本，随字号自动缩放，不再占用"字号"名额）：

| 比例 | 用途 |
| --- | --- |
| `0.9em` | 流式光标 `▍` |
| `1.25em` | 行内字形：品牌 `⌘`、提示符 `⌘`、思考折叠箭头、助手头像 `✳` |
| `1.5em` | 控件字形：侧栏图标、发送箭头、弹层关闭 `×` |
| `2.5em` | 欢迎页大符号 `✳` |

配套两个字体族 token：`--font-ui`（根字体栈）、`--font-mono`（`Consolas, ui-monospace, monospace`）。

约束（写进注释，避免再次漂移）：

- 新组件只能从 8 个 token 里选，`font-size` 不允许再出现字面量 px。
- 字形尺寸一律 `em`，不新增断点覆盖。
- 只有品牌字和展示标题允许有窄屏变体（`--text-brand`、`--text-display-sm`），其他 token 不跟着断点改。
- 行高不纳入本次改动（`.message-content` 1.85、`.reasoning-text` 1.8 等保持原样），避免和字号变动混在一起排查。

## 三、字号调整明细（淘汰 9 个、保留 1 个）

| 现值 | 出现处 | 处理 | 理由 |
| --- | --- | --- | --- |
| 10px | 品牌副标、`kbd` 键帽、`已编辑`/`生成中` 徽标、窄屏输入提示、窄屏版本行、窄屏时间 | → 11px | 中文 10px 已低于舒适可读下限，11px 同属"微字号"档位，合并后不再需要 10 |
| 15px | `.prompt-indicator` | → 1.25em | 纯字形，跟随 11px 提示文本缩放 |
| 17px | 发送箭头、窄屏侧栏图标 | → 1.5em | 字形比例，随按钮/导航文本缩放 |
| 19px | 桌面 `.brand`、窄屏 `.brand-mark` | → 18px / 1.25em | 品牌字与品牌字形各归一 |
| 20px | 侧栏图标、窄屏弹层标题 | 图标 → 1.5em；标题保留 20px | 图标改比例；标题 21 与 20 合并为 20 |
| 21px | 桌面 `.modal-header h2` | → 20px | 与窄屏统一，只留一个标题档 |
| 23px | `.brand-mark` | → 1.25em | 18px 品牌字旁 22.5px，与现观感一致 |
| 24px | `.icon-button` 关闭按钮 | → 1.5em | 16px 根字号下正好 24px，与现观感一致 |
| 27px | 窄屏欢迎标题 | → 28px | 展示刻度取整，与 32 形成两个正式档位 |
| 40px | `.welcome-symbol` | → 2.5em | 纯字形 |

16px 不淘汰：它退成 `--text-brand` 的窄屏值。品牌字 19→18、窄屏 16 保持不动，`.brand-mark` 用 `1.25em` 后自动变成 22.5px / 20px（现状 23 / 19），两个断点的比例都不再手调。

结果：17 种 → 9 种（归入 8 个 token）；声明 96 → 78（删除 18 条重复声明）。

## 四、逐条映射表

表中「删除」指该断点覆盖不再需要（同值重复、旧值漂移、或改由 `em`/token 接管），逐条原因见第六节。

### 基础

| 选择器 | 现在 | 之后 | 行 |
| --- | --- | --- | --- |
| `button,textarea,input` | inherit | `inherit` · 保持不变 | 30 |

### 顶栏

| 选择器 | 现在 | 之后 | 行 |
| --- | --- | --- | --- |
| `.brand` | 19px | `--text-brand` · 19 → 18 | 71 |
| `.brand-mark` | 23px | `1.25em` · 23 → 1.25em | 83 |
| `.brand small` | 10px | `--text-micro` · 10 → 11 | 88 |
| `.eyebrow` | 11px | `--text-micro` | 102 |
| `.session-heading strong` | 14px | `--text-body` | 109 |
| `.save-status` | 12px | `--text-small` | 114 |
| `.top-status` | 12px | `--text-small` | 121 |

### 侧栏

| 选择器 | 现在 | 之后 | 行 |
| --- | --- | --- | --- |
| `.section-label` | 11px | `--text-micro` | 176 |
| `.nav-action` | 13px | `--text-control` | 192 |
| `.nav-action .icon` | 20px | `1.5em` · 20 → 1.5em | 206 |
| `.nav-action kbd` | 10px | `--text-micro` · 10 → 11 | 215 |
| `.count` | 11px | `--text-micro` | 227 |
| `.subvalue` | 11px | `--text-micro` | 232 |
| `.setting-row` | 12px | `--text-small` | 245 |
| `.text-action` | 11px | `--text-micro` | 278 |
| `.local-note` | 11px | `--text-micro` | 291 |

### 会话栏 / 欢迎页

| 选择器 | 现在 | 之后 | 行 |
| --- | --- | --- | --- |
| `.conversation-meta` | 11px | `--text-micro` | 316 |
| `.quiet-button` | 11px | `--text-micro` | 337 |
| `.welcome-symbol` | 40px | `2.5em` · 40 → 2.5em | 365 |
| `.welcome h1` | 32px | `--text-display` | 370 |
| `.welcome > p:not(.eyebrow)` | 14px | `--text-body` | 377 |
| `.welcome-hints` | 11px | `--text-micro` | 383 |
| `.welcome-hints kbd` | 11px | `--text-micro` | 388 |

### 消息

| 选择器 | 现在 | 之后 | 行 |
| --- | --- | --- | --- |
| `.message-role` | 11px | `--text-micro` | 403 |
| `.message.assistant .message-role` | 13px | `calc(var(--text-micro) * 1.25)` · 13 → 13.75 | 417 |
| `.message-label` | 12px | `--text-small` | 427 |
| `.message-label .node-id` | 11px | `--text-micro` · 11px + --font-mono | 435 |
| `.message-label .badge` | 10px | `--text-micro` · 10 → 11 | 440 |
| `.message-content` | 14px | `--text-body` | 450 |
| `.message-stats` | 11px | `--text-micro` | 466 |
| `.message-tools button` | 11px | `--text-micro` | 484 |
| `.reasoning summary` | 11px | `--text-micro` | 501 |
| `.reasoning summary:before` | 14px | `1.25em` · 14 → 1.25em | 514 |
| `.reasoning-text` | 12px | `--text-small` | 521 |
| `.interrupted-note` | 11px | `--text-micro` | 529 |
| `.error-message` | 13px | `--text-control` | 539 |
| `.streaming-cursor:after` | 12px | `0.9em` · 12 → 0.9em | 546 |

### 输入区

| 选择器 | 现在 | 之后 | 行 |
| --- | --- | --- | --- |
| `.composer textarea` | 14px | `--text-body` | 579 |
| `.composer-hint` | 11px | `--text-micro` | 593 |
| `.prompt-indicator` | 15px | `1.25em` · 15 → 1.25em | 601 |
| `.send-button` | 12px | `--text-small` | 617 |
| `.send-button span:last-child` | 17px | `1.5em` · 17 → 1.5em | 624 |
| `.interrupt-button` | 11px | `--text-micro` | 633 |
| `.composer-footnote` | 11px | `--text-micro` | 638 |
| `.local-context` | 12px | `--text-small` | 647 |
| `.local-context button` | 11px | `--text-micro` | 659 |

### 命令补全

| 选择器 | 现在 | 之后 | 行 |
| --- | --- | --- | --- |
| `.command-suggestion` | 12px | `--text-small` | 701 |
| `.command-suggestion code` | 12px | `--text-small` · 12px + --font-mono | 715 |
| `.command-suggestion span` | 11px | `--text-micro` | 721 |

### 弹层 / 按钮 / 列表

| 选择器 | 现在 | 之后 | 行 |
| --- | --- | --- | --- |
| `.modal-header h2` | 21px | `--text-title` · 21 → 20 | 756 |
| `.icon-button` | 24px | `1.5em` · 24 → 1.5em | 765 |
| `.modal-body` | 13px | `--text-control` | 775 |
| `.button` | 12px | `--text-small` | 790 |
| `.button.small` | 11px | `--text-micro` | 810 |
| `.modal-description` | 12px | `--text-small` | 813 |
| `.list-row-title` | 13px | `--text-control` | 833 |
| `.list-row-sub` | 11px | `--text-micro` | 843 |
| `.list-row-meta` | 11px | `--text-micro` | 851 |
| `.current-badge` | 11px | `--text-micro` | 858 |
| `.empty-state` | 13px | `--text-control` | 867 |

### 预设 / 会话树 / 表单

| 选择器 | 现在 | 之后 | 行 |
| --- | --- | --- | --- |
| `.preset-row .preset-name` | 13px | `--text-control` | 893 |
| `.preset-row .preset-model` | 12px | `--text-small` | 898 |
| `.preset-row .preset-provider` | 11px | `--text-micro` | 903 |
| `.tree-list` | 12px | `--text-small` | 907 |
| `.tree-role` | 11px | `--text-micro` | 984 |
| `.tree-actions .button` | 11px | `--text-micro` | 1005 |
| `.field-label` | 11px | `--text-micro` | 1010 |
| `.field-input,.field-textarea` | 13px | `--text-control` | 1022 |
| `.field-note` | 11px | `--text-micro` | 1032 |
| `.params-grid` | 12px | `--text-small` | 1040 |
| `.params-section` | 11px | `--text-micro` | 1055 |

### 查询面板 / Toast

| 选择器 | 现在 | 之后 | 行 |
| --- | --- | --- | --- |
| `.query-panel pre` | 12px | `--text-small` · 12px/1.9 + --font-mono | 1081 |
| `.toast` | 12px | `--text-small` | 1105 |

### 响应式覆盖

| 选择器 | 现在 | 之后 | 行 |
| --- | --- | --- | --- |
| `.message-content` | 14px · (min-width: 1400px) | 删除（与基础声明重复） | 1149 |
| `.nav-action` | 12px · (max-width: 1000px) | 删除（与基础声明重复） | 1184 |
| `.brand` | 18px · (max-width: 1000px) | 删除（与基础声明重复） | 1187 |
| `.top-status` | 11px · (max-width: 1000px) | `--text-micro` | 1197 |
| `.session-heading strong` | 13px · (max-width: 1000px) | `--text-control` | 1200 |
| `.brand` | 16px · (max-width: 720px) | 删除（与基础声明重复） | 1211 |
| `.brand small` | 10px · (max-width: 720px) | 删除（与基础声明重复） | 1214 |
| `.brand-mark` | 19px · (max-width: 720px) | 删除（与基础声明重复） | 1220 |
| `.top-status` | 11px · (max-width: 720px) | 删除（与基础声明重复） | 1228 |
| `.nav-action` | 11px · (max-width: 720px) | `--text-micro` | 1274 |
| `.nav-action .icon` | 17px · (max-width: 720px) | 删除（与基础声明重复） | 1278 |
| `.conversation-meta` | 11px · (max-width: 720px) | 删除（与基础声明重复） | 1294 |
| `.message-role` | 11px · (max-width: 720px) | 删除（与基础声明重复） | 1311 |
| `.message-content` | 14px · (max-width: 720px) | 删除（与基础声明重复） | 1314 |
| `.message-tools button` | 11px · (max-width: 720px) | 删除（与基础声明重复） | 1320 |
| `.composer textarea` | 14px · (max-width: 720px) | 删除（与基础声明重复） | 1340 |
| `.composer-hint` | 10px · (max-width: 720px) | 删除（与基础声明重复） | 1345 |
| `.composer-footnote` | 10px · (max-width: 720px) | 删除（与基础声明重复） | 1354 |
| `.welcome h1` | 27px · (max-width: 720px) | `--text-display-sm` · 27 → 28 | 1374 |
| `.welcome-hints` | 11px · (max-width: 720px) | 删除（与基础声明重复） | 1379 |
| `.modal-header h2` | 20px · (max-width: 720px) | 删除（与基础声明重复） | 1396 |
| `.list-row-meta` | 10px · (max-width: 720px) | 删除（与基础声明重复） | 1410 |

## 五、CSS 落地草案

`:root` 增加刻度，原有颜色变量不动：

```css
:root {
  --font-ui: Inter, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
  --font-mono: Consolas, ui-monospace, monospace;
  /* 字号刻度：全站只用这 8 个 token */
  --text-micro: 11px;
  --text-small: 12px;
  --text-control: 13px;
  --text-body: 14px;
  --text-brand: 18px;
  --text-title: 20px;
  --text-display-sm: 28px;
  --text-display: 32px;
  font-family: var(--font-ui);
}
```

代表性改动：

```css
.brand { font-size: var(--text-brand); }
.brand-mark { font-size: 1.25em; }              /* 22.5px @18，窄屏 20px @16 */
.nav-action .icon { font-size: 1.5em; }         /* 19.5px @13，窄屏自动 16.5px */
.message.assistant .message-role { font-size: calc(var(--text-micro) * 1.25); }
.reasoning summary:before { font-size: 1.25em; }
.streaming-cursor:after { font-size: 0.9em; }
.prompt-indicator { font-size: 1.25em; }
.send-button span:last-child { font-size: 1.5em; }
.icon-button { font-size: 1.5em; }
.welcome-symbol { font-size: 2.5em; }
.welcome h1 { font-size: var(--text-display); }
.modal-header h2 { font-size: var(--text-title); }
```

三处字体简写拆开，改用字体族 token（其余属性不变）：

```css
.message-label .node-id {
  font-family: var(--font-mono);
  font-size: var(--text-micro);
  font-weight: 400;
}
.command-suggestion code {
  font-family: var(--font-mono);
  font-size: var(--text-small);
}
.query-panel pre {
  font-family: var(--font-ui);
  font-size: var(--text-small);
  line-height: 1.9;
}
```

响应式段落只保留四条字号变化，加一条品牌 token 覆写：

```css
@media (max-width: 720px) {
  :root { --text-brand: 16px; }                 /* 沿用现状的窄屏品牌字号 */
  .welcome h1 { font-size: var(--text-display-sm); }
  .nav-action { font-size: var(--text-micro); }
}
@media (max-width: 1000px) {
  .top-status { font-size: var(--text-micro); }
  .session-heading strong { font-size: var(--text-control); }
}
```

## 六、必须删除的 18 条重复声明

| 断点 | 选择器 | 行 | 说明 |
| --- | --- | --- | --- |
| 1400px | `.message-content` | 1149 | 与基础 14px 完全相同，空操作 |
| 1000px | `.nav-action` | 1184 | 12px 与基础 13px 只差 1px，删除后统一 13px |
| 1000px | `.brand` | 1187 | 18px 与基础重复（基础由 19 改为 18） |
| 720px | `.brand` | 1211 | 只删 `font-size`（`width: auto` 保留），值由 `--text-brand` 的窄屏定义接管 |
| 720px | `.brand small` | 1214 | 只删 `font-size`，保留 `letter-spacing: 1.3px` |
| 720px | `.brand-mark` | 1220 | 由 `em` 自动缩放 |
| 720px | `.top-status` | 1228 | 与 1000px 的 11px 重复 |
| 720px | `.nav-action .icon` | 1278 | 由 `em` 自动缩放 |
| 720px | `.conversation-meta` | 1294 | 与基础 11px 重复 |
| 720px | `.message-role` | 1311 | 与基础 11px 重复 |
| 720px | `.message-content` | 1314 | 与基础 14px 重复 |
| 720px | `.message-tools button` | 1320 | 与基础 11px 重复 |
| 720px | `.composer textarea` | 1340 | 与基础 14px 重复 |
| 720px | `.composer-hint` | 1345 | 10px → 11px，与基础统一 |
| 720px | `.composer-footnote` | 1354 | 同上 |
| 720px | `.welcome-hints` | 1379 | 与基础 11px 重复 |
| 720px | `.modal-header h2` | 1396 | 20px 与 token 值重复 |
| 720px | `.list-row-meta` | 1410 | 10px → 11px，与基础统一 |

其中 8 条独占一条规则，删掉字号后规则变空，要把整块一起删掉，否则留下空选择器：第 1148–1150（`.message-content` @1400）、1183–1185（`.nav-action` @1000）、1186–1188（`.brand` @1000）、1313–1315（`.message-content` @720）、1344–1346（`.composer-hint`）、1353–1355（`.composer-footnote`）、1395–1397（`.modal-header h2`）、1409–1411（`.list-row-meta`）。其余 10 条只删 `font-size` 一行，同规则里的 `width`、`padding`、`letter-spacing` 等保留。

## 七、预期可见变化

只有下面几处会差 1px 左右，其余像素完全一致：

- 品牌字桌面 19→18、窄屏 16 不变；品牌 `⌘` 桌面 23→22.5、窄屏 19→20。
- 10→11：品牌副标 `SESSION STUDIO`、`Ctrl N` 键帽、`已编辑/生成中` 徽标、窄屏输入提示/版本行/时间。
- 侧栏图标 20→19.5（窄屏 17→16.5）；发送箭头 17→18；提示符 `⌘` 15→13.75。
- 弹层标题 21→20（窄屏不变）；窄屏欢迎标题 27→28。
- 输入框、消息正文、思考正文、按钮、Toast、树、参数表数值全部不变。

## 八、验证

静态检查（改完必须是这个结果）：

```powershell
# 除 token 定义外，不应再有字面量 px 字号（em 不算）
rg -n 'font-size:\s*[\d.]+px' chatcli/web/static/app.css              # 0 命中
rg -n '^\s+--text-' chatcli/web/static/app.css                             # 9 行（8 个定义 + 窄屏品牌覆写）
# 确认字号只经由 token 或 em 生效
rg -n 'font-size:' chatcli/web/static/app.css                              # 77 行（68 token + 8 em + 1 calc）
```

视觉检查（桌面 1440×1000、1000×800、720×900、390×844）：

- 顶栏：品牌、会话标题、状态行在 390px 下不换行、不溢出。
- 欢迎页：`h1` 32/28 两档、大符号与提示键帽。
- 消息：长回答、思考折叠、`已编辑` 徽标、流式光标、统计行。
- 输入区：多行增长、命令补全列表（代码列 + 描述）、中断按钮、窄屏提示截断。
- 弹层：会话树缩进与深层级、预设列表、历史编辑表单、`/help` 查询面板、Toast。
- 窄屏侧栏单行导航：11px 文本 + 1.5em 图标不错位。

回归：

```powershell
python -m unittest discover -s test -p 'test_*.py'
git diff --stat    # 只应有 chatcli/web/static/app.css
```

## 九、实施顺序

1. `:root` 加 8 个字号 token、2 个字体族 token，根 `font-family` 改用 `var(--font-ui)`（纯新增，不改观感）。
2. 基础区块替换为 token（顶栏、侧栏、欢迎页、消息、输入区、命令补全、弹层、预设/树/表单、查询/Toast）。
3. 删除 18 条重复媒体查询声明，再把保留的 4 条断点声明换成 token。
4. 9 处字形改相对尺寸（8 处 `em`，助手头像因与基础 11px 同元素，用 `calc(var(--text-micro) * 1.25)`），3 处 `font` 简写拆成独立属性。
5. 跑静态检查、四个视口截图对比、单元测试；确认 diff 只落在 `app.css`。

单文件改动，无构建步骤，可整段回退；预计一次提交完成。

## 十、本次不做的两件事

- **12 → 13 的进一步合并。** 涉及 16 处（`.save-status`、`.top-status`、`.setting-row`、`.message-label`、`.reasoning-text`、`.send-button`、`.local-context`、`.command-suggestion`、`.button`、`.modal-description`、`.preset-model`、`.tree-list`、`.params-grid`、`.toast`、`.query-panel pre` 等），会整体抬高按钮/提示/Toast 的视觉重量，属于改版而非归一。要做应单独一轮，并同步调 `padding`。
- **px → rem。** 目前间距、高度、宽度全是 px（顶栏 76px、输入框 `min-height: 56px`、侧栏 242px 等），只把字号改成 rem，用户调整浏览器默认字号时会撑破固定高度。要做就字号和间距一起 rem 化，否则维持 px。
