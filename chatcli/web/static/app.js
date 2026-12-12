(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const ui = {
    title: $('session-title'), saved: $('save-status'), model: $('model-chip'), connection: $('connection-text'),
    connectionDot: $('connection-dot'), generation: $('generation-text'), preset: $('preset-nav'),
    branch: $('branch-label'), context: $('context-label'), count: $('branch-count'), transcript: $('transcript'),
    // 欢迎卡片每次重绘都会被 replaceChildren 移出 #transcript，必须缓存引用；
    // 切回空会话时再 $('welcome') 只会拿到 null。
    welcome: $('welcome'),
    input: $('message-input'), send: $('send-button'), interrupt: $('interrupt-button'), version: $('version-label'),
    local: $('local-context'), suggestions: $('command-suggestions'), composerHint: $('composer-hint'),
    thinking: $('thinking-toggle'), reasoning: $('reasoning-toggle'), backdrop: $('modal-backdrop'),
    listenNote: $('listen-note'),
    theme: $('theme-toggle'),
    modalTitle: $('modal-title'), modalBody: $('modal-body'), modalFooter: $('modal-footer'),
    query: $('query-panel'), queryContent: $('query-content'), toasts: $('toast-region'),
  };
  let clientId = sessionStorage.getItem('chatcli.client_id');
  let state = null, source = null, syncing = false, actionPending = false;
  const pendingActions = new Map();
  let streaming = null, streamedEntry = null, modalKind = null, editing = null, promptEditing = null;
  let treeMode = 'switch';
  // 展开过的思考块按消息 id 记住：重绘（新消息到达、其它标签页改动）后不把用户正在读的内容收回去。
  const expandedReasoning = new Set();
  let suggestions = [], suggestionIndex = 0, suggestionValue = '';
  const COMPOSER_HINT = 'Enter 发送 · Shift + Enter 换行';
  const SUGGEST_HINT = '↑↓ 选择 · Tab 补全';
  // http://<局域网 IP> 不是安全上下文：crypto.randomUUID 与 navigator.clipboard 都不存在，
  // 只有 crypto.getRandomValues 还能用。操作 id 仅用于服务端去重，随机性够即可。
  function uuidFallback() {
    const bytes = new Uint8Array(16);
    if (globalThis.crypto?.getRandomValues) globalThis.crypto.getRandomValues(bytes);
    else for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    bytes[6] = (bytes[6] & 0x0f) | 0x40; // version 4
    bytes[8] = (bytes[8] & 0x3f) | 0x80; // variant 10xx
    const hex = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }
  const operationId = () => globalThis.crypto?.randomUUID?.() || uuidFallback();

  function el(tag, options = {}, children = []) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(options)) {
      if (key === 'class') node.className = value;
      else if (key === 'text') node.textContent = value;
      else if (key === 'dataset') Object.assign(node.dataset, value);
      else if (key === 'style') Object.assign(node.style, value);
      else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
      else if (value !== undefined && value !== null) node.setAttribute(key, String(value));
    }
    for (const child of Array.isArray(children) ? children : [children]) {
      if (child !== null && child !== undefined) node.append(child.nodeType ? child : document.createTextNode(String(child)));
    }
    return node;
  }
  const button = (text, handler, className = 'button', extra = {}) => el('button', { class: className, type: 'button', text, onclick: handler, ...extra });
  // 头像图标走内联 SVG（与主题开关同一套 .glyph 描边），createElement 造不出 SVG 节点；
  // SVG_NS 复用下方会话树图形里的那一份。
  function glyph(shapes, className = 'glyph') {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', className);
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    for (const [tag, attrs] of shapes) {
      const node = document.createElementNS(SVG_NS, tag);
      for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
      svg.append(node);
    }
    return svg;
  }
  const ROLE_GLYPHS = {
    user: [['circle', { cx: 12, cy: 7.5, r: 3.5 }], ['path', { d: 'M5 20a7 7 0 0 1 14 0' }]],
    assistant: [['path', { d: 'M12 4.5v15M5.5 8.25l13 7.5M18.5 8.25l-13 7.5' }]],
  };
  const escapeHTML = value => String(value).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const short = (text, length = 80) => String(text || '').replace(/\s+/g, ' ').trim().slice(0, length) || '(空消息)';
  const phaseText = { idle: '就绪', waiting: '等待模型…', thinking: '思考中…', answering: '回答中…' };

  // ---- 夜间模式 ----------------------------------------------------------
  // 纯前端本地视觉状态：不进 /api/state、不写会话文件、不影响任何共享状态。
  // 首帧主题由 index.html 的内联脚本确定，这里只负责切换、记忆与跨标签同步。
  const THEME_KEY = 'chatcli.theme';
  const THEME_SWITCH_MS = 380; // 350ms 过渡 + 缓冲，与 app.css 的 .theme-switching 一致
  const darkMedia = globalThis.matchMedia('(prefers-color-scheme: dark)');
  let themeTimer = null;

  function readStoredTheme() {
    try {
      const value = localStorage.getItem(THEME_KEY);
      return value === 'dark' || value === 'light' ? value : null;
    } catch { return null; }
  }
  const isDark = () => document.documentElement.dataset.theme === 'dark';
  function syncThemeButton() {
    const dark = isDark();
    const label = dark ? '切换到日间模式' : '切换到夜间模式';
    ui.theme.setAttribute('aria-checked', String(dark));
    ui.theme.setAttribute('aria-label', label);
    ui.theme.title = label;
  }
  function applyTheme(next, { animate = true } = {}) {
    const root = document.documentElement;
    if (isDark() === (next === 'dark')) return;
    clearTimeout(themeTimer);
    // 先挂过渡类再改主题：两次修改在同一次样式重算里生效，浏览器会按新值过渡。
    if (animate) root.classList.add('theme-switching');
    root.dataset.theme = next;
    syncThemeButton();
    if (!animate) return;
    themeTimer = setTimeout(() => root.classList.remove('theme-switching'), THEME_SWITCH_MS);
  }

  function toast(message, level = 'info', timeout = 4600) {
    if (!message) return;
    const item = el('div', { class: `toast ${level}`, text: message });
    ui.toasts.append(item);
    setTimeout(() => item.remove(), timeout);
  }
  function setConnection(online, text) {
    ui.connection.textContent = text;
    ui.connectionDot.classList.toggle('online', online);
    ui.connectionDot.classList.toggle('offline', !online && text === '已断开');
  }
  function updateBusy() {
    const busy = Boolean(state?.generation?.active);
    ui.send.disabled = busy || actionPending;
    ui.interrupt.classList.toggle('hidden', !busy);
    ui.input.placeholder = busy ? '正在生成回复；可以先写草稿，或中断本轮…' : '发送消息，或输入 / 使用命令…';
    for (const id of ['new-session', 'clone-session', 'show-tree', 'show-edit', 'show-presets', 'thinking-toggle', 'reasoning-toggle']) {
      $(id).disabled = busy || actionPending;
    }
    ui.generation.textContent = state?.generation?.cancel_requested ? '正在中断…' : phaseText[state?.generation?.phase] || '就绪';
    document.title = `${busy ? '● ' : ''}${state ? `ChatCLI · ${state.settings.model}` : 'ChatCLI'}`;
  }

  // ---- 转录区滚动跟随 -----------------------------------------------------
  // 和 TUI 的 follow 同一个模型：只有用户贴着底部时才跟随新内容，上翻后停止，
  // 直到自己滚回底部。不能拿“距底多少像素”逐帧猜——流式输出每个 token 都在
  // 长高，任何宽容阈值都会把用户的一次上滚反复抹平（表现为滚不动）。
  const TAIL_GAP = 4;
  let stickToBottom = true;
  let lastScrollTop = ui.transcript.scrollTop;

  const transcriptGap = () => {
    const box = ui.transcript;
    return box.scrollHeight - box.scrollTop - box.clientHeight;
  };
  function scrollToTail() {
    ui.transcript.scrollTop = ui.transcript.scrollHeight;
    lastScrollTop = ui.transcript.scrollTop;
  }
  // 内容增长只改 scrollHeight、不改 scrollTop，所以“scrollTop 变小”可靠地等于
  // 用户往上滚：滚轮、触控板、拖滚动条、PageUp / Home 全覆盖。
  // 值没变的事件是我们在改（吸底 / 重绘后恢复位置），不代表用户意图，直接忽略——
  // 否则重绘时内容变短导致的 scrollTop 钳位会被误当成“回到最底”而重新开启跟随。
  ui.transcript.addEventListener('scroll', () => {
    const top = ui.transcript.scrollTop;
    if (top === lastScrollTop) return;
    if (top < lastScrollTop - 1) stickToBottom = false;
    else if (transcriptGap() <= TAIL_GAP) stickToBottom = true;
    lastScrollTop = top;
  }, { passive: true });
  // 输入框长高（多行草稿）会压低转录区：贴底时补一次钉底，否则尾行会被压掉。
  if (globalThis.ResizeObserver) {
    new ResizeObserver(() => { if (stickToBottom) scrollToTail(); }).observe(ui.transcript);
  }

  function renderHeader() {
    if (!state) return;
    const { session: s, settings: p } = state;
    ui.title.textContent = s.id ? `会话 ${s.id}` : '新会话';
    ui.saved.textContent = s.saved ? '已保存' : '尚未保存';
    ui.model.textContent = p.model;
    ui.model.title = `${p.preset} · ${p.provider}`;
    ui.preset.textContent = p.preset.replace(/\.json$/i, '');
    ui.branch.textContent = s.leaf ? `活动分支 · #${s.leaf}` : '空起点';
    ui.context.textContent = `${s.context_count} 条 / ${s.context_chars} 字`;
    ui.count.textContent = s.branch_count;
    ui.version.textContent = `v${state.version}`;
    ui.thinking.setAttribute('aria-checked', String(p.thinking));
    ui.reasoning.setAttribute('aria-checked', String(p.show_reasoning));
    if (ui.listenNote && state.web) {
      // 侧栏说明服务实际暴露范围：绑到 0.0.0.0 时不能再写“仅监听本机”。
      const { host, loopback, wildcard } = state.web;
      if (wildcard) ui.listenNote.textContent = '监听所有网卡';
      else if (loopback) ui.listenNote.textContent = '仅监听本机';
      else ui.listenNote.textContent = `监听 ${host}`;
    }
    updateBusy();
  }

  // 思考块自己实现折叠：<details> 的原生展开无法过渡，而且展开后只有 summary 一行是响应区。
  const reasoningLabel = text => `· 思考过程 ${text.length} 字`;

  function reasoningNode(text, key, expanded) {
    const root = el('div', { class: 'reasoning', dataset: { expanded: String(expanded) } });
    const head = el('button', {
      class: 'reasoning-head', type: 'button', 'aria-expanded': String(expanded),
      'aria-controls': key ? `reasoning-${key}` : null,
    }, [el('span', { class: 'reasoning-label', text: reasoningLabel(text) })]);
    const body = el('div', { class: 'reasoning-body', id: key ? `reasoning-${key}` : null }, [
      el('div', {}, [el('div', { class: 'reasoning-text', text })]),
    ]);
    root.append(el('span', { class: 'reasoning-rule', 'aria-hidden': 'true' }), head, body);
    root.addEventListener('click', event => {
      // 整块都是响应区；正在拖选文字或双击选词时不切换，避免误收起。
      if (event.detail > 1) return;
      if (String(globalThis.getSelection?.()?.toString() || '').trim()) return;
      const next = root.dataset.expanded !== 'true';
      root.dataset.expanded = String(next);
      head.setAttribute('aria-expanded', String(next));
      if (!key) return;
      if (next) expandedReasoning.add(key);
      else expandedReasoning.delete(key);
    });
    return root;
  }

  function messageNode(message, isStreaming = false) {
    const role = message.role || 'assistant';
    const main = el('div', { class: 'message-main' });
    const label = el('div', { class: 'message-label' }, [role === 'user' ? '你' : '助手']);
    if (message.id) label.append(el('span', { class: 'node-id', text: `#${message.id}` }));
    if (isStreaming) label.append(el('span', { class: 'badge', text: phaseText[state.generation.phase] || '生成中' }));
    main.append(label);
    const reasoning = isStreaming ? state.generation.reasoning : message.reasoning;
    if (reasoning && state.settings.show_reasoning) {
      const reasoningKey = message.id ? String(message.id) : '';
      main.append(reasoningNode(reasoning, reasoningKey, isStreaming || expandedReasoning.has(reasoningKey)));
    }
    const content = isStreaming ? state.generation.content : message.content;
    main.append(el('div', {
      class: `message-content${isStreaming ? ' streaming-cursor' : ''}`,
      text: content || (isStreaming ? (reasoning ? '' : '等待回复…') : '（空，未进入上下文）'),
    }));
    if (message.status === 'interrupted') main.append(el('div', { class: 'interrupted-note', text: '本轮已中断并回退；记录仅保留在会话树中。' }));
    const stats = isStreaming ? '' : message.stats;
    const tools = el('div', { class: 'message-tools' });
    if (message.id && !isStreaming && !state.generation.active) {
      if (role === 'user') tools.append(button('重新发送', () => branchPrefill(message.id), ''));
      tools.append(button('编辑', () => beginEdit(message.id), ''));
      tools.append(button('复制', () => copyText(message.content), ''));
    }
    main.append(el('div', { class: 'message-footer' }, [el('span', { class: 'message-stats', text: stats || '' }), tools]));
    return el('article', { class: `message ${role}`, dataset: { messageId: message.id || 'streaming' } }, [
      el('div', { class: 'message-role' }, [glyph(ROLE_GLYPHS[role === 'user' ? 'user' : 'assistant'])]), main,
    ]);
  }

  function renderTranscript() {
    if (!state) return;
    const old = ui.transcript;
    const oldTop = old.scrollTop;
    const previousSession = old.dataset.session || '';
    if (previousSession && previousSession !== state.session.id) expandedReasoning.clear();
    // 跟随与否完全由 stickToBottom（等价 TUI 的 follow）决定：重绘后恢复用户的位置，
    // 不拿几何距离重新猜——内容变短时的钳位会让“距底距离”变成 0，一猜就会跳底。
    // 首次渲染和切会话仍然直接到底部。
    const followBottom = !old.dataset.rendered || previousSession !== state.session.id || stickToBottom;
    const wrapper = el('div', { class: 'transcript-inner' });
    if (!state.session.entries.length && !state.generation.active) {
      if (ui.welcome) {
        wrapper.append(ui.welcome);
        ui.welcome.classList.remove('hidden');
      }
    } else {
      for (const entry of state.session.entries) {
        if (entry.role === 'error') wrapper.append(el('div', { class: 'error-message', text: `[错误] ${entry.content}` }));
        else wrapper.append(messageNode(entry));
      }
      if (state.generation.active && state.session.entries.at(-1)?.role === 'user') {
        wrapper.append(messageNode({ role: 'assistant', id: null }, true));
      }
    }
    ui.transcript.replaceChildren(wrapper);
    ui.transcript.dataset.rendered = '1';
    ui.transcript.dataset.session = state.session.id;
    stickToBottom = followBottom;
    if (followBottom) scrollToTail();
    else {
      ui.transcript.scrollTop = oldTop;
      lastScrollTop = ui.transcript.scrollTop;
    }
    // 字体、图片、折叠思考块可能在下一帧改变高度，贴底时再钉一次。
    requestAnimationFrame(() => {
      if (stickToBottom) scrollToTail();
    });
    renderLocal();
  }

  function renderLocal() {
    if (!state) return;
    const local = state.local;
    ui.local.replaceChildren();
    if (local.branch_pending) {
      ui.local.append(el('span', { text: `待分叉：发送本条消息将从 ${local.pending_parent ? `#${local.pending_parent}` : '空起点'} 创建新分支。` }));
      ui.local.append(button('离开重新发送模式', () => leaveResendMode(), ''));
      ui.local.classList.remove('hidden');
    } else ui.local.classList.add('hidden');
    if (local.edit && !editing) editing = { ...local.edit };
    if (local.edit && modalKind === 'edit-message') renderEditModal();
    if (local.prefill && !ui.input.value) {
      ui.input.value = local.prefill;
      resizeInput();
    }
  }

  async function api(path, options = {}) {
    const response = await fetch(path, { cache: 'no-store', ...options });
    let data;
    try { data = await response.json(); } catch { data = { ok: false, message: `HTTP ${response.status}` }; }
    return { response, data };
  }

  async function loadState({ newClient = false, sessions = false, render = true } = {}) {
    const params = new URLSearchParams({ client_id: clientId || '' });
    if (newClient || !clientId) params.set('new_client', '1');
    if (sessions) params.set('include_sessions', '1');
    const { response, data } = await api(`/api/state?${params}`);
    if (!response.ok) {
      if (response.status === 400 && !newClient) return loadState({ newClient: true });
      throw new Error(data.message || '无法读取会话状态');
    }
    clientId = data.client_id;
    sessionStorage.setItem('chatcli.client_id', clientId);
    state = data;
    if (state.generation.active) {
      if (!streaming || !state.session.entries.some(e => e.id === streamedEntry)) {
        streaming = { reasoning: state.generation.reasoning, content: state.generation.content };
        streamedEntry = state.session.entries.at(-1)?.id;
      } else {
        state.generation.reasoning = streaming.reasoning;
        state.generation.content = streaming.content;
      }
    } else { streaming = null; streamedEntry = null; }
    if (render) { renderHeader(); renderTranscript(); }
    return data;
  }

  let syncTimer = null;
  async function sync({ rebuild = true, sessions = false } = {}) {
    if (syncing) return;
    syncing = true;
    clearTimeout(syncTimer);
    try {
      await loadState({ sessions, render: rebuild });
      if (!rebuild) renderHeader();
      setConnection(true, '已连接');
    } catch (error) {
      setConnection(false, '已断开');
      toast(error.message, 'error');
    } finally { syncing = false; }
  }
  function scheduleSync(delay = 20) {
    clearTimeout(syncTimer);
    syncTimer = setTimeout(() => sync(), delay);
  }

  async function action(name, payload = {}, options = {}) {
    if (actionPending && !options.background) return null;
    if (!options.background) actionPending = true;
    updateBusy();
    const opId = operationId();
    let settled = false;
    let settle;
    const outcome = new Promise(resolve => {
      settle = data => {
        if (settled) return;
        settled = true;
        const entry = pendingActions.get(opId);
        if (entry) clearTimeout(entry.timer);
        pendingActions.delete(opId);
        resolve(data);
      };
    });
    // 动作在主线程执行，真正结果经 SSE 回来；HTTP 202 只是受理回执。
    const timer = setTimeout(() => settle({
      ok: false, status: 504, kind: 'timeout',
      message: '操作结果未送达；页面状态可能已变化，请刷新后确认。',
    }), 10000);
    pendingActions.set(opId, { settle, timer, name });
    try {
      const { response, data } = await api('/api/actions', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ client_id: clientId, action: name, operation_id: opId, payload }),
      });
      if (!response.ok || !data.ok || data.kind !== 'accepted') {
        // 忙冲突/版本过期等立即拒绝，或服务端同步执行时的兜底回包。
        settle(data);
      }
      const result = await outcome;
      if (!result || !result.ok) {
        if (result) {
          toast(result.message || '操作未执行', result.status === 409 ? 'warning' : 'error');
          if (result.kind === 'stale') { closeModal(); await sync(); }
          if (result.kind === 'timeout') await sync();
        }
        return null;
      }
      await handleResult(name, result);
      if (!['send', 'edit_preview', 'interrupt', 'branch_prefill', 'edit_begin'].includes(name)) scheduleSync(70);
      return result;
    } catch (error) {
      settle(null);
      toast(`无法提交操作：${error.message}。页面不会自动重试发送。`, 'error');
      return null;
    } finally {
      if (!options.background) actionPending = false;
      updateBusy();
    }
  }

  async function handleResult(name, data) {
    if (data.kind === 'query') {
      if (data.query === 'system') showSystemModal(data.text);
      else showQuery(data.text);
    }
    else if (data.kind === 'panel') {
      if (data.panel === 'resume') showResume(data.sessions || []);
      else if (data.panel === 'preset') showPresets();
      else if (data.panel === 'prompt') showPrompts();
      else if (data.panel === 'tree') showTree('switch');
      else if (data.panel === 'edit') showTree('edit');
    } else if (data.kind === 'local_context') {
      await sync();
      if (data.prefill !== undefined) {
        ui.input.value = data.prefill;
        resizeInput();
        ui.input.focus();
      }
      if (data.edit) { editing = { ...data.edit }; showEditModal(); }
      if (data.prompt_edit) { promptEditing = { ...data.prompt_edit }; showPromptEditModal(); }
    } else if (data.kind === 'export') toast(data.message, 'info', 8000);
    else if (data.kind === 'process_exit') { setConnection(false, '进程已退出'); closeModal(); }
    else if (name !== 'edit_preview' && data.message && !['message_started', 'accepted', 'branch_replaced', 'settings_changed', 'session_replaced', 'edit_committed', 'prompt_edit_committed'].includes(data.kind)) {
      toast(data.message);
    }
  }

  function connectEvents() {
    source?.close();
    // EventSource 原生发送 Last-Event-ID；没有初始 ID 时服务端要求快照。
    source = new EventSource(`/api/events?client_id=${encodeURIComponent(clientId)}`);
    source.onopen = () => { setConnection(true, '已连接'); };
    source.onerror = () => { setConnection(false, '正在重连…'); };
    const rebuildTypes = ['session_replaced', 'branch_replaced', 'settings_changed', 'message_finished', 'generation_status'];
    for (const type of rebuildTypes) source.addEventListener(type, () => scheduleSync());
    source.addEventListener('message_started', event => {
      const data = JSON.parse(event.data);
      streaming = { reasoning: '', content: '' };
      streamedEntry = data.entry.id;
      scheduleSync(0);
    });
    source.addEventListener('message_delta', event => {
      if (!state || !state.generation.active) return;
      const data = JSON.parse(event.data);
      if (!streaming) { streaming = { reasoning: state.generation.reasoning || '', content: state.generation.content || '' }; streamedEntry = state.session.entries.at(-1)?.id; }
      streaming[data.field] += data.delta;
      state.generation[data.field] = streaming[data.field];
      state.generation.phase = data.field === 'content' ? 'answering' : (state.generation.phase === 'waiting' ? 'thinking' : state.generation.phase);
      // 增量直接改自己的节点，避免每个 token 重放整个会话树。
      let node = ui.transcript.querySelector('[data-message-id="streaming"]');
      if (!node) { renderTranscript(); return; }
      const content = node.querySelector('.message-content');
      content.textContent = streaming.content || (streaming.reasoning ? '' : '等待回复…');
      const reasoning = node.querySelector('.reasoning');
      if (streaming.reasoning && state.settings.show_reasoning) {
        if (!reasoning) { renderTranscript(); return; }
        // 只更新内容，不强制展开：用户流式过程中手动收起后不会被下一段增量重新顶开。
        reasoning.querySelector('.reasoning-label').textContent = reasoningLabel(streaming.reasoning);
        reasoning.querySelector('.reasoning-text').textContent = streaming.reasoning;
      }
      if (stickToBottom) scrollToTail();
      updateBusy();
    });
    source.addEventListener('operation_result', event => {
      const data = JSON.parse(event.data);
      const pending = pendingActions.get(data.operation_id);
      if (pending && data.client_id === clientId) {
        // 只把结果交还给发起它的标签页；其他标签页只同步共享状态。
        pending.settle(data);
        return;
      }
      if (data.shared) scheduleSync();
      if (data.client_id !== clientId && ['error', 'busy', 'stale'].includes(data.kind)) toast(data.message, 'warning');
    });
    source.addEventListener('notice', event => {
      const data = JSON.parse(event.data);
      if (data.client_id === null || data.client_id === clientId) toast(data.message, data.level);
    });
    for (const type of ['snapshot_required', 'resync_required']) source.addEventListener(type, () => sync());
    source.addEventListener('process_exit', () => { setConnection(false, '进程已退出'); source.close(); toast('应用已退出，可以关闭此页面。'); });
    source.addEventListener('web_server_stopped', () => { setConnection(false, '已断开'); source.close(); toast('Web 服务已停止，请在终端查看状态。', 'warning', 9000); });
  }

  function openModal(title, kind) {
    modalKind = kind;
    ui.modalTitle.textContent = title;
    ui.modalBody.replaceChildren();
    ui.modalBody.className = 'modal-body';
    ui.modalFooter.replaceChildren();
    ui.modalFooter.classList.add('hidden');
    ui.backdrop.classList.remove('hidden');
    document.body.style.overflow = 'hidden';
    $('modal-close').focus();
  }
  function closeModal() {
    ui.backdrop.classList.add('hidden');
    modalKind = null;
    document.body.style.overflow = '';
  }
  function showQuery(text) {
    ui.queryContent.textContent = text || '(无内容)';
    ui.query.classList.remove('hidden');
  }
  function copyText(text) {
    const value = text || '';
    // 非安全上下文没有 navigator.clipboard，退回隐藏 textarea + execCommand。
    const legacyCopy = () => {
      const area = el('textarea', { class: 'clipboard-shim', readonly: '', 'aria-hidden': 'true' });
      area.value = value;
      document.body.append(area);
      area.select();
      const copied = document.execCommand?.('copy');
      area.remove();
      return copied;
    };
    const write = navigator.clipboard?.writeText
      ? navigator.clipboard.writeText(value)
      : Promise.resolve(legacyCopy()).then(copied => { if (!copied) throw new Error('clipboard unavailable'); });
    write.then(() => toast('已复制消息正文')).catch(() => toast('浏览器未允许写入剪贴板', 'warning'));
  }

  async function showResume(items = null) {
    openModal('恢复一段对话', 'resume');
    if (!items) {
      const { response, data } = await api('/api/sessions');
      if (!response.ok) { toast(data.message, 'error'); return; }
      items = data.sessions;
    }
    if (!items.length) { ui.modalBody.append(el('div', { class: 'empty-state', text: '还没有已保存的会话。发送第一条消息后，这里就会出现记录。' })); return; }
    for (const session of items) {
      ui.modalBody.append(el('div', { class: 'list-row' }, [
        el('div', { class: 'list-row-main' }, [
          el('div', { class: 'list-row-title' }, [el('strong', { text: short(session.preview || '新会话', 42) }), session.current ? el('span', { class: 'current-badge', text: '当前' }) : null]),
          el('div', { class: 'list-row-sub', text: `${session.id} · ${session.messages} 条消息 · ${session.file}` }),
        ]),
        el('div', { class: 'list-row-meta', text: session.modified.replace('T', ' ').slice(0, 16) }),
        button('恢复', async () => { closeModal(); await action('resume', { session: session.id }); }, 'button small'),
      ]));
    }
  }

  function showPresets() {
    if (!state) return;
    openModal('模型与生成参数', 'preset');
    const grid = el('div', { class: 'preset-grid' });
    for (const preset of state.settings.presets) {
      grid.append(el('button', {
        type: 'button', class: `preset-row${preset.name === state.settings.preset ? ' selected' : ''}`,
        disabled: !preset.valid || state.generation.active ? '' : null,
        onclick: async () => { closeModal(); await action('preset', { name: preset.name }); },
      }, [
        el('span', { class: 'preset-name', text: preset.name }),
        el('span', { class: 'preset-model', text: preset.valid ? preset.model : preset.error }),
        el('span', { class: 'preset-provider', text: preset.valid ? preset.provider : '无效' }),
      ]));
    }
    const p = state.settings;
    const values = el('dl', { class: 'params-grid' });
    const add = (label, value) => values.append(el('dt', { text: label }), el('dd', { text: value }));
    values.append(el('div', { class: 'params-section', text: '当前配置' }));
    add('模型', p.model); add('Base URL', p.base_url || '(空)'); add('API key', p.api_key_set ? '已设置（密钥不会发送到网页）' : '(空)');
    add('max_tokens', p.max_tokens);
    add('思考配置', Object.entries(p.thinking_config).map(([key, value]) => `${key}=${value === null ? '不干预' : value}`).join(' · '));
    values.append(el('div', { class: 'params-section', text: '采样参数' }));
    for (const [name, value] of Object.entries(p.sampling)) add(name, `${value}${p.sampling_sent.includes(name) ? '' : '（provider 不发送）'}`);
    ui.modalBody.append(el('p', { class: 'modal-description', text: '预设文件只保存在服务端 presets/ 目录。网页只能切换，不会暴露或编辑密钥。' }), grid, values);
  }

  // ---- 会话树泳道图 --------------------------------------------------------
  //
  // 列 = 「分叉嵌套深度」，由树**静态**决定，不随渲染流动：
  //   · 不分叉时孩子沿用父节点那一列，主干在单链上永远是同一条竖线；
  //   · 分叉时最后一个孩子（id 最新的一条分支）接着主干，其余孩子依次占右边各列；
  //   · 分支在它的最后一个节点（叶子）上就结束，**不会汇流回主线**——树没有 merge。
  //
  // 列号不是算出来的（`父列 + 1 + 序号` 会与祖先的贯穿列撞车），而是**按生命周期分配**：
  // 一条分支从分叉点到叶子独占一列，分配时取「大于父列且未被占用」的最小空闲列；
  // 占用集合 = 祖先列 + 还没轮到的兄弟分支的列（即下面每行的 gutters）。分支结束后
  // 列自动释放，后面的分支可以复用，所以树不会越画越宽。
  //
  // 连线画法直接用 vscode Source Control Graph 的实现（`scmHistory.ts` 的
  // `renderSCMHistoryItemGraph`）：分叉画在**父节点那一行**——从圆心水平到目标车道
  // 左沿，再用一段半径 = 一列宽的四分之一圆兜下去，然后竖着走到底（代码里的 `-- Draw -\`）；
  // 分支自己那几行只是接着竖线往下走。
  // 还有一个 git 图里没有的东西：树按前序渲染，“还没轮到的兄弟分支”的车道必须一直
  // 吊着（gutters），否则轮到时线会从半空开始。
  //
  // 行宽按该行最右的列算，所以文字左界随层级变化（同 vscode：缩进只看这一行占几列）。
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const GRAPH = {
    width: 13,   // 一列宽；列 c 的中心在 x = width*(c+1)，2px 描边正好落在整像素
    radius: 5,   // 普通节点 r=radius+1，当前节点外圈 r=radius+3、内圈 r=2 挖空成空心环
  };

  // 行高只认 CSS 的 --tree-row-h：SVG 高度、圆心 cy、分叉弧全按它算，两处不能各写一份。
  const treeRowHeight = () => parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--tree-row-h')) || 34;

  function graphRows(nodes) {
    const byId = new Map(nodes.map(node => [node.id, node]));
    const children = new Map();
    const roots = [];
    const hasSyntheticRoot = byId.has('0');
    for (const node of nodes) {
      if (node.id === '0') { roots.push(node); continue; }
      let parent = node.parent_id;
      if (!parent || !byId.has(parent)) parent = hasSyntheticRoot ? '0' : null;
      if (parent === null) roots.push(node);
      else {
        if (!children.has(parent)) children.set(parent, []);
        children.get(parent).push(node);
      }
    }
    // 前序 DFS 必须和后端 _tree() 一致（孩子按 id 升序）；入参就是这个顺序，
    // 所以 children 里按到达顺序 push，不再排序。
    // parentId 是规范化后的父指针（缺失/悬空的记录都挂到了 "0"），hover 走父链
    // 时直接用它，不用在前端再抄一遍“父节点不存在怎么办”的规则。
    const rows = [];
    const stack = roots
      .map(node => ({ node, column: 0, gutters: [], extent: 0, root: true, parentId: null }))
      .reverse();
    while (stack.length) {
      const frame = stack.pop();
      const kids = children.get(frame.node.id) || [];
      // 自己算有没有孩子，不用后端给的 children 计数：父节点不存在的记录会被
      // 挂到 "0" 下，两边对不上时下半段线会断掉。
      frame.continues = kids.length > 0;

      // 给孩子分列：最后一个接着本行的列，其余按顺序取右边最小的空闲列。
      // used 里的都是“当下被占着”的列：本行的列、祖先留下的贯穿列、
      // 以及这一批里先分出去的孩子；不这样做就会把新分支画到别人的列上。
      const used = new Set(frame.gutters);
      used.add(frame.column);
      const columns = kids.map((kid, index) => {
        if (index === kids.length - 1) return frame.column;
        let column = frame.column + 1;
        while (used.has(column)) column += 1;
        used.add(column);
        return column;
      });
      frame.forks = columns.slice(0, kids.length - 1);   // 除最后一个孩子外，每个挂一条分叉
      for (const column of frame.forks) frame.extent = Math.max(frame.extent, column);
      frame.extent = Math.max(frame.extent, frame.column);
      rows.push(frame);

      for (let index = kids.length - 1; index >= 0; index -= 1) {
        const gutters = new Set(frame.gutters);
        if (index < kids.length - 1) {
          // 主干那一列要穿过这整棵分支，否则最后那个孩子接不上父节点
          gutters.add(frame.column);
          // 还没轮到的兄弟分支：它们那几列也得一直吊着
          for (let later = index + 1; later < kids.length; later += 1) gutters.add(columns[later]);
        }
        let extent = columns[index];
        for (const gutter of gutters) extent = Math.max(extent, gutter);
        stack.push({ node: kids[index], column: columns[index], gutters: [...gutters], extent, parentId: frame.node.id });
      }
    }
    return rows;
  }

  function graphSvg(row, height) {
    const { width: lane, radius: R } = GRAPH;
    const half = height / 2;
    const at = column => lane * (column + 1);
    // 右边多留一列：圆点外圈与分叉弧都要向右探出最多 9px
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', 'tree-graph');
    svg.setAttribute('width', String(lane * (row.extent + 2)));
    svg.setAttribute('height', String(height));
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    const path = d => {
      const node = document.createElementNS(SVG_NS, 'path');
      node.setAttribute('d', d);
      svg.append(node);
    };

    // 1. 祖先列上还在等兄弟的竖线：贯穿整行
    for (const column of row.gutters) path(`M ${at(column)} 0 V ${height}`);

    // 2. 分叉：每个挂到右边的孩子一条，完全照 vscode 的 `-- Draw -\`：
    //    从圆心水平到目标车道左沿，四分之一圆（半径 = 一列宽）兜下去，再竖着走到底。
    for (const column of row.forks) {
      const target = at(column);
      path(
        `M ${target - lane} ${half} ` +
        `A ${lane} ${lane} 0 0 1 ${target} ${half + lane} ` +
        `V ${height} ` +
        `M ${target - lane} ${half} H ${at(row.column)}`
      );
    }

    // 3. 上半段：接到上一行（根节点没有上半段）
    if (!row.root) path(`M ${at(row.column)} 0 V ${half}`);

    // 4. 下半段：有孩子才往下接（叶子就停在圆点上）
    if (row.continues) path(`M ${at(row.column)} ${half} V ${height}`);

    // 5. 圆点最后画，压住穿过它的线。当前节点 = 外圈实心 + 内圈挖空；内圈的
    //    颜色与填充由 CSS 按行底色给，hover 时填实成实心大圆点。
    const circle = (radius, strokeWidth) => {
      const node = document.createElementNS(SVG_NS, 'circle');
      node.setAttribute('cx', String(at(row.column)));
      node.setAttribute('cy', String(half));
      node.setAttribute('r', String(radius));
      node.style.strokeWidth = `${strokeWidth}px`;
      svg.append(node);
    };
    if (row.node.current) {
      circle(R + 3, 2);
      circle(2, R - 1);
    } else {
      circle(R + 1, 2);
    }
    return svg;
  }

  const TREE_COPY = {
    switch: '选择 assistant 或空起点直接切换；选择 user 将预填原文，并在下次发送时从其父节点分叉',
    edit: '点击可编辑的消息预填原文；提交后创建新分支，原消息与其后代都会保留。',
  };
  const TREE_LABEL = { switch: '切换模式', edit: '编辑模式' };

  // 模式决定点击语义：切换模式沿用原按钮规则，编辑模式只接受可编辑消息。
  function treeAction(node) {
    if (treeMode === 'edit') return node.editable ? () => beginEdit(node.id) : null;
    if (node.role === 'root') return () => selectBranch('0');
    if (node.role === 'user') return () => branchPrefill(node.id);
    if (node.role === 'error') return null;
    return () => selectBranch(node.id);
  }

  function treeActionTitle(node) {
    if (treeMode === 'edit') return '编辑此消息并创建新分支';
    if (node.role === 'root') return '切换到此起点';
    if (node.role === 'user') return '切换到此用户消息的父节点，并预填原文';
    return '切换到此分支';
  }

  function showTree(mode = 'switch', focusMode = false) {
    if (!state) return;
    // 切换模式只重绘同一棵树：记住列表滚动位置，避免跳回顶部。
    const previous = ui.modalBody.querySelector('.tree-scroll');
    const scrollTop = previous ? previous.scrollTop : 0;
    treeMode = mode === 'edit' ? 'edit' : 'switch';
    openModal('会话树', treeMode === 'edit' ? 'edit-picker' : 'tree');
    ui.modalBody.classList.add('tree-layout');
    const modeButton = (value, text) => el('button', {
      type: 'button', class: `tree-mode${treeMode === value ? ' selected' : ''}`,
      'aria-pressed': String(treeMode === value), dataset: { mode: value }, text,
      onclick: () => { if (treeMode !== value) showTree(value, true); },
    });
    // 模式条固定，不随节点列表滚动；文案随模式切换。
    const head = el('div', { class: 'tree-panel-head' }, [
      el('p', { class: 'tree-panel-copy' }, [
        el('span', { class: 'live-dot' }),
        el('span', { class: 'tree-mode-label', text: TREE_LABEL[treeMode] }),
        el('span', { class: 'meta-separator', text: '/' }),
        el('span', { class: 'tree-panel-text', text: TREE_COPY[treeMode] }),
      ]),
      el('div', { class: 'tree-mode-group' }, [modeButton('switch', '切换'), modeButton('edit', '编辑')]),
    ]);
    const list = el('div', { class: 'tree-list' });
    const rowHeight = treeRowHeight();
    // 行没有常驻高亮：hover 一行的响应区时，把它所有的祖先（切过去后会被显示的
    // 消息）按原来的活跃分支底色点亮，行自己的 hover 底色用深一级的 --accent-soft。
    // 两个高亮是同一个交互，所以只有能响应 hover 的行才走这条链——不可操作的节点
    // （error 行、编辑模式下不可编辑的行）没有指针目标，也就不点亮父链。
    const rowById = new Map();
    let pathRows = [];
    function clearPath() {
      for (const row of pathRows) row.classList.remove('path');
      pathRows = [];
    }
    function paintPath(nodeId) {
      clearPath();
      const seen = new Set([nodeId]);
      let parentId = rowById.get(nodeId)?.dataset.parentId;
      while (parentId && parentId !== '0' && !seen.has(parentId)) {
        seen.add(parentId);
        const row = rowById.get(parentId);
        if (!row) break;
        row.classList.add('path');
        pathRows.push(row);
        parentId = row.dataset.parentId;
      }
    }
    for (const frame of graphRows(state.session.tree)) {
      const node = frame.node;
      const action = treeAction(node);
      // 整行就是响应区：无描边，所有层级与根行左对齐，缩进只由泳道图宽度体现。
      const row = el(action ? 'button' : 'div', {
        type: action ? 'button' : null,
        class: `tree-row${action ? ' clickable' : ' disabled'}${node.current ? ' current' : ''}`,
        title: action ? treeActionTitle(node) : null,
        'aria-disabled': action ? null : 'true',
        onclick: action,
        dataset: { nodeId: node.id, parentId: frame.parentId ?? '' },
        // 键盘走到同一行时也要高亮同一串祖先，所以 focus 跟 hover 绑同一套。
        ...(action ? {
          onmouseenter: () => paintPath(node.id),
          onmouseleave: clearPath,
          onfocus: () => paintPath(node.id),
          onblur: clearPath,
        } : {}),
      }, [
        graphSvg(frame, rowHeight),
        el('span', { class: 'tree-content' }, [
          el('span', { class: 'tree-role', text: `#${node.id} ${node.role}` }),
          el('span', { class: 'tree-preview', title: node.content || '', text: short(node.content) }),
        ]),
      ]);
      rowById.set(node.id, row);
      list.append(row);
    }
    // 指针离开列表兜底；滚轮/触控板滚动会换掉指针下面的行，而 mouseenter 不一定
    // 重发，所以滚动后按 :hover 重新对一次，别让父链停在滚走的那一行上。
    list.addEventListener('mouseleave', clearPath);
    const scroll = el('div', { class: 'tree-scroll' }, [list]);
    scroll.addEventListener('scroll', () => {
      const hovered = list.querySelector('.tree-row.clickable:hover');
      if (hovered) paintPath(hovered.dataset.nodeId);
      else clearPath();
    });
    ui.modalBody.append(head, scroll);
    if (focusMode) head.querySelector(`.tree-mode[data-mode="${treeMode}"]`)?.focus();
    requestAnimationFrame(() => { scroll.scrollTop = scrollTop; });
  }

  async function selectBranch(nodeId) {
    const result = await action('branch_select', { node_id: nodeId, base_version: state.version });
    if (result) { closeModal(); await sync(); }
  }
  async function branchPrefill(nodeId) {
    const result = await action('branch_prefill', { node_id: nodeId, base_version: state.version });
    if (result) { closeModal(); ui.input.value = result.prefill || ''; ui.input.focus(); resizeInput(); await sync(); }
  }
  async function leaveResendMode() {
    // 先等服务端确认退出待分叉，再清空草稿：取消失败（忙/版本冲突）时输入框必须原样保留。
    const result = await action('branch_cancel');
    if (!result) return;
    ui.input.value = '';
    hideSuggestions();
    resizeInput();
    ui.input.focus();
  }
  async function beginEdit(nodeId) {
    const result = await action('edit_begin', { node_id: nodeId, base_version: state.version });
    if (result?.edit) { editing = { ...result.edit }; showEditModal(); }
  }
  function showEditModal() {
    openModal(`编辑 ${editing.role === 'user' ? '用户' : '助手'}消息 #${editing.entry_id}`, 'edit-message');
    renderEditModal();
  }
  function renderEditModal() {
    if (!editing) return;
    ui.modalBody.replaceChildren(
      el('p', { class: 'modal-description', text: '这会创建原消息的新副本，并复制它的整个后代子树；原始分支不会被覆盖。预览分支基于打开编辑时的共享版本。' }),
      el('label', { class: 'field-label', text: '消息正文' }),
      el('textarea', { class: 'field-textarea', id: 'edit-text', text: editing.text }),
      el('p', { class: 'field-note', text: `分支预览末端：#${editing.tail_id} · 状态版本：v${editing.base_version}` }),
    );
    ui.modalFooter.replaceChildren(
      button('取消编辑', async () => { await action('edit_cancel'); editing = null; closeModal(); }, 'button'),
      button('提交并创建分支', async () => {
        const text = $('edit-text').value;
        const result = await action('edit_commit', { text, base_version: editing.base_version });
        if (result) { editing = null; closeModal(); await sync(); toast('编辑成功，已创建新分支'); }
      }, 'button primary'),
    );
    ui.modalFooter.classList.remove('hidden');
    $('edit-text').addEventListener('input', event => { editing.text = event.target.value; });
    $('edit-text').focus();
  }
  function showSystem() {
    // 系统提示词属于私有查询，必须走 /system 动作，不能从共享快照读取。
    action('command', { text: '/system' });
  }
  function showSystemModal(text) {
    openModal('系统提示词', 'system');
    ui.modalBody.append(
      el('p', { class: 'modal-description', text: `${String(text || '').length} 字 · 仅本页显示。会话始终使用存档版本。` }),
      el('div', { class: 'field-note', style: { whiteSpace: 'pre-wrap', color: '#4c5e53', maxHeight: '40vh', overflow: 'auto' }, text: text || '(空)' }),
    );
    ui.modalFooter.append(
      button('编辑提示词', () => action('command', { text: '/edit-prompt' }), 'button'),
      button('更换提示词', () => showPrompts(), 'button primary'),
    );
    ui.modalFooter.classList.remove('hidden');
  }
  function showPromptEditModal() {
    openModal('编辑系统提示词', 'prompt-edit');
    renderPromptEditModal();
  }
  function renderPromptEditModal() {
    if (!promptEditing) return;
    ui.modalBody.replaceChildren(
      el('p', { class: 'modal-description', text: '只改本会话存档的提示词：不写回 prompts/ 下的文件，也不新建会话，下一轮请求立即生效。关闭弹窗即放弃本次修改。' }),
      el('label', { class: 'field-label', text: '系统提示词' }),
      el('textarea', { class: 'field-textarea', id: 'prompt-edit-text', text: promptEditing.text }),
      el('p', { class: 'field-note', text: `当前存档 ${promptEditing.text.length} 字 · 状态版本：v${promptEditing.base_version}` }),
    );
    ui.modalFooter.replaceChildren(
      button('取消', () => { promptEditing = null; closeModal(); }, 'button'),
      button('保存到本会话', async () => {
        const text = $('prompt-edit-text').value;
        const result = await action('prompt_edit_commit', { text, base_version: promptEditing.base_version });
        if (result) { promptEditing = null; closeModal(); await sync(); toast('提示词已更新，下一轮请求生效'); }
      }, 'button primary'),
    );
    ui.modalFooter.classList.remove('hidden');
    $('prompt-edit-text').addEventListener('input', event => { promptEditing.text = event.target.value; });
    $('prompt-edit-text').focus();
  }
  function showPrompts() {
    if (!state) return;
    openModal('更换系统提示词', 'prompt');
    const grid = el('div', { class: 'preset-grid' });
    for (const prompt of state.settings.prompts) {
      const current = prompt.name === state.settings.prompt_file;
      grid.append(el('button', {
        type: 'button', class: `preset-row${current ? ' selected' : ''}`,
        disabled: !prompt.valid || state.generation.active ? '' : null,
        onclick: async () => { closeModal(); await action('set_prompt', { name: prompt.name }); },
      }, [
        el('span', { class: 'preset-name', text: prompt.name }),
        el('span', { class: 'preset-model', text: prompt.valid ? `${prompt.chars} 字` : prompt.error }),
        el('span', { class: 'preset-provider', text: current ? '当前' : '' }),
      ]));
    }
    ui.modalBody.append(el('p', { class: 'modal-description', text: '提示词文件只保存在服务端 prompts/ 目录，网页不上传文件。更换会复制整棵会话树并创建新会话，原会话保留。' }), grid);
  }

  function hideSuggestions() {
    ui.suggestions.classList.add('hidden');
    ui.input.setAttribute('aria-expanded', 'false');
    ui.input.removeAttribute('aria-activedescendant');
    ui.composerHint.textContent = COMPOSER_HINT;
    suggestions = [];
    suggestionIndex = 0;
    suggestionValue = '';
  }

  function acceptSuggestion(command) {
    if (!command) return;
    ui.input.value = command.name + ' ';
    ui.input.focus();
    hideSuggestions();
    ui.input.setSelectionRange(ui.input.value.length, ui.input.value.length);
  }

  function updateSuggestions() {
    const value = ui.input.value;
    if (!state || !/^\/[\w-]*$/.test(value)) { hideSuggestions(); return; }
    if (value !== suggestionValue) {
      suggestionValue = value;
      suggestionIndex = 0;
    }
    suggestions = state.commands.filter(c => c.name.startsWith(value));
    if (!suggestions.length) { hideSuggestions(); return; }
    suggestionIndex = (suggestionIndex + suggestions.length) % suggestions.length;
    ui.suggestions.replaceChildren(...suggestions.map((command, index) => el('button', {
      type: 'button', role: 'option', id: `command-option-${index}`,
      class: `command-suggestion${index === suggestionIndex ? ' active' : ''}`,
      'aria-selected': index === suggestionIndex ? 'true' : 'false',
      onclick: () => acceptSuggestion(command),
    }, [el('code', { text: command.name }), el('span', { text: command.description })])));
    ui.suggestions.classList.remove('hidden');
    ui.input.setAttribute('aria-expanded', 'true');
    ui.input.setAttribute('aria-activedescendant', `command-option-${suggestionIndex}`);
    ui.composerHint.textContent = SUGGEST_HINT;
    requestAnimationFrame(() => {
      const active = ui.suggestions.querySelector('.command-suggestion.active');
      if (!active) return;
      const top = active.offsetTop;
      const bottom = top + active.offsetHeight;
      if (top < ui.suggestions.scrollTop) ui.suggestions.scrollTop = top;
      else if (bottom > ui.suggestions.scrollTop + ui.suggestions.clientHeight) {
        ui.suggestions.scrollTop = bottom - ui.suggestions.clientHeight;
      }
    });
  }
  function resizeInput() {
    ui.input.style.height = 'auto';
    ui.input.style.height = `${Math.min(ui.input.scrollHeight, 200)}px`;
  }
  async function submit() {
    const text = ui.input.value.trim();
    if (!text || state?.generation.active || actionPending) return;
    hideSuggestions();
    if (text.startsWith('/')) {
      ui.input.value = '';
      resizeInput();
      await action('command', { text });
    } else {
      // 自己发消息总回到末尾（与常见聊天客户端一致）；被拒时把跟随状态也退回去。
      const wasFollowing = stickToBottom;
      stickToBottom = true;
      const result = await action('send', { text });
      if (result) { ui.input.value = ''; resizeInput(); }
      else stickToBottom = wasFollowing;
    }
    ui.input.focus();
  }

  ui.input.addEventListener('input', () => { resizeInput(); updateSuggestions(); });
  ui.input.addEventListener('focus', updateSuggestions);
  ui.input.addEventListener('keydown', event => {
    if (!ui.suggestions.classList.contains('hidden') && suggestions.length) {
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault(); suggestionIndex = (suggestionIndex + (event.key === 'ArrowDown' ? 1 : -1) + suggestions.length) % suggestions.length; updateSuggestions(); return;
      }
      if (event.key === 'Tab') { event.preventDefault(); acceptSuggestion(suggestions[suggestionIndex]); return; }
    }
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      // 命令只输入到一半时，Enter 先补全；已是完整命令才直接执行。
      const popupOpen = !ui.suggestions.classList.contains('hidden');
      const exact = suggestions.some(command => command.name === ui.input.value);
      if (popupOpen && suggestions.length && !exact) {
        acceptSuggestion(suggestions[suggestionIndex]);
        return;
      }
      submit();
    }
    if (event.key === 'Escape') { hideSuggestions(); if (!ui.backdrop.classList.contains('hidden')) closeModal(); }
  });
  document.addEventListener('click', event => {
    if (!ui.suggestions.contains(event.target) && event.target !== ui.input) hideSuggestions();
  });
  $('composer').addEventListener('submit', event => { event.preventDefault(); submit(); });
  $('new-session').onclick = () => action('new');
  $('clone-session').onclick = () => action('clone');
  $('resume-session').onclick = () => showResume();
  $('show-tree').onclick = () => showTree('switch');
  $('show-edit').onclick = () => showTree('edit');
  $('show-presets').onclick = () => showPresets();
  $('show-system').onclick = () => showSystem();
  $('show-help').onclick = () => action('command', { text: '/help' });
  $('export-session').onclick = () => action('export');
  ui.interrupt.onclick = () => action('interrupt');
  ui.thinking.onclick = () => action('think', { enabled: !state.settings.thinking });
  ui.reasoning.onclick = () => action('show_reasoning', { enabled: !state.settings.show_reasoning });
  ui.theme.onclick = () => {
    const next = isDark() ? 'light' : 'dark';
    applyTheme(next);
    try { localStorage.setItem(THEME_KEY, next); } catch { /* 隐私模式下忽略 */ }
  };
  // 没手动选过时跟随系统；选过就以本地记忆为准。
  darkMedia.addEventListener('change', event => {
    if (!readStoredTheme()) applyTheme(event.matches ? 'dark' : 'light');
  });
  // 多标签页同步：storage 事件不会在触发它的标签页本身触发，所以不会和自己的点击相互覆盖。
  window.addEventListener('storage', event => {
    if (event.key !== THEME_KEY) return;
    applyTheme(event.newValue === 'dark' ? 'dark' : 'light');
  });
  $('modal-close').onclick = () => { if (modalKind === 'edit-message' && editing) toast('编辑上下文已保留，可稍后从“编辑历史”继续。'); closeModal(); };
  ui.backdrop.addEventListener('click', event => { if (event.target === ui.backdrop) closeModal(); });
  $('query-close').onclick = () => ui.query.classList.add('hidden');
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') { closeModal(); ui.query.classList.add('hidden'); }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'n' && !state?.generation.active) { event.preventDefault(); action('new'); }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') { event.preventDefault(); ui.input.focus(); }
  });

  // 首帧的 data-theme 已由 head 里的内联脚本写好，这里只需把按钮的 aria 状态补上。
  syncThemeButton();
  (async function start() {
    try { await loadState({ newClient: !clientId }); connectEvents(); }
    catch (error) { setConnection(false, '已断开'); toast(`无法加载 WebUI：${error.message}`, 'error', 12000); connectEvents(); }
    resizeInput(); ui.input.focus();
  })();
})();
