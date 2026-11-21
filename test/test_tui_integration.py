# -*- coding: utf-8 -*-
"""端到端：把 `main.run_tui` 跑在假终端上，喂一串按键，验证整条链路。

链路：按键 → `Editor` → `Submit` → `begin_turn`（主线程落盘）→ worker 假流 →
`message().append()` → `finish_turn`（主线程落盘）→ 画面。

这是唯一能自动化验证 `run_tui` 接线的地方；真正的终端行为靠 `_probe/tui_selftest.py`
人工看一眼。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main as entry  # noqa: E402
from chatcli import api, config, sampling  # noqa: E402
from chatcli.commands import ChatState  # noqa: E402
from chatcli.sessions import Session, load_session  # noqa: E402
from chatcli.tui import adapter  # noqa: E402
from chatcli.tui.input import Key  # noqa: E402
from chatcli.tui.terminal import FakeTerminal  # noqa: E402


class ScriptedReader:
    """按帧把预置按键吐出来，替代真 stdin 读线程。"""

    def __init__(self, script: list[list]) -> None:
        self.script = list(script)
        self.read_errors = 0

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def poll(self) -> list:
        return self.script.pop(0) if self.script else []


def fake_stream(messages):
    yield "content", "假回答正文"
    yield "usage", {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
    yield "finish", "stop"


class RunTuiIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self._saved = (
            config.SESSIONS_DIR,
            config.EXPORTS_DIR,
            config.SYSTEM_PROMPT_FILE,
            api.stream_chat,
            sampling.current_preset(),
        )
        prompt = base / "prompt.md"
        prompt.write_text("自检提示词", encoding="utf-8")
        config.SESSIONS_DIR = base / "sessions"
        config.EXPORTS_DIR = base / "exports"
        config.SYSTEM_PROMPT_FILE = prompt
        api.stream_chat = fake_stream
        sampling.set_preset("think")

        # 按键脚本：第一帧输入 "你好"，第二帧回车，之后空帧（让 worker 有时间跑完）
        self.term = FakeTerminal(60, 16)
        self.reader = ScriptedReader(
            [[Key(char)] for char in "你好"] + [[Key("\r")]] + [[] for _ in range(80)]
        )
        self.frames = 0
        self._captured: list[str] = []

    def tearDown(self) -> None:
        config.SESSIONS_DIR, config.EXPORTS_DIR, config.SYSTEM_PROMPT_FILE, api.stream_chat, preset = self._saved
        sampling.set_preset(preset)

    def _patch(self):
        term = self.term
        reader = self.reader
        test = self

        class BoundedTui(adapter.TuiUI):
            def __init__(self, *args, **kwargs):
                kwargs.pop("commands", None)
                kwargs.pop("status_provider", None)
                super().__init__(terminal=term)

            def start(self) -> None:  # 不碰真 stdin
                self.terminal.start()
                self.reader = reader

            def run(self, handler, on_tick=None) -> None:
                self._handler = handler
                self.running = True
                for _ in range(120):
                    if on_tick is not None:
                        on_tick()
                    for event in self.reader.poll():
                        self._handle_event(event)
                    self.app.status = self.status_provider()
                    self.app.render_frame()
                    test.frames += 1
                    if not self.running:
                        break
                self.running = False

        return mock.patch.object(adapter, "TuiUI", BoundedTui)

    def test_submit_streams_and_persists(self) -> None:
        state = ChatState(Session.create("自检提示词"))
        with self._patch():
            entry.run_tui(state)

        screen = "\n".join(self.term.screen_lines())
        self.assertIn("你 > 你好", screen)
        self.assertIn("假回答正文", screen)

        files = list((config.SESSIONS_DIR).glob("*.jsonl"))
        self.assertEqual(len(files), 1)
        loaded = load_session(files[0])
        messages = [e for e in loaded.entries if e.get("type") == "message"]
        self.assertEqual([m["message"]["role"] for m in messages], ["user", "assistant"])
        self.assertEqual(messages[0]["message"]["content"], "你好")
        self.assertEqual(messages[1]["message"]["content"], "假回答正文")

    def test_session_leaf_points_at_answer(self) -> None:
        state = ChatState(Session.create("自检提示词"))
        with self._patch():
            entry.run_tui(state)
        self.assertIsNotNone(state.session.leaf)

    def test_esc_opens_the_tree_panel(self) -> None:
        """回归：Esc 曾经只弹一句“暂未接入”，根本没走 /tree。

        第一帧 Esc 开树，第二帧 Esc 关树 —— 否则 choose() 的嵌套循环会一直等下去。
        """
        self.reader.script = [[Key("\x1b")], [Key("\x1b")]] + [[] for _ in range(20)]
        state = ChatState(Session.create("自检提示词"))
        with self._patch():
            entry.run_tui(state)
        written = "".join(self.term.raw_writes)
        self.assertIn("会话树", written)
        self.assertIn("空起点", written)


if __name__ == "__main__":
    unittest.main()
