# -*- coding: utf-8 -*-
"""零依赖自研的全屏 TUI 层。设计见 docs/tui-design.md。

模块分工（自下而上）：

- `text`       显示宽度 / 截断 / 折行 / 按列切片（CJK 与 ANSI 安全）
- `terminal`   终端抽象：真控制台（Windows `SetConsoleMode` + 备用屏）+ 测试用假终端（迷你 VT 模拟器）
- `screen`     屏幕缓冲与行差分（同步输出、绝对定位）
- `input`      读线程 + 转义序列切分 + 按键分类
- `editor`     多行输入区（T2 档）+ 上边框的活动指示（`── ⠋ 思考中 ────`）
- `activity`   活动指示的阶段机（等待中 → 思考中 → 回答中）与转圈帧，不碰终端
- `transcript` 消息条目（Message / Block / Notice）+ 按宽度重排 + 增量重建 + 按行定段 + 重放条目化
- `panel`      浮层列表（`/tree`、`/resume` 共用）
- `clipboard`  Windows 剪贴板（ctypes）
- `app`        四段布局 + 帧渲染 + 滚动/滚动条/选区 + 双击命中（`copy_at_row`）
- `adapter`    `TuiUI`：把上面这些接到 `chatcli.ui.UI` 协议上，并持有帧循环与双击复制
"""
