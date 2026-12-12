# -*- coding: utf-8 -*-
"""Web 控制层与 Flask/SSE 测试。全程使用临时目录与离线假模型。"""

from __future__ import annotations

import io
import json
import sys
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main as entry  # noqa: E402
from chatcli import api, config, presets, ui  # noqa: E402
from chatcli.commands import ChatState  # noqa: E402
from chatcli.control import Action, EventBus, SessionController  # noqa: E402
from chatcli.sessions import Session, load_session  # noqa: E402


class WebUITestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        self.saved = (
            config.SESSIONS_DIR, config.EXPORTS_DIR, config.SYSTEM_PROMPT_FILE,
            config.PRESETS_DIR, config.PROMPTS_DIR, config.DEFAULT_PROMPT_FILE,
            config.SHOW_REASONING, api.stream_chat,
        )
        config.SESSIONS_DIR = self.base / "sessions"
        config.EXPORTS_DIR = self.base / "exports"
        config.SYSTEM_PROMPT_FILE = self.base / "prompt.md"
        config.SYSTEM_PROMPT_FILE.write_text("测试提示词", encoding="utf-8")
        config.DEFAULT_PROMPT_FILE = config.SYSTEM_PROMPT_FILE
        config.PROMPTS_DIR = self.base / "prompts"
        config.PROMPTS_DIR.mkdir()
        config.PRESETS_DIR = self.base / "presets"
        presets.reset_state()
        presets.ensure_dir()
        presets.write_default("test.json", api_key="secret-key", base_url="https://example.test/v1")
        presets.activate("test.json")
        self.requests = []
        api.stream_chat = self.stream
        self.output = io.StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.old_ui = ui.current()
        ui.set_current(ui.PlainUI())
        self.controller = SessionController(ChatState(Session.create("测试提示词", model_preset="test.json", thinking=True)))
        self.client = self.controller.new_client()

    def tearDown(self) -> None:
        self.controller.cancel.set()
        ui.set_current(self.old_ui)
        (config.SESSIONS_DIR, config.EXPORTS_DIR, config.SYSTEM_PROMPT_FILE,
         config.PRESETS_DIR, config.PROMPTS_DIR, config.DEFAULT_PROMPT_FILE,
         config.SHOW_REASONING, api.stream_chat) = self.saved
        presets.reset_state()

    def stream(self, messages):
        self.requests.append([dict(m) for m in messages])
        yield "reasoning", "先思考"
        yield "content", "你好"
        yield "content", "，世界"
        yield "usage", {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11}
        yield "finish", "stop"

    def act(self, name: str, payload=None, *, client=None, operation_id=""):
        return self.controller.wait(Action(name, payload or {}, client or self.client, operation_id), timeout=0.1)

    def pump(self):
        self.controller.pump()

    def test_stream_turn_uses_one_session_and_restores_from_snapshot(self):
        self.act("send", {"text": "第一问"})
        self.controller.drain_until_idle()
        self.assertFalse(self.controller.busy)
        self.assertEqual(self.requests[-1][-1]["content"], "第一问")
        snapshot = self.controller.snapshot(self.client)
        self.assertEqual([m["content"] for m in snapshot["session"]["entries"]], ["第一问", "你好，世界"])
        self.assertEqual(snapshot["session"]["entries"][1]["reasoning"], "先思考")
        self.assertEqual(snapshot["session"]["leaf"], self.controller.state.session.leaf)
        self.assertIn("你好", self.output.getvalue())
        stored = json.dumps(snapshot, ensure_ascii=False)
        self.assertNotIn("secret-key", stored)
        self.assertNotIn('"api_key":', stored)

    def test_operation_deduplication_never_sends_twice(self):
        action = Action("send", {"text": "只发一次"}, self.client, "same-id")
        self.assertEqual(self.controller.wait(action, timeout=0.1).status, 202)
        self.pump()
        self.controller.drain_until_idle()
        # 用新 action 模拟网络重试；不得再次执行或发送。
        retry = Action("send", {"text": "只发一次"}, self.client, "same-id")
        result = self.controller.submit(retry)
        self.assertEqual(result.message, "消息已发送")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self.controller.state.session.entries), 2)

    def test_busy_rejects_mutations_and_interrupt_finishes_partial(self):
        entered = threading.Event()
        finish = threading.Event()

        def slow_stream(messages):
            yield "content", "半截"
            entered.set()
            finish.wait(2)
            if api.is_cancelled():
                raise api.ApiCancelled
            yield "content", "不该出现"

        api.stream_chat = slow_stream
        self.act("send", {"text": "开始"})
        self.pump()
        self.assertTrue(entered.wait(2))
        for action, payload in [
            ("new", {}),
            ("preset", {"name": "test.json"}),
            ("edit_begin", {"node_id": "1", "base_version": self.controller.version}),
            ("prompt_edit_commit", {"text": "新提示词", "base_version": self.controller.version}),
        ]:
            result = self.controller.submit(Action(action, payload, self.client))
            self.assertEqual(result.status, 409)
        self.act("interrupt")
        self.assertTrue(self.controller.cancel.is_set())
        finish.set()
        self.controller.drain_until_idle()
        assistant = self.controller.state.session.by_id["2"]
        self.assertEqual(assistant["message"]["content"], "半截")
        self.assertEqual(assistant["message"]["status"], "interrupted")
        self.assertIsNone(self.controller.state.session.leaf)
        self.assertFalse(self.controller.busy)

    def test_browser_pending_branch_is_private(self):
        other = self.controller.new_client()
        self.act("send", {"text": "原始问题"})
        self.controller.drain_until_idle()
        version = self.controller.version
        self.act("branch_prefill", {"node_id": "1", "base_version": version})
        self.assertEqual(self.controller.snapshot(self.client)["local"]["prefill"], "原始问题")
        self.assertFalse(self.controller.snapshot(other)["local"]["branch_pending"])
        self.assertFalse(self.controller.state.branch_pending)
        # 原始分支仍用于另一个标签页；发出方发送前才定位到 user 的父节点。
        self.assertEqual(self.controller.state.session.leaf, "2")
        self.act("send", {"text": "分叉问题"})
        self.controller.drain_until_idle()
        forked = next(e for e in self.controller.state.session.entries if e.get("type") == "message" and e["message"].get("content") == "分叉问题")
        self.assertIsNone(forked["parentId"])
        self.assertIsNone(self.controller.snapshot(self.client)["local"]["pending_parent"])

    def test_pending_branch_is_rejected_after_shared_branch_changes(self):
        other = self.controller.new_client()
        self.act("send", {"text": "原始问题"})
        self.controller.drain_until_idle()
        self.act("branch_prefill", {"node_id": "1", "base_version": self.controller.version})
        # 另一端正常续聊，共享 leaf 与版本都前进了；旧待分叉点必须失效。
        self.act("send", {"text": "另一端的续聊"}, client=other)
        self.controller.drain_until_idle()
        result = self.act("send", {"text": "不应写入"})
        self.assertEqual(result.status, 409)
        self.assertEqual(result.kind, "stale")
        self.assertFalse(self.controller.snapshot(self.client)["local"]["branch_pending"])
        contents = [e["message"].get("content") for e in self.controller.state.session.entries if e.get("type") == "message"]
        self.assertNotIn("不应写入", contents)

    def test_branch_cancel_leaves_resend_mode(self):
        self.act("send", {"text": "原始问题"})
        self.controller.drain_until_idle()
        leaf = self.controller.state.session.leaf
        self.act("branch_prefill", {"node_id": "1", "base_version": self.controller.version})
        local = self.controller.snapshot(self.client)["local"]
        self.assertTrue(local["branch_pending"])
        self.assertEqual(local["prefill"], "原始问题")
        result = self.act("branch_cancel")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.message, "已离开重新发送模式")
        local = self.controller.snapshot(self.client)["local"]
        self.assertFalse(local["branch_pending"])
        self.assertIsNone(local["pending_parent"])
        self.assertEqual(local["prefill"], "")
        # 模式已退出：下一条消息正常接在活动 leaf 后面，不再从 user 的父节点分叉。
        self.act("send", {"text": "继续追问"})
        self.controller.drain_until_idle()
        added = next(e for e in self.controller.state.session.entries if e.get("type") == "message" and e["message"].get("content") == "继续追问")
        self.assertEqual(added["parentId"], leaf)

    def test_webui_pending_branch_truncates_terminal_transcript(self):
        """回归：WebUI 重新发送把 leaf 拉回父节点后，TUI 必须收回旧分支尾巴。

        转录区是增量追加的，如果不重画，旧 leaf 之前那段会和新消息拼在一起，
        屏幕内容与实际分支不一致。
        """

        class RecordingTui:
            def __init__(self):
                self.log = []

            def message(self, role, text=""):
                self.log.append(("message", role, text))

            def streaming_message(self):
                outer = self

                class Handle:
                    def append(self, text, reasoning=False):
                        outer.log.append(("stream", text))

                    def end(self):
                        pass

                return Handle()

            def set_busy(self, busy):
                pass

            def clear_transcript(self):
                self.log.append("clear")
                return True

            def replay_branch(self, session, focus_id=None):
                ids = tuple(e["id"] for e in session.path_entries())
                self.log.append(("replay", focus_id, ids))

        tui = RecordingTui()
        self.controller.bind_terminal_tui(tui)
        self.act("send", {"text": "第一问"})
        self.controller.drain_until_idle()
        self.act("send", {"text": "第二问"})
        self.controller.drain_until_idle()
        # #1 第一问 / #2 回答 / #3 第二问 / #4 回答
        self.act("branch_prefill", {"node_id": "3", "base_version": self.controller.version})
        start = len(tui.log)
        self.act("send", {"text": "重发的第二问"})
        self.controller.drain_until_idle()
        tail = tui.log[start:]
        # 先把画面截到分叉点 #2（只剩 #1 #2），然后才追加重发的新消息。
        self.assertEqual(tail[0], "clear")
        self.assertEqual(tail[1], ("replay", "2", ("1", "2")))
        self.assertEqual(tail[2], ("message", "user", "重发的第二问"))
        path = self.controller.state.session.path_entries()
        # 新消息确实接在分叉点 #2 上，路径上不再有旧回答。
        self.assertEqual([e["message"].get("content") for e in path], ["第一问", "你好，世界", "重发的第二问", "你好，世界"])
        self.assertEqual(path[2]["parentId"], "2")

    def test_edit_copies_descendants_and_rejects_stale_version(self):
        self.act("send", {"text": "原始问题"})
        self.controller.drain_until_idle()
        stale = self.controller.version - 1
        result = self.act("edit_begin", {"node_id": "2", "base_version": stale})
        self.assertEqual(result.status, 409)
        version = self.controller.version
        result = self.act("edit_begin", {"node_id": "2", "base_version": version})
        self.assertEqual(result.data["edit"]["original"], "你好，世界")
        self.assertIsNone(self.controller.snapshot(self.controller.new_client())["local"]["edit"])
        result = self.act("edit_commit", {"text": "改过的回答", "base_version": version})
        self.assertTrue(result.ok, result.message)
        loaded = load_session(self.controller.state.session.path)
        self.assertEqual(len([e for e in loaded.entries if e.get("type") == "message"]), 3)
        edited = next(e for e in loaded.entries if e.get("type") == "message" and e["message"].get("edited"))
        self.assertEqual(edited["message"]["content"], "改过的回答")
        self.assertEqual(loaded.leaf, edited["id"])

    def test_query_is_private_and_snapshot_does_not_leak_it(self):
        self.act("command", {"text": "/help"})
        self.pump()
        self.assertNotIn("/exit", self.output.getvalue())
        self.assertTrue(any(e["type"] == "operation_result" for e in self.controller.bus.after(0)))
        self.assertNotIn("query", self.controller.snapshot(self.client))

    def test_plain_web_reads_stdin_in_background_and_still_lands_messages(self):
        old_stdin = sys.stdin
        sys.stdin = io.StringIO("终端问题\n/exit\n")
        try:
            entry.run_plain_web(self.controller)
        finally:
            sys.stdin = old_stdin
        messages = [
            entry["message"]["content"]
            for entry in self.controller.state.session.path_entries()
            if entry.get("type") == "message"
        ]
        self.assertEqual(messages, ["终端问题", "你好，世界"])
        self.assertFalse(self.controller.state.running)
        self.assertNotIn("[回答] 终端问题", self.output.getvalue())

    def test_web_help_and_command_hints_avoid_tui_only_wording(self):
        result = self.act("command", {"text": "/help"})
        self.assertEqual(result.kind, "query")
        self.assertIn("退出整个进程", result.data["text"])
        self.assertNotIn("仅 TUI", result.data["text"])
        descriptions = [c["description"] for c in self.controller.snapshot(self.client)["commands"]]
        self.assertFalse(any("仅 TUI" in text or "Ctrl+P" in text for text in descriptions))
        self.assertIn("退出整个进程", descriptions)

    def test_private_query_is_not_broadcast(self):
        other = self.controller.new_client()
        bus = self.controller.bus
        token_a, out_a, _ = bus.subscribe(bus.sequence, client_id=self.client)
        token_b, out_b, _ = bus.subscribe(bus.sequence, client_id=other)
        try:
            # 首次订阅（序号为 0）会先要求快照；清掉这条基础设施事件再断言私有结果。
            while not out_a.empty():
                out_a.get_nowait()
            while not out_b.empty():
                out_b.get_nowait()
            result = self.act("command", {"text": "/system"})
            self.assertIn("测试提示词", result.data["text"])
            received = []
            while not out_a.empty():
                received.append(out_a.get_nowait())
            self.assertTrue(any(e["type"] == "operation_result" for e in received))
            self.assertTrue(out_b.empty())
            snapshot = self.controller.snapshot(other)
            self.assertNotIn("system_prompt", snapshot["session"])
            self.assertNotIn("测试提示词", json.dumps(snapshot, ensure_ascii=False))
        finally:
            bus.unsubscribe(token_a)
            bus.unsubscribe(token_b)

    def test_new_resume_preset_and_thinking_share_state(self):
        self.act("send", {"text": "旧会话"})
        self.controller.drain_until_idle()
        old = self.controller.state.session
        self.act("new")
        self.assertIsNot(self.controller.state.session, old)
        self.assertIsNone(self.controller.state.session.leaf)
        self.act("resume", {"session": old.id})
        self.assertEqual(self.controller.state.session.id, old.id)
        self.act("think", {"enabled": False})
        self.assertFalse(presets.thinking())
        self.assertFalse(self.controller.snapshot(self.client)["settings"]["thinking"])
        self.act("show_reasoning", {"enabled": False})
        self.assertFalse(config.SHOW_REASONING)

    def test_clone_set_prompt_and_export(self):
        self.act("send", {"text": "保留我"})
        self.controller.drain_until_idle()
        old_id = self.controller.state.session.id
        self.act("clone")
        self.assertNotEqual(self.controller.state.session.id, old_id)
        prompt = config.PROMPTS_DIR / "new-prompt.md"
        prompt.write_text("新的系统提示词", encoding="utf-8")
        self.act("set_prompt", {"name": prompt.name})
        self.assertEqual(self.controller.state.session.system_prompt, "新的系统提示词")
        result = self.act("export")
        self.assertTrue(Path(result.data["path"]).is_file())

    def test_set_prompt_without_name_opens_panel(self):
        (config.PROMPTS_DIR / "另一个.md").write_text("另一个提示词", encoding="utf-8")
        result = self.act("set_prompt", {})
        self.assertEqual(result.data["panel"], "prompt")
        listed = self.controller.snapshot(self.client)["settings"]
        self.assertEqual(listed["prompt_file"], "prompt.md")
        self.assertEqual(
            [(item["name"], item["valid"]) for item in listed["prompts"]],
            [("prompt.md", True), ("另一个.md", True)],
        )

    def test_set_prompt_rejects_paths_and_unknown_names(self):
        for bad in (str(config.PROMPTS_DIR / "x.md"), "不存在.md"):
            result = self.act("set_prompt", {"name": bad})
            self.assertEqual(result.status, 400)
        self.assertEqual(self.controller.state.session.system_prompt, "测试提示词")

    def test_edit_prompt_is_private_and_commit_persists(self):
        self.act("send", {"text": "第一问"})
        self.controller.drain_until_idle()
        other = self.controller.new_client()
        bus = self.controller.bus
        token_a, out_a, _ = bus.subscribe(bus.sequence, client_id=self.client)
        token_b, out_b, _ = bus.subscribe(bus.sequence, client_id=other)
        try:
            # 首次订阅（序号为 0）会先要求快照；清掉这条基础设施事件再断言私有结果。
            while not out_a.empty():
                out_a.get_nowait()
            while not out_b.empty():
                out_b.get_nowait()

            result = self.act("command", {"text": "/edit-prompt"})
            self.assertEqual(result.kind, "local_context")
            self.assertEqual(result.data["prompt_edit"]["text"], "测试提示词")
            base_version = result.data["prompt_edit"]["base_version"]
            self.assertEqual(base_version, self.controller.version)
            # 提示词正文只走发起者的私有结果：别的标签页与任何快照都看不到
            self.assertTrue(out_b.empty())
            self.assertNotIn(
                "测试提示词",
                json.dumps(self.controller.snapshot(other), ensure_ascii=False),
            )

            result = self.act(
                "prompt_edit_commit",
                {"text": "  改过的提示词  ", "base_version": base_version},
            )
            self.assertTrue(result.ok, result.message)
            self.assertEqual(result.kind, "prompt_edit_committed")
            self.assertEqual(self.controller.state.session.system_prompt, "改过的提示词")

            path = self.controller.state.session.path
            header = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(header["system_prompt"], "测试提示词")   # 首行一个字节都不动
            self.assertEqual(load_session(path).system_prompt, "改过的提示词")

            events = []
            while not out_b.empty():
                events.append(out_b.get_nowait())
            self.assertTrue(any(e["type"] == "settings_changed" for e in events))
            self.assertNotIn("改过的提示词", json.dumps(events, ensure_ascii=False))
            self.assertNotIn(
                "改过的提示词",
                json.dumps(self.controller.snapshot(other), ensure_ascii=False),
            )
        finally:
            bus.unsubscribe(token_a)
            bus.unsubscribe(token_b)

    def test_prompt_edit_commit_rejects_blank_unchanged_and_stale(self):
        self.act("send", {"text": "第一问"})
        self.controller.drain_until_idle()
        version = self.controller.version
        for payload, status in [
            ({"text": "   ", "base_version": version}, 422),
            ({"text": "测试提示词", "base_version": version}, 422),
            ({"text": "新提示词", "base_version": version - 1}, 409),
        ]:
            result = self.act("prompt_edit_commit", payload)
            self.assertEqual(result.status, status, result.message)
        self.assertEqual(self.controller.state.session.system_prompt, "测试提示词")
        self.assertFalse(
            [
                entry
                for entry in self.controller.state.session.entries
                if entry.get("type") == "setting" and "system_prompt" in entry
            ]
        )

    def test_plain_terminal_goes_through_controller_without_double_output(self):
        action = Action("command", {"text": "/help"}, "terminal")
        self.controller.wait(action, timeout=0.1)
        self.pump()
        self.assertIn("/exit", self.output.getvalue())
        self.assertFalse(any(e["type"] == "branch_replaced" for e in self.controller.bus.after(0)))

    def test_event_bus_replay_and_gap(self):
        bus = EventBus(history=2)
        bus.publish("notice", {"n": 1})
        bus.publish("notice", {"n": 2})
        bus.publish("notice", {"n": 3})
        self.assertEqual([e["data"]["n"] for e in bus.after(1)], [2, 3])
        token, outbox, replay = bus.subscribe(0)
        self.assertEqual(outbox.get_nowait()["type"], "snapshot_required")
        bus.unsubscribe(token)
        token, outbox, replay = bus.subscribe(2)
        self.assertTrue(replay)
        self.assertEqual(outbox.get_nowait()["data"]["n"], 3)
        bus.unsubscribe(token)

    def test_parse_web_arguments_and_lazy_import(self):
        args = entry.parse_args(["--webui", "--webui-port", "9000"])
        self.assertTrue(args.webui)
        self.assertEqual(args.webui_port, 9000)
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                entry.parse_args(["--webui-port", "9000"])
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                entry.parse_args(["--webui", "--webui-port", "0"])
        self.assertEqual(entry.parse_args([]).webui_port, None)

    def test_parse_webui_host_argument(self):
        self.assertEqual(entry.parse_args(["--webui", "--webui-host", "0.0.0.0"]).webui_host, "0.0.0.0")
        self.assertEqual(entry.parse_args(["--webui", "--webui-host", " 192.168.1.5 "]).webui_host, "192.168.1.5")
        self.assertEqual(entry.parse_args(["--webui", "--webui-host", "::1"]).webui_host, "::1")
        self.assertEqual(entry.parse_args(["--webui", "--webui-host", "lan-host.local"]).webui_host, "lan-host.local")
        self.assertEqual(entry.parse_args([]).webui_host, None)
        for argv in (
            ["--webui-host", "0.0.0.0"],                    # 没开 --webui
            ["--webui", "--webui-host", ""],                # 空
            ["--webui", "--webui-host", "0.0.0.0:9000"],    # 端口写进 host
            ["--webui", "--webui-host", "http://0.0.0.0"],  # 带协议
            ["--webui", "--webui-host", "bad host"],        # 空格
        ):
            with self.subTest(argv=argv), self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                entry.parse_args(argv)


