# -*- coding: utf-8 -*-
"""一次性迁移：v1 会话 → v2，并生成旧的硬编码配置对应的 preset 文件。

v1 把 `sampling` / `model` / `provider` 快照写在每条 assistant 消息里；v2 只在会话头
记 `model_preset` + `thinking`，中途变更追加 `setting` 记录。

做法（对每个会话文件）：
- 复制一份 `<name>.jsonl.v1.bak` 作备份（已存在则不覆盖，保留最早那份快照）；
- header 写 `version: 2`、`model_preset`、`thinking`（取最后一条正常 assistant 的
  `sampling.thinking`，取不到就用 true）；
- 删掉 assistant 消息里的 `sampling` / `model` / `provider`，其余字段一个不动；
- 整份重写（先写临时文件再替换）。

脚本可重复运行：已经是 v2 的文件直接跳过。

    python scripts/migrate_sessions_v1_to_v2.py \
        --api-key sk-... --base-url https://gateway.example/v1
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from chatcli import config, presets  # noqa: E402

DROP_MESSAGE_FIELDS = ("sampling", "model", "provider")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="把 v1 会话文件迁移到 v2")
    parser.add_argument("--api-key", required=True, help="写进新 preset 的 api_key")
    parser.add_argument("--base-url", required=True, help="写进新 preset 的 base_url")
    parser.add_argument(
        "--preset-name", default="deepseek.json", help="要生成的 preset 文件名（默认 deepseek.json）"
    )
    parser.add_argument("--model", default=config.DEFAULT_MODEL, help="预设里的模型名")
    parser.add_argument(
        "--sessions-dir", default=str(config.SESSIONS_DIR), help="会话目录（默认 config.SESSIONS_DIR）"
    )
    parser.add_argument(
        "--presets-dir", default=str(config.PRESETS_DIR), help="preset 目录（默认 config.PRESETS_DIR）"
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印将要做什么")
    return parser.parse_args(argv)


def write_preset(directory: Path, name: str, api_key: str, base_url: str, model: str, dry: bool) -> Path:
    payload = presets.default_payload(api_key=api_key, base_url=base_url)
    payload["model"] = model
    path = directory / name
    if path.exists():
        print(f"[跳过] {path} 已存在")
        return path
    if not dry:
        directory.mkdir(parents=True, exist_ok=True)
        ignore = directory / ".gitignore"
        if not ignore.exists():
            ignore.write_text(config.PRESETS_GITIGNORE, encoding="utf-8")
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    print(f"[生成] {path}")
    return path


def last_thinking(entries: list[dict]) -> bool:
    """取最后一条正常 assistant 的 sampling.thinking；没有就用 true。"""
    for entry in reversed(entries):
        if entry.get("type") != "message":
            continue
        message = entry.get("message") or {}
        if message.get("role") != "assistant" or message.get("status"):
            continue
        snapshot = message.get("sampling")
        if isinstance(snapshot, dict) and isinstance(snapshot.get("thinking"), bool):
            return bool(snapshot["thinking"])
    return True


def migrate_file(path: Path, preset_name: str, dry: bool) -> str:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return f"读不出来：{exc}"

    objects: list[dict] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return "有无法解析的行，已跳过（请手动检查）"
        if not isinstance(obj, dict):
            return "有非对象行，已跳过（请手动检查）"
        objects.append(obj)

    if not objects or objects[0].get("type") != "session":
        return "首行不是会话头，已跳过"
    header = objects[0]
    version = header.get("version", 1)
    if version == config.SESSION_VERSION:
        return "已是 v2，跳过"
    if version != 1:
        return f"未知版本 {version}，跳过"

    entries = objects[1:]
    thinking = last_thinking(entries)
    new_header = dict(header)
    new_header["version"] = config.SESSION_VERSION
    new_header["model_preset"] = preset_name
    new_header["thinking"] = thinking

    for entry in entries:
        if entry.get("type") != "message":
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        if message.get("role") != "assistant":
            continue
        for field in DROP_MESSAGE_FIELDS:
            message.pop(field, None)

    if dry:
        return f"将迁移 {len(entries)} 条记录（thinking={thinking}）"

    backup = path.parent / (path.name + ".v1.bak")
    if not backup.exists():
        backup.write_bytes(path.read_bytes())
    tmp = path.parent / (path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(new_header, ensure_ascii=False) + "\n")
        for entry in entries:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        fh.flush()
    os.replace(tmp, path)
    return f"已迁移 {len(entries)} 条记录（thinking={thinking}，备份 {backup.name}）"


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    sessions_dir = Path(args.sessions_dir)
    presets_dir = Path(args.presets_dir)

    write_preset(presets_dir, args.preset_name, args.api_key, args.base_url, args.model, args.dry_run)

    files = sorted(sessions_dir.glob("*.jsonl")) if sessions_dir.is_dir() else []
    if not files:
        print(f"[提示] {sessions_dir} 下没有会话文件")
        return 0
    for path in files:
        print(f"[会话] {path.name}：{migrate_file(path, Path(args.preset_name).name, args.dry_run)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
