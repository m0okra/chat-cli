# -*- coding: utf-8 -*-
"""`/edit` 的会话层与编辑模式入口测试。"""

from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chatcli import config, edit, ui  # noqa: E402
from chatcli.sessions import Session, load_session  # noqa: E402
from chatcli.tui.adapter import TuiUI  # noqa: E402
from chatcli.tui.terminal import FakeTerminal  # noqa: E402


class EditSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._saved_dir = config.SESSIONS_DIR
        config.SESSIONS_DIR = Path(self._tmp.name) / "sessions"
        self.addCleanup(self._restore_dir)

    def _restore_dir(self) -> None:
        config.SESSIONS_DIR = self._saved_dir

    def path_session(self) -> Session:
        return Session.create("TEST PROMPT", model_preset="test.json", thinking=True)

    def test_fork_copies_subtree_and_remaps_ids(self) -> None:
        session = self.path_session()
        user1 = session.append_message("user", "第一问")
        assistant1 = session.append_message(
            "assistant",
            "第一答",
            reasoning="旧思考",
            timings={"elapsed": 1.2},
            usage={"total_tokens": 9},
            stop="stop",
            status="interrupted",
        )
        user2 = session.append_message("user", "第二问")
        assistant2 = session.append_message("assistant", "第二答")
        original_entries = copy.deepcopy(session.entries)
        original_leaf = session.leaf

        new_entry, new_leaf = session.fork_with_edit(
            assistant1["id"], "改过的答", tail_id=assistant2["id"]
        )

        self.assertEqual(new_entry["parentId"], user1["id"])
        message = new_entry["message"]
        self.assertEqual(message["role"], "assistant")
        self.assertEqual(message["content"], "改过的答")
        self.assertEqual(message["reasoning"], "旧思考")
        self.assertTrue(message["edited"])
        self.assertEqual(message["edited_from"], assistant1["id"])
        self.assertNotIn("timings", message)
        self.assertNotIn("usage", message)
        self.assertNotIn("stop", message)
        self.assertNotIn("status", message)

        # 旧记录原样保留
        by_id = {entry["id"]: entry for entry in session.entries}
        self.assertEqual(
            [by_id[entry["id"]] for entry in original_entries], original_entries
        )
        self.assertNotEqual(original_leaf, new_leaf)

        # 两个后代都被复制，parentId 指向克隆后的新节点
        new_user = by_id[new_leaf]["parentId"]
        self.assertNotEqual(new_user, user2["id"])
        self.assertEqual(by_id[new_user]["message"]["content"], "第二问")
        self.assertEqual(by_id[new_user]["parentId"], new_entry["id"])
        self.assertEqual(by_id[new_leaf]["message"]["content"], "第二答")
        self.assertEqual(by_id[new_leaf]["parentId"], new_user)
        self.assertEqual(by_id[new_leaf]["timestamp"], assistant2["timestamp"])

        self.assertEqual(session.leaf, new_leaf)
        self.assertEqual(
            [(entry["id"], entry["message"]["content"]) for entry in session.path_entries()],
            [
                (user1["id"], "第一问"),
                (new_entry["id"], "改过的答"),
                (new_user, "第二问"),
                (new_leaf, "第二答"),
            ],
        )

        loaded = load_session(session.path)
        self.assertEqual(loaded.leaf, new_leaf)
        self.assertEqual(
            [entry["message"]["content"] for entry in loaded.path_entries()],
            ["第一问", "改过的答", "第二问", "第二答"],
        )

    def test_fork_without_descendants_stops_at_new_node(self) -> None:
        session = self.path_session()
        session.append_message("user", "问")
        leaf = session.append_message("assistant", "答")
        new_entry, new_leaf = session.fork_with_edit(leaf["id"], "改答", tail_id=leaf["id"])
        self.assertEqual(new_leaf, new_entry["id"])
        self.assertEqual(session.leaf, new_entry["id"])

    def test_leaf_record_targets_new_leaf(self) -> None:
        session = self.path_session()
        session.append_message("user", "问")
        leaf = session.append_message("assistant", "答")
        new_entry, new_leaf = session.fork_with_edit(leaf["id"], "改答", tail_id=leaf["id"])
        leaf_records = [entry for entry in session.entries if entry.get("type") == "leaf"]
        self.assertEqual(leaf_records[-1]["targetId"], new_leaf)
        self.assertEqual(leaf_records[-1]["parentId"], leaf["id"])

    def test_tail_prefers_current_leaf_when_inside_subtree(self) -> None:
        session = self.path_session()
        user1 = session.append_message("user", "问一")
        session.append_message("assistant", "答一")
        session.append_message("user", "问二")
        leaf = session.append_message("assistant", "答二")
        self.assertEqual(edit.tail_for(session, user1["id"]), leaf["id"])

    def test_tail_uses_latest_leaf_when_off_active_branch(self) -> None:
        session = self.path_session()
        user1 = session.append_message("user", "问一")
        assistant1 = session.append_message("assistant", "答一")
        user2 = session.append_message("user", "问二")
        assistant2 = session.append_message("assistant", "答二")
        session.set_leaf(assistant1["id"])
        replacement = session.append_message("user", "问二改")
        replacement_leaf = session.append_message("assistant", "答二改")

        # user2 不在活动分支上：取它子树里最新的叶子（就是它的回答）
        self.assertEqual(edit.tail_for(session, user2["id"]), assistant2["id"])
        # user1 在活动分支上：直接用当前 leaf
        self.assertEqual(edit.tail_for(session, user1["id"]), replacement_leaf["id"])
        self.assertNotEqual(replacement_leaf["id"], replacement["id"])

    def test_edit_marks_and_keeps_user_content(self) -> None:
        session = self.path_session()
        user = session.append_message("user", "原问")
        session.append_message("assistant", "答")
        new_entry, _leaf = session.fork_with_edit(user["id"], "新问", tail_id=session.leaf)
        message = new_entry["message"]
        self.assertEqual(message["content"], "新问")
        self.assertTrue(message["edited"])
        self.assertEqual(message["edited_from"], user["id"])

    def test_change_detection_is_exact_except_crlf(self) -> None:
        self.assertFalse(edit.is_changed("答案", "答案"))
        self.assertFalse(edit.is_changed("答案\r\n下一步", "答案\n下一步"))
        self.assertTrue(edit.is_changed("答案", "答案 "))
        self.assertTrue(edit.is_changed("答案", "答案\n"))
        self.assertTrue(edit.is_blank(" \n\t"))