class FlaskAPITests(WebUITestBase):
    def setUp(self):
        super().setUp()
        from chatcli.web.server import create_app
        self.app = create_app(self.controller)
        self.http = self.app.test_client()

    def test_static_snapshot_and_no_secret(self):
        self.assertEqual(self.http.get("/").status_code, 200)
        with self.http.get("/static/app.js") as response:
            self.assertEqual(response.status_code, 200)
        self.assertEqual(self.http.get("/api/state").status_code, 400)
        response = self.http.get("/api/state?new_client=1")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("secret-key", response.get_data(as_text=True))
        self.assertNotIn('"system_prompt":', response.get_data(as_text=True))
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_state_reports_listen_scope(self):
        from types import SimpleNamespace

        from chatcli.web.server import create_app

        # 直接 create_app（测试里没有 WebServer）时不能凭空造出监听信息。
        self.assertNotIn("web", self.http.get("/api/state?new_client=1").get_json())
        app = create_app(self.controller, web_server=SimpleNamespace(
            host="0.0.0.0", url="http://127.0.0.1:8765/", loopback=False, wildcard=True,
        ))
        with app.test_client() as client:
            data = client.get("/api/state?new_client=1").get_json()
        self.assertEqual(data["web"], {
            "host": "0.0.0.0", "url": "http://127.0.0.1:8765/",
            "loopback": False, "wildcard": True,
        })

    def test_post_action_and_validation(self):
        response = self.http.post("/api/actions", json={
            "client_id": self.client, "action": "command", "operation_id": "help-1", "payload": {"text": "/help"},
        })
        self.assertEqual(response.status_code, 202)
        self.pump()
        self.assertIn((self.client, "help-1"), self.controller._operations)
        self.assertEqual(self.http.post("/api/actions", json={"client_id": self.client, "action": "command", "payload": []}).status_code, 400)
        self.assertEqual(self.http.post("/api/actions", json={"client_id": "invalid", "action": "new", "payload": {}}).status_code, 400)

    def test_flask_error_log_goes_to_notice_not_stderr(self):
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.app.logger.error("boom")
        self.assertEqual(errors.getvalue(), "")
        self.assertIn("[WebUI] boom", self.output.getvalue())

    def test_sse_initial_snapshot_and_live_delta(self):
        response = self.http.get("/api/events", buffered=False)
        iterator = response.response
        first = next(iterator).decode("utf-8")
        second = next(iterator).decode("utf-8")
        self.assertIn("retry:", first)
        self.assertIn("event: snapshot_required", second)
        self.controller.submit(Action("send", {"text": "流式"}, self.client))
        self.pump()
        self.controller.drain_until_idle()
        events = []
        # 读取已发布事件直到结束；queue 超时会在下个 15 秒心跳才到，
        # 故这里仅读取本测试明确会产生的有限数量事件。
        for _ in range(10):
            events.append(next(iterator).decode("utf-8"))
        text = "".join(events)
        self.assertIn("event: message_started", text)
        self.assertIn("event: message_delta", text)
        self.assertIn("你好", text)
        response.close()

    def test_web_exit_ends_shared_process(self):
        self.http.post("/api/actions", json={"client_id": self.client, "action": "command", "payload": {"text": "/exit"}})
        self.pump()
        self.assertFalse(self.controller.state.running)


