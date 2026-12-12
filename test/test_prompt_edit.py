# -*- coding: utf-8 -*-
"""`/edit-prompt` 的会话层、命令入口与 TUI 编辑模式测试。"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chatcli import commands, config, ui  # noqa: E402
from chatcli.commands import ChatState  # noqa: E402
from chatcli.sessions import Session, SessionError, load_session, sha256  # noqa: E402
from chatcli.tui.adapter import TuiUI  # noqa: E402
from chatcli.tui.input import Key  # noqa: E402
from chatcli.tui.terminal import FakeTerminal  # noqa: E402


class PromptSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._saved_dir = config.SESSIONS_DIR
        config.SESSIONS_DIR = Path(self._tmp.name) / "sessions"
        self.addCleanup(self._restore_dir)

    def _restore_dir(self) -> None:
        config.SESSIONS_DIR = self._saved_dir

    def new_session(self, prompt: str = "原提示词") -> Session:
        return Session.create(prompt, model_preset="test.json", thinking=True)

    def persisted_session(self, prompt: str = "原提示词") -> Session:
        session = self.new_session(prompt)
        session.append_message("user", "第一问")
        session.append_message("assistant", "第一答")
        return session

    def header_line(self, session: Session) -> str:
        assert session.path is not None
        return session.path.read_text(encoding="utf-8").splitlines()[0]

    def test_unpersisted_session_only_touches_memory_header(self) -> None:
        session = self.new_session()
        session.append_prompt("新提示词")

        self.assertIsNone(session.path)   # 不为一条记录提前建文件
        self.assertEqual(session.entries, [])
        self.assertEqual(session.system_prompt, "新提示词")
        self.assertEqual(session.header["system_prompt_sha256"], sha256("新提示词"))
        self.assertEqual(session.header["system_prompt_chars"], len("新提示词"))

    def test_persisted_session_appends_prompt_only_setting(self) -> None:
        session = self.persisted_session()
        before = self.header_line(session)

        session.append_prompt("  新提示词\n")

        settings = [e for e in session.entries if e.get("type") == "setting"]
        self.assertEqual(len(settings), 1)
        # 只带 system_prompt：顺带写 preset/thinking 会把会话状态打回默认值
        self.assertEqual(
            set(settings[0]), {"type", "id", "timestamp", "system_prompt"}
        )
        self.assertEqual(settings[0]["system_prompt"], "新提示词")
        self.assertEqual(session.system_prompt, "新提示词")
        self.assertEqual(self.header_line(session), before)   # 首行一个字节都不动

        loaded = load_session(session.path)
        self.assertEqual(loaded.system_prompt, "新提示词")
        self.assertEqual(loaded.header["system_prompt_sha256"], sha256("新提示词"))
        self.assertEqual(loaded.header["system_prompt_chars"], len("新提示词"))

    def test_last_setting_wins_and_blank_records_are_ignored(self) -> None:
        session = self.persisted_session()
        session.append_prompt("提示词 B")
        session.append_prompt("提示词 C")
        self.assertEqual(load_session(session.path).system_prompt, "提示词 C")

        # 载入时的叠加必须自己校验：空白/非字符串的记录不能把提示词清空。
        assert session.path is not None
        with open(session.path, "a", encoding="utf-8", newline="\n") as fh:
            for index, bogus in enumerate(("   ", 123), start=900):
                fh.write(
                    json.dumps(
                        {
                            "type": "setting",
                            "id": str(index),
                            "timestamp": "2026-01-01T00:00:00Z",
                            "system_prompt": bogus,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )

        self.assertEqual(load_session(session.path).system_prompt, "提示词 C")

    def test_blank_prompt_is_rejected(self) -> None:
        session = self.persisted_session()
        for blank in ("", "   ", "\n\t "):
            with self.assertRaises(SessionError):
                session.append_prompt(blank)
        self.assertEqual(session.system_prompt, "原提示词")
        self.assertEqual(load_session(session.path).system_prompt, "原提示词")

    def test_clone_with_prompt_drops_prompt_history(self) -> None:
        source = self.persisted_session("提示词 A")
        source.append_prompt("提示词 B")

        clone = Session.clone_with_prompt(
            source, system_prompt="提示词 X", model_preset="test.json", thinking=True
        )

        self.assertEqual(clone.system_prompt, "提示词 X")
        self.assertFalse(
            [
                entry
                for entry in clone.entries
                if entry.get("type") == "setting" and "system_prompt" in entry
            ]
        )
        # 副本以自己的 header 为准；源会话的历史记录不能覆盖它
        self.assertEqual(load_session(clone.path).system_prompt, "提示词 X")
        self.assertEqual(load_session(source.path).system_prompt, "提示词 B")

        ids = [entry["id"] for entry in clone.entries]
        self.assertEqual(len(ids), len(set(ids)))
        appended = clone.append_message("user", "克隆之后")
        self.assertNotIn(appended["id"], ids)
        self.assertEqual(load_session(clone.path).next_seq, clone.next_seq)

    def test_clone_branch_inherits_edited_prompt(self) -> None:
        source = self.persisted_session("提示词 A")
        source.append_prompt("提示词 B")

        clone = Session.clone_branch(
            source, model_preset="test.json", thinking=True
        )

        self.assertEqual(clone.system_prompt, "提示词 B")
        self.assertEqual(load_session(clone.path).system_prompt, "提示词 B")


class PromptCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._saved_dir = config.SESSIONS_DIR
        self._saved_ui = ui.current()
        config.SESSIONS_DIR = Path(self._tmp.name) / "sessions"
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        ui.set_current(self._saved_ui)
        config.SESSIONS_DIR = self._saved_dir

    def state(self) -> ChatState:
        return ChatState(Session.create("存档提示词", model_preset="test.json", thinking=True))

    def test_plain_backend_only_notices(self) -> None:
        state = self.state()
        ui.set_current(ui.PlainUI())
        with redirect_stdout(io.StringIO()) as out:
            commands.dispatch(state, "/edit-prompt", "")
        self.assertIn("仅在全屏 TUI 下可用", out.getvalue())
        self.assertEqual(state.session.system_prompt, "存档提示词")
        self.assertEqual(state.session.entries, [])
        self.assertIsNone(state.session.path)

    def test_tui_backend_enters_prompt_edit_mode(self) -> None:
        class FakeUI:
            def __init__(self) -> None:
                self.begun: list[tuple[str, str]] = []

            def supports_edit(self) -> bool:
                return True

            def begin_edit(self, text: str, kind: str = "message") -> None:
                self.begun.append((text, kind))

            def notice(self, text: str, color: str = "") -> None:
                raise AssertionError(f"不该提示：{text}")

        fake = FakeUI()
        state = self.state()
        ui.set_current(fake)
        commands.dispatch(state, "/edit-prompt", "")

        self.assertEqual(fake.begun, [("存档提示词", "prompt")])
        # 只进编辑模式：不写盘、不动 leaf
        self.assertEqual(state.session.system_prompt, "存档提示词")
        self.assertEqual(state.session.entries, [])
        self.assertIsNone(state.session.path)

    def test_arguments_are_rejected(self) -> None:
        class FakeUI:
            def __init__(self) -> None:
                self.notices: list[str] = []

            def supports_edit(self) -> bool:
                return True

            def begin_edit(self, text: str, kind: str = "message") -> None:
                raise AssertionError("带参数时不该进编辑模式")

            def notice(self, text: str, color: str = "") -> None:
                self.notices.append(text)

        fake = FakeUI()
        ui.set_current(fake)
        commands.dispatch(self.state(), "/edit-prompt", "多余的参数")

        self.assertEqual(len(fake.notices), 1)
        self.assertIn("不接受参数", fake.notices[0])


class PromptEditModeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.term = FakeTerminal(60, 16)
        self.term.start()
        self.tui = TuiUI(terminal=self.term)
        self.tui._handler = lambda _event: None
        self.events: list = []
        self.tui._handler = self.events.append

    def test_begin_edit_prefills_and_labels_status(self) -> None:
        self.tui.begin_edit("第一行\n第二行", kind="prompt")

        self.assertTrue(self.tui.edit_mode)
        self.assertEqual(self.tui.edit_kind, "prompt")
        self.assertEqual(self.tui.editor.text, "第一行\n第二行")
        self.assertEqual(self.tui._status().right, "编辑提示词")

    def test_enter_submits_prompt_text(self) -> None:
        self.tui.begin_edit("旧提示词", kind="prompt")
        self.tui.editor.clear()
        self.tui.editor.paste("新提示词")
        self.tui._handle_event(Key("\r"))

        self.assertEqual([type(e).__name__ for e in self.events], ["PromptEditSubmit"])
        self.assertEqual(self.events[0].text, "新提示词")
        self.assertTrue(self.tui.edit_mode)   # 何时退出由控制层决定

    def test_ctrl_j_inserts_newline_instead_of_submitting(self) -> None:
        self.tui.begin_edit("第一行", kind="prompt")
        self.tui._handle_event(Key("\x0a"))

        self.assertEqual(self.events, [])
        self.assertEqual(self.tui.editor.text, "第一行\n")
        self.assertTrue(self.tui.edit_mode)

    def test_esc_cancels_and_leaves_mode(self) -> None:
        self.tui.begin_edit("旧提示词", kind="prompt")
        self.tui._handle_event(Key("\x1b"))

        self.assertFalse(self.tui.edit_mode)
        self.assertEqual(self.tui.edit_kind, "message")
        self.assertEqual(self.tui.editor.text, "")
        self.assertEqual([type(e).__name__ for e in self.events], ["CancelPromptEdit"])

    def test_message_edit_still_uses_message_events(self) -> None:
        self.tui.begin_edit("旧回答")
        self.assertEqual(self.tui._status().right, "编辑模式")
        self.tui.editor.clear()
        self.tui.editor.paste("新回答")
        self.tui._handle_event(Key("\r"))
        self.tui.begin_edit("旧回答")
        self.tui._handle_event(Key("\x1b"))

        self.assertEqual(
            [type(e).__name__ for e in self.events], ["EditSubmit", "CancelEdit"]
        )
        self.assertEqual(self.events[0].text, "新回答")


if __name__ == "__main__":
    unittest.main()
