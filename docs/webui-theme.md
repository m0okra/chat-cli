# WebUI 夜间模式与配色 token

目标：在不改版式、不改交互、不加构建步骤的前提下给 `chatcli/web/static/` 加一套深色主题，
切换过程只过渡颜色，不出现底色跳变；白天模式的观感保持不变。

## 一、主题状态

| 项 | 约定 |
| --- | --- |
| 载体 | `<html data-theme="light｜dark">`，浅色是默认值 |
| 记忆 | `localStorage['chatcli.theme']`，只存 `light` / `dark` |
| 取值优先级 | `?theme=` 调试参数 > 本地记忆 > `prefers-color-scheme` |
| 跟随系统 | 仅在**从未手动切换过**时生效（`matchMedia` 变化时才重算） |
| 多标签页 | 监听 `storage` 事件同步；触发页自身不会收到该事件，所以不会与本地点击互相覆盖 |
| 服务端 | 不参与。主题是每个前端独立的视觉状态，不进 `/api/state`、不写会话文件（与 `webui-design.md` 里"每个前端独立状态"的划分一致） |

`?theme=light|dark` 只影响当前页面、不写回 `localStorage`，用于截图与排障；手动点过开关后仍会正常记忆。

## 二、首帧不闪白

`app.js` 是 `defer`，等它执行才定主题会先渲染一帧白色。因此 `index.html` 的 `<head>` 里放了一段
阻塞内联脚本，在解析样式表之前就把 `data-theme` 写进 `<html>`：

```js
(function () {
  var forced = new URLSearchParams(location.search).get('theme');
  var saved = null;
  try { saved = localStorage.getItem('chatcli.theme'); } catch (e) {}
  var theme = forced === 'dark' || forced === 'light' ? forced
    : saved === 'dark' || saved === 'light' ? saved
    : (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
  document.documentElement.dataset.theme = theme;
})();
```

同理，开关太阳/月亮字形的显隐由 **`:root[data-theme="dark"]` 驱动**、而不是 `aria-checked`：
后者要等 `app.js` 执行才正确，会出现"深色页面里先亮错图标"的一下。`aria-checked` 只承担语义。

`<meta name="color-scheme" content="light dark">` 配合 token 块里的 `color-scheme: light/dark`，
让滚动条、输入框光标、自动填充跟随主题。

## 三、过渡

不做常驻的全局 `transition`——那会让 hover、流式追加都变慢。切换时只临时给 `<html>` 挂一个类：

```css
:root.theme-switching,
:root.theme-switching *,
:root.theme-switching *::before,
:root.theme-switching *::after {
  transition-property: background-color, border-color, color, box-shadow, outline-color, fill, stroke;
  transition-duration: 350ms;
  transition-timing-function: cubic-bezier(0.4, 0, 0.2, 1);
}
```

- `app.js` 先加类、再改 `data-theme`，两次修改落在同一次样式重算里，浏览器会按新值过渡；
  380ms（350ms + 缓冲）后摘掉该类，`THEME_SWITCH_MS` 与 CSS 时长必须一起改。
- 只过渡颜色相关属性：布局、字号、圆角、阴影位置都不动，所以不会出现"抖动"或重排。
- `.theme-toggle .glyph` 有一条更高优先级的规则把过渡属性改回 `opacity, transform`，
  否则开关自己的字形旋转会被上面那条规则吃掉。
- `@media (prefers-reduced-motion: reduce)` 里既有的 `transition: none !important` 会自动把切换变成瞬切，
  无需额外分支。

## 四、配色 token

`app.css` 顶部 `:root` 是唯一的颜色来源：浅色写默认值，深色只在
`:root[data-theme="dark"]` 里整组覆盖。**组件里不允许再出现颜色字面量**；新组件需要新颜色时，
先判断能不能复用下面某一级，确实不能才新增 token，并且深浅两套值必须同时写。

### 面与线

