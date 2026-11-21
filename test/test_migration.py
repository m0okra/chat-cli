# -*- coding: utf-8 -*-
"""一次性迁移脚本的测试：v1 会话 → v2 + 生成 preset 文件。"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "migrate_sessions_v1_to_v2.py"


def v1_session(thinking: bool = True) -> list[dict]:
    return [
        {
            "type": "session", "version": 1, "id": "abcd1234",
            "timestamp": "2026-11-20T10:00:00+08:00",
            "system_prompt": "SYS", "system_prompt_sha256": "x", "system_prompt_chars": 3,
        },
        {
            "type": "message", "id": "1", "timestamp": "2026-11-20T10:00:01+08:00",
            "parentId": None, "message": {"role": "user", "content": "问"},
        },
        {
            "type": "message", "id": "2", "timestamp": "2026-11-20T10:00:02+08:00",
            "parentId": "1",
            "message": {
                "role": "assistant", "content": "答", "model": "deepseek-flash",
                "provider": "openai", "timings": {"elapsed": 1.0},
                "sampling": {"preset": "think", "overrides": {}, "thinking": thinking},
            },
        },
        {"type": "leaf", "id": "3", "timestamp": "2026-11-20T10:00:03+08:00",
         "parentId": "2", "targetId": "2"},
    ]


class MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.sessions = base / "sessions"
        self.presets = base / "presets"
        self.sessions.mkdir()
        self.path = self.sessions / "20261120-100000_abcd1234.jsonl"

    def write(self, objects: list[dict]) -> None:
        text = "".join(json.dumps(obj, ensure_ascii=False) + "\n" for obj in objects)
        self.path.write_text(text, encoding="utf-8")

    def run_script(self, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable, str(SCRIPT),
                "--api-key", "secret-key",
                "--base-url", "https://gw.example/v1",
                "--sessions-dir", str(self.sessions),
                "--presets-dir", str(self.presets),
                *extra,
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def objects(self) -> list[dict]:
        return [
            json.loads(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_migrates_header_and_strips_message_params(self) -> None:
        self.write(v1_session(thinking=False))
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)

        objects = self.objects()
        header = objects[0]
        self.assertEqual(header["version"], 2)
        self.assertEqual(header["model_preset"], "deepseek.json")
        self.assertFalse(header["thinking"])
        self.assertEqual(header["id"], "abcd1234")
        self.assertEqual(header["system_prompt"], "SYS")

        assistant = objects[2]["message"]
        self.assertEqual(assistant["content"], "答")
        self.assertEqual(assistant["timings"], {"elapsed": 1.0})
        for field in ("sampling", "model", "provider"):
            self.assertNotIn(field, assistant)

        preset = json.loads((self.presets / "deepseek.json").read_text(encoding="utf-8"))
        self.assertEqual(preset["api_key"], "secret-key")
        self.assertEqual(preset["base_url"], "https://gw.example/v1")
        self.assertEqual(
            preset["thinking"], {"enabled": True, "effort": "high", "off": "omit"}
        )

        backup = self.sessions / (self.path.name + ".v1.bak")
        self.assertTrue(backup.is_file())
        self.assertIn('"version": 1', backup.read_text(encoding="utf-8"))

    def test_second_run_is_a_noop(self) -> None:
        self.write(v1_session())
        self.run_script()
        migrated = self.path.read_bytes()

        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("已是 v2", result.stdout)
        self.assertEqual(self.path.read_bytes(), migrated)
        # 已有的 preset 不被覆盖（第二次传的 key 不同）
        self.assertIn("已存在", result.stdout)

    def test_broken_line_is_reported_and_file_left_alone(self) -> None:
        self.write(v1_session())
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write("{broken\n")
        before = self.path.read_bytes()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("无法解析", result.stdout)
        self.assertEqual(self.path.read_bytes(), before)

    def test_dry_run_changes_nothing(self) -> None:
        self.write(v1_session())
        before = self.path.read_bytes()
        result = self.run_script("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("将迁移", result.stdout)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.presets.exists())


if __name__ == "__main__":
    unittest.main()
