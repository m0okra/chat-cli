# -*- coding: utf-8 -*-
"""终端与 WebUI 共用的会话控制器。

HTTP/终端线程只负责产生 :class:`Action`；``pump()`` 在应用主线程执行所有
会话、preset 与 JSONL 修改。模型 worker 只产生流式增量，并通过 ``run_turn``
的 handle 送进 :class:`EventBus`。
"""

from __future__ import annotations

import copy
import json
import queue
import secrets
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

from . import api, config, console, edit, presets, prompts, providers, ui
from .commands import COMMAND_HINTS, ChatState
from .export import write_branch_markdown
from .session_info import context_info, count_branches, prompt_status, session_tokens
from .sessions import Session, SessionError, find_session_by_prefix, fmt_iso, load_session, node_label, session_files, session_meta
from .turn import begin_turn, finish_turn, run_turn, stats_text
from .tui.activity import ANSWERING, THINKING, WAITING


BUSY_MUTATIONS = {
    "send", "new", "clone", "resume", "preset", "rotate_preset", "think",
    "show_reasoning", "set_prompt", "branch_select", "branch_prefill",
    "edit_begin", "edit_commit", "edit_cancel", "prompt_edit_commit",
}
VERSIONED_ACTIONS = {"branch_select", "branch_prefill", "edit_begin", "edit_commit", "prompt_edit_commit"}
QUERY_COMMANDS = {"/help", "/params", "/system", "/session", "/preset"}

# WebUI 不应看到 TUI 专属键位/限制（如“仅全屏 TUI”）。
WEB_COMMAND_HINTS: list[tuple[str, str]] = [
    ("/exit", "退出整个进程"),
    ("/tree", "打开会话树，或 /tree <编号> 直接切换"),
    ("/edit", "编辑历史消息并创建新分支"),
    ("/edit-prompt", "编辑本会话存档的系统提示词（不写回提示词文件）"),
    ("/export", "导出当前分支为 Markdown"),
    ("/new", "新开会话"),
    ("/clone", "复制当前分支为新会话"),
    ("/set-prompt", "换提示词并复制为新会话；无参数时打开面板"),
    ("/resume", "打开恢复会话面板"),
    ("/session", "查看当前会话信息"),
    ("/system", "查看系统提示词"),
    ("/params", "查看当前 preset 与采样"),
    ("/preset", "切换预设；无参数时打开面板"),
    ("/think", "模型思考开关 on|off"),
    ("/show-reasoning", "显示/隐藏思考内容 on|off"),
    ("/help", "显示本帮助"),
]

WEB_HELP_TEXT = """\
/exit            退出整个进程
/tree [编号]     打开会话树；给编号直接切换，选 user 则预填原文并等待发送分叉
/edit [编号]     编辑历史消息并创建新分支；不给编号打开选择器
/edit-prompt     编辑本会话存档的系统提示词（只改本会话，不写回提示词文件）
/export          把当前分支导出为 Markdown（正文，不含思考）
/new             新开一个会话（当前会话保留，可 /resume 找回）
/clone           把当前分支复制成新会话
/set-prompt [文件名] 换提示词并整份复制成新会话；不带参数打开提示词面板
/resume [id]     不带参数打开恢复面板；给会话 id 直接恢复
/session         查看当前会话信息（仅本页显示）
/system          查看本会话存档的系统提示词（仅本页显示）
/params          查看当前 preset 与生效采样（仅本页显示）
/preset [文件名] 切换模型预设；不带参数打开预设面板
/think on|off    模型思考开关（会话级，随会话存档）
/show-reasoning on|off 是否显示思考内容（仅本进程）
/help            显示本帮助（仅本页显示）
"""


@dataclass
class ClientContext:
    """一个浏览器标签页私有的编辑/分叉状态，不写进 Session。"""

    client_id: str
    branch_pending: bool = False
    pending_parent: str | None = None
    prefill: str = ""
    base_version: int | None = None
    edit_target: edit.EditTarget | None = None
    edit_text: str = ""


@dataclass
class Action:
    name: str
    payload: dict[str, Any] = field(default_factory=dict)
    client_id: str = "terminal"
    operation_id: str = ""
    completion: queue.Queue | None = None
    async_request: bool = False


class EventBus:
    """短小、有序、线程安全的 SSE 环形日志。

    状态版本只在主线程推进；message_delta 等流式事件由 worker 发布，不改变
    版本，所以重连后的状态比较不会被 token 增量打断。每个订阅者拥有独立
    队列，慢浏览器不会阻塞模型 worker 或终端。
    """

    def __init__(self, history: int = 2048, subscriber_queue: int = 512) -> None:
        self._events: deque[dict[str, Any]] = deque(maxlen=history)
        self._sequence = 0
        self._condition = threading.Condition()
        self._subscribers: dict[int, dict[str, Any]] = {}
        self._next_subscriber = 1
        self._subscriber_queue = subscriber_queue

    @property
    def sequence(self) -> int:
        with self._condition:
            return self._sequence

    def publish(
        self, kind: str, data: dict[str, Any] | None = None, *, version: int = 0,
        only_client: str | None = None,
    ) -> int:
        with self._condition:
            self._sequence += 1
            event = {
                "id": self._sequence,
                "type": kind,
                "version": version,
                "data": data or {},
                "only_client": only_client,
            }
            self._events.append(event)
            for subscriber in self._subscribers.values():
                if only_client is not None and subscriber["client_id"] != only_client:
                    continue
                outbox = subscriber["queue"]
                if outbox.full():
                    # 某标签页长期不消费：丢弃它尚未读的事件并给出显式重同步信号，
                    # 不能用全局事件总线为坏连接做无限内存背书。
                    try:
                        while True:
                            outbox.get_nowait()
                    except queue.Empty:
                        pass
                    outbox.put_nowait({
                        "id": self._sequence,
                        "type": "resync_required",
                        "version": version,
                        "data": {"message": "事件接收过慢，请重新同步"},
                    })
                else:
                    outbox.put_nowait(event)
            self._condition.notify_all()
            return self._sequence

    def after(self, last_event_id: int) -> list[dict[str, Any]]:
        with self._condition:
            if not self._events:
                return []
            oldest = self._events[0]["id"]
            if last_event_id and last_event_id < oldest - 1:
                return [{
                    "id": last_event_id,
                    "type": "resync_required",
                    "version": 0,
                    "data": {"message": "事件日志已滚动，请重新同步"},
                }]
            return [copy.deepcopy(event) for event in self._events if event["id"] > last_event_id]

    def subscribe(self, last_event_id: int = 0, *, client_id: str | None = None) -> tuple[int, queue.Queue, bool]:
        outbox: queue.Queue = queue.Queue(maxsize=self._subscriber_queue)
        with self._condition:
            token = self._next_subscriber
            self._next_subscriber += 1
            self._subscribers[token] = {"queue": outbox, "client_id": client_id}
            oldest = self._events[0]["id"] if self._events else self._sequence + 1
            replay = bool(last_event_id and last_event_id >= oldest - 1)
            if not last_event_id:
                outbox.put_nowait({"id": self._sequence, "type": "snapshot_required", "version": 0, "data": {}})
            elif replay:
                for event in self._events:
                    target = event.get("only_client")
                    if event["id"] > last_event_id and (target is None or target == client_id):
                        outbox.put_nowait(copy.deepcopy(event))
            else:
                outbox.put_nowait({"id": last_event_id, "type": "resync_required", "version": 0, "data": {}})
            return token, outbox, replay

    def unsubscribe(self, token: int) -> None:
        with self._condition:
            self._subscribers.pop(token, None)
            self._condition.notify_all()