| token | 浅色 | 深色 | 角色 |
| --- | --- | --- | --- |
| `--paper` | `#f8f9fb` | `#101415` | 页面底 |
| `--surface` | `#fff` | `#171c1e` | 顶栏、卡片、输入区、弹层 |
| `--surface-sunken` | `#fbfcfc` | `#14191b` | 侧栏 |
| `--surface-hover` | `#f9fcfa` | `#1d2426` | 白底卡片上的悬停 |
| `--surface-active` | `#f1f7f3` | `#1f2a28` | 选中行（会话树、预设） |
| `--soft` | `#f0f3f2` | `#222a28` | 控件悬停底色 |
| `--chip` | `#e9edeb` | `#242c2c` | 计数徽章 |
| `--line` | `#e7eaeb` | `#262d2e` | 主分隔线 |
| `--line-soft` | `#eff2ef` | `#212729` | 列表行分隔 |
| `--control-line` | `#d6dfda` | `#2e3739` | 按钮、输入框、键帽描边 |
| `--rule` / `--rule-hover` | `#e2e9e4` / `#cfdad2` | `#2b3432` / `#3b4744` | 思考块竖线 |
| `--guide` | `#c2cfc7` | `#39443f` | 会话树分支线 |
| `--separator` | `#c0c8c3` | `#46514c` | 元信息里的 `/` |
| `--switch-track` / `--switch-knob` | `#e0e5e2` / `#fff` | `#2b3332` / `#d6dedb` | 开关 |
| `--scroll-thumb` / `--scroll-thumb-hover` | `#d3ddd7` / `#b8c9bf` | `#3a4442` / `#4c5855` | 补全浮层滚动条 |

### 字色阶梯

自上而下逐级变淡，深色下同样保持这个相对顺序（越靠前越亮）。取最接近的一级，不要随手新建。

| token | 浅色 | 深色 | 用途 |
| --- | --- | --- | --- |
| `--ink-title` | `#2f3b36` | `#f0f4f2` | 欢迎页大标题 |
| `--ink` | `#22282c` | `#e6ebe9` | 根文本、开关/输入框文字 |
| `--ink-body` | `#303d37` | `#dde4e1` | 消息正文 |
| `--ink-label` | `#42504a` | `#cbd4d1` | 消息标签、列表标题、Toast 正文、查询结果 |
| `--ink-soft` | `#52605a` | `#b9c3bf` | 用户消息正文、侧栏导航 |
| `--ink-control` | `#56675e` | `#aab5b1` | 控件文字、树行、状态文案 |
| `--ink-subtle` | `#65756b` | `#9aa5a1` | 预设模型名 |
| `--muted` | `#7b848b` | `#8d9794` | 元信息、计数 |
| `--ink-faint` | `#87948b` | `#868f8b` | 思考正文、思考标题、键帽、消息工具 |
| `--ink-dim` | `#98a29c` | `#7e8783` | 列表副标题、欢迎页提示、禁用行、本机提示 |
| `--faint` | `#a3ada8` | `#757e7a` | 统计、输入提示、占位符、`#节点号`、页脚 |
| `--ghost` | `#b7c0bb` | `#4c5653` | 未连接状态点 |
| `--icon` | `#728a82` | `#82a099` | 侧栏图标、用户头像字形 |

### 强调色：填充与文字分两级

深色下两者必须分开，否则两头都不合格：

- `--accent`（`#2f8f84`）：实心填充，上面放 `--on-accent`（白字）——压暗才能保证按钮文字对比度。
- `--accent-ink`（`#6bc4b4`）：底色上的强调文字（hover、代码、徽章、流式光标、焦点圈）——提亮才够对比。

| token | 浅色 | 深色 | 用途 |
| --- | --- | --- | --- |
| `--accent` | `#26776f` | `#2f8f84` | 发送按钮、品牌块、助手头像、开关开启、选中模式条 |
| `--accent-strong` | `#185d56` | `#3aa599` | 实心强调的 hover，以及"新建会话"文字 |
| `--accent-ink` | `#26776f` | `#6bc4b4` | 强调文字、焦点圈、选中指示条 |
| `--accent-soft` | `#e8f2ef` | `#1a2b28` | 强调底色（命令补全选中、主导航项） |
| `--accent-line` / `--accent-line-strong` | `#a3c2b3` / `#94b8a9` | `#3c5d56` / `#4d8078` | 预设行 hover 描边、输入区聚焦描边 |
| `--online` / `--glow-online` | `#4d9c7a` / `0 0 0 3px #4d9c7a13` | `#57b58d` / `0 0 0 3px #57b58d1f` | 连接成功状态点及其光晕 |
| `--on-accent` | `#fff` | `#fff` | 实心强调上的文字 |

### 语义色与阴影

