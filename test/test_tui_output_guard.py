# -*- coding: utf-8 -*-
"""TUI 备用屏幕的输出隔离测试。"""

from __future__ import annotations

import io
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chatcli.tui.output_guard import BackgroundOutputGuard  # noqa: E402


class _Sink:
    def __init__(self) -> None:
        self.notices: list[str] = []

    def notice(self, text: str, color: str = "") -> None:
        self.notices.append(text)


class BackgroundOutputGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.old_out, self.old_err = sys.stdout, sys.stderr
        self.out, self.err = io.StringIO(), io.StringIO()
        sys.stdout, sys.stderr = self.out, self.err
        self.sink = _Sink()
        self.guard = BackgroundOutputGuard(self.sink)
        self.guard.install()

    def tearDown(self) -> None:
        self.guard.restore()
        sys.stdout, sys.stderr = self.old_out, self.old_err

    def test_background_stdout_and_stderr_become_notices(self) -> None:
        thread = threading.Thread(target=lambda: (print("web log"), print("boom", file=sys.stderr)))
        thread.start()
        thread.join()
        self.assertEqual(self.out.getvalue(), "")
        self.assertEqual(self.err.getvalue(), "")
        self.assertIn("[后台] web log", self.sink.notices)
        self.assertIn("[后台] boom", self.sink.notices)

    def test_main_thread_print_is_also_captured(self) -> None:
        # 会话加载警告等主线程直写同样会顶掉输入框，也要走通知。
        print("resume warning")
        self.assertEqual(self.out.getvalue(), "")
        self.assertIn("[后台] resume warning", self.sink.notices)

    def test_terminal_sequences_bypass_capture(self) -> None:
        sys.stdout.write_terminal("\x1b[2J")  # type: ignore[attr-defined]
        self.assertEqual(self.out.getvalue(), "\x1b[2J")
        self.assertEqual(self.sink.notices, [])

    def test_partial_line_flushes_on_restore(self) -> None:
        print("half line", end="")
        self.assertEqual(self.sink.notices, [])
        self.guard.restore()
        self.assertTrue(any("half line" in item for item in self.sink.notices))
        self.guard.install()   # tearDown 会再次 restore

    def test_empty_writes_are_ignored(self) -> None:
        print("", end="")
        sys.stdout.write("")
        self.assertEqual(self.sink.notices, [])


if __name__ == "__main__":
    unittest.main()