@dataclass
class _PendingTurn:
    session: Session
    parent: str | None
    user_entry: dict
    messages: list[dict]
    operation_id: str
    client_id: str


class SessionController:
    """所有前端的唯一会话入口。只有调用 ``pump()`` 的线程能改共享状态。"""

    def __init__(self, state: ChatState, *, event_history: int = 2048) -> None:
        self.state = state
        self.bus = EventBus(history=event_history)
        self.actions: queue.Queue[Action | None] = queue.Queue()
        self.clients: dict[str, ClientContext] = {}
        self.version = 0
        self.cancel = threading.Event()
        self.generation: dict[str, Any] = self._idle_generation()
        self._pending_turn: _PendingTurn | None = None
        self._finished: queue.Queue[_PendingTurn] = queue.Queue()
        self._pending_cancel = False
        self._closed = False
        self._operations: dict[tuple[str, str], ActionResult] = {}
        self._terminal_tui = None
        self._web_server = None
        self._terminal_context = ClientContext("terminal")
        self.web_url: str | None = None
        self._read_lock = threading.RLock()
        self._submit_lock = threading.Lock()
        self._pump_thread = threading.current_thread()

    @staticmethod
    def _idle_generation() -> dict[str, Any]:
        return {
            "active": False, "phase": "idle", "reasoning": "", "content": "",
            "started_at": None, "cancel_requested": False, "stats": "",
        }

    @property
    def busy(self) -> bool:
        return bool(self.generation["active"])

    def bind_terminal_tui(self, tui) -> None:
        self._terminal_tui = tui

    def bind_web_server(self, server) -> None:
        self._web_server = server
        self.web_url = getattr(server, "url", None)

    def new_client(self) -> str:
        client_id = secrets.token_urlsafe(18)
        with self._submit_lock:
            self.clients[client_id] = ClientContext(client_id)
        return client_id

    def has_client(self, client_id: str) -> bool:
        return client_id in self.clients

    def context(self, client_id: str) -> ClientContext:
        return self.clients[client_id] if client_id in self.clients else self._terminal_context

    def submit(self, action: Action) -> ActionResult:
        """HTTP 请求的非阻塞入口；忙冲突、参数形状与重复操作在这里判定。"""
        with self._submit_lock:
            if self._closed and action.name != "exit":
                return ActionResult(False, 503, "应用正在退出", "error")
            if not isinstance(action.payload, dict):
                return ActionResult(False, 400, "操作参数必须是 JSON 对象", "error")
            if action.operation_id and len(action.operation_id) > 160:
                return ActionResult(False, 400, "操作 ID 过长", "error")
            if action.operation_id:
                key = (action.client_id, action.operation_id)
                if key in self._operations:
                    return copy.deepcopy(self._operations[key])
            if action.name in BUSY_MUTATIONS and self.busy:
                return ActionResult(False, 409, "正在生成中，请先中断或等待本轮结束", "busy")
            if action.name == "interrupt" and not self.busy:
                return ActionResult(False, 409, "当前没有正在生成的回复", "busy")
            if action.name in VERSIONED_ACTIONS:
                expected = action.payload.get("base_version")
                if not isinstance(expected, int) or isinstance(expected, bool) or expected != self.version:
                    return ActionResult(False, 409, "会话已变化，请刷新后重试", "stale")
            self.actions.put(action)
            return ActionResult(True, 202, "操作已提交", "accepted", operation_id=action.operation_id)

    def wait(self, action: Action, timeout: float = 30.0) -> ActionResult:
        """主线程测试入口：提交动作、执行队列并返回实际业务结果。"""
        if threading.current_thread() is not self._pump_thread:
            raise RuntimeError("wait() 只能在主线程测试中使用")
        action.completion = queue.Queue(maxsize=1)
        receipt = self.submit(action)
        if receipt.status != 202:
            return receipt
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.pump()
            try:
                return action.completion.get_nowait()
            except queue.Empty:
                # 浮层延迟动作仍需由外层真实循环继续泵；单测不在这里
                # 启动第二个控制循环来篡改 FIFO。
                time.sleep(0.001)
        return ActionResult(False, 504, "操作等待超时", "error")

    def pump(self) -> None:
        """在应用主线程执行已排队动作及生成完成后的落盘。"""
        assert threading.current_thread() is self._pump_thread, "Session 只能在主线程修改"
        deferred: list[Action] = []
        blocked = self._terminal_tui is not None and getattr(self._terminal_tui, "_panel", None) is not None
        while True:
            try:
                action = self.actions.get_nowait()
            except queue.Empty:
                break
            if action is None:
                self.state.running = False
                continue
            # 终端动作按 FIFO 执行；真实 run() 在每次按键处理后调用 on_tick。
            # 外部动作暂缓到浮层关闭，防止 choose() 嵌套和转录区重入。
            if blocked and action.client_id != "terminal":
                deferred.append(action)
            else:
                self._execute(action)
                blocked = self._terminal_tui is not None and getattr(self._terminal_tui, "_panel", None) is not None
        for action in deferred:
            self.actions.put(action)
        if self._pending_cancel:
            self._pending_cancel = False
            self.cancel.set()
        while True:
            try:
                pending = self._finished.get_nowait()
            except queue.Empty:
                break
            self._complete_turn(pending)

    def drain_until_idle(self, timeout: float = 5.0) -> None:
        """测试辅助：主线程泵队列直到本轮模型 worker 完成。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.pump()
            if not self.busy and self.actions.empty():
                return
            time.sleep(0.005)
        raise TimeoutError("会话控制器未在限定时间内空闲")

    # -- 事件与快照 ----------------------------------------------------

    def _bump(self, kind: str, data: dict[str, Any] | None = None) -> None:
        self.version += 1
        self.bus.publish(kind, data or {}, version=self.version)

    def _notice(self, message: str, *, client_id: str | None = None, level: str = "info") -> None:
        if client_id is None:
            color = console.RED if level == "error" else (console.YELLOW if level == "warning" else console.CYAN)
            ui.current().notice(message, color)
        self.bus.publish(
            "notice", {"message": message, "client_id": client_id, "level": level},
            version=self.version, only_client=client_id,
        )

    def notify_background(self, message: str, *, level: str = "warning") -> None:
        """Web 服务等后台线程的提示出口：不能直接 print 污染 TUI 屏幕。"""
        text = " ".join(str(message).split())
        if not text:
            return
        if len(text) > 1200:
            text = text[:1200] + "…"
        self._notice(text, level=level)

    def _shared_change(self, kind: str, data: dict[str, Any] | None = None, *, redraw: bool = True) -> None:
        self._bump(kind, data)
        if redraw and self._terminal_tui is not None:
            self._terminal_tui.clear_transcript()
            self._terminal_tui.replay_branch(self.state.session)

    def _result(self, action: Action, result: ActionResult, *, shared: bool = False) -> ActionResult:
        result.operation_id = action.operation_id
        if action.operation_id:
            self._operations[(action.client_id, action.operation_id)] = copy.deepcopy(result)
            if len(self._operations) > 4096:
                self._operations.pop(next(iter(self._operations)))
        payload = result.to_dict()
        payload["operation_id"] = action.operation_id
        payload["client_id"] = action.client_id
        payload["shared"] = shared
        # 私有查询不能混进全局事件日志；真实共享结果随 _bump 一起推送。
        self.bus.publish("operation_result", payload, version=self.version, only_client=action.client_id)
        if action.completion is not None:
            action.completion.put(result)
        return result

    def _fail(self, action: Action, message: str, status: int = 400, kind: str = "error") -> ActionResult:
        return self._result(action, ActionResult(False, status, message, kind))

    def publish(self, kind: str, data: dict[str, Any]) -> None:
        """流式 worker 的只读事件出口。"""
        self.bus.publish(kind, data, version=self.version)

    def _stream_message(self):
        controller = self
        terminal_handle = controller._terminal_tui.streaming_message() if controller._terminal_tui is not None else None

        class StreamMessage:
            def append(self, text: str, reasoning: bool = False) -> None:
                if not text:
                    return
                # 快照在锁下复制缓冲区，delta 不推进共享状态版本。
                with controller._read_lock:
                    key = "reasoning" if reasoning else "content"
                    controller.generation[key] += text
                    phase = controller.generation["phase"]
                    if reasoning and phase == WAITING:
                        controller.generation["phase"] = THINKING
                    elif not reasoning:
                        controller.generation["phase"] = ANSWERING
                    controller.publish("message_delta", {"field": key, "delta": text})
                if terminal_handle is not None:
                    terminal_handle.append(text, reasoning=reasoning)

            def end(self) -> None:
                if terminal_handle is not None:
                    terminal_handle.end()

        return StreamMessage()

    def snapshot(self, client_id: str = "terminal") -> dict[str, Any]:
        with self._read_lock:
            session = self.state.session
            preset = presets.current()
            context_count, context_chars = context_info(session)
            prompt_tokens, completion_tokens, total_tokens = session_tokens(session)
            ctx = self.context(client_id)
            entries = [self._public_entry(entry) for entry in session.path_entries() if entry.get("type") in {"message", "error"}]
            return {
                "version": self.version,
                "event_id": self.bus.sequence,
                "running": self.state.running,
                "client_id": client_id,
                "commands": [
                    {"name": name, "description": desc}
                    for name, desc in (COMMAND_HINTS if client_id == "terminal" else WEB_COMMAND_HINTS)
                ],
                "session": {
                    "id": session.id, "timestamp": session.header.get("timestamp"),
                    "created": fmt_iso(session.header.get("timestamp")),
                    "parent_id": session.header.get("parent_session"),
                    "file": str(session.path) if session.path else None,
                    "saved": session.path is not None,
                    "system_prompt_chars": len(session.system_prompt),
                    "prompt_status": prompt_status(session),
                    "leaf": session.leaf, "entries": entries,
                    "tree": self._tree(session),
                    "context_count": context_count, "context_chars": context_chars,
                    "message_count": sum(1 for e in session.entries if e.get("type") == "message"),
                    "branch_count": count_branches(session),
                    "tokens": {"prompt": prompt_tokens, "completion": completion_tokens, "total": total_tokens},
                },
                "settings": {
                    "preset": preset.name, "provider": preset.provider, "model": preset.model,
                    "base_url": preset.base_url, "max_tokens": preset.max_tokens,
                    "thinking": presets.thinking(), "show_reasoning": config.SHOW_REASONING,
                    "thinking_config": dict(preset.thinking), "sampling": dict(preset.sampling),
                    "sampling_sent": sorted(providers.sampling_keys(preset.provider)),
                    "api_key_set": bool(preset.api_key), "dirty": presets.is_dirty(),
                    "presets": self._preset_list(), "prompts": prompts.entries(),
                    "prompt_file": config.SYSTEM_PROMPT_FILE.name,
                },
                "generation": copy.deepcopy(self.generation),
                "local": self._local_snapshot(ctx),
            }

    @staticmethod
    def _public_entry(entry: dict) -> dict[str, Any]:
        result = {"id": str(entry["id"]), "parent_id": entry.get("parentId"), "type": entry.get("type")}
        if entry.get("type") == "error":
            result.update({"role": "error", "content": str(entry.get("message") or "")})
            return result
        message = entry.get("message") or {}
        result.update({
            "role": message.get("role", "assistant"),
            "content": message.get("content") or "",
            "reasoning": message.get("reasoning") or "",
            "status": message.get("status"),
            "edited": bool(message.get("edited")),
            "usage": message.get("usage") or {},
            "timings": message.get("timings") or {},
            "stats": stats_text({
                "elapsed": (message.get("timings") or {}).get("elapsed"),
                "ttft": (message.get("timings") or {}).get("ttft"),
                "reasoning_chars": len(message.get("reasoning") or ""),
                "answer_chars": len((message.get("content") or "").rstrip("\n")),
                "usage": message.get("usage") or {},
            }) or "",
        })
        return result

    @staticmethod
    def _tree(session: Session) -> list[dict[str, Any]]:
        children: dict[str | None, list[dict]] = defaultdict(list)
        for entry in session.entries:
            if entry.get("type") in {"message", "error"}:
                children[entry.get("parentId")].append(entry)
        for siblings in children.values():
            siblings.sort(key=lambda e: int(e["id"]) if str(e["id"]).isdigit() else 0)
        rows = [{
            # 空起点是真实可选的起点（/tree 0），leaf 为 None 时它就是当前节点；
            # TUI 那边也是用 ◉ 标它，与普通节点的 current 同一套语义。
            "id": "0", "parent_id": None, "role": "root", "content": "仅系统提示词",
            "depth": 0, "editable": False, "current": session.leaf is None,
            "children": len(children.get(None, [])),
        }]
        stack = [(entry, 0) for entry in reversed(children.get(None, []))]
        while stack:
            entry, depth = stack.pop()
            public = SessionController._public_entry(entry)
            public.update({
                "depth": depth + 1, "editable": edit.editable(entry),
                "children": len(children.get(entry["id"], [])), "current": entry["id"] == session.leaf,
            })
            rows.append(public)
            stack.extend((child, depth + 1) for child in reversed(children.get(entry["id"], [])))
        return rows

    @staticmethod
    def _local_snapshot(ctx: ClientContext) -> dict[str, Any]:
        target = ctx.edit_target
        return {
            "branch_pending": ctx.branch_pending,
            "pending_parent": ctx.pending_parent,
            "prefill": ctx.prefill,
            "base_version": ctx.base_version,
            "edit": None if target is None else {
                "entry_id": target.entry_id, "role": target.role,
                "original": target.content, "text": ctx.edit_text,
                "tail_id": target.tail_id, "base_version": ctx.base_version,
            },
        }

    @staticmethod
    def _preset_list() -> list[dict[str, Any]]:
        found = []
        for path in presets.preset_files():
            try:
                item = presets.load_path(path)
                found.append({"name": path.name, "model": item.model, "provider": item.provider, "valid": True})
            except presets.PresetError as exc:
                found.append({"name": path.name, "valid": False, "error": exc.reason})
        return found

    def sessions(self) -> list[dict[str, Any]]:
        with self._read_lock:
            current = self.state.session.path
            items = []
            for path in session_files():
                meta = session_meta(path)
                if not meta:
                    continue
                items.append({
                    "id": str(meta["header"].get("id", "")), "file": path.name,
                    "timestamp": meta["header"].get("timestamp"),
                    "modified": meta["mtime"].isoformat(timespec="seconds"),
                    "preview": meta["first_user"], "messages": meta["messages"],
                    "context_tokens": meta["context_tokens"], "total_tokens": meta["total_tokens"],
                    "current": current == path,
                })
            return items

    def params_text(self) -> str:
        with self._read_lock:
            preset = presets.current()
            lines = [
                f"预设 {preset.name} · {preset.provider} · 模型 {preset.model} · "
                f"思考 {'开' if presets.thinking() else '关'}",
                f"base_url: {preset.base_url or '(空)'}",
                f"api_key: {'已设置（' + str(len(preset.api_key)) + ' 字符）' if preset.api_key else '(空)'}",
                f"max_tokens: {preset.max_tokens}",
                f"thinking: {json.dumps(preset.thinking, ensure_ascii=False)}",
                f"provider 实际发送: {' '.join(sorted(providers.sampling_keys(preset.provider)))}",
            ]
            for key, value in preset.sampling.items():
                lines.append(f"{key}: {presets.fmt_value(key, value)}")
            if presets.is_dirty():
                lines.append("预设变更尚未落盘，下一条消息时写入会话。")
            return "\n".join(lines)

    def session_text(self) -> str:
        s = self.snapshot()["session"]
        return "\n".join([
            f"会话 {s['id']}", f"创建 {s['created']}", f"文件 {s['file'] or '(未保存)'}",
            f"消息 {s['message_count']} 条 · 上下文 {s['context_count']} 条 / {s['context_chars']} 字 · 分支 {s['branch_count']}",
            f"tokens {s['tokens']['prompt']}+{s['tokens']['completion']}={s['tokens']['total']}",
            f"提示词 存档 {s['system_prompt_chars']} 字 · {s['prompt_status']}",
        ])

    # -- 主线程动作 ----------------------------------------------------

    def _execute(self, action: Action) -> None:
        if self._closed and action.name != "exit":
            return self._fail(action, "应用正在退出", 503)
        if action.operation_id and (action.client_id, action.operation_id) in self._operations:
            return
        if action.name in BUSY_MUTATIONS and self.busy:
            return self._fail(action, "正在生成中，请先中断或等待本轮结束", 409, "busy")
        if action.name in VERSIONED_ACTIONS and action.payload.get("base_version") != self.version:
            return self._fail(action, "会话已变化，请刷新后重试", 409, "stale")
        if action.client_id != "terminal" and not self.has_client(action.client_id):
            return self._fail(action, "无效或已失效的 client_id，请刷新页面", 400)
        try:
            self._dispatch(action)
        except (SessionError, presets.PresetError, presets.PresetBootstrap, OSError, ValueError) as exc:
            self._fail(action, str(exc), 400)
        except Exception as exc:
            # 控制层错误要同时让原发起者看见，而不是悄悄只留一行日志。
            self._fail(action, f"{type(exc).__name__}: {exc}", 500)

    def _pump_allowed(self) -> bool:
        # TUI.choose() 的嵌套循环只泵 tick，不允许重入另一个选择面板。
        return not (self._terminal_tui is not None and getattr(self._terminal_tui, "_panel", None) is not None)

    def _dispatch(self, action: Action) -> None:
        name = action.name
        # 终端仍走经过现有测试的命令实现；Web 的结构化动作与终端文本最终
        # 在同一个主线程队列里串行执行，但终端不会收到浏览器私有查询。
        if action.client_id == "terminal":
            if name == "send":
                text = str(action.payload.get("text", ""))
                if text.strip().startswith("/"):
                    return self._terminal_command(action, text.strip())
                ctx = self.context("terminal")
                ctx.branch_pending = self.state.branch_pending
                ctx.pending_parent = self.state.pending_parent
                return self._send(action)
            if name == "command":
                return self._terminal_command(action, str(action.payload.get("text", "")))
            if name == "rotate_preset":
                from .commands import rotate_preset
                rotate_preset()
                self._shared_change("settings_changed", {"preset": presets.current_name(), "dirty": presets.is_dirty()}, redraw=False)
                return self._result(action, ActionResult(True, 200, "已切换预设", "settings_changed"), shared=True)
            if name == "show_reasoning":
                from .commands import toggle_show_reasoning
                toggle_show_reasoning()
                self._shared_change("settings_changed", {"show_reasoning": config.SHOW_REASONING}, redraw=False)
                return self._result(action, ActionResult(True, 200, "已切换思考显示", "settings_changed"), shared=True)
            if name == "edit_commit":
                return self._terminal_edit_commit(action)
            if name == "prompt_edit_commit":
                return self._terminal_prompt_edit_commit(action)
            if name == "edit_cancel":
                target = self.state.edit_target
                self.state.edit_target = None
                if target is not None:
                    edit.cancel_edit(self.state.session, target)
                    self.state.pending_parent = target.previous_pending_parent
                    self.state.branch_pending = target.previous_branch_pending
                if self._terminal_tui is not None:
                    self._terminal_tui.restore_view()
                return self._result(action, ActionResult(True, 200, "已取消编辑", "local_context"))
            if name == "exit":
                return self._exit(action)
        if name == "send":
            self._send(action)
        elif name == "command":
            self._command(action, str(action.payload.get("text", "")))
        elif name == "interrupt":
            self._interrupt(action)
        elif name == "new":
            self._new(action)
        elif name == "clone":
            self._clone(action)
        elif name == "resume":
            self._resume(action, str(action.payload.get("session", "")))
        elif name == "preset":
            self._preset(action, str(action.payload.get("name", "")))
        elif name == "rotate_preset":
            self._rotate_preset(action)
        elif name == "think":
            self._think(action, action.payload.get("enabled"))
        elif name == "show_reasoning":
            self._show_reasoning(action, action.payload.get("enabled"))
        elif name == "set_prompt":
            self._set_prompt(action, str(action.payload.get("name", "")))
        elif name == "export":
            self._export(action)
        elif name == "branch_select":
            self._branch_select(action, str(action.payload.get("node_id", "")))
        elif name == "branch_prefill":
            self._branch_prefill(action, str(action.payload.get("node_id", "")))
        elif name == "branch_cancel":
            self._branch_cancel(action)
        elif name == "edit_begin":
            self._edit_begin(action, str(action.payload.get("node_id", "")))
        elif name == "edit_preview":
            self._edit_preview(action)
        elif name == "edit_cancel":
            self._edit_cancel(action)
        elif name == "edit_commit":
            self._edit_commit(action)
        elif name == "prompt_edit_commit":
            self._prompt_edit_commit(action)
        elif name == "exit":
            self._exit(action)
        else:
            self._fail(action, f"未知操作：{name}", 404)

    def _send(self, action: Action) -> None:
        text = action.payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return self._fail(action, "消息不能为空", 422)
        text = text.strip()
        if text.startswith("/"):
            return self._command(action, text)
        ctx = self.context(action.client_id)
        if ctx.edit_target is not None:
            return self._fail(action, "请先提交或取消当前历史编辑", 409, "busy")
        if ctx.branch_pending:
            if action.client_id != "terminal" and ctx.base_version != self.version:
                # 共享分支已变化：这个待分叉点属于旧视图，不能把 leaf 拉回去。
                ctx.branch_pending = False
                ctx.pending_parent = None
                ctx.prefill = ""
                ctx.base_version = None
                return self._fail(
                    action, "共享分支已变化，待分叉定位已取消；请确认后重新发送", 409, "stale"
                )
            parent = ctx.pending_parent
            previous_leaf = self.state.session.leaf
            self.state.session.set_leaf(parent)
            ctx.branch_pending = False
            ctx.pending_parent = None
            ctx.prefill = ""
            ctx.base_version = None
            if parent != previous_leaf and self._terminal_tui is not None:
                # 转录区是增量追加的：leaf 被拉回父节点后，旧分支从父节点到旧 leaf 的那段
                # 内容必须收回，否则新消息会接在已废弃的历史后面（WebUI 重新发送时的漂移）。
                # 终端自己的 /tree 重发已在选择时把画面预览到父节点，leaf 没动，这里不重画。
                self._terminal_tui.clear_transcript()
                self._terminal_tui.replay_branch(self.state.session, focus_id=parent)
        pending = self._begin_turn(action, text)
        self._result(action, ActionResult(True, 202, "消息已发送", "message_started", {"entry_id": pending.user_entry["id"]}))

    def _begin_turn(self, action: Action, text: str) -> _PendingTurn:
        current = self.state.session
        parent, user_entry, messages = begin_turn(current, text)
        pending = _PendingTurn(current, parent, user_entry, messages, action.operation_id, action.client_id)
        self._pending_turn = pending
        self.cancel.clear()
        api.set_cancel(self.cancel)
        self.generation = self._idle_generation()
        self.generation.update({"active": True, "phase": WAITING, "started_at": time.time()})
        self._bump("message_started", {"entry": self._public_entry(user_entry)})
        self._bump("generation_status", {"active": True, "phase": "waiting"})
        if self._terminal_tui is not None:
            self._terminal_tui.message("user", text)
            self._terminal_tui.set_busy(True)
        elif not ui.is_plain():
            # plain 模式由终端自己回显；再走 message() 会以 [回答] 前缀重复一次。
            ui.current().message("user", text)
        threading.Thread(
            target=self._turn_worker, args=(pending,), name="session-turn", daemon=True,
        ).start()
        return pending

    def _turn_worker(self, pending: _PendingTurn) -> None:
        from . import render

        outer = self

        class FanoutMessage:
            def __init__(self) -> None:
                self.handle = outer._stream_message()
                self.reasoning_merger = render.StreamingNewlineMerger()
                self.answer_merger = render.StreamingNewlineMerger()
                self.reasoning_started = False
                self.answer_started = False
                self.finished = False

            def append(self, text: str, reasoning: bool = False) -> None:
                self.handle.append(text, reasoning)
                merger = self.reasoning_merger if reasoning else self.answer_merger
                shown = merger.feed(text)
                if not shown or (reasoning and not config.SHOW_REASONING):
                    return
                if reasoning and not self.reasoning_started:
                    self.reasoning_started = True
                    print()
                    print(console.colorize("[思考] ", console.YELLOW), end="", flush=True)
                elif not reasoning:
                    if self.reasoning_started:
                        print()
                    if not self.answer_started:
                        self.answer_started = True
                        if not self.reasoning_started:
                            print()
                        print(console.colorize("[回答] ", console.GREEN), end="", flush=True)
                print(console.colorize(shown, console.DIM) if reasoning else shown, end="", flush=True)

            def end(self) -> None:
                if not self.finished and (self.reasoning_started or self.answer_started):
                    print(flush=True)
                self.finished = True

        handle = FanoutMessage() if self._terminal_tui is None else self._stream_message()
        result = run_turn(pending.messages, handle=handle)
        pending.result = result  # type: ignore[attr-defined]
        self._finished.put(pending)

    def _complete_turn(self, pending: _PendingTurn) -> None:
        if self._pending_turn is not pending:
            return
        result: dict[str, Any] = pending.result  # type: ignore[attr-defined]
        current = self.state.session
        try:
            self.state.session = pending.session
            finish_turn(pending.session, pending.parent, pending.user_entry, result)
        finally:
            self.state.session = current
        self._pending_turn = None
        self.generation = self._idle_generation()
        api.set_cancel(None)
        if self._terminal_tui is not None:
            self._terminal_tui.set_busy(False)
        self._bump("message_finished", {
            "entry_id": self.state.session.leaf,
            "stats": stats_text(result) or "",
            "interrupted": bool(result.get("interrupted")),
            "error": str(result["error"]) if result.get("error") else None,
        })
        self._bump("generation_status", {"active": False, "phase": "idle"})
        # TUI 的流式消息和统计已经在转录区，无需从头回放一次。
        self._shared_change("branch_replaced", {"leaf": self.state.session.leaf}, redraw=False)

    def _interrupt(self, action: Action) -> None:
        if not self.busy:
            return self._fail(action, "当前没有正在生成的回复", 409, "busy")
        self._pending_cancel = True
        self.generation["cancel_requested"] = True
        self.bus.publish("generation_status", {
            "active": True, "phase": self.generation["phase"], "cancel_requested": True,
        }, version=self.version)
        self._result(action, ActionResult(True, 202, "正在中断；部分回复将按现有规则存档", "interrupting"))

    def _new(self, action: Action) -> None:
        try:
            session = Session.create(config.load_system_prompt(), model_preset=presets.current_name(), thinking=presets.thinking())
        except SystemExit as exc:
            return self._fail(action, str(exc), 400)
        self._replace_session(action, session, f"[新会话] {session.id}（尚未保存）")

    def _clone(self, action: Action) -> None:
        session = Session.clone_branch(self.state.session, model_preset=presets.current_name(), thinking=presets.thinking())
        self._replace_session(action, session, f"[已克隆] {session.id} ← {self.state.session.id}")

    def _resume(self, action: Action, selector: str) -> None:
        if not selector.strip():
            return self._result(action, ActionResult(True, 200, "请选择一个已保存会话", "panel", {"panel": "resume", "sessions": self.sessions()}))
        picked = load_session(find_session_by_prefix(selector))
        presets.use_for_session(picked)
        self._replace_session(action, picked, f"[已恢复] {picked.id}")

    def _replace_session(self, action: Action, session: Session, message: str) -> None:
        self.state.session = session
        self.state.edit_target = None
        self.state.pending_parent = None
        self.state.branch_pending = False
        self._reset_client_views()
        presets.mark_clean()
        self._notice(message)
        self._shared_change("session_replaced", {"session_id": session.id})
        self._result(action, ActionResult(True, 200, message, "session_replaced", {"session_id": session.id}), shared=True)

    def _reset_client_views(self) -> None:
        for ctx in self.clients.values():
            ctx.branch_pending = False
            ctx.pending_parent = None
            ctx.prefill = ""
            ctx.base_version = None
            ctx.edit_target = None
            ctx.edit_text = ""

    def _preset(self, action: Action, name: str) -> None:
        if not name.strip():
            return self._result(action, ActionResult(True, 200, "请选择一个预设", "panel", {"panel": "preset"}))
        preset = presets.activate(name)
        presets.persist(self.state.session)
        self._notice(f"[已切换预设] {presets.summary()}")
        self._shared_change("settings_changed", {"preset": preset.name})
        self._result(action, ActionResult(True, 200, f"已切换到 {preset.name}", "settings_changed", {"preset": preset.name}))

    def _rotate_preset(self, action: Action) -> None:
        rotated = presets.rotate()
        if rotated is None:
            return self._fail(action, "没有可用的预设文件", 400)
        preset, skipped = rotated
        self._shared_change("settings_changed", {"preset": preset.name, "dirty": True})
        self._result(action, ActionResult(True, 200, f"预设 {preset.name}" + (f"（跳过 {skipped} 个无效）" if skipped else ""), "settings_changed"))

    def _think(self, action: Action, enabled: Any) -> None:
        if not isinstance(enabled, bool):
            return self._fail(action, "thinking enabled 必须是 true 或 false", 422)
        presets.set_thinking(enabled)
        presets.persist(self.state.session)
        self._notice(f"[模型思考] {'开' if enabled else '关'}")
        if not enabled and presets.current().thinking.get("off") == "unsupported":
            self._notice("[提示] 该上游强制思考，无法关闭", level="warning")
        self._shared_change("settings_changed", {"thinking": enabled})
        self._result(action, ActionResult(True, 200, f"模型思考已{'开启' if enabled else '关闭'}", "settings_changed"))

    def _show_reasoning(self, action: Action, enabled: Any) -> None:
        if not isinstance(enabled, bool):
            return self._fail(action, "show_reasoning enabled 必须是 true 或 false", 422)
        config.set_show_reasoning(enabled)
        ui.current().refresh_transcript()
        self._shared_change("settings_changed", {"show_reasoning": enabled})
        self._result(action, ActionResult(True, 200, "已显示思考" if enabled else "已隐藏思考（仍生成并存档）", "settings_changed"))

    def _set_prompt(self, action: Action, name: str) -> None:
        if not name.strip():
            return self._result(action, ActionResult(True, 200, "请选择一个提示词", "panel", {"panel": "prompt"}))
        try:
            path = prompts.find_path(name)
            prompt = config.read_system_prompt_file(path)
        except (prompts.PromptError, SystemExit) as exc:
            return self._fail(action, str(exc), 400)
        if prompt == self.state.session.system_prompt:
            config.set_system_prompt_file(path)
            return self._result(action, ActionResult(True, 200, "提示词未改变，未创建新会话", "notice"))
        source = self.state.session
        forked = Session.clone_with_prompt(source, system_prompt=prompt, model_preset=presets.current_name(), thinking=presets.thinking())
        config.set_system_prompt_file(path)
        self._replace_session(action, forked, f"[已更换提示词] {forked.id} ← {source.id}")

    def _export(self, action: Action) -> None:
        path, count = write_branch_markdown(self.state.session)
        message = f"[已导出] {count} 条消息 · {path}"
        self._notice(message)
        self._result(action, ActionResult(True, 200, message, "export", {"path": str(path), "count": count}), shared=True)

    def _branch_select(self, action: Action, node_id: str) -> None:
        if node_id == "0":
            target = None
        else:
            entry = self.state.session.by_id.get(node_id)
            if entry is None or entry.get("type") not in {"message", "error"}:
                return self._fail(action, f"未知节点 #{node_id}", 404)
            target = entry["id"] if entry.get("type") == "message" else entry.get("parentId")
        self.state.session.set_leaf(target)
        self._shared_change("branch_replaced", {"leaf": target})
        self._result(action, ActionResult(True, 200, f"已切到 {node_label(target)}", "branch_replaced"))

    def _branch_prefill(self, action: Action, node_id: str) -> None:
        ctx = self.context(action.client_id)
        if node_id == "0":
            content, parent = "", None
        else:
            entry = self.state.session.by_id.get(node_id)
            message = (entry or {}).get("message") or {}
            if entry is None or message.get("role") != "user":
                return self._fail(action, "待分叉定位需要选择一条 user 消息或空起点", 422)
            content, parent = message.get("content") or "", entry.get("parentId")
        ctx.branch_pending, ctx.pending_parent, ctx.prefill = True, parent, content
        ctx.base_version = self.version
        ctx.edit_target = None
        ctx.edit_text = ""
        self._result(action, ActionResult(True, 200, f"发送后将从 {node_label(parent)} 分叉", "local_context", {"prefill": content, "pending_parent": parent}))

    def _branch_cancel(self, action: Action) -> None:
        ctx = self.context(action.client_id)
        ctx.branch_pending, ctx.pending_parent, ctx.prefill, ctx.base_version = False, None, "", None
        self._result(action, ActionResult(True, 200, "已离开重新发送模式", "local_context"))

    def _edit_begin(self, action: Action, node_id: str) -> None:
        entry = self.state.session.by_id.get(node_id)
        if not edit.editable(entry):
            return self._fail(action, "空起点、错误记录或未知节点不可编辑", 422)
        ctx = self.context(action.client_id)
        target = edit.EditTarget(
            entry_id=node_id, role=entry["message"]["role"], content=entry["message"].get("content") or "",
            tail_id=edit.tail_for(self.state.session, node_id), previous_leaf=self.state.session.leaf,
        )
        ctx.edit_target = target
        ctx.edit_text = target.content
        ctx.base_version = self.version
        ctx.branch_pending = False
        ctx.pending_parent = None
        self._result(action, ActionResult(True, 200, "编辑副本将保留原节点，并复制整个后代子树", "local_context", {"edit": self._local_snapshot(ctx)["edit"]}))

    def _edit_preview(self, action: Action) -> None:
        text = action.payload.get("text")
        if not isinstance(text, str):
            return self._fail(action, "编辑预览需要 text", 422)
        ctx = self.context(action.client_id)
        ctx.edit_text = edit.normalize_text(text)
        # 预览仅在提交时随状态快照读取，不向其他浏览器广播草稿。
        self._result(action, ActionResult(True, 200, "预览已更新", "edit_preview"))

    def _edit_cancel(self, action: Action) -> None:
        ctx = self.context(action.client_id)
        ctx.edit_target, ctx.edit_text, ctx.base_version = None, "", None
        self._result(action, ActionResult(True, 200, "已取消历史编辑", "local_context"))

    def _edit_commit(self, action: Action) -> None:
        ctx = self.context(action.client_id)
        target = ctx.edit_target
        if target is None:
            return self._fail(action, "请先选择要编辑的历史消息", 409)
        text = edit.normalize_text(str(action.payload.get("text", ctx.edit_text)))
        if edit.is_blank(text):
            return self._fail(action, "消息不能为空", 422)
        if not edit.is_changed(target.content, text):
            return self._fail(action, "消息未改变", 422)
        result = edit.apply_edit(self.state.session, target, text)
        ctx.edit_target, ctx.edit_text, ctx.base_version = None, "", None
        self._shared_change("branch_replaced", {"leaf": result.new_leaf, "focus_id": result.new_entry_id})
        self._result(action, ActionResult(True, 200, "编辑成功，已创建新分支", "edit_committed", {"entry_id": result.new_entry_id, "leaf": result.new_leaf}), shared=True)

    def _check_prompt_edit(self, raw: object) -> tuple[str, str]:
        """校验提示词编辑的提交文本，返回 (可提交的文本, 失败原因)。

        失败原因非空表示不通过。空白一律拒绝：会话头要求提示词非空，载入时也会校验。
        """
        text = edit.normalize_text(str(raw)).strip()
        if edit.is_blank(text):
            return "", "提示词不能为空"
        if not edit.is_changed(self.state.session.system_prompt, text):
            return "", "提示词未改变"
        return text, ""

    def _commit_prompt(self, action: Action, text: str) -> None:
        self.state.session.append_prompt(text)
        # 提示词不属转录区：只广播版本变化让各前端重同步，不重画终端历史。
        self._shared_change("settings_changed", {"system_prompt_chars": len(text)}, redraw=False)
        self._result(
            action,
            ActionResult(True, 200, f"提示词已更新 · {len(text)} 字", "prompt_edit_committed",
                         {"system_prompt_chars": len(text)}),
            shared=True,
        )

    def _prompt_edit_commit(self, action: Action) -> None:
        text, reason = self._check_prompt_edit(action.payload.get("text", ""))
        if reason:
            return self._fail(action, reason, 422)
        self._commit_prompt(action, text)

    def _terminal_prompt_edit_commit(self, action: Action) -> None:
        text, reason = self._check_prompt_edit(action.payload.get("text", ""))
        if reason:
            # 终端不消费 operation_result 事件，失败原因必须自己 flash；并且**不能**退出
            # 编辑模式（不调 end_edit），用户要能接着改。
            if self._terminal_tui is not None:
                self._terminal_tui.flash(reason)
            return self._fail(action, reason, 422)
        self._commit_prompt(action, text)
        if self._terminal_tui is not None:
            self._terminal_tui.end_edit()
            self._terminal_tui.flash(f"提示词已更新 · {len(text)} 字")

    def _command(self, action: Action, text: str) -> None:
        parts = text.strip().split(maxsplit=1)
        if not parts:
            return self._fail(action, "命令不能为空", 422)
        command, arg = parts[0], parts[1].strip() if len(parts) > 1 else ""
        if command in {"/exit", "/quit", "/q"}:
            return self._exit(action)
        if command == "/help":
            return self._query(action, WEB_HELP_TEXT.rstrip(), "help")
        if command == "/params":
            return self._query(action, self.params_text(), "params")
        if command == "/system":
            return self._query(action, self.state.session.system_prompt, "system")
        if command == "/session":
            return self._query(action, self.session_text(), "session")
        if command == "/new":
            return self._new(action)
        if command == "/clone":
            return self._clone(action)
        if command == "/resume":
            return self._resume(action, arg)
        if command == "/preset":
            return self._preset(action, arg)
        if command == "/think":
            if arg not in {"on", "off"}:
                return self._query(action, f"用法：/think on|off　当前：{'on' if presets.thinking() else 'off'}", "usage")
            return self._think(action, arg == "on")
        if command == "/show-reasoning":
            if arg not in {"on", "off"}:
                return self._query(action, f"用法：/show-reasoning on|off　当前：{'on' if config.SHOW_REASONING else 'off'}", "usage")
            return self._show_reasoning(action, arg == "on")
        if command == "/set-prompt":
            return self._set_prompt(action, arg)
        if command == "/export":
            return self._export(action)
        if command == "/tree":
            if not arg or arg.lower() in {"u", "user"}:
                return self._result(action, ActionResult(True, 200, "会话树", "panel", {"panel": "tree", "user_only": bool(arg)}))
            return self._branch_select_from_command(action, arg)
        if command == "/edit":
            if not arg:
                return self._result(action, ActionResult(True, 200, "选择一条要编辑的历史消息", "panel", {"panel": "edit"}))
            return self._edit_begin_versioned(action, arg)
        if command == "/edit-prompt":
            # 提示词正文只走这条私有 operation_result（only_client）：快照与
            # /api/state 绝不能带上它，否则会把会话提示词泄漏给所有标签页。
            return self._result(action, ActionResult(
                True, 200, "编辑本会话存档的系统提示词", "local_context",
                {"prompt_edit": {"text": self.state.session.system_prompt, "base_version": self.version}},
            ))
        return self._fail(action, f"未知命令：{command}（/help 查看可用命令）", 404)

    def _branch_select_from_command(self, action: Action, node_id: str) -> None:
        action.payload["base_version"] = self.version
        entry = self.state.session.by_id.get(node_id)
        message = (entry or {}).get("message") or {}
        if message.get("role") == "user":
            return self._branch_prefill(action, node_id)
        return self._branch_select(action, node_id)

    def _edit_begin_versioned(self, action: Action, node_id: str) -> None:
        action.payload["base_version"] = self.version
        self._edit_begin(action, node_id)

    def _query(self, action: Action, text: str, kind: str) -> None:
        self._result(action, ActionResult(True, 200, text, "query", {"query": kind, "text": text}))

    def _terminal_command(self, action: Action, text: str) -> None:
        from .commands import dispatch
        previous_session = self.state.session
        previous_leaf = previous_session.leaf
        previous_entries = len(previous_session.entries)
        previous_preset = presets.current_name()
        previous_thinking = presets.thinking()
        previous_show = config.SHOW_REASONING
        parts = text.split(maxsplit=1)
        try:
            self.state = dispatch(self.state, parts[0], parts[1].strip() if len(parts) > 1 else "")
        except NotImplementedError as exc:
            return self._fail(action, str(exc), 400)
        ctx = self.context("terminal")
        ctx.branch_pending = self.state.branch_pending
        ctx.pending_parent = self.state.pending_parent
        ctx.edit_target = self.state.edit_target
        if not self.state.running:
            return self._exit(action)
        if self.state.session is not previous_session:
            self._reset_client_views()
            self._shared_change("session_replaced", {"session_id": self.state.session.id}, redraw=False)
        elif (
            previous_preset != presets.current_name() or previous_thinking != presets.thinking()
            or previous_show != config.SHOW_REASONING
        ):
            self._shared_change("settings_changed", {"preset": presets.current_name()}, redraw=False)
        elif previous_leaf != self.state.session.leaf or previous_entries != len(self.state.session.entries):
            self._shared_change("branch_replaced", {"leaf": self.state.session.leaf}, redraw=False)
        self._result(action, ActionResult(True, 200, text, "command"))

    def _terminal_edit_commit(self, action: Action) -> None:
        target = self.state.edit_target
        if target is None:
            return self._fail(action, "请先选择要编辑的历史消息", 409)
        text = edit.normalize_text(str(action.payload.get("text", "")))
        if edit.is_blank(text):
            return self._fail(action, "消息不能为空", 422)
        if not edit.is_changed(target.content, text):
            return self._fail(action, "消息未改变", 422)
        result = edit.apply_edit(self.state.session, target, text)
        self.state.edit_target = None
        self.state.pending_parent = None
        self.state.branch_pending = False
        if self._terminal_tui is not None:
            self._terminal_tui.end_edit()
            self._terminal_tui.discard_view()
            self._terminal_tui.show_branch(self.state.session, focus_id=result.new_entry_id)
            self._terminal_tui.flash("编辑成功")
        self._shared_change("branch_replaced", {"leaf": result.new_leaf, "focus_id": result.new_entry_id}, redraw=False)
        self._result(action, ActionResult(True, 200, "编辑成功", "edit_committed"), shared=True)

    def _exit(self, action: Action) -> None:
        if self.busy:
            self.cancel.set()
        self.state.running = False
        self._closed = True
        self.bus.publish("process_exit", {"message": "应用正在退出"}, version=self.version)
        self._result(action, ActionResult(True, 200, "应用正在退出", "process_exit"))

    def stop(self) -> None:
        self.state.running = False
        self._closed = True
        if self.busy:
            self.cancel.set()
        self.bus.publish("process_exit", {"message": "终端已退出"}, version=self.version)


@dataclass
class ActionResult:
    ok: bool
    status: int
    message: str
    kind: str = "notice"
    data: dict[str, Any] = field(default_factory=dict)
    operation_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "status": self.status, "message": self.message,
            "kind": self.kind, **self.data,
        }


class TerminalClientContext(ClientContext):
    """保留给扩展使用的显式终端上下文类型。"""


def terminal_context(controller: SessionController) -> ClientContext:
    """终端复用 ChatState 的 pending 字段，而不是浏览器的 ClientContext。"""
    return ClientContext(
        client_id="terminal", branch_pending=controller.state.branch_pending,
        pending_parent=controller.state.pending_parent,
        edit_target=controller.state.edit_target,
    )