| token | 浅色 | 深色 | 用途 |
| --- | --- | --- | --- |
| `--warn` / `--warn-ink` | `#b97841` / `#a56248` | `#d29a64` / `#d29577` | `已编辑`徽标、`本轮已中断`、warning Toast |
| `--warn-line` / `--warn-line-soft` | `#e3c7bb` / `#e9dccc` | `#4a3327` / `#4a3a22` | 中断按钮描边、徽标描边 |
| `--warn-bg` | `#fff8f5` | `#241a16` | 中断按钮底 |
| `--danger` / `--danger-line` / `--danger-bg` | `#b65252` / `#f0dede` / `#fff9f8` | `#e07a7a` / `#462a2a` / `#241818` | 错误块、断开状态、danger 按钮 |
| `--notice-bg` / `--notice-line` | `#f0f7f2` / `#d9e8de` | `#16211d` / `#26362f` | 待分叉提示条 |
| `--shadow-lg` | `0 16px 60px #253b3414` | `0 20px 64px #00000066` | 弹层 |
| `--shadow-pop` | `0 -10px 34px #253b3417` | `0 -10px 34px #00000073` | 命令补全浮层 |
| `--shadow-toast` | `0 8px 30px #1c382214` | `0 8px 30px #00000059` | Toast |
| `--shadow-composer` / `-focus` | `0 5px 24px #223b2e07` / `#26776f0b` | `0 6px 26px #0000003d` / `#2f8f8426` | 输入区常态 / 聚焦 |
| `--scrim` | `#1d322a38` | `#04090a99` | 弹层遮罩 |
| `--edge` | `#ffffff60` | `#ffffff14` | 弹层 1px 高光边 |
| `--knob-shadow` | `0 1px 2px #0001` | `0 1px 3px #00000066` | 开关滑块投影 |

深色的阴影一律换成纯黑低透明度：带绿色调的浅色阴影在暗底上会发灰、发脏。

## 五、右上角开关

```html
<button class="theme-toggle" id="theme-toggle" type="button" role="switch"
        aria-checked="false" aria-label="切换到夜间模式" title="切换到夜间模式">
  <svg class="glyph glyph-sun" viewBox="0 0 24 24" aria-hidden="true">…</svg>
  <svg class="glyph glyph-moon" viewBox="0 0 24 24" aria-hidden="true">…</svg>
</button>
```

- 位置：顶栏最右，`#generation-text` 之后，前置一个 `.divider`；窄屏（≤720px）跟随
  `.top-status` 的 `margin-left: auto` 贴右，不需要额外断点。
- 图标表示"点下去会进入的模式"：白天显示月亮，夜间显示太阳；两个 SVG 叠在同一个网格单元里
  交叉淡入 + 旋转 300ms，不产生位移。
- 用内联 SVG 而不是 `☀` / `☾` 字形：两个字形来自不同字面、描边重量一粗一细，月牙的左右静区也不对称，
  没法靠 `font-size` 调平；两条同 `stroke-width` 的路径则完全对齐。
- 状态语义：`aria-checked` 表示"是否夜间"，`aria-label` / `title` 随状态改写为
  "切换到日间模式" / "切换到夜间模式"。
- **不参与 `updateBusy()` 的禁用名单**：生成过程中也应该能切换主题，它是纯本地视觉状态。

## 六、加新组件时

1. 只用上表的 token；`background` / `color` / `border` / `box-shadow` 里出现 `#` 或 `rgb()` 视为错误。
2. 需要新 token 时，浅色与深色两个块必须一起加，并回到本文档登记角色。
3. 强调色记住两级：实心填充用 `--accent`，底色上的文字用 `--accent-ink`。
4. 新增动效沿用既有 0.12–0.22s 的局部过渡，不要加全局 `transition`。

## 七、验证

```powershell
python main.py --webui --webui-port 8770
```

- 浅色回归：把 `git show HEAD:chatcli/web/static/app.css` 临时换回磁盘，与新版各截一张 1440×1000，
  逐像素比对（隐藏开关节点后，全页最大通道差应 ≤ 12，差异像素 < 1%，且只剩文字抗锯齿边缘）。
- 深色检查项：顶栏/侧栏/输入区底色、消息与思考块、错误块、Toast、待分叉提示条、会话树/预设/编辑弹层、
  命令补全浮层、窄屏（390×844）。
- 过渡检查：点击开关后 ~80ms 截帧应看到中间灰，而不是直接跳到深色。
- `prefers-reduced-motion: reduce` 下 `transition-duration` 应为 `0s`。
