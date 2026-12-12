# -*- coding: utf-8 -*-
"""端到端：把 `main.run_tui` 跑在假终端上，喂一串按键，验证整条链路。

链路：按键 → `Editor` → `Submit` → `begin_turn`（主线程落盘）→ worker 假流 →
`message().append()` → `finish_turn`（主线程落盘）→ 画面。

这是唯一能自动化验证 `run_tui` 接线的地方；真正的终端行为（按键、鼠标上报、光标、
剪贴板）只能开一个真终端人工看一眼。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main as entry  # noqa: E402
from chatcli import api, config, presets  # noqa: E402
from chatcli.commands import ChatState  # noqa: E402
from chatcli.control import SessionController  # noqa: E402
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


def new_session(prompt: str = "自检提示词") -> Session:
    return Session.create(prompt, model_preset="test.json", thinking=True)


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
            config.DEFAULT_PROMPT_FILE,
            config.PRESETS_DIR,
            config.PROMPTS_DIR,
            config.SHOW_REASONING,
            api.stream_chat,
        )
        prompt = base / "prompt.md"
        prompt.write_text("自检提示词", encoding="utf-8")
        config.SESSIONS_DIR = base / "sessions"
        config.EXPORTS_DIR = base / "exports"
        config.SYSTEM_PROMPT_FILE = prompt
        config.DEFAULT_PROMPT_FILE = prompt
        config.PRESETS_DIR = base / "presets"
        config.PROMPTS_DIR = base / "prompts"
        config.PROMPTS_DIR.mkdir()
        presets.reset_state()
        presets.ensure_dir()
        presets.write_default("test.json", api_key="k", base_url="https://gw.example/v1")
        presets.activate("test.json")
        api.stream_chat = fake_stream

        # 按键脚本：第一帧输入 "你好"，第二帧回车，之后空帧（让 worker 有时间跑完）
        self.term = FakeTerminal(60, 16)
        self.reader = ScriptedReader(
            [[Key(char)] for char in "你好"] + [[Key("\r")]] + [[] for _ in range(80)]
        )
        self.frames = 0
        self._captured: list[str] = []
        self.tui = None
        # 可选钩子：每帧把屏幕行记一份（上边框活动指示的端到端断言用）
        self._record = None

    def tearDown(self) -> None:
        (
            config.SESSIONS_DIR,
            config.EXPORTS_DIR,
            config.SYSTEM_PROMPT_FILE,
            config.DEFAULT_PROMPT_FILE,
            config.PRESETS_DIR,
            config.PROMPTS_DIR,
            config.SHOW_REASONING,
            api.stream_chat,
        ) = self._saved
        presets.reset_state()

    def _patch(self):
        term = self.term
        reader = self.reader
        test = self

        class BoundedTui(adapter.TuiUI):
            def __init__(self, *args, **kwargs):
                kwargs.pop("commands", None)
                super().__init__(terminal=term, **kwargs)
                test.tui = self

            def start(self) -> None:  # 不碰真 stdin
                self.terminal.start()
                self.reader = reader

            def run(self, handler, on_tick=None) -> None:
                self._handler = handler
                self.running = True
                for _ in range(120):
                    if on_tick is not None:
                        on_tick()
                    # 使用生产代码的输入泵，避免测试自己的按键循环绕过
                    # /edit 与 EditSubmit 之间的 FIFO 执行语义。
                    self._pump_input(on_tick)
                    self.app.status = self.status_provider()
                    self.app.render_frame()
                    if test._record is not None:
                        test._record(term.screen_lines())
                    test.frames += 1
                    time.sleep(0.002)   # 给 worker 线程一点时间，否则忙态判断会随机器而变
                    if not self.running:
                        break
                self.running = False

        return mock.patch.object(adapter, "TuiUI", BoundedTui)

    def test_submit_streams_and_persists(self) -> None:
        state = ChatState(new_session())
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
        state = ChatState(new_session())
        with self._patch():
            entry.run_tui(state)
        self.assertIsNotNone(state.session.leaf)

    def test_border_shows_turn_phase_then_clears(self) -> None:
        """输入框上边框是"忙不忙、在哪一档"的唯一出口（状态行不再写 `生成中…`）。"""
        seen_thinking = threading.Event()
        seen_answering = threading.Event()

        def stream(messages):
            yield "reasoning", "先想一想"
            # 等主循环真画出一帧「思考中」再发正文：不靠 sleep 撞时间窗
            seen_thinking.wait(2.0)
            yield "content", "假回答正文"
            # 同上：答案短的时候整轮可能在两帧之间就结束了，等「回答中」真的画出来
            seen_answering.wait(2.0)
            yield "usage", {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
            yield "finish", "stop"

        api.stream_chat = stream
        frames: list[str] = []

        def record(lines: list[str]) -> None:
            text = "\n".join(lines)
            if "思考中" in text:
                seen_thinking.set()
            if "回答中" in text:
                seen_answering.set()
            frames.append(text)

        self._record = record
        state = ChatState(new_session())
        with self._patch():
            entry.run_tui(state)

        self.assertTrue(any("思考中" in frame for frame in frames), "思考中没标出来")
        self.assertTrue(any("回答中" in frame for frame in frames), "回答中没标出来")
        first_thinking = next(i for i, f in enumerate(frames) if "思考中" in f)
        first_answering = next(i for i, f in enumerate(frames) if "回答中" in f)
        self.assertLess(first_thinking, first_answering)
        # 只进不退：正文开始之后不该再退回「思考中」
        self.assertFalse(any("思考中" in f for f in frames[first_answering:]))
        # 本轮结束后边框恢复成一条线，状态行也不再重复“生成中”
        self.assertNotIn("回答中", frames[-1])
        self.assertFalse(any("生成中" in frame for frame in frames))

    def test_resume_switches_prompt_and_session_for_next_turn(self) -> None:
        """回归：/resume 后主循环闭包还拿着旧会话，下一轮仍用旧提示词并写回旧文件。"""
        path_a = self.make_saved_session("PROMPT A", "A 问")
        path_b = self.make_saved_session("PROMPT B", "B 问")
        now = time.time()
        os.utime(path_b, (now - 60, now - 60))
        os.utime(path_a, (now, now))
        # /resume 列表按 mtime 倒序：A 第 1 行，B 第 2 行
        state = ChatState(load_session(path_a))

        requests: list[list[dict]] = []

        def recording_stream(messages):
            requests.append([dict(message) for message in messages])
            yield "content", "新回答"
            yield "finish", "stop"

        api.stream_chat = recording_stream
        script = [[Key(char)] for char in "/resume"] + [
            [Key("\r")],          # 执行 /resume
            [Key("\x1b[B")],      # 列表里 ↓ 选到 B
            [Key("\r")],          # 确认
        ]
        script += [[Key(char)] for char in "新问题"] + [[Key("\r")]]
        script += [[] for _ in range(120)]
        self.reader.script = script

        with self._patch():
            entry.run_tui(state)

        self.assertEqual(state.session.path, path_b)
        self.assertTrue(requests)
        self.assertEqual(requests[-1][0], {"role": "system", "content": "PROMPT B"})
        self.assertEqual(
            [message["content"] for message in requests[-1][1:]],
            ["B 问", "B 问 的旧回答", "新问题"],
        )
        self.assertEqual(
            self.session_messages(path_b),
            ["B 问", "B 问 的旧回答", "新问题", "新回答"],
        )
        self.assertEqual(self.session_messages(path_a), ["A 问", "A 问 的旧回答"])

    def test_set_prompt_switches_prompt_and_session_for_next_turn(self) -> None:
        """回归：/set-prompt 后主循环闭包还拿着旧会话，下一轮会写回旧文件。"""
        alt = config.PROMPTS_DIR / "alt.md"
        alt.write_text("PROMPT B", encoding="utf-8")
        state = ChatState(new_session("PROMPT A"))

        requests: list[list[dict]] = []

        def recording_stream(messages):
            requests.append([dict(message) for message in messages])
            yield "content", "新回答"
            yield "finish", "stop"

        api.stream_chat = recording_stream
        script = [[Key(char)] for char in "/set-prompt alt"] + [[Key("\r")]]
        script += [[Key(char)] for char in "新问题"] + [[Key("\r")]]
        script += [[] for _ in range(120)]
        self.reader.script = script

        with self._patch():
            entry.run_tui(state)

        self.assertIsNotNone(state.session.path)
        self.assertEqual(requests[-1][0], {"role": "system", "content": "PROMPT B"})
        self.assertEqual(
            [message["content"] for message in requests[-1][1:]], ["新问题"]
        )
        self.assertEqual(
            self.session_messages(state.session.path), ["新问题", "新回答"]
        )

    def test_ctrl_p_rotates_preset_and_persists_on_next_turn(self) -> None:
        payload = presets.default_payload(api_key="k2", base_url="https://gw2.example/v1")
        payload["model"] = "second-model"
        (config.PRESETS_DIR / "zzz.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )

        state = ChatState(new_session())
        script = [[Key(char)] for char in "你好"] + [[Key("\r")]]
        script += [[] for _ in range(30)]
        script += [[Key("\x10")]]                     # Ctrl+P → zzz.json
        script += [[] for _ in range(4)]
        script += [[Key(char)] for char in "再见"] + [[Key("\r")]]
        script += [[] for _ in range(80)]
        self.reader.script = script

        with self._patch():
            entry.run_tui(state)

        self.assertEqual(presets.current_name(), "zzz.json")
        loaded = load_session(list((config.SESSIONS_DIR).glob("*.jsonl"))[0])
        settings = [e for e in loaded.entries if e.get("type") == "setting"]
        self.assertEqual(len(settings), 1)
        self.assertEqual(settings[0]["model_preset"], "zzz.json")
        self.assertTrue(settings[0]["thinking"])
        self.assertEqual(loaded.model_preset, "zzz.json")

        # 轮换只 flash，不往转录区堆 notice
        written = "".join(self.term.raw_writes)
        self.assertIn("预设 zzz.json", written)
        self.assertNotIn("[轮换预设]", written)

    def test_show_reasoning_off_hides_stream_and_existing_rows(self) -> None:
        """关掉后：新生成的思考不打，之前已经画出来的思考也随重绘一起消失。"""

        def stream_with_reasoning(messages):
            yield "reasoning", "先想一下"
            yield "content", "正式回答"
            yield "finish", "stop"

        api.stream_chat = stream_with_reasoning
        script = [[Key(char)] for char in "你好"] + [[Key("\r")]]
        script += [[] for _ in range(30)]
        script += [[Key(char)] for char in "/show-reasoning off"] + [[Key("\r")]]
        script += [[] for _ in range(4)]
        script += [[Key(char)] for char in "再来"] + [[Key("\r")]]
        script += [[] for _ in range(40)]
        self.reader.script = script

        state = ChatState(new_session())
        with self._patch():
            entry.run_tui(state)

        screen = "\n".join(self.term.screen_lines())
        self.assertIn("[思考展示] 关", screen)
        self.assertIn("正式回答", screen)
        self.assertNotIn("[思考]", screen)
        self.assertNotIn("先想一下", screen)
        # 请求参数不受影响：思考开还是开
        self.assertTrue(presets.thinking())

    def test_show_reasoning_on_reveals_turn_generated_while_hidden(self) -> None:
        """隐藏期间生成的那轮思考也要留在条目里，打开开关才能原地恢复。"""
        calls = 0

        def stream_with_reasoning(messages):
            nonlocal calls
            calls += 1
            yield "reasoning", f"第{calls}次思考"
            yield "content", f"第{calls}次回答"
            yield "finish", "stop"

        api.stream_chat = stream_with_reasoning
        previous = config.SHOW_REASONING
        config.SHOW_REASONING = False
        try:
            state = ChatState(new_session())
            script = [[Key(char)] for char in "你好"] + [[Key("\r")]]
            script += [[] for _ in range(30)]
            script += [[Key(char)] for char in "/show-reasoning on"] + [[Key("\r")]]
            script += [[] for _ in range(6)]
            self.reader.script = script
            with self._patch():
                entry.run_tui(state)
        finally:
            config.SHOW_REASONING = previous

        screen = "\n".join(self.term.screen_lines())
        self.assertIn("[思考展示] 开", screen)
        self.assertIn("[思考] 第1次思考", screen)
        self.assertIn("第1次回答", screen)

    def test_ctrl_r_hides_reasoning_and_updates_status(self) -> None:
        """Ctrl+R 与 `/show-reasoning` 同一条路：只改显示，不动请求参数。"""

        def stream_with_reasoning(messages):
            yield "reasoning", "先想一下"
            yield "content", "正式回答"
            yield "finish", "stop"

        api.stream_chat = stream_with_reasoning
        script = [[Key(char)] for char in "你好"] + [[Key("\r")]]
        script += [[] for _ in range(30)]
        script += [[Key("\x12")]]
        script += [[] for _ in range(10)]
        self.reader.script = script

        state = ChatState(new_session())
        with self._patch():
            entry.run_tui(state)

        screen = "\n".join(self.term.screen_lines())
        self.assertIn("正式回答", screen)
        self.assertNotIn("[思考]", screen)
        self.assertNotIn("先想一下", screen)
        self.assertTrue(presets.thinking())

        # 状态行：左欄不变，提示挂在上下文中段末尾（flash 期间中段会被挤掉，
        # 所以直接问 status provider，而不是看那一帧屏幕）
        status = self.tui.status_provider()
        self.assertNotIn("不显示思考", status.left)
        self.assertRegex(status.middle, r"^上下文 \d+ 条 / \d+ 字 不显示思考$")

    def test_ctrl_r_restores_hidden_reasoning(self) -> None:
        """再按一次 Ctrl+R：思考原处回来（靠条目缓存作废重绘）。"""

        def stream_with_reasoning(messages):
            yield "reasoning", "先想一下"
            yield "content", "正式回答"
            yield "finish", "stop"

        api.stream_chat = stream_with_reasoning
        script = [[Key(char)] for char in "你好"] + [[Key("\r")]]
        script += [[] for _ in range(30)]
        script += [[Key("\x12")]] + [[] for _ in range(6)]
        script += [[Key("\x12")]] + [[] for _ in range(10)]
        self.reader.script = script

        state = ChatState(new_session())
        with self._patch():
            entry.run_tui(state)

        screen = "\n".join(self.term.screen_lines())
        self.assertIn("[思考] 先想一下", screen)
        self.assertNotIn("不显示思考", screen)

    def make_saved_session(self, prompt: str, question: str) -> Path:
        session = new_session(prompt)
        session.append_message("user", question)
        session.append_message("assistant", f"{question} 的旧回答")
        assert session.path is not None
        return session.path

    def session_messages(self, path: Path) -> list[str]:
        loaded = load_session(path)
        return [
            entry["message"]["content"] for entry in loaded.entries
            if entry.get("type") == "message"
        ]

    def test_web_url_is_shown_inside_the_tui(self) -> None:
        """启动 URL 不能只打印在备用屏幕前的普通屏上，否则用户看不到。"""
        state = ChatState(new_session())
        controller = SessionController(state)
        controller.web_url = "http://127.0.0.1:8765/"
        with self._patch():
            entry.run_tui(state, controller=controller)
        self.assertIn("http://127.0.0.1:8765/", "\n".join(self.term.screen_lines()))

    def test_esc_opens_the_tree_panel(self) -> None:
        """回归：Esc 曾经只弹一句“暂未接入”，根本没走 /tree。

        第一帧 Esc 开树，第二帧 Esc 关树 —— 否则 choose() 的嵌套循环会一直等下去。
        """
        self.reader.script = [[Key("\x1b")], [Key("\x1b")]] + [[] for _ in range(20)]
        state = ChatState(new_session())
        with self._patch():
            entry.run_tui(state)
        written = "".join(self.term.raw_writes)
        self.assertIn("会话树", written)
        self.assertIn("空起点", written)

    def test_edit_command_copies_a_new_branch(self) -> None:
        """`/edit <id>` 改完回车：新节点带 edited 标记，旧节点保留，leaf 挪到新节点。"""
        script = [[Key(char)] for char in "你好"] + [[Key("\r")]]
        script += [[] for _ in range(20)]
        script += [[Key(char)] for char in "/edit 2"] + [[Key("\r")]]
        script += [[] for _ in range(4)]
        script += [[Key("补")]] + [[Key("\r")]]
        script += [[] for _ in range(60)]
        self.reader.script = script

        state = ChatState(new_session())
        with self._patch():
            entry.run_tui(state)

        files = list((config.SESSIONS_DIR).glob("*.jsonl"))
        self.assertEqual(len(files), 1)
        loaded = load_session(files[0])
        messages = [e for e in loaded.entries if e.get("type") == "message"]
        self.assertEqual(
            [(m["id"], m["message"]["content"]) for m in messages],
            [("1", "你好"), ("2", "假回答正文"), ("3", "假回答正文\u8865")],
        )
        edited = messages[-1]["message"]
        self.assertTrue(edited.get("edited"))
        self.assertEqual(edited.get("edited_from"), "2")
        self.assertEqual(messages[-1]["parentId"], "1")
        self.assertEqual(loaded.leaf, "3")

        screen = "\n".join(self.term.screen_lines())
        self.assertIn("假回答正文", screen)

    def test_edit_unchanged_keeps_session_untouched(self) -> None:
        """内容没变（只多了回车）：不写任何记录，继续留在编辑模式。"""
        script = [[Key(char)] for char in "你好"] + [[Key("\r")]]
        script += [[] for _ in range(20)]
        script += [[Key(char)] for char in "/edit 2"] + [[Key("\r")]]
        script += [[] for _ in range(4)] + [[Key("\r")]]
        script += [[] for _ in range(60)]
        self.reader.script = script

        state = ChatState(new_session())
        with self._patch():
            entry.run_tui(state)

        loaded = load_session(list((config.SESSIONS_DIR).glob("*.jsonl"))[0])
        messages = [e for e in loaded.entries if e.get("type") == "message"]
        self.assertEqual(len(messages), 2)
        self.assertEqual(loaded.leaf, "2")

    def test_edit_panel_selects_node_and_esc_restores(self) -> None:
        """/edit 无参数时走树面板：选到 user 节点后进编辑模式，Esc 取消不写盘。"""
        script = [[Key(char)] for char in "你好"] + [[Key("\r")]]
        script += [[] for _ in range(20)]
        script += [[Key(char)] for char in "/edit"] + [[Key("\r")]]
        script += [[] for _ in range(2)]
        script += [[Key("\x1b[B")]]    # [0] 空起点 → [1] user
        script += [[Key("\r")]]        # 确认选择
        script += [[] for _ in range(3)]
        script += [[Key("\x1b")]]      # 退出编辑模式
        script += [[] for _ in range(40)]
        self.reader.script = script

        state = ChatState(new_session())
        with self._patch():
            entry.run_tui(state)

        self.assertIn("编辑消息", "".join(self.term.raw_writes))
        self.assertFalse(self.tui.edit_mode)
        self.assertEqual(self.tui.editor.text, "")
        loaded = load_session(list((config.SESSIONS_DIR).glob("*.jsonl"))[0])
        messages = [e for e in loaded.entries if e.get("type") == "message"]
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0]["message"]["content"], "你好")


if __name__ == "__main__":
    unittest.main()