class WebListenAddressTests(unittest.TestCase):
    """--webui-host 的地址投影：绑定地址与“能贴进浏览器的 URL”是两回事。"""

    def test_public_url_never_returns_a_wildcard(self):
        from chatcli.web.server import public_url

        self.assertEqual(public_url("127.0.0.1", 8765), "http://127.0.0.1:8765/")
        self.assertEqual(public_url("0.0.0.0", 9000), "http://127.0.0.1:9000/")
        self.assertEqual(public_url("::", 8765), "http://[::1]:8765/")
        self.assertEqual(public_url("::1", 8765), "http://[::1]:8765/")
        self.assertEqual(public_url("lan.local", 8765), "http://lan.local:8765/")

    def test_loopback_detection(self):
        from chatcli.web.server import is_loopback_host

        for host in ("127.0.0.1", "127.0.0.5", "::1", "localhost"):
            self.assertTrue(is_loopback_host(host), host)
        for host in ("0.0.0.0", "::", "192.168.1.5", "lan.local"):
            self.assertFalse(is_loopback_host(host), host)


class WebServerLoggingTests(WebUITestBase):
    def test_request_logs_are_silent_and_stderr_is_clean(self):
        import socket

        import requests

        from chatcli.web.server import WebServer

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        errors = io.StringIO()
        with redirect_stderr(errors):
            server = WebServer(self.controller, port=port)
            server.start()
            try:
                state = requests.get(f"{server.url}api/state?new_client=1", timeout=5)
                page = requests.get(server.url, timeout=5)
            finally:
                server.stop()
        self.assertEqual(state.status_code, 200)
        self.assertEqual(page.status_code, 200)
        # Werkzeug 访问日志、Flask 启动提示都不能落到 stderr / stdout。
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
