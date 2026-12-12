# -*- coding: utf-8 -*-
"""main.py + chatcli/ 的离线测试：不连模型服务，不读写真实的 prompt.md。

补丁原则：全局状态归谁就补谁——路径补 `config`、采样补 `sampling`、HTTP 补 `api`。
不要给 `from x import Y` 拷出来的副本赋值，那样改了不生效。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main as entry  # noqa: E402  仓库根的入口模块
from chatcli import api, config, console, export, presets, sessions, transcript, tree, ui  # noqa: E402
from chatcli.commands import HELP_TEXT  # noqa: E402
from chatcli.turn import begin_turn  # noqa: E402


def read_jsonl(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class ChatTestBase(unittest.TestCase):
    # 子类可以关掉，用测试自己控制 presets/ 的初始状态（空目录引导的用例）
    WRITE_PRESETS = True

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)

        self.prompt_file = base / "prompt.md"
        self.prompt_file.write_text("TEST SYSTEM PROMPT", encoding="utf-8")
        self.sessions_dir = base / "sessions"
        self.presets_dir = base / "presets"
        self.prompts_dir = base / "prompts"
        self.prompts_dir.mkdir()

        self._saved = {
            "SYSTEM_PROMPT_FILE": config.SYSTEM_PROMPT_FILE,
            "DEFAULT_PROMPT_FILE": config.DEFAULT_PROMPT_FILE,
            "SESSIONS_DIR": config.SESSIONS_DIR,
            "EXPORTS_DIR": config.EXPORTS_DIR,
            "PRESETS_DIR": config.PRESETS_DIR,
            "PROMPTS_DIR": config.PROMPTS_DIR,
            "SHOW_REASONING": config.SHOW_REASONING,
            "stream_chat": api.stream_chat,
        }
        config.SYSTEM_PROMPT_FILE = self.prompt_file
        config.DEFAULT_PROMPT_FILE = self.prompt_file
        config.SESSIONS_DIR = self.sessions_dir
        config.EXPORTS_DIR = base / "exports"
        config.PRESETS_DIR = self.presets_dir
        config.PROMPTS_DIR = self.prompts_dir
        presets.reset_state()
        presets.ensure_dir()
        if self.WRITE_PRESETS:
            presets.write_default(
                "deepseek.json", api_key="test-key-3", base_url="https://gw.example/v1"
            )
            presets.activate("deepseek.json")
        api.stream_chat = self._fake_stream

        self.requests: list[list[dict]] = []
        self.last_stderr = ""

    def tearDown(self) -> None:
        config.SYSTEM_PROMPT_FILE = self._saved["SYSTEM_PROMPT_FILE"]
        config.DEFAULT_PROMPT_FILE = self._saved["DEFAULT_PROMPT_FILE"]
        config.SESSIONS_DIR = self._saved["SESSIONS_DIR"]
        config.EXPORTS_DIR = self._saved["EXPORTS_DIR"]
        config.PRESETS_DIR = self._saved["PRESETS_DIR"]
        config.PROMPTS_DIR = self._saved["PROMPTS_DIR"]
        config.SHOW_REASONING = self._saved["SHOW_REASONING"]
        api.stream_chat = self._saved["stream_chat"]
        presets.reset_state()

    # -- helpers -------------------------------------------------------
    def _fake_stream(self, messages):
        self.requests.append([dict(message) for message in messages])
        yield "reasoning", "思考内容"
        yield "content", "回答内容"
        yield "usage", {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        yield "finish", "stop"

    def add_preset(self, name: str, **fields) -> Path:
        """另写一份 preset（默认与 deepseek.json 同源，可覆盖任意字段）。"""
        payload = presets.default_payload(
            api_key="test-key-3", base_url="https://gw.example/v1"
        )
        payload.update(fields)
        path = self.presets_dir / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def settings(self, path: Path | None = None) -> list[dict]:
        return [obj for obj in self.objects(path) if obj.get("type") == "setting"]

    def run_cli(self, lines: list[str], argv: list[str] | None = None) -> tuple[int, str]:
        iterator = iter(lines)
        output = io.StringIO()
        errors = io.StringIO()

        def fake_input(prompt: str = "") -> str:
            print(prompt, end="")
            try:
                return next(iterator)
            except StopIteration:
                raise EOFError

        with mock.patch("builtins.input", fake_input), redirect_stdout(output), mock.patch(
            "sys.stderr", errors
        ):
            code = entry.main(argv or [])
        self.last_stderr = errors.getvalue()
        return code, output.getvalue()

    def session_files(self) -> list[Path]:
        return sorted(config.SESSIONS_DIR.glob("*.jsonl"))

    def only_session(self) -> Path:
        files = self.session_files()
        self.assertEqual(len(files), 1, files)
        return files[0]

    def objects(self, path: Path | None = None) -> list[dict]:
        return read_jsonl(path or self.only_session())

    def messages(self, path: Path | None = None) -> list[dict]:
        return [obj for obj in self.objects(path) if obj.get("type") == "message"]

    def leaves(self, path: Path | None = None) -> list[dict]:
        return [obj for obj in self.objects(path) if obj.get("type") == "leaf"]


class SessionPersistenceTests(ChatTestBase):
    def test_new_session_persists_header_and_turns(self) -> None:
        code, out = self.run_cli(["你好", "/exit"])
        self.assertEqual(code, 0)

        objects = self.objects()
        header = objects[0]
        self.assertEqual(header["type"], "session")
        self.assertEqual(header["version"], 2)
        self.assertEqual(header["model_preset"], "deepseek.json")
        self.assertTrue(header["thinking"])
        # 具体参数不进会话文件：模型/协议/采样只在 preset 里
        self.assertNotIn("model", header)
        self.assertEqual(header["system_prompt"], "TEST SYSTEM PROMPT")
        self.assertEqual(
            header["system_prompt_sha256"],
            hashlib.sha256(b"TEST SYSTEM PROMPT").hexdigest(),
        )

        messages = [obj for obj in objects if obj["type"] == "message"]
        self.assertEqual([m["message"]["role"] for m in messages], ["user", "assistant"])
        self.assertEqual(messages[0]["id"], "1")
        self.assertIsNone(messages[0]["parentId"])
        self.assertEqual(messages[1]["parentId"], "1")
        self.assertEqual(messages[1]["message"]["content"], "回答内容")
        self.assertEqual(messages[1]["message"]["reasoning"], "思考内容")
        self.assertEqual(messages[1]["message"]["usage"]["total_tokens"], 15)
        for field in ("sampling", "model", "provider"):
            self.assertNotIn(field, messages[1]["message"])
        self.assertIn("回答内容", out)

    def test_no_file_before_first_message(self) -> None:
        code, out = self.run_cli(["/session", "/exit"])
        self.assertEqual(code, 0)
        self.assertEqual(self.session_files(), [])
        self.assertIn("未保存", out)

    def test_continue_replays_archived_prompt(self) -> None:
        self.run_cli(["第一句", "/exit"])
        self.prompt_file.write_text("CHANGED PROMPT", encoding="utf-8")

        self.requests.clear()
        code, out = self.run_cli(["第二句", "/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(
            self.requests[0][0],
            {"role": "system", "content": "TEST SYSTEM PROMPT"},
        )
        self.assertEqual(
            [m["role"] for m in self.requests[0]],
            ["system", "user", "assistant", "user"],
        )
        self.assertIn("不一致", out)

    def test_new_command_starts_another_file(self) -> None:
        self.run_cli(["甲", "/new", "乙", "/exit"])
        files = self.session_files()
        self.assertEqual(len(files), 2)
        first_words = sorted(
            self.messages(path)[0]["message"]["content"] for path in files
        )
        self.assertEqual(set(first_words), {"甲", "乙"})

    def test_session_restores_preset_and_thinking(self) -> None:
        self.add_preset("other.json", model="other-model")
        self.run_cli(["/preset other.json", "/think off", "问题", "/exit"])

        # 模拟重启：运行时回到默认 preset + 思考开
        presets.reset_state()
        presets.activate("deepseek.json")
        self.assertTrue(presets.thinking())

        code, out = self.run_cli(["/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        self.assertEqual(presets.current_name(), "other.json")
        self.assertFalse(presets.thinking())
        self.assertIn("预设 other.json · openai · 模型 other-model · 思考 关", out)
        self.assertNotIn("已恢复上次设置", out)

    def test_startup_prints_the_preset_exactly_once(self) -> None:
        self.run_cli(["问题", "/exit"])
        code, out = self.run_cli(["/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        self.assertIn("流式对话 CLI", out)
        self.assertEqual(out.count("预设 deepseek.json"), 1)

    def test_set_and_reset_are_gone(self) -> None:
        code, out = self.run_cli(["/set temperature=0.2", "/reset", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("[未知命令] /set", out)
        self.assertIn("[未知命令] /reset", out)

    def test_corrupt_line_is_skipped(self) -> None:
        self.run_cli(["问题", "/exit"])
        path = self.only_session()
        with path.open("a", encoding="utf-8") as fh:
            fh.write("{broken json\n")

        session = sessions.load_session(path)
        self.assertEqual(len(session.context_messages()), 2)

    def test_corrupt_header_is_rejected(self) -> None:
        self.sessions_dir.mkdir(parents=True)
        path = self.sessions_dir / "bad.jsonl"
        path.write_text("hello\n", encoding="utf-8")
        with self.assertRaises(sessions.SessionError):
            sessions.load_session(path)

    def test_prefix_lookup(self) -> None:
        self.run_cli(["问题", "/exit"])
        path = self.only_session()
        session_id = read_jsonl(path)[0]["id"]

        found = sessions.find_session_by_prefix(session_id[:4])
        self.assertEqual(found.resolve(), path.resolve())
        with self.assertRaises(sessions.SessionError):
            sessions.find_session_by_prefix("zzzzzz")

    def test_picker_returns_selected_session(self) -> None:
        self.run_cli(["甲", "/exit"])
        first = self.only_session()
        self.run_cli(["乙", "/exit"])
        second = [p for p in self.session_files() if p != first][0]

        os.utime(first, (1000, 1000))
        os.utime(second, (2000, 2000))

        with mock.patch("builtins.input", lambda prompt="": "1"), redirect_stdout(io.StringIO()):
            picked = sessions.pick_session(None)
        self.assertIsNotNone(picked)
        self.assertEqual(picked.path.resolve(), second.resolve())

    def test_picker_title_is_single_line(self) -> None:
        """回归：两行标题里的 `\\n` 会把浮层上边框从“：”到右上角整段吃掉。"""
        self.run_cli(["甲", "/exit"])

        class FakeUI:
            title = None

            def choose(
                self, title, rows, prompt, extra_keys=None, hint=None, initial_key=None
            ):
                self.title = title
                return None

        fake = FakeUI()
        previous = ui.current()
        ui.set_current(fake)
        try:
            self.assertIsNone(sessions.pick_session(None))
        finally:
            ui.set_current(previous)
        self.assertNotIn("\n", fake.title)
        self.assertIn("已保存的会话", fake.title)
        self.assertNotIn("上下文", fake.title)   # 第二行说明已移除

    def test_picker_colors_the_current_session_like_the_title(self) -> None:
        """当前会话不再缀“←当前”，改为整行用标题同色（CYAN）标出。"""
        self.run_cli(["甲问题", "/exit"])
        first = self.only_session()
        self.run_cli(["乙问题", "/exit"])
        current = sessions.load_session(first)

        def always_color(text: str, color: str) -> str:
            return f"{color}{text}{console.RESET}"

        out = io.StringIO()
        with mock.patch.object(console, "colorize", side_effect=always_color):
            with mock.patch("builtins.input", lambda prompt="": ""):
                with redirect_stdout(out):
                    self.assertIsNone(sessions.pick_session(current))
        listing = out.getvalue()

        self.assertNotIn("←当前", listing)
        current_line = next(line for line in listing.splitlines() if "甲问题" in line)
        other_line = next(line for line in listing.splitlines() if "乙问题" in line)
        self.assertIn(console.CYAN, current_line)
        self.assertNotIn(console.CYAN, other_line)

    def test_picker_separates_context_and_cumulative_tokens(self) -> None:
        """picker 的两个 token 口径：上下文只算当前分支最近一次请求，累计数全文件。

        文件里 #3/#4 是被回退掉的旧分支：#4 的 220 只进「累计」，不进「上下文」。
        """
        self.sessions_dir.mkdir(parents=True)
        path = self.sessions_dir / "20260101-000000_abcdef12.jsonl"
        entries = [
            {
                "type": "session", "version": 1, "id": "abcdef12",
                "timestamp": "2026-01-01T00:00:00+08:00", "model": "m",
                "system_prompt": "S", "system_prompt_sha256": "x", "system_prompt_chars": 1,
            },
            {"type": "message", "id": "1", "parentId": None,
             "message": {"role": "user", "content": "甲"}},
            {"type": "message", "id": "2", "parentId": "1",
             "message": {"role": "assistant", "content": "答1",
                         "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}}},
            {"type": "message", "id": "3", "parentId": "2",
             "message": {"role": "user", "content": "乙(旧)"}},
            {"type": "message", "id": "4", "parentId": "3",
             "message": {"role": "assistant", "content": "答2(旧)",
                         "usage": {"prompt_tokens": 200, "completion_tokens": 20, "total_tokens": 220}}},
            {"type": "leaf", "id": "5", "parentId": "4", "targetId": "2"},
            {"type": "message", "id": "6", "parentId": "2",
             "message": {"role": "user", "content": "乙(新)"}},
            {"type": "message", "id": "7", "parentId": "6",
             "message": {"role": "assistant", "content": "答2(新)",
                         "usage": {"prompt_tokens": 130, "completion_tokens": 15, "total_tokens": 145}}},
        ]
        path.write_text(
            "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries),
            encoding="utf-8",
        )

        meta = sessions.session_meta(path)
        self.assertEqual(meta["messages"], 4)  # 分支外 #3/#4 不算条数
        self.assertEqual(meta["context_tokens"], 145)  # 最近一次请求 130+15
        self.assertEqual(meta["total_tokens"], 475)  # 110+220+145

        out = io.StringIO()
        with mock.patch("builtins.input", lambda prompt="": ""), redirect_stdout(out):
            self.assertIsNone(sessions.pick_session(None))
        listing = out.getvalue()
        self.assertIn("上下文", listing)
        self.assertIn("145", listing)
        self.assertIn("475", listing)


class TurnRollbackTests(ChatTestBase):
    def test_interrupt_keeps_record_and_rolls_back(self) -> None:
        def interrupted_stream(messages):
            yield "content", "半截"
            raise KeyboardInterrupt

        api.stream_chat = interrupted_stream
        code, out = self.run_cli(["问题", "/exit"])
        self.assertEqual(code, 0)

        messages = self.messages()
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[1]["message"]["status"], "interrupted")
        self.assertEqual(messages[1]["message"]["content"], "半截")
        self.assertIsNone(self.leaves()[-1]["targetId"])

        session = sessions.load_session(self.only_session())
        self.assertEqual(session.context_messages(), [])
        self.assertIn("已中断", out)

    def test_error_stores_summary_and_rolls_back(self) -> None:
        def failing_stream(messages):
            yield "content", "部分"
            raise RuntimeError("HTTP 500: " + "x" * 400)

        api.stream_chat = failing_stream
        code, _ = self.run_cli(["问题", "/exit"])
        self.assertEqual(code, 0)

        objects = self.objects()
        errors = [obj for obj in objects if obj["type"] == "error"]
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0]["message"].startswith("HTTP 500:"))
        self.assertLessEqual(len(errors[0]["message"]), 201)
        self.assertEqual(errors[0]["parentId"], "1")

        messages = [obj for obj in objects if obj["type"] == "message"]
        self.assertEqual(len(messages), 1)  # 只有 user，部分回答不落盘
        self.assertIsNone(self.leaves()[-1]["targetId"])

    def test_empty_answer_is_treated_as_error(self) -> None:
        def empty_stream(messages):
            yield "finish", "length"

        api.stream_chat = empty_stream
        self.run_cli(["问题", "/exit"])

        errors = [obj for obj in self.objects() if obj["type"] == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("空回答", errors[0]["message"])
        self.assertIsNone(self.leaves()[-1]["targetId"])

    def test_selecting_error_redirects_to_user_edit(self) -> None:
        def failing_stream(messages):
            yield "content", ""
            raise RuntimeError("boom")

        api.stream_chat = failing_stream
        self.run_cli(["问题", "/exit"])
        error_id = [obj for obj in self.objects() if obj["type"] == "error"][0]["id"]

        self.requests.clear()
        self.run_cli(["/tree", error_id, "", "/exit"], argv=["--continue"])
        messages = self.messages()
        self.assertEqual(messages[-2]["message"]["content"], "问题")
        self.assertIsNone(messages[-2]["parentId"])

    def test_edit_is_unavailable_in_plain_mode(self) -> None:
        """/edit 只服务于 TUI；行模式下只提示不可用，不能碰会话。"""
        self.run_cli(["问题", "/exit"])
        before = self.objects()
        code, out = self.run_cli(["/edit 1", "/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        self.assertIn("/edit 仅在全屏 TUI 下可用", out)
        self.assertEqual(self.objects(), before)

    def test_edit_prompt_is_unavailable_in_plain_mode(self) -> None:
        """/edit-prompt 同理：行模式只提示，提示词与会话都不动。"""
        self.run_cli(["问题", "/exit"])
        before = self.objects()
        code, out = self.run_cli(["/edit-prompt", "/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        self.assertIn("/edit-prompt 仅在全屏 TUI 下可用", out)
        self.assertEqual(self.objects(), before)


class TreeNavigationTests(ChatTestBase):
    def test_tree_select_assistant_branches_from_it(self) -> None:
        self.run_cli(["第一句", "/exit"])
        code, out = self.run_cli(["/tree", "2", "第二句", "/exit"], argv=["--continue"])
        self.assertEqual(code, 0)

        messages = self.messages()
        self.assertEqual(len(messages), 4)
        self.assertEqual(messages[2]["parentId"], "2")
        self.assertEqual(messages[2]["message"]["content"], "第二句")
        self.assertIn("[2]", out)

    def test_tree_user_empty_input_resends(self) -> None:
        self.run_cli(["原始问题", "/exit"])
        self.requests.clear()
        self.run_cli(["/tree", "1", "", "/exit"], argv=["--continue"])

        messages = self.messages()
        self.assertEqual(len(messages), 4)
        self.assertEqual(messages[2]["message"]["content"], "原始问题")
        self.assertIsNone(messages[2]["parentId"])
        self.assertEqual(self.requests[0][-1]["content"], "原始问题")
        # 预览时 leaf 已在内存里指向父节点，发送时不用再写 leaf 记录；
        # 新 user 的 parentId 已经记录了分叉点。
        self.assertEqual(self.leaves(), [])

    def test_tree_user_input_replaces_text(self) -> None:
        self.run_cli(["原始问题", "/exit"])
        self.run_cli(["/tree", "1", "改写后的问题", "/exit"], argv=["--continue"])

        messages = self.messages()
        self.assertEqual(messages[2]["message"]["content"], "改写后的问题")
        self.assertIsNone(messages[2]["parentId"])

    def test_tree_user_cancel_restores_leaf(self) -> None:
        """选中 user 只改内存预览，不写 leaf 记录，所以退出后文件里的 leaf 不变。"""
        self.run_cli(["第一句", "/exit"])
        before = self.leaves()
        self.run_cli(["/tree", "1", "/exit"], argv=["--continue"])

        self.assertEqual(len(self.messages()), 2)
        self.assertEqual(self.leaves(), before)  # 没有任何新的 leaf 记录

    def test_tree_user_prefill_is_not_persisted_until_sent(self) -> None:
        """预填后直接退出：输入区里那行字不应被当成消息写进会话。"""
        self.run_cli(["第一句", "/exit"])
        self.run_cli(["/tree", "1", "/exit"], argv=["--continue"])
        self.assertEqual(len(self.messages()), 2)

    def test_switching_session_clears_pending_branch(self) -> None:
        """回归：/new 之后旧会话布下的分叉点不能招到新会话上。"""
        self.run_cli(["第一句", "/exit"])
        self.run_cli(["/tree", "1", "/new", "新会话首句", "/exit"], argv=["--continue"])

        # /new 会再开一个文件，所以不能只拿 only_session()，得找出装「新会话首句」的那个
        target = None
        for path in self.session_files():
            if "新会话首句" in path.read_text(encoding="utf-8"):
                target = path
        self.assertIsNotNone(target)
        session = sessions.load_session(target)
        users = [
            e for e in session.entries
            if e.get("type") == "message" and e["message"]["role"] == "user"
        ]
        self.assertTrue(users)
        # 布下的分叉点指向旧会话的根（None），如果没清就会在写 user 消息时被 set_leaf 应用
        self.assertIsNone(users[0].get("parentId"), users[0])
        self.assertFalse(any(e.get("type") == "leaf" for e in session.entries))

    def test_tree_zero_starts_new_root(self) -> None:
        self.run_cli(["第一句", "/exit"])
        self.run_cli(["/tree", "0", "新根问题", "/exit"], argv=["--continue"])

        messages = self.messages()
        self.assertEqual(messages[2]["message"]["content"], "新根问题")
        self.assertIsNone(messages[2]["parentId"])

        session = sessions.load_session(self.only_session())
        self.assertEqual(
            [m["content"] for m in session.context_messages()],
            ["新根问题", "回答内容"],
        )

    def test_user_only_tree_folds_to_users(self) -> None:
        self.run_cli(["第一句", "/exit"])
        session = sessions.load_session(self.only_session())
        nodes, _children, roots = tree.build_tree(session, user_only=True)
        self.assertEqual([node["message"]["role"] for node in nodes], ["user"])
        self.assertEqual(len(roots), 1)

    def test_inline_tree_prompt_selects_number(self) -> None:
        self.run_cli(["第一句", "/exit"])
        code, out = self.run_cli(["/tree u", "1", "", "/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        self.assertIn("输入编号切换", out)
        self.assertIn("[已定位]", out)
        self.assertNotIn("[重发]", out)


class TreeRenderingTests(ChatTestBase):
    """树形渲染：缩进只表示分叉，单链原地不偏移。"""

    def lines(self, user_only: bool = False) -> list[str]:
        session = sessions.load_session(self.only_session())
        return tree.tree_lines(session, user_only=user_only)

    def test_empty_start_only(self) -> None:
        lines = tree.tree_lines(
            sessions.Session.create(
                "TEST SYSTEM PROMPT", model_preset="deepseek.json", thinking=True
            )
        )
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("◉ [0] 空起点"))
        self.assertNotIn("← 当前", lines[0])

    def test_chain_stays_flush_left(self) -> None:
        self.run_cli(["第一句", "追问", "/exit"])
        lines = self.lines()
        self.assertTrue(lines[0].startswith("○ [0] 空起点"))
        body = lines[1:]
        # 活动分支上是 ●，只有当前节点（leaf）是 ◉；单链都不带缩进
        self.assertEqual([line[:1] for line in body], ["●", "●", "●", "◉"])
        for line in body:
            for glyph in ("├", "└", "│"):
                self.assertNotIn(glyph, line)

    def test_branch_draws_connectors_and_gutter(self) -> None:
        self.run_cli(["第一句", "/tree", "2", "第二句", "/tree", "2", "第三句", "/exit"])
        lines = self.lines()
        self.assertEqual(lines[2][:5], "● [2]")
        self.assertTrue(lines[3].startswith("├─ ○ [3]"))
        self.assertTrue(lines[4].startswith("│  ○ [4]"))  # 未结束分支的后代带竖线
        self.assertTrue(lines[5].startswith("└─ ● [6]"))
        self.assertTrue(lines[6].startswith("   ◉ [7]"))
        self.assertNotIn("← 当前", lines[6])

    def test_multiple_roots_are_siblings_of_the_empty_start(self) -> None:
        self.run_cli(["第一句", "/tree", "0", "另一个根", "/exit"])
        lines = self.lines()
        self.assertTrue(lines[1].startswith("├─ ○ [1]"))
        self.assertTrue(lines[2].startswith("│  ○ [2]"))
        self.assertTrue(lines[3].startswith("└─ ● [4]"))
        self.assertTrue(lines[4].startswith("   ◉ [5]"))
        self.assertEqual(len(lines), 5)  # 多根之间不再插空行

    def test_user_only_tree_folds_but_keeps_layout(self) -> None:
        self.run_cli(["第一句", "/tree", "2", "第二句", "/tree", "2", "第三句", "/exit"])
        lines = self.lines(user_only=True)
        self.assertTrue(lines[1].startswith("● [1]"))
        self.assertTrue(lines[2].startswith("├─ ○ [3]"))
        self.assertTrue(lines[3].startswith("└─ ● [6]"))
        self.assertEqual(len(lines), 4)

    def test_current_key_tracks_the_leaf(self) -> None:
        self.run_cli(["第一句", "/exit"])
        session = sessions.load_session(self.only_session())
        self.assertEqual(tree.current_key(session), session.leaf)
        # user-only 树里没有 assistant 行：取活动分支上最近的 user
        self.assertEqual(tree.current_key(session, user_only=True), "1")

        session.preview_leaf(None)   # 空起点的内存预览
        self.assertEqual(tree.current_key(session), "0")
        self.assertEqual(tree.current_key(session, user_only=True), "0")

    def test_panel_opens_on_the_current_node(self) -> None:
        self.run_cli(["第一句", "/exit"])
        session = sessions.load_session(self.only_session())

        class FakeUI:
            def __init__(self) -> None:
                self.initial_key = None

            def choose(self, title, rows, prompt, extra_keys=None, hint=None, initial_key=None):
                self.initial_key = initial_key
                return None

        fake = FakeUI()
        previous = ui.current()
        ui.set_current(fake)
        try:
            tree.handle_tree(session, "")
        finally:
            ui.set_current(previous)
        self.assertEqual(fake.initial_key, session.leaf)

        # u 切到 user-only 后重开浮层，同样对准最近一条 user
        fake.initial_key = None
        ui.set_current(fake)
        try:
            tree.handle_tree(session, "u")
        finally:
            ui.set_current(previous)
        self.assertEqual(fake.initial_key, "1")


class HistoryReplayTests(ChatTestBase):
    def test_continue_prints_transcript(self) -> None:
        self.run_cli(["第一句", "/exit"])
        code, out = self.run_cli(["/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        self.assertIn("历史记录（当前分支）", out)
        # 回放格式与正常对话一致：[思考] 全量思考，[回答] 全量正文，后跟统计行
        self.assertIn("你 > 第一句", out)
        self.assertIn("[思考] 思考内容", out)
        self.assertIn("[回答] 回答内容", out)
        self.assertIn("思考 4 字", out)
        self.assertIn("tokens 10+5=15", out)
        self.assertNotIn("已省略", out)
        self.assertNotIn("[1]", out)

    def test_replay_hides_reasoning_when_disabled(self) -> None:
        self.run_cli(["第一句", "/exit"])
        with mock.patch.object(config, "SHOW_REASONING", False):
            _, out = self.run_cli(["/exit"], argv=["--continue"])
        self.assertNotIn("[思考]", out)
        self.assertNotIn("思考内容", out)
        self.assertIn("思考 4 字", out)  # 统计行仍透出存在思考

    def test_resume_command_prints_transcript(self) -> None:
        self.run_cli(["第一句", "/exit"])
        code, out = self.run_cli(["/resume", "1", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("历史记录（当前分支）", out)
        self.assertIn("第一句", out)

    def test_transcript_marks_interrupted_backtracked_turn(self) -> None:
        def interrupted_stream(messages):
            yield "reasoning", "半截思考"
            yield "content", "半截"
            raise KeyboardInterrupt

        api.stream_chat = interrupted_stream
        self.run_cli(["问题", "/exit"])

        session = sessions.load_session(self.only_session())
        session.leaf = session.entries[-1]["id"]  # 强行把 leaf 指到中断记录，模拟存档状态
        with redirect_stdout(io.StringIO()) as buf:
            transcript.print_transcript(session)
        self.assertIn("已中断", buf.getvalue())
        self.assertIn("[思考] 半截思考", buf.getvalue())
        self.assertIn("[回答] 半截", buf.getvalue())


class PlainSpacingTests(ChatTestBase):
    """plain 模式的排版与 TUI 同一套：消息前空一行，思考与回答不空行。"""

    def test_reasoning_and_answer_stay_adjacent(self) -> None:
        _code, out = self.run_cli(["问题", "/exit"])
        self.assertIn("[思考] 思考内容\n[回答] 回答内容", out)
        self.assertNotIn("[思考] 思考内容\n\n[回答]", out)

    def test_blank_line_precedes_the_message(self) -> None:
        _code, out = self.run_cli(["问题", "/exit"])
        # 管道里没有终端回显，prompt 后面只剩这一行从 _begin() 来的换行
        self.assertIn("你 > \n[思考] 思考内容", out)

    def test_failed_turn_leaves_no_blank_line(self) -> None:
        def broken_stream(messages):
            raise RuntimeError("连不上")
            yield  # pragma: no cover

        api.stream_chat = broken_stream
        _code, out = self.run_cli(["问题", "/exit"])
        self.assertNotIn("\n\n[回答]", out)
        self.assertIn("[错误]", out)

    def test_replay_keeps_the_same_spacing(self) -> None:
        self.run_cli(["第一句", "/exit"])
        _code, out = self.run_cli(["/exit"], argv=["--continue"])
        self.assertIn("你 > 第一句\n\n[思考] 思考内容\n[回答] 回答内容", out)


class PlainMessageSpacingTests(unittest.TestCase):
    """`_PlainMessage` 的逐字节排版（不进 main，直接看接口层）。"""

    def render(self, events) -> str:
        from chatcli.ui import _PlainMessage

        buf = io.StringIO()
        with redirect_stdout(buf):
            handle = _PlainMessage("assistant")
            for text, reasoning in events:
                handle.append(text, reasoning=reasoning)
            handle.end()
        return buf.getvalue()

    def test_message_starts_after_a_blank_line(self) -> None:
        self.assertEqual(self.render([("答案", False)]), "\n[回答] 答案\n")

    def test_reasoning_and_answer_are_adjacent(self) -> None:
        self.assertEqual(
            self.render([("想", True), ("答案", False)]),
            "\n[思考] 想\n[回答] 答案\n",
        )

    def test_empty_message_prints_nothing(self) -> None:
        self.assertEqual(self.render([("", True)]), "")

    def test_merges_answer_newlines_across_chunks(self) -> None:
        self.assertEqual(
            self.render([("答案\n", False), ("\n\n", False), ("尾", False)]),
            "\n[回答] 答案\n尾\n",
        )

    def test_merges_reasoning_newlines_across_chunks(self) -> None:
        self.assertEqual(
            self.render([
                ("想", True),
                ("\n\n", True),
                ("进一步", True),
                ("答案", False),
            ]),
            "\n[思考] 想\n进一步\n[回答] 答案\n",
        )

    def test_switch_off_keeps_every_newline(self) -> None:
        with mock.patch.object(config, "MERGE_CONSECUTIVE_NEWLINES", False):
            rendered = self.render([("a\n", False), ("\n\n", False), ("b", False)])
        self.assertEqual(rendered, "\n[回答] a\n\n\nb\n")

    def test_hides_reasoning_when_disabled(self) -> None:
        """显示开关在界面层生效：隐藏时思考整段不打，正文也不被空行隔开。"""
        with mock.patch.object(config, "SHOW_REASONING", False):
            rendered = self.render([("想", True), ("答案", False)])
        self.assertEqual(rendered, "\n[回答] 答案\n")


class NewlineMergeTests(ChatTestBase):
    """连续换行只在渲染层合并：会话存档与 /export 保留原文。"""

    def multiline_stream(self, messages):
        yield "reasoning", "想\n\n想二"
        yield "content", "答\n\n答二"
        yield "finish", "stop"

    def test_plain_render_merges_but_session_keeps_raw(self) -> None:
        api.stream_chat = self.multiline_stream
        code, out = self.run_cli(["问", "/exit"])

        self.assertEqual(code, 0)
        self.assertIn("[思考] 想\n想二", out)
        self.assertIn("[回答] 答\n答二", out)
        self.assertNotIn("[回答] 答\n\n答二", out)
        message = self.messages()[-1]["message"]
        self.assertEqual(message["reasoning"], "想\n\n想二")
        self.assertEqual(message["content"], "答\n\n答二")

    def test_replay_merges_but_export_keeps_raw(self) -> None:
        api.stream_chat = self.multiline_stream
        self.run_cli(["问", "/export", "/exit"])

        exports = sorted(config.EXPORTS_DIR.glob("*.md"))
        self.assertEqual(len(exports), 1, exports)
        self.assertEqual(
            exports[0].read_text(encoding="utf-8"),
            "[user] 问\n\n[assistant] 答\n\n答二\n",
        )

        _code, out = self.run_cli(["/exit"], argv=["--continue"])
        self.assertIn("[思考] 想\n想二", out)
        self.assertIn("[回答] 答\n答二", out)
        self.assertNotIn("[回答] 答\n\n答二", out)

    def test_replay_merges_user_content(self) -> None:
        self.run_cli(["问一\n\n问二", "/exit"])
        self.assertEqual(self.messages()[0]["message"]["content"], "问一\n\n问二")

        _code, out = self.run_cli(["/exit"], argv=["--continue"])
        self.assertIn("你 > 问一\n问二", out)
        self.assertNotIn("你 > 问一\n\n问二", out)

    def test_switch_off_keeps_plain_output_raw(self) -> None:
        def stream(messages):
            yield "content", "答\n\n答二"
            yield "finish", "stop"

        api.stream_chat = stream
        with mock.patch.object(config, "MERGE_CONSECUTIVE_NEWLINES", False):
            code, out = self.run_cli(["问", "/exit"])

        self.assertEqual(code, 0)
        self.assertIn("[回答] 答\n\n答二", out)


class CloneCommandTests(ChatTestBase):
    """`/clone`：把当前活动分支复制成新会话，原文件与分支外的记录都不受影响。"""

    def clone_of(self, source: Path) -> Path:
        others = [path for path in self.session_files() if path != source]
        self.assertEqual(len(others), 1, others)
        return others[0]

    def test_copies_only_the_active_branch(self) -> None:
        # 1,2 = 第一句；/tree 2 分叉出 3,4；再 /tree 2 留下 leaf 记录 5 并分叉出 6,7，
        # 3/4 成为废弃支
        self.run_cli(["第一句", "/tree", "2", "第二句", "/tree", "2", "第三句", "/exit"])
        source = self.only_session()

        code, out = self.run_cli(["/clone", "/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        clone = self.clone_of(source)
        self.assertEqual(
            [obj["id"] for obj in self.messages(clone)], ["1", "2", "6", "7"]
        )
        self.assertEqual(
            [obj["message"]["content"] for obj in self.messages(clone)],
            ["第一句", "回答内容", "第三句", "回答内容"],
        )
        self.assertNotIn("第二句", clone.read_text(encoding="utf-8"))
        self.assertIn("[已克隆]", out)

    def test_switches_to_the_copy_and_leaves_the_source_untouched(self) -> None:
        self.run_cli(["第一句", "/exit"])
        source = self.only_session()
        before = source.read_bytes()

        code, out = self.run_cli(["/clone", "第二句", "/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        self.assertEqual(source.read_bytes(), before)

        clone = self.clone_of(source)
        self.assertEqual(
            [obj["message"]["content"] for obj in self.messages(clone)],
            ["第一句", "回答内容", "第二句", "回答内容"],
        )
        clone_id = self.objects(clone)[0]["id"]
        self.assertIn(f"-s {clone_id}", out)

    def test_header_records_the_source_session(self) -> None:
        self.run_cli(["第一句", "/exit"])
        source = self.only_session()
        source_header = self.objects(source)[0]

        self.run_cli(["/clone", "/exit"], argv=["--continue"])
        header = self.objects(self.clone_of(source))[0]

        self.assertEqual(header["type"], "session")
        self.assertEqual(header["version"], 2)
        self.assertEqual(header["model_preset"], "deepseek.json")
        self.assertTrue(header["thinking"])
        self.assertNotEqual(header["id"], source_header["id"])
        self.assertIsNotNone(sessions.parse_dt(header["timestamp"]))
        self.assertGreaterEqual(
            sessions.parse_dt(header["timestamp"]),
            sessions.parse_dt(source_header["timestamp"]),
        )
        self.assertEqual(header["system_prompt"], source_header["system_prompt"])
        self.assertEqual(
            header["system_prompt_sha256"], source_header["system_prompt_sha256"]
        )
        self.assertEqual(
            header["system_prompt_chars"], source_header["system_prompt_chars"]
        )
        self.assertEqual(header["parent_session"], source_header["id"])

    def test_keeps_entry_ids_and_moves_leaf_to_the_last_entry(self) -> None:
        self.run_cli(["第一句", "/tree", "2", "第二句", "/tree", "2", "第三句", "/exit"])
        source = self.only_session()
        self.run_cli(["/clone", "/exit"], argv=["--continue"])

        clone = sessions.load_session(self.clone_of(source))
        self.assertEqual(
            [entry["id"] for entry in clone.path_entries()], ["1", "2", "6", "7"]
        )
        self.assertEqual(clone.leaf, "7")
        self.assertEqual(clone.next_seq, 8)  # 空档 id 不复用，后续追加从 8 开始
        self.assertEqual(
            [message["content"] for message in clone.context_messages()],
            ["第一句", "回答内容", "第三句", "回答内容"],
        )

    def test_empty_branch_creates_nothing(self) -> None:
        code, out = self.run_cli(["/clone", "/exit"])
        self.assertEqual(code, 0)
        self.assertEqual(self.session_files(), [])
        self.assertIn("无法克隆", out)

    def test_empty_leaf_does_not_touch_the_session(self) -> None:
        self.run_cli(["第一句", "/exit"])
        source = self.only_session()

        code, out = self.run_cli(["/tree", "0", "/clone", "/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        # /tree 0 本身会写一条 leaf 记录，但 /clone 不能再多出一个文件
        self.assertEqual(self.session_files(), [source])
        self.assertEqual(
            [obj["type"] for obj in self.objects(source)], ["session", "message", "message", "leaf"]
        )
        self.assertIn("无法克隆", out)

    def test_session_info_shows_the_source(self) -> None:
        self.run_cli(["第一句", "/exit"])
        source_id = self.objects()[0]["id"]

        code, out = self.run_cli(["/clone", "/session", "/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        self.assertIn(f"来自    {source_id}", out)

    def test_rejects_arguments(self) -> None:
        self.run_cli(["第一句", "/exit"])
        source = self.only_session()

        code, out = self.run_cli(["/clone now", "/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        self.assertEqual(self.session_files(), [source])
        self.assertIn("不接受参数", out)


class SetPromptCommandTests(ChatTestBase):
    """`/set-prompt`：整份复制会话，只换系统提示词（外加 id/时间戳）。"""

    def prompt(self, text: str = "NEW PROMPT", name: str = "new.md") -> Path:
        path = self.prompts_dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def forked(self, source: Path) -> Path:
        others = [path for path in self.session_files() if path != source]
        self.assertEqual(len(others), 1, others)
        return others[0]

    def test_copies_the_whole_tree_including_abandoned_branches(self) -> None:
        # 1,2 = 第一句；3 = /think off 的 setting；4 = /tree 2 的 leaf；
        # 5,6 = 第二句（切走后成为弃用分支）；7 = 再切回 2；8,9 = 第三句
        self.run_cli([
            "第一句", "/think off", "/tree", "2", "第二句", "/tree", "2",
            "第三句", "/exit",
        ])
        source = self.only_session()
        source_objects = self.objects(source)
        new = self.prompt()

        code, out = self.run_cli([f"/set-prompt {new.name}", "/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        forked = self.forked(source)

        # 除 header 一行外整份记录原样复制：弃用分支、leaf、setting 一个不少
        self.assertEqual(self.objects(forked)[1:], source_objects[1:])
        self.assertIn("第二句", forked.read_text(encoding="utf-8"))
        self.assertEqual(
            [obj["id"] for obj in self.objects(forked)[1:]],
            [obj["id"] for obj in source_objects[1:]],
        )
        self.assertIn("[已更换提示词]", out)

    def test_header_only_changes_identity_prompt_and_source(self) -> None:
        self.run_cli(["第一句", "/exit"])
        source = self.only_session()
        source_header = self.objects(source)[0]
        new = self.prompt()

        self.run_cli([f"/set-prompt {new.name}", "/exit"], argv=["--continue"])
        header = self.objects(self.forked(source))[0]

        self.assertEqual(header["system_prompt"], "NEW PROMPT")
        self.assertEqual(
            header["system_prompt_sha256"], hashlib.sha256(b"NEW PROMPT").hexdigest()
        )
        self.assertEqual(header["system_prompt_chars"], len("NEW PROMPT"))
        self.assertEqual(header["parent_session"], source_header["id"])
        self.assertNotEqual(header["id"], source_header["id"])
        self.assertGreaterEqual(
            sessions.parse_dt(header["timestamp"]),
            sessions.parse_dt(source_header["timestamp"]),
        )

        changed = {
            "id", "timestamp", "system_prompt", "system_prompt_sha256",
            "system_prompt_chars", "parent_session",
        }
        self.assertEqual(
            {key: value for key, value in header.items() if key not in changed},
            {key: value for key, value in source_header.items() if key not in changed},
        )
        self.assertEqual(
            sessions.load_session(self.forked(source)).next_seq,
            sessions.load_session(source).next_seq,
        )

    def test_switches_to_the_copy_and_leaves_the_source_untouched(self) -> None:
        self.run_cli(["第一句", "/exit"])
        source = self.only_session()
        before = source.read_bytes()
        new = self.prompt()

        code, out = self.run_cli(
            [f"/set-prompt {new.name}", "/session", "/exit"], argv=["--continue"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(source.read_bytes(), before)
        forked = self.forked(source)
        self.assertEqual(
            [m["message"]["content"] for m in self.messages(forked)],
            ["第一句", "回答内容"],
        )
        forked_id = self.objects(forked)[0]["id"]
        source_id = self.objects(source)[0]["id"]
        self.assertIn(f"-s {forked_id}", out)
        self.assertIn(f"来自    {source_id}", out)

    def test_next_turn_uses_the_new_prompt_and_writes_the_new_file(self) -> None:
        self.run_cli(["第一句", "/exit"])
        source = self.only_session()
        new = self.prompt()

        self.run_cli([f"/set-prompt {new.name}", "第二句", "/exit"], argv=["--continue"])
        forked = self.forked(source)

        self.assertEqual(
            self.requests[-1][0], {"role": "system", "content": "NEW PROMPT"}
        )
        self.assertEqual(
            [m["message"]["content"] for m in self.messages(source)],
            ["第一句", "回答内容"],
        )
        self.assertEqual(
            [m["message"]["content"] for m in self.messages(forked)],
            ["第一句", "回答内容", "第二句", "回答内容"],
        )
        self.assertEqual(config.SYSTEM_PROMPT_FILE, new.resolve())

    def test_copy_drops_the_source_prompt_history(self) -> None:
        """源会话改过提示词（/edit-prompt 留下的 setting）时，副本仍以新提示词为准。"""
        self.run_cli(["第一句", "/exit"])
        source = self.only_session()
        with open(source, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(
                json.dumps(
                    {
                        "type": "setting",
                        "id": "99",
                        "timestamp": "2026-01-01T00:00:00Z",
                        "system_prompt": "EDITED PROMPT",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        new = self.prompt()

        self.run_cli([f"/set-prompt {new.name}", "第二句", "/exit"], argv=["--continue"])
        forked = self.forked(source)

        self.assertEqual(sessions.load_session(forked).system_prompt, "NEW PROMPT")
        self.assertEqual(
            self.requests[-1][0], {"role": "system", "content": "NEW PROMPT"}
        )
        self.assertFalse(
            [
                obj
                for obj in self.objects(forked)
                if obj.get("type") == "setting" and "system_prompt" in obj
            ]
        )
        self.assertEqual(sessions.load_session(source).system_prompt, "EDITED PROMPT")

    def test_unchanged_prompt_creates_nothing_but_points_config_at_the_file(self) -> None:
        self.run_cli(["第一句", "/exit"])
        source = self.only_session()
        same = self.prompt("TEST SYSTEM PROMPT", "same.md")

        code, out = self.run_cli(
            [f"/set-prompt {same.name}", "/session", "/exit"], argv=["--continue"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.session_files(), [source])
        self.assertIn("提示词未改变", out)
        self.assertIn("未创建新会话", out)
        self.assertEqual(config.SYSTEM_PROMPT_FILE, same.resolve())
        self.assertIn("与当前 same.md 一致", out)

    def test_missing_or_empty_file_changes_nothing(self) -> None:
        self.run_cli(["第一句", "/exit"])
        source = self.only_session()
        self.prompt("   \n", "empty.md")

        for bad in ("not-there.md", "empty"):
            code, out = self.run_cli(
                [f"/set-prompt {bad}", "第二句", "/exit"], argv=["--continue"]
            )
            self.assertEqual(code, 0)
            self.assertIn("无法更换", out)
            self.assertEqual(self.session_files(), [source])
            self.assertEqual(config.SYSTEM_PROMPT_FILE, self.prompt_file)
        # 两次失败都没有拦住后续对话：消息仍然写回原会话
        self.assertEqual(len(self.messages(source)), 6)

    def test_name_is_matched_inside_prompts_dir_and_extension_is_optional(self) -> None:
        self.run_cli(["第一句", "/exit"])
        source = self.only_session()
        named = self.prompt("REL PROMPT", "relative.md")
        old_cwd = os.getcwd()
        os.chdir(self.prompt_file.parent)
        self.addCleanup(os.chdir, old_cwd)

        self.run_cli(["/set-prompt RELATIVE", "/exit"], argv=["--continue"])

        self.assertEqual(config.SYSTEM_PROMPT_FILE, named.resolve())
        self.assertEqual(
            self.objects(self.forked(source))[0]["system_prompt"], "REL PROMPT"
        )

    def test_path_argument_is_rejected(self) -> None:
        self.run_cli(["第一句", "/exit"])
        source = self.only_session()
        new = self.prompt()

        code, out = self.run_cli(
            [f"/set-prompt {new}", "/exit"], argv=["--continue"]
        )

        self.assertEqual(code, 0)
        self.assertIn("不能带路径", out)
        self.assertEqual(self.session_files(), [source])
        self.assertEqual(config.SYSTEM_PROMPT_FILE, self.prompt_file)

    def test_unsaved_session_stays_unsaved(self) -> None:
        new = self.prompt()

        code, out = self.run_cli([f"/set-prompt {new.name}", "/system", "/exit"])
        self.assertEqual(code, 0)
        self.assertEqual(self.session_files(), [])
        self.assertIn("[已更换提示词]", out)
        self.assertIn("尚未保存", out)
        self.assertIn("NEW PROMPT", out)
        self.assertNotIn("继续本会话", out)

    def test_without_argument_lists_prompts(self) -> None:
        self.prompt("ANOTHER", "another.md")
        code, out = self.run_cli(["/set-prompt", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("/set-prompt <文件名>", out)
        self.assertIn("可用提示词", out)
        self.assertIn("another.md", out)
        self.assertIn("prompt.md", out)
        self.assertEqual(self.session_files(), [])


class CloneWithPromptTests(ChatTestBase):
    """`Session.clone_with_prompt` 的细节：预览 leaf、运行时状态、未落盘会话。"""

    def memory_session(self) -> sessions.Session:
        session = sessions.Session.create(
            "OLD PROMPT", model_preset="deepseek.json", thinking=True
        )
        session.append_message("user", "问")
        session.append_message("assistant", "答")
        return session

    def test_preview_leaf_is_persisted_into_the_copy(self) -> None:
        session = self.memory_session()
        session.preview_leaf(None)   # /tree 选中 user 后才有的内存预览，未写盘

        clone = sessions.Session.clone_with_prompt(
            session,
            system_prompt="NEW PROMPT",
            model_preset="deepseek.json",
            thinking=True,
        )

        self.assertIsNotNone(clone.path)
        last = self.objects(clone.path)[-1]
        self.assertEqual(last["type"], "leaf")
        self.assertIsNone(last["targetId"])
        self.assertIsNone(sessions.load_session(clone.path).leaf)
        # 源会话只是内存预览：文件里不能多出记录，内存 leaf 也不受影响
        self.assertIsNone(session.leaf)
        self.assertEqual(
            [obj["type"] for obj in self.objects(session.path)],
            ["session", "message", "message"],
        )

    def test_runtime_state_difference_is_appended_as_setting(self) -> None:
        session = self.memory_session()

        clone = sessions.Session.clone_with_prompt(
            session,
            system_prompt="NEW PROMPT",
            model_preset="other.json",
            thinking=False,
        )

        setting = self.settings(clone.path)[-1]
        self.assertEqual(setting["model_preset"], "other.json")
        self.assertFalse(setting["thinking"])
        reloaded = sessions.load_session(clone.path)
        self.assertEqual(reloaded.model_preset, "other.json")
        self.assertFalse(reloaded.thinking)
        self.assertEqual(
            [obj["type"] for obj in self.objects(clone.path)],
            ["session", "message", "message", "setting"],
        )

    def test_unsaved_session_keeps_the_runtime_state_in_the_header(self) -> None:
        session = sessions.Session.create(
            "OLD", model_preset="deepseek.json", thinking=True
        )

        clone = sessions.Session.clone_with_prompt(
            session, system_prompt="NEW", model_preset="other.json", thinking=False
        )

        self.assertIsNone(clone.path)
        self.assertEqual(self.session_files(), [])
        self.assertEqual(clone.system_prompt, "NEW")
        self.assertEqual(clone.header["model_preset"], "other.json")
        self.assertFalse(clone.header["thinking"])


class ExportCommandTests(ChatTestBase):
    """`/export`：把当前分支的 user/assistant 正文导出成 exports/<会话主干>.md。"""

    def export_files(self) -> list[Path]:
        return sorted(config.EXPORTS_DIR.glob("*.md"))

    def only_export(self) -> Path:
        files = self.export_files()
        self.assertEqual(len(files), 1, files)
        return files[0]

    def test_exports_branch_as_markdown_without_reasoning(self) -> None:
        code, out = self.run_cli(["你好", "/export", "/exit"])
        self.assertEqual(code, 0)
        target = self.only_export()
        self.assertEqual(target.name, self.only_session().stem + ".md")
        text = target.read_text(encoding="utf-8")
        self.assertEqual(text, "[user] 你好\n\n[assistant] 回答内容\n")
        self.assertNotIn("思考内容", text)
        self.assertNotIn("timings", text)
        self.assertIn("[已导出] 2 条消息", out)
        self.assertIn(str(target), out)

    def test_exports_only_the_active_branch(self) -> None:
        self.run_cli(
            ["第一句", "/tree", "2", "第二句", "/tree", "2", "第三句", "/export", "/exit"]
        )
        text = self.only_export().read_text(encoding="utf-8")
        self.assertEqual(
            text,
            "[user] 第一句\n\n[assistant] 回答内容\n\n"
            "[user] 第三句\n\n[assistant] 回答内容\n",
        )
        self.assertNotIn("第二句", text)

    def test_empty_branch_writes_nothing(self) -> None:
        code, out = self.run_cli(["第一句", "/tree", "0", "/export", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("[无法导出] 当前分支没有消息", out)
        self.assertEqual(self.export_files(), [])
        self.assertFalse(config.EXPORTS_DIR.exists())

    def test_overwrites_existing_export(self) -> None:
        self.run_cli(["问题", "/export", "/exit"])
        target = self.only_export()
        target.write_text("脏内容", encoding="utf-8")

        code, _ = self.run_cli(["/export", "/exit"], argv=["--continue"])

        self.assertEqual(code, 0)
        self.assertEqual(self.only_export(), target)
        self.assertEqual(
            target.read_text(encoding="utf-8"),
            "[user] 问题\n\n[assistant] 回答内容\n",
        )

    def test_rejects_arguments(self) -> None:
        code, out = self.run_cli(["/export foo.md", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("[用法] /export 不接受参数", out)
        self.assertEqual(self.export_files(), [])

    def test_keeps_multiline_body_and_trims_trailing_blank_lines(self) -> None:
        def fenced_stream(messages):
            yield "content", "答\n\n```py\nx = 1\n```\n\n"
            yield "finish", "stop"

        api.stream_chat = fenced_stream
        self.run_cli(["问题", "/export", "/exit"])

        target = self.only_export()
        self.assertEqual(
            target.read_text(encoding="utf-8"),
            "[user] 问题\n\n[assistant] 答\n\n```py\nx = 1\n```\n",
        )
        # Windows 上 write_text 默认会把 \n 翻成 \r\n；导出必须显式 newline="\n"
        self.assertNotIn(b"\r", target.read_bytes())

    def test_falls_back_to_header_timestamp_for_unsaved_session(self) -> None:
        header = sessions.Session.create(
            "提示词", model_preset="deepseek.json", thinking=True
        ).header
        entries = [
            {
                "type": "message",
                "id": "1",
                "timestamp": header["timestamp"],
                "parentId": None,
                "message": {"role": "user", "content": "第一行\n第二行\n"},
            },
            {
                "type": "message",
                "id": "2",
                "timestamp": header["timestamp"],
                "parentId": "1",
                "message": {"role": "assistant", "content": "回答\n"},
            },
        ]
        session = sessions.Session(header, entries)
        session.leaf = "2"

        path, count = export.write_branch_markdown(session)

        self.assertEqual(count, 2)
        self.assertEqual(
            export.render_branch_markdown(session), path.read_text(encoding="utf-8")
        )
        created = sessions.parse_dt(header["timestamp"])
        self.assertEqual(path.name, f"{created:%Y%m%d-%H%M%S}_{header['id']}.md")
        self.assertEqual(
            path.read_text(encoding="utf-8"),
            "[user] 第一行\n第二行\n\n[assistant] 回答\n",
        )

    def test_leaves_session_file_untouched(self) -> None:
        self.run_cli(["问题", "/exit"])
        source = self.only_session()
        before = source.read_bytes()

        self.run_cli(["/export", "/exit"], argv=["--continue"])

        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(self.session_files(), [source])


class PromptFileTests(ChatTestBase):
    """-p/--prompt-file：按 prompts/ 下的文件名换提示词，恢复已有会话时提示并忽略。"""

    def custom_prompt(self, text: str = "CUSTOM PROMPT", name: str = "custom.md") -> Path:
        path = self.prompts_dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_new_session_uses_custom_prompt(self) -> None:
        custom = self.custom_prompt()
        code, _ = self.run_cli(["你好", "/exit"], argv=["-p", custom.name])
        self.assertEqual(code, 0)

        header = self.objects()[0]
        self.assertEqual(header["system_prompt"], "CUSTOM PROMPT")
        self.assertEqual(
            header["system_prompt_sha256"],
            hashlib.sha256(b"CUSTOM PROMPT").hexdigest(),
        )
        self.assertEqual(
            self.requests[0][0],
            {"role": "system", "content": "CUSTOM PROMPT"},
        )

    def test_name_is_resolved_inside_prompts_dir_not_cwd(self) -> None:
        custom = self.custom_prompt("REL PROMPT", "relative.md")
        old_cwd = os.getcwd()
        os.chdir(self.prompt_file.parent)
        self.addCleanup(os.chdir, old_cwd)

        self.run_cli(["问题", "/exit"], argv=["-p", "relative"])

        self.assertEqual(config.SYSTEM_PROMPT_FILE, custom.resolve())
        self.assertEqual(self.objects()[0]["system_prompt"], "REL PROMPT")

    def test_path_argument_is_rejected(self) -> None:
        custom = self.custom_prompt()
        code, _out = self.run_cli(["问题", "/exit"], argv=["-p", str(custom)])
        self.assertEqual(code, 1)
        self.assertIn("不能带路径", self.last_stderr)
        self.assertEqual(self.session_files(), [])

    def test_ignored_when_continuing(self) -> None:
        self.run_cli(["第一句", "/exit"])
        custom = self.custom_prompt()
        self.requests.clear()

        code, out = self.run_cli(
            ["第二句", "/exit"], argv=["--continue", "-p", custom.name]
        )
        self.assertEqual(code, 0)
        self.assertIn("已忽略", out)
        self.assertEqual(self.requests[0][0]["content"], "TEST SYSTEM PROMPT")
        self.assertEqual(config.SYSTEM_PROMPT_FILE, self.prompt_file)

    def test_missing_file_not_validated_when_ignored(self) -> None:
        self.run_cli(["第一句", "/exit"])
        code, out = self.run_cli(["/exit"], argv=["--continue", "-p", "not-there.md"])
        self.assertEqual(code, 0)
        self.assertIn("已忽略", out)

    def test_ignored_when_opening_by_prefix(self) -> None:
        self.run_cli(["问题", "/exit"])
        session_id = read_jsonl(self.only_session())[0]["id"]
        custom = self.custom_prompt()

        code, out = self.run_cli(
            ["/exit"], argv=["--session", session_id[:4], "-p", custom.name]
        )
        self.assertEqual(code, 0)
        self.assertIn("已忽略", out)
        self.assertEqual(config.SYSTEM_PROMPT_FILE, self.prompt_file)

    def test_ignored_when_resuming_from_list(self) -> None:
        self.run_cli(["问题", "/exit"])
        custom = self.custom_prompt()

        code, out = self.run_cli(["1", "/exit"], argv=["--resume", "-p", custom.name])
        self.assertEqual(code, 0)
        self.assertIn("已忽略", out)

    def test_continue_without_sessions_still_applies(self) -> None:
        custom = self.custom_prompt()
        code, out = self.run_cli(
            ["问题", "/exit"], argv=["--continue", "-p", custom.name]
        )
        self.assertEqual(code, 0)
        self.assertIn("已新开一个", out)
        self.assertNotIn("已忽略", out)
        self.assertEqual(self.objects()[0]["system_prompt"], "CUSTOM PROMPT")

    def test_new_command_keeps_custom_prompt(self) -> None:
        custom = self.custom_prompt()
        self.run_cli(["甲", "/new", "乙", "/exit"], argv=["-p", custom.name])

        headers = [read_jsonl(path)[0] for path in self.session_files()]
        self.assertEqual(len(headers), 2)
        for header in headers:
            self.assertEqual(header["system_prompt"], "CUSTOM PROMPT")

    def test_missing_or_empty_file_fails_before_writing(self) -> None:
        code, _out = self.run_cli(["问题", "/exit"], argv=["-p", "not-there.md"])
        self.assertEqual(code, 1)
        self.assertIn("文件不存在", self.last_stderr)
        self.assertEqual(self.session_files(), [])

        self.custom_prompt("   \n", "empty.md")
        code, _out = self.run_cli(["问题", "/exit"], argv=["-p", "empty.md"])
        self.assertEqual(code, 1)
        self.assertIn("系统提示词文件是空的", self.last_stderr)
        self.assertEqual(self.session_files(), [])

    def test_missing_file_exits_nonzero_in_real_cli(self) -> None:
        """真进程：报错文本由解释器在顶层打到 stderr，退出码 1。"""
        result = subprocess.run(
            [sys.executable, str(ROOT / "main.py"), "-p", "not-there.md"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("文件不存在", result.stderr)

    def test_status_line_names_current_file(self) -> None:
        custom = self.custom_prompt()
        self.run_cli(["问题", "/exit"], argv=["-p", custom.name])

        _, out = self.run_cli(
            ["/session", "/exit"], argv=["--continue", "-p", custom.name]
        )
        self.assertIn("与当前 custom.md 一致", out)

        # 模拟另一个进程：-p 的配置覆盖不跨进程，这里手动还原
        config.SYSTEM_PROMPT_FILE = self.prompt_file
        _, out = self.run_cli(["/session", "/exit"], argv=["--continue"])
        self.assertIn("与当前 prompt.md 不一致", out)


class ResumeHintTests(ChatTestBase):
    """退出（/exit、Ctrl+C、EOF）时提示 `-s <id>`；未落盘则静默。"""

    def run_cli_with_interrupt(self, first: str | None) -> tuple[int, str]:
        """给一条输入后让下一次 input() 抛 KeyboardInterrupt（模拟 REPL 处 Ctrl+C）。"""
        calls = {"n": 0}
        output = io.StringIO()

        def fake_input(prompt: str = "") -> str:
            print(prompt, end="")
            calls["n"] += 1
            if first is not None and calls["n"] == 1:
                return first
            raise KeyboardInterrupt

        with mock.patch("builtins.input", fake_input), redirect_stdout(output):
            code = entry.main([])
        return code, output.getvalue()

    def test_exit_prints_hint_once(self) -> None:
        code, out = self.run_cli(["你好", "/exit"])
        self.assertEqual(code, 0)
        session_id = self.objects()[0]["id"]
        self.assertIn(f"[继续本会话] 在启动参数后加上 -s {session_id}", out)
        self.assertEqual(out.count("继续本会话"), 1)

    def test_ctrl_c_prints_hint(self) -> None:
        code, out = self.run_cli_with_interrupt("你好")
        self.assertEqual(code, 0)
        session_id = self.objects()[0]["id"]
        self.assertIn(f"-s {session_id}", out)

    def test_eof_prints_hint(self) -> None:
        code, out = self.run_cli(["你好"])  # 输入耗尽 → EOFError
        self.assertEqual(code, 0)
        session_id = self.objects()[0]["id"]
        self.assertIn(f"-s {session_id}", out)

    def test_unsaved_session_is_silent_on_exit(self) -> None:
        code, out = self.run_cli(["/session", "/exit"])
        self.assertEqual(code, 0)
        self.assertNotIn("继续本会话", out)

    def test_unsaved_session_is_silent_on_ctrl_c(self) -> None:
        code, out = self.run_cli_with_interrupt(None)
        self.assertEqual(code, 0)
        self.assertNotIn("继续本会话", out)
        self.assertEqual(self.session_files(), [])

    def test_continued_session_hint_matches_archive(self) -> None:
        self.run_cli(["第一句", "/exit"])
        session_id = self.objects()[0]["id"]
        self.requests.clear()

        code, out = self.run_cli(["/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        self.assertIn(f"[继续本会话] 在启动参数后加上 -s {session_id}", out)
        self.assertEqual(out.count("继续本会话"), 1)


class PresetCommandTests(ChatTestBase):
    """`-m` / `/preset` / `/params` / `/think` 在行模式下的行为。"""

    def test_default_preset_is_first_by_filename(self) -> None:
        self.add_preset("aaa.json", model="aaa-model")
        code, out = self.run_cli(["/params", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("预设 aaa.json", out)
        self.assertIn("aaa-model", out)

    def test_model_preset_flag_selects_file(self) -> None:
        self.add_preset("other.json", model="other-model")
        code, out = self.run_cli(["问题", "/params", "/exit"], argv=["-m", "other"])
        self.assertEqual(code, 0)
        self.assertIn("预设 other.json", out)
        self.assertIn("other-model", out)
        self.assertEqual(self.objects()[0]["model_preset"], "other.json")

    def test_model_preset_ignored_on_resume(self) -> None:
        self.add_preset("other.json", model="other-model")
        self.run_cli(["问题", "/exit"])
        code, out = self.run_cli(["/exit"], argv=["--continue", "-m", "other.json"])
        self.assertEqual(code, 0)
        self.assertIn("已忽略", out)
        self.assertEqual(presets.current_name(), "deepseek.json")

    def test_preset_without_argument_lists_names_in_plain_mode(self) -> None:
        self.add_preset("other.json")
        code, out = self.run_cli(["/preset", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("行模式不支持", out)
        self.assertIn("deepseek.json", out)
        self.assertIn("other.json", out)

    def test_preset_switch_is_persisted_as_setting(self) -> None:
        self.add_preset("other.json", model="other-model")
        self.run_cli(["问题", "/preset other.json", "/exit"])
        records = self.settings()
        self.assertEqual(records[-1]["model_preset"], "other.json")
        self.assertTrue(records[-1]["thinking"])
        header = self.objects()[0]
        self.assertEqual(header["model_preset"], "deepseek.json")   # header 不动
        self.assertEqual(
            sessions.load_session(self.only_session()).model_preset, "other.json"
        )

    def test_unknown_preset_keeps_the_current_one(self) -> None:
        code, out = self.run_cli(["/preset nope", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("无法切换", out)
        self.assertEqual(presets.current_name(), "deepseek.json")

    def test_preset_rejects_paths(self) -> None:
        code, out = self.run_cli(["/preset ../deepseek.json", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("不能带路径", out)
        self.assertEqual(presets.current_name(), "deepseek.json")

    def test_params_masks_the_key(self) -> None:
        code, out = self.run_cli(["/params", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("已设置（10 字符）", out)
        self.assertNotIn("test-key-3", out)
        self.assertIn("base_url", out)

    def test_think_on_unsaved_session_rewrites_header(self) -> None:
        self.run_cli(["/think off", "问题", "/exit"])
        header = self.objects()[0]
        self.assertFalse(header["thinking"])
        self.assertEqual(self.settings(), [])

    def test_think_after_saving_appends_setting(self) -> None:
        self.run_cli(["问题", "/think off", "/exit"])
        records = self.settings()
        self.assertFalse(records[-1]["thinking"])
        self.assertEqual(records[-1]["model_preset"], "deepseek.json")

    def test_unsupported_off_style_says_so(self) -> None:
        self.add_preset(
            "locked.json",
            model="locked-model",
            thinking={"enabled": True, "effort": "high", "off": "unsupported"},
        )
        code, out = self.run_cli(["/preset locked.json", "/think off", "/params", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("强制思考，无法关闭", out)
        self.assertIn("思考 关（上游不支持）", out)

    def test_rotate_persists_only_when_a_turn_starts(self) -> None:
        self.add_preset("other.json")
        self.run_cli(["问题", "/exit"])
        path = self.only_session()
        session = sessions.load_session(path)
        presets.use_for_session(session)

        rotated, skipped = presets.rotate()
        self.assertEqual(rotated.name, "other.json")
        self.assertEqual(skipped, 0)
        self.assertTrue(presets.is_dirty())
        self.assertEqual(self.settings(path), [])   # 还没落盘

        begin_turn(session, "下一句")
        records = self.settings(path)
        self.assertEqual(records[-1]["model_preset"], "other.json")
        self.assertFalse(presets.is_dirty())

    def test_rotate_skips_broken_files(self) -> None:
        (self.presets_dir / "broken.json").write_text("{", encoding="utf-8")
        rotated, skipped = presets.rotate()
        self.assertEqual(rotated.name, "deepseek.json")
        self.assertEqual(skipped, 1)

    def test_broken_first_preset_is_a_hard_error(self) -> None:
        (self.presets_dir / "aaa.json").write_text("{", encoding="utf-8")
        code, _out = self.run_cli(["问题", "/exit"])
        self.assertEqual(code, 1)
        self.assertIn("JSON 语法错误", self.last_stderr)
        self.assertEqual(self.session_files(), [])

    def test_resume_falls_back_when_recorded_preset_is_broken(self) -> None:
        self.add_preset("other.json", model="other-model")
        # 会话指向 other.json，但那个文件已损坏；deepseek.json 是第一个可用的
        self.run_cli(["问题", "/preset other.json", "/exit"])
        (self.presets_dir / "other.json").write_text("{", encoding="utf-8")

        code, out = self.run_cli(["/exit"], argv=["--continue"])
        self.assertEqual(code, 0)
        self.assertIn("预设失效", out)
        self.assertEqual(presets.current_name(), "deepseek.json")
        # 不写回会话：记录还是原来的坏名字
        session = sessions.load_session(self.only_session())
        self.assertEqual(session.model_preset, "other.json")

    def test_resume_errors_when_no_valid_preset_is_left(self) -> None:
        self.run_cli(["问题", "/exit"])
        (self.presets_dir / "deepseek.json").write_text("{", encoding="utf-8")
        code, _out = self.run_cli(["/exit"], argv=["--continue"])
        self.assertEqual(code, 1)
        self.assertIn("没有可用的预设文件", self.last_stderr)


class PresetBootstrapTests(ChatTestBase):
    """presets/ 为空时先生成一份待填文件再退出。"""

    WRITE_PRESETS = False

    def test_empty_dir_generates_default_and_exits(self) -> None:
        code, out = self.run_cli(["你好", "/exit"])
        self.assertEqual(code, 1)
        self.assertEqual(self.session_files(), [])
        path = self.presets_dir / "default.json"
        self.assertTrue(path.is_file())
        self.assertIn("已生成", out)
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["api_key"], "")
        self.assertEqual(payload["base_url"], "")
        self.assertEqual(
            payload["thinking"], {"enabled": True, "effort": "high"}
        )
        self.assertTrue((self.presets_dir / ".gitignore").is_file())

    def test_empty_dir_with_model_flag_still_generates_default(self) -> None:
        code, out = self.run_cli([], argv=["-m", "mine.json"])
        self.assertEqual(code, 1)
        self.assertTrue((self.presets_dir / "default.json").is_file())
        self.assertIn("没有找到 -m mine.json", out)

    def test_empty_dir_on_resume_generates_the_recorded_name(self) -> None:
        self.sessions_dir.mkdir(parents=True)
        session = sessions.Session.create(
            "PROMPT", model_preset="deepseek.json", thinking=False
        )
        session.append_message("user", "旧问题")

        code, out = self.run_cli([], argv=["--continue"])
        self.assertEqual(code, 1)
        self.assertIn("deepseek.json", out)
        self.assertTrue((self.presets_dir / "deepseek.json").is_file())
        self.assertFalse((self.presets_dir / "default.json").exists())


class ShowReasoningTests(ChatTestBase):
    """`/show-reasoning` 与 `--hide-reasoning`：只改显示，不改请求与存档。"""

    def test_command_off_hides_stream_but_keeps_stats_and_archive(self) -> None:
        code, out = self.run_cli(["/show-reasoning off", "问题", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("[思考展示] 关", out)
        self.assertNotIn("[思考]", out)
        self.assertNotIn("思考内容", out)
        self.assertIn("思考 4 字", out)   # 统计行仍透出存在思考
        message = self.messages()[-1]["message"]
        self.assertEqual(message["reasoning"], "思考内容")
        self.assertEqual(message["content"], "回答内容")

    def test_command_on_shows_reasoning_again(self) -> None:
        code, out = self.run_cli(
            ["/show-reasoning off", "/show-reasoning on", "问题", "/exit"]
        )
        self.assertEqual(code, 0)
        self.assertIn("[思考展示] 开", out)
        self.assertIn("[思考] 思考内容", out)

    def test_invalid_argument_prints_usage_and_keeps_state(self) -> None:
        code, out = self.run_cli(["/show-reasoning maybe", "问题", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("[用法] /show-reasoning on|off", out)
        self.assertIn("当前：on", out)
        self.assertIn("[思考] 思考内容", out)

    def test_missing_argument_prints_usage(self) -> None:
        code, out = self.run_cli(["/show-reasoning", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("[用法] /show-reasoning on|off", out)
        self.assertIn("当前：on", out)

    def test_not_persisted_into_session(self) -> None:
        self.run_cli(["问题", "/show-reasoning off", "/exit"])
        self.assertEqual(self.settings(), [])
        header = self.objects()[0]
        self.assertNotIn("show_reasoning", header)

    def test_hide_flag_hides_live_stream(self) -> None:
        code, out = self.run_cli(["问题", "/exit"], argv=["--hide-reasoning"])
        self.assertEqual(code, 0)
        self.assertNotIn("[思考]", out)
        self.assertIn("[回答] 回答内容", out)

    def test_hide_flag_hides_replay_on_continue(self) -> None:
        self.run_cli(["第一句", "/exit"])
        code, out = self.run_cli(["/exit"], argv=["--continue", "--hide-reasoning"])
        self.assertEqual(code, 0)
        self.assertNotIn("[思考]", out)
        self.assertNotIn("思考内容", out)
        self.assertIn("[回答] 回答内容", out)
        self.assertIn("思考 4 字", out)

    def test_command_can_override_hide_flag(self) -> None:
        code, out = self.run_cli(
            ["/show-reasoning on", "问题", "/exit"], argv=["--hide-reasoning"]
        )
        self.assertEqual(code, 0)
        self.assertIn("[思考展示] 开", out)
        self.assertIn("[思考] 思考内容", out)


class EntryPointTests(unittest.TestCase):
    def test_help_exits_zero(self) -> None:
        with redirect_stdout(io.StringIO()) as buf, self.assertRaises(SystemExit) as ctx:
            entry.main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("--continue", buf.getvalue())
        self.assertIn("--prompt-file", buf.getvalue())
        self.assertIn("--model-preset", buf.getvalue())
        self.assertIn("--hide-reasoning", buf.getvalue())

    def test_help_text_lists_every_command(self) -> None:
        for cmd in [
            "/exit", "/tree", "/edit", "/edit-prompt", "/new", "/clone", "/set-prompt",
            "/resume", "/session", "/system", "/params", "/preset", "/think", "/export",
            "/help", "/show-reasoning",
        ]:
            self.assertIn(cmd, HELP_TEXT)

    def test_help_text_no_longer_mentions_removed_commands(self) -> None:
        self.assertNotIn("/history", HELP_TEXT)
        self.assertNotIn("/cancel", HELP_TEXT)
        self.assertNotIn("/set ", HELP_TEXT)
        self.assertNotIn("/reset", HELP_TEXT)


if __name__ == "__main__":
    unittest.main()