class EditPickerTests(unittest.TestCase):
    def test_picker_opens_on_the_current_leaf(self) -> None:
        header = Session.create("P", model_preset="test.json", thinking=True).header
        entries = [
            {
                "type": "message", "id": "1", "parentId": None,
                "message": {"role": "user", "content": "问"},
            },
            {
                "type": "message", "id": "2", "parentId": "1",
                "message": {"role": "assistant", "content": "答"},
            },
        ]
        session = Session(header, entries)
        session.leaf = "2"

        class FakeUI:
            initial_key = None

            def choose(
                self, title, rows, prompt, extra_keys=None, hint=None, initial_key=None
            ):
                self.initial_key = initial_key
                return None

        fake = FakeUI()
        previous = ui.current()
        ui.set_current(fake)
        try:
            self.assertIsNone(edit.choose_target(session, ""))
        finally:
            ui.set_current(previous)
        self.assertEqual(fake.initial_key, "2")


class EditModeUiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._saved_dir = config.SESSIONS_DIR
        self._saved_ui = ui.current()
        config.SESSIONS_DIR = Path(self._tmp.name) / "sessions"
        self.term = FakeTerminal(60, 16)
        self.term.start()
        self.tui = TuiUI(terminal=self.term)
        self.tui._handler = lambda _event: None
        ui.set_current(self.tui)

    def tearDown(self) -> None:
        ui.set_current(self._saved_ui)
        config.SESSIONS_DIR = self._saved_dir

    def make_session(self) -> Session:
        session = Session.create("TEST PROMPT", model_preset="test.json", thinking=True)
        session.append_message("user", "第一问")
        session.append_message("assistant", "第一答", reasoning="旧思考")
        session.append_message("user", "第二问")
        session.append_message("assistant", "第二答")
        return session

    def test_begin_edit_prefills_previews_and_lights_borders(self) -> None:
        session = self.make_session()
        previous_leaf = session.leaf
        self.tui.block("进入前的残留")
        self.tui.app.render_frame()
        self.tui.app.scroll_to_top()
        self.tui.app.render_frame()

        target = edit.begin_edit(session, "2")
        self.assertIsNotNone(target)
        self.assertEqual(target.entry_id, "2")
        self.assertEqual(target.previous_leaf, previous_leaf)
        self.assertEqual(target.tail_id, previous_leaf)
        self.assertEqual(session.leaf, previous_leaf)  # 只在内存里预览，不写 leaf
        self.assertTrue(self.tui.edit_mode)
        self.assertEqual(self.tui.editor.text, "第一答")

        self.tui.app.status = self.tui._status()
        self.tui.app.render_frame()
        screen = "\n".join(self.tui.app.screen.lines)
        self.assertIn("\x1b[94m", screen)
        self.assertIn("编辑模式", self.tui.app.screen.lines[-1])
        self.assertNotIn("进入前的残留", screen)

    def test_cancel_restores_view_leaf_and_clears_input(self) -> None:
        session = self.make_session()
        previous_leaf = session.leaf
        self.tui.block("进入前的残留")
        self.tui.app.render_frame()
        target = edit.begin_edit(session, "2")
        self.assertIsNotNone(target)
        self.tui.begin_edit("第一答")  # 模拟仍在编辑模式
        cancel = target  # type: ignore[assignment]

        self.tui.end_edit()
        edit.cancel_edit(session, cancel)
        self.tui.restore_view()
        self.tui.app.render_frame()

        self.assertEqual(session.leaf, previous_leaf)
        self.assertFalse(self.tui.edit_mode)
        self.assertEqual(self.tui.editor.text, "")
        self.assertIn("进入前的残留", "\n".join(self.tui.app.screen.lines))

    def test_edit_mode_keys_do_not_leave_mode_or_exit(self) -> None:
        from chatcli.tui.input import Key

        session = self.make_session()
        edit.begin_edit(session, "2")
        events: list = []
        self.tui._handler = events.append

        self.tui._handle_event(Key("\x03"))  # Ctrl+C
        self.assertEqual(self.tui.editor.text, "")
        self.assertTrue(self.tui.edit_mode)
        self.assertEqual(events, [])

        self.tui._handle_event(Key("\x04"))  # Ctrl+D 空输入
        self.assertTrue(self.tui.edit_mode)
        self.assertEqual(events, [])

        self.tui.editor.paste("改过的答")
        self.tui._handle_event(Key("\r"))
        self.assertTrue(self.tui.edit_mode)
        self.assertEqual(len(events), 1)
        self.assertEqual(type(events[0]).__name__, "EditSubmit")
        self.assertEqual(events[0].text, "改过的答")

    def test_esc_cancels_and_clears_input(self) -> None:
        from chatcli.tui.input import Key

        session = self.make_session()
        edit.begin_edit(session, "2")
        events: list = []
        self.tui._handler = events.append
        self.tui._handle_event(Key("\x1b"))
        self.assertFalse(self.tui.edit_mode)
        self.assertEqual(self.tui.editor.text, "")
        self.assertEqual(type(events[0]).__name__, "CancelEdit")

    def test_show_branch_scrolls_focused_message_to_top(self) -> None:
        session = Session.create("TEST PROMPT", model_preset="test.json", thinking=True)
        for index in range(12):
            session.append_message("user", f"问题{index}")
            session.append_message("assistant", f"回答{index}")
        focus = next(
            entry["id"] for entry in session.path_entries()
            if (entry.get("message") or {}).get("content") == "问题2"
        )
        self.tui.show_branch(session, focus_id=focus)
        self.tui.app.render_frame()

        self.assertFalse(self.tui.app.follow)
        window = self.tui.transcript.window(
            self.tui.app._body_width(), self.tui.app.top, 1
        )
        self.assertIn("问题2", window[0])
        self.assertIn("点击移动至最下", "".join(self.term.screen_lines()))

    def test_show_branch_without_focus_goes_to_bottom(self) -> None:
        session = Session.create("TEST PROMPT", model_preset="test.json", thinking=True)
        for index in range(20):
            session.append_message("user", f"问题{index}")
        self.tui.show_branch(session)
        self.assertTrue(self.tui.app.follow)

    def test_begin_edit_plain_backend_is_unavailable(self) -> None:
        from chatcli import ui as ui_module

        session = self.make_session()
        previous = ui.current()
        ui.set_current(ui_module.PlainUI())
        try:
            self.assertIsNone(edit.begin_edit(session, "2"))
        finally:
            ui.set_current(previous)


if __name__ == "__main__":
    unittest.main()
