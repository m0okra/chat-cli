# -*- coding: utf-8 -*-
"""渲染期换行合并（chatcli/render.py）的单元测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chatcli import config, render  # noqa: E402


class MergeConsecutiveNewlinesTests(unittest.TestCase):
    def test_collapses_runs_into_one(self) -> None:
        self.assertEqual(render.merge_consecutive_newlines("a\n\nb"), "a\nb")
        self.assertEqual(render.merge_consecutive_newlines("a\n\n\n\nb"), "a\nb")

    def test_keeps_single_newlines(self) -> None:
        self.assertEqual(render.merge_consecutive_newlines("a\nb\nc"), "a\nb\nc")

    def test_collapses_leading_and_trailing_runs(self) -> None:
        self.assertEqual(render.merge_consecutive_newlines("\n\nfoo\n\n"), "\nfoo\n")

    def test_whitespace_only_line_is_not_a_run(self) -> None:
        self.assertEqual(render.merge_consecutive_newlines("a\n \nb"), "a\n \nb")

    def test_switch_off_returns_text_untouched(self) -> None:
        with mock.patch.object(config, "MERGE_CONSECUTIVE_NEWLINES", False):
            self.assertEqual(render.merge_consecutive_newlines("a\n\n\nb"), "a\n\n\nb")


class StreamingNewlineMergerTests(unittest.TestCase):
    def collect(self, chunks: list[str]) -> str:
        merger = render.StreamingNewlineMerger()
        return "".join(merger.feed(chunk) for chunk in chunks)

    def test_collapses_within_a_chunk(self) -> None:
        self.assertEqual(self.collect(["a\n\nb"]), "a\nb")

    def test_collapses_across_chunks(self) -> None:
        self.assertEqual(self.collect(["a\n", "\n\n", "b"]), "a\nb")

    def test_all_newline_chunk_is_swallowed(self) -> None:
        self.assertEqual(self.collect(["a\n", "\n", "\n"]), "a\n")

    def test_non_newline_content_is_not_delayed(self) -> None:
        merger = render.StreamingNewlineMerger()
        self.assertEqual(merger.feed("a\n"), "a\n")
        self.assertEqual(merger.feed("b"), "b")

    def test_whitespace_line_does_not_count_as_a_run(self) -> None:
        self.assertEqual(self.collect(["a\n", " \n", "b"]), "a\n \nb")

    def test_switch_off_is_verbatim(self) -> None:
        with mock.patch.object(config, "MERGE_CONSECUTIVE_NEWLINES", False):
            self.assertEqual(self.collect(["a\n", "\n\n", "b"]), "a\n\n\nb")


if __name__ == "__main__":
    unittest.main()
