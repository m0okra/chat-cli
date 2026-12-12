# -*- coding: utf-8 -*-
"""会话存储：一条会话 = 一个 JSONL 文件，entries 通过 id/parentId 组成树。

文件格式（version 2）：
    第 1 行   {"type": "session", ...}   会话头，含系统提示词存档、model_preset、thinking
    之后      每行一条 entry，type ∈ {message, error, leaf, setting}

会话头只记录与本会话绑定、且无法从运行环境重建的东西（id/时间/提示词存档；
克隆出来的会话另有 parent_session 记录来源会话 id）。

**不存具体参数**：模型/协议/采样/思考强度都在 `presets/<model_preset>` 里，会话只记
一个 preset 文件名（以及会话级的 `thinking` 开关）。会话中途 `/preset` 或 `/think`
改动了状态就追加一条 `setting` 记录，header 一个字节都不改——保持只追加的写盘纪律。
载入时 = header 初值 + 按序叠加 `setting`。

`/edit-prompt` 改系统提示词走同一条路：`append_prompt()` 追加一条**只带
`system_prompt`** 的 `setting` 记录（不带 preset/thinking，否则会把会话状态打回
默认值），载入时叠加到**内存 header**（文件不动）。所以克隆出来的副本以它自己的
header 为准：`clone_with_prompt()` 复制 entries 时会丢掉这些记录，否则源会话最后一次
编辑的提示词会在副本重载时覆盖掉刚设定的新提示词。

v1 的会话（在每个 assistant 消息里存 sampling/model/provider 快照）不再兼容，
由 scripts/migrate_sessions_v1_to_v2.py 一次性升级。

`config.SESSIONS_DIR` / `config.SESSION_VERSION` 一律按属性访问，别拷贝成局部名。

写盘只有三个入口：逐条 `append_*` / `set_leaf`，`fork_with_edit()`（`/edit` 用），
以及整份落盘的克隆（`clone_branch()` / `clone_with_prompt()`）。后者也是一次写文件，
不碰源会话。`fork_with_edit()` 是一次纯 append：编辑后的新节点 + 整棵后代子树的副本 +
一条 leaf 记录，旧记录一个字节都不动。
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
import uuid
from datetime import datetime
from pathlib import Path

from . import config, console, ui


class SessionError(Exception):
    """会话文件无法读取/写入时抛出。"""


# ---------------------------------------------------------------- 小工具


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_dt(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def fmt_iso(value) -> str:
    dt = parse_dt(value)
    return dt.strftime("%Y-%m-%d %H:%M") if dt else str(value or "")


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def node_label(node_id: str | None) -> str:
    return f"#{node_id}" if node_id is not None else "空起点"


def _entry_seq(entry: dict) -> int:
    entry_id = str(entry.get("id", ""))
    return int(entry_id) if entry_id.isdigit() else 0


def _derive_leaf(entries: list[dict]) -> str | None:
    """按追加顺序推导当前 leaf（与 load_session 同口径）。

    message 会把 leaf 移到自己身上（追加消息即新分支末端），leaf 记录则显式指定。
    克隆整份会话时用它和 source.leaf 对账：`/tree` 选中 user 后的 leaf 只是内存
    预览，文件里没有对应记录，差额需要补一条 leaf 记录才能重放出来。
    """
    leaf: str | None = None
    for entry in entries:
        if entry.get("type") == "leaf":
            leaf = entry.get("targetId")
        elif entry.get("type") == "message":
            leaf = entry["id"]
    return leaf


# ---------------------------------------------------------------- Session


class Session:
    """一条会话 = 一个 JSONL 文件；entries 通过 id/parentId 组成树。"""

    def __init__(self, header: dict, entries: list[dict], path: Path | None = None):
        self.header = header
        self.entries = entries
        self.path = path
        self.by_id: dict[str, dict] = {e["id"]: e for e in entries}
        numeric = [int(e["id"]) for e in entries if str(e.get("id", "")).isdigit()]
        self.next_seq = (max(numeric) if numeric else 0) + 1
        self.leaf: str | None = None
        # 会话级运行状态：preset 文件名 + 思考开关。load_session 会把 setting 记录叠加上来。
        self.model_preset: str = str(header.get("model_preset", ""))
        self.thinking: bool = bool(header.get("thinking", True))

    # -- 基本属性 ------------------------------------------------------
    @property
    def id(self) -> str:
        return str(self.header.get("id", ""))

    @property
    def system_prompt(self) -> str:
        return str(self.header.get("system_prompt", ""))

    @classmethod
    def create(
        cls, system_prompt: str, *, model_preset: str, thinking: bool
    ) -> "Session":
        header = {
            "type": "session",
            "version": config.SESSION_VERSION,
            "id": uuid.uuid4().hex[:8],
            "timestamp": now_iso(),
            "system_prompt": system_prompt,
            "system_prompt_sha256": sha256(system_prompt),
            "system_prompt_chars": len(system_prompt),
            "model_preset": model_preset,
            "thinking": bool(thinking),
        }
        return cls(header, [], None)

    @classmethod
    def clone_branch(
        cls, source: "Session", *, model_preset: str, thinking: bool
    ) -> "Session":
        """把 source 的活动分支复制成一个新会话并立即落盘。

        只复制 `source.path_entries()`——从当前 leaf 回溯到根的那一条，分支外的
        记录不带过去。条目 id/parentId/内容/时间戳一律原样保留，所以副本的 /tree
        编号和原会话对得上；也正因如此副本的 id 可能不连续，而 next_seq 由最大
        数字 id 推导，仍然自洽。

        系统提示词沿用 source 的存档（不重读 prompt.md）：这条分支是在那份提示词
        下产生的。但 preset / 思考开关取**当前运行时**的值（调用方传入）——用户看到
        的配置就是新会话要用的配置。header 里的 parent_session 只记源会话 id，
        不记路径——`-s <前缀>` 本来就按 id 找会话，记路径会在仓库搬移后失效。
        """
        path_entries = source.path_entries()
        if not path_entries:
            raise SessionError(
                "当前分支没有可复制的记录（还没发过消息，或用 /tree 切到了空起点）"
            )

        prompt = source.system_prompt
        header = {
            "type": "session",
            "version": config.SESSION_VERSION,
            "id": uuid.uuid4().hex[:8],
            "timestamp": now_iso(),
            "system_prompt": prompt,
            "system_prompt_sha256": sha256(prompt),
            "system_prompt_chars": len(prompt),
            "parent_session": source.id,
            "model_preset": model_preset,
            "thinking": bool(thinking),
        }
        clone = cls(header, copy.deepcopy(path_entries))
        clone.leaf = clone.entries[-1]["id"]
        clone._persist_all()
        return clone

    @classmethod
    def clone_with_prompt(
        cls,
        source: "Session",
        *,
        system_prompt: str,
        model_preset: str,
        thinking: bool,
    ) -> "Session":
        """整份复制 source，只换会话 id、时间戳与系统提示词（`/set-prompt`）。

        与 `clone_branch()` 的“只复制活动分支”不同，这里把**整棵树**原样带过去：
        所有 message/error/leaf/setting 记录、全部弃用分支、消息 id 都不动，所以
        副本的 `/tree` 编号与分支数跟原会话完全一致，重载后 `next_seq` 也接着走。
        弃用分支本来就在 entries 里，因此天然被一起复制；源文件一个字节不改。

        leaf 按记录推导后与 `source.leaf` 对齐：`/tree` 选中 user 时 leaf 只是内存
        里的预览（文件中没有对应 leaf 记录），只复制记录会让重载后的分支跳回旧位置，
        所以差额会补一条 leaf 记录写进**新**文件。

        preset / 思考开关先取 source 的生效值（它可能来自 setting 记录）；与调用方
        传入的运行时值不一致时追加一条 setting——用户眼前的状态才是新会话要用的
        状态。空会话尚未落盘时直接改 header 初值，不为一条 setting 提前建文件。

        header 的 parent_session 记源会话 id，不记路径（`-s <前缀>` 按 id 找会话）。

        复制 entries 时丢掉源会话的**提示词 setting 记录**（`/edit-prompt` 留下的）：载入时
        它们会叠加到 header 上，把这里刚设定的新提示词覆盖回源会话最后一次编辑的内容。
        副本以自己的 header 为准。
        """
        header = copy.deepcopy(source.header)
        header.update(
            {
                "type": "session",
                "version": config.SESSION_VERSION,
                "id": uuid.uuid4().hex[:8],
                "timestamp": now_iso(),
                "system_prompt": system_prompt,
                "system_prompt_sha256": sha256(system_prompt),
                "system_prompt_chars": len(system_prompt),
                "parent_session": source.id,
            }
        )
        entries = [
            entry for entry in source.entries
            if not (entry.get("type") == "setting" and "system_prompt" in entry)
        ]
        clone = cls(header, copy.deepcopy(entries))
        clone.model_preset = source.model_preset
        clone.thinking = source.thinking
        clone.leaf = _derive_leaf(clone.entries)
        # 空会话不建文件：没有可保存的内容，等第一条消息再落盘
        if source.path is not None or clone.entries:
            clone._persist_all()
            if source.leaf != clone.leaf:
                clone.set_leaf(source.leaf)
        if (clone.model_preset, clone.thinking) != (model_preset, thinking):
            if clone.path is None:
                clone.set_header_state(model_preset, thinking)
            else:
                clone.append_setting(model_preset, thinking)
        return clone

    # -- 写入 ----------------------------------------------------------
    def _allocate_path(self) -> Path:
        """按 header 时间戳 + 会话 id 分配一个不冲突的文件路径（不落盘）。"""
        sessions_dir = config.SESSIONS_DIR
        try:
            sessions_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SessionError(f"无法创建会话目录 {sessions_dir}：{exc}") from exc

        created = parse_dt(self.header.get("timestamp")) or datetime.now()
        base = f"{created.strftime('%Y%m%d-%H%M%S')}_{self.id}"
        path = sessions_dir / f"{base}.jsonl"
        suffix = 2
        while path.exists():
            path = sessions_dir / f"{base}-{suffix}.jsonl"
            suffix += 1
        return path

    def ensure_file(self) -> None:
        """惰性创建文件：直到第一条记录才把 header 写盘。"""
        if self.path is not None:
            return
        path = self._allocate_path()
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(self.header, ensure_ascii=False) + "\n")
                fh.flush()
        except OSError as exc:
            raise SessionError(f"无法创建会话文件 {path}：{exc}") from exc
        self.path = path

    def _new_entry(self, entry_type: str, **fields) -> dict:
        entry = {"type": entry_type, "id": str(self.next_seq), "timestamp": now_iso()}
        self.next_seq += 1
        entry.update(fields)
        return entry

    def _write(self, entry: dict) -> None:
        self.ensure_file()
        assert self.path is not None
        try:
            with open(self.path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                fh.flush()
        except OSError as exc:
            raise SessionError(f"写入会话失败 {self.path}：{exc}") from exc
        self.entries.append(entry)
        self.by_id[entry["id"]] = entry

    def _write_many(self, new_entries: list[dict]) -> None:
        """一次追加多条记录（编辑分叉用）。

        先全部写进文件，成功后才更新内存里的 entries/by_id —— 中途写失败时内存不会
        出现半截分支。文件层面仍不是事务：OS 写失败可能留下部分行，但这是保留
        append-only 格式的代价，和现有的逐条追加一致。
        """
        if not new_entries:
            return
        self.ensure_file()
        assert self.path is not None
        try:
            with open(self.path, "a", encoding="utf-8", newline="\n") as fh:
                for entry in new_entries:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                fh.flush()
        except OSError as exc:
            raise SessionError(f"写入会话失败 {self.path}：{exc}") from exc
        for entry in new_entries:
            self.entries.append(entry)
            self.by_id[entry["id"]] = entry

    def _persist_all(self) -> None:
        """整份会话一次落盘：header + 全部 entries（克隆用，与逐条 append 并列）。"""
        path = self._allocate_path()
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(self.header, ensure_ascii=False) + "\n")
                for entry in self.entries:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                fh.flush()
        except OSError as exc:
            raise SessionError(f"无法创建会话文件 {path}：{exc}") from exc
        self.path = path

    def append_message(self, role: str, content: str, **extra) -> dict:
        message = {"role": role, "content": content}
        message.update(extra)
        entry = self._new_entry("message", parentId=self.leaf, message=message)
        self._write(entry)
        self.leaf = entry["id"]
        return entry

    def append_error(self, message: str, parent_id: str | None) -> dict:
        entry = self._new_entry("error", parentId=parent_id, message=message)
        self._write(entry)
        return entry

    def set_header_state(self, model_preset: str, thinking: bool) -> None:
        """会话还没落盘时直接改内存里的初值（避免写出 header 与 setting 打架的文件）。"""
        if self.path is not None:
            raise SessionError("会话已落盘，状态变更必须追加 setting 记录")
        self.header["model_preset"] = model_preset
        self.header["thinking"] = bool(thinking)
        self.model_preset = model_preset
        self.thinking = bool(thinking)

    def append_setting(self, model_preset: str, thinking: bool) -> dict:
        """追加一条会话级状态（preset + 思考开关）。只追加，不改 header。"""
        entry = self._new_entry(
            "setting", model_preset=model_preset, thinking=bool(thinking)
        )
        self._write(entry)
        self.model_preset = model_preset
        self.thinking = bool(thinking)
        return entry

    def append_prompt(self, system_prompt: str) -> None:
        """改本会话存档的系统提示词（`/edit-prompt`）。只追加，不改已落盘的 header。

        未落盘时直接改内存 header（与 `set_header_state()` 同口径：不为一条记录提前
        建文件）；已落盘则追加一条**只带 system_prompt** 的 setting 记录。记录里不能
        顺带写 model_preset/thinking——载入时缺字段沿用上一个值，带上反而会把会话
        状态打回默认值。
        """
        text = system_prompt.strip()
        if not text:
            raise SessionError("系统提示词不能为空")
        if self.path is not None:
            self._write(self._new_entry("setting", system_prompt=text))
        self._apply_prompt(text)

    def _apply_prompt(self, text: str) -> None:
        """把提示词写进内存 header。sha/chars 一律重算，不信任记录里的值。"""
        self.header["system_prompt"] = text
        self.header["system_prompt_sha256"] = sha256(text)
        self.header["system_prompt_chars"] = len(text)

    def set_leaf(self, target_id: str | None) -> None:
        if target_id is not None and target_id not in self.by_id:
            raise SessionError(f"目标节点不存在：{target_id}")
        if target_id == self.leaf:
            return
        entry = self._new_entry("leaf", parentId=self.leaf, targetId=target_id)
        self._write(entry)
        self.leaf = target_id

    def preview_leaf(self, target_id: str | None) -> None:
        """只改内存里的 leaf，不写 JSONL（`/tree` 选中 user 时预览分支用）。

        选中 user 只是把界面挪到它的父节点并预填原文，真正分叉要等发送。这里不写
        leaf 记录，避免用户看一眼就留下垃圾；发送时新 user 消息的 parentId 会记录
        分叉，之后的 leaf 从新消息推导。
        """
        if target_id is not None and target_id not in self.by_id:
            raise SessionError(f"目标节点不存在：{target_id}")
        self.leaf = target_id

    # -- 编辑分叉 ------------------------------------------------------
    def _children_map(self) -> dict[str, list[dict]]:
        """只按 message/error 建父子表；leaf 记录不是树节点，不参与复制。"""
        children: dict[str, list[dict]] = {}
        for entry in self.entries:
            if entry.get("type") not in {"message", "error"}:
                continue
            parent_id = entry.get("parentId")
            if isinstance(parent_id, str) and parent_id:
                children.setdefault(parent_id, []).append(entry)
        for kids in children.values():
            kids.sort(key=_entry_seq)
        return children

    def _descendants(self, entry_id: str) -> list[dict]:
        """返回 entry_id 的全部后代（含所有分支），按原始 id 升序。

        按 id 升序保证父节点总在子节点之前：本程序的 entry 永远是先写父再写子，
        克隆会话也保持这个顺序。这样重映射 parentId 时不需要额外的拓扑排序。
        """
        children = self._children_map()
        found: list[dict] = []
        stack = [entry_id]
        seen: set[str] = {entry_id}
        while stack:
            current = stack.pop()
            for child in children.get(current, []):
                child_id = child.get("id")
                if not isinstance(child_id, str) or child_id in seen:
                    continue
                seen.add(child_id)
                found.append(child)
                stack.append(child_id)
        found.sort(key=_entry_seq)
        return found

    def fork_with_edit(
        self, entry_id: str, content: str, tail_id: str
    ) -> tuple[dict, str]:
        """编辑一条消息并把它的整个后代子树复制到新分支。

        - 新节点 N' 与原节点共享祖先（parentId 不变），并标记 edited/edited_from；
        - assistant 的 reasoning 保留，其余生成元数据不复制；
        - 后代按原始 id 升序复制，只重映射 id/parentId，timestamp 等字段原样保留；
        - 新 leaf 取 tail_id 对应的克隆（调用方保证 tail_id 在子树内）。

        返回 (新节点, 新 leaf id)。所有记录一次写入，成功后内存状态才更新。
        """
        original = self.by_id.get(entry_id)
        if original is None or original.get("type") != "message":
            raise SessionError(f"只能编辑消息节点：#{entry_id}")
        message = original.get("message") or {}
        role = message.get("role")
        if role not in {"user", "assistant"}:
            raise SessionError(f"#{entry_id} 不是 user/assistant 消息")

        edited_message: dict = {
            "role": role,
            "content": content,
            "edited": True,
            "edited_from": entry_id,
        }
        if role == "assistant" and message.get("reasoning"):
            edited_message["reasoning"] = message["reasoning"]
        new_entry = self._new_entry(
            "message", parentId=original.get("parentId"), message=edited_message
        )

        mapping: dict[str, str] = {entry_id: new_entry["id"]}
        clones: list[dict] = []
        for child in self._descendants(entry_id):
            child_id = child["id"]
            clone = copy.deepcopy(child)
            clone["id"] = str(self.next_seq)
            self.next_seq += 1
            old_parent = child.get("parentId")
            clone["parentId"] = mapping.get(old_parent, new_entry["id"])
            mapping[child_id] = clone["id"]
            clones.append(clone)

        new_leaf = mapping.get(tail_id, new_entry["id"])
        leaf_entry = self._new_entry("leaf", parentId=self.leaf, targetId=new_leaf)
        self._write_many([new_entry, *clones, leaf_entry])
        self.leaf = new_leaf
        return new_entry, new_leaf

    # -- 读取 ----------------------------------------------------------
    def path_entries(self) -> list[dict]:
        """从当前 leaf 回溯到根，返回根→叶顺序的 entry 列表。"""
        if self.leaf is None:
            return []
        path: list[dict] = []
        seen: set[str] = set()
        current = self.by_id.get(self.leaf)
        while current is not None and current["id"] not in seen:
            seen.add(current["id"])
            path.append(current)
            parent_id = current.get("parentId")
            current = self.by_id.get(parent_id) if parent_id else None
        path.reverse()
        return path

    def active_ids(self) -> set[str]:
        return {
            e["id"] for e in self.path_entries()
            if e.get("type") == "message"
        }

    def context_messages(self) -> list[dict]:
        """当前分支上真正发给模型的消息（不含 system）。"""
        messages: list[dict] = []
        for entry in self.path_entries():
            if entry.get("type") != "message":
                continue
            message = entry.get("message") or {}
            if message.get("role") == "assistant" and message.get("status"):
                continue  # 中断/异常记录只存档，不回传
            content = message.get("content") or ""
            if not content:
                continue
            messages.append({"role": message.get("role"), "content": content})
        return messages


# ---------------------------------------------------------------- 目录索引


def session_files() -> list[Path]:
    sessions_dir = config.SESSIONS_DIR
    if not sessions_dir.is_dir():
        return []
    try:
        files = [p for p in sessions_dir.glob("*.jsonl") if p.is_file()]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return []
    return files


def latest_session_path() -> Path | None:
    files = session_files()
    return files[0] if files else None


def load_session(path: Path) -> Session:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SessionError(f"读取会话失败 {path}：{exc}") from exc

    header: dict | None = None
    raw_entries: list[dict] = []
    skipped = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            skipped += 1
            continue
        if not isinstance(obj, dict):
            skipped += 1
            continue
        if header is None:
            if obj.get("type") != "session":
                raise SessionError("会话头缺失或损坏（首行不是 session）")
            header = obj
            continue
        raw_entries.append(obj)

    if header is None:
        raise SessionError("空文件或缺少会话头")

    version = header.get("version", 1)
    if version != config.SESSION_VERSION:
        raise SessionError(f"不支持的会话版本 {version}（本程序支持 {config.SESSION_VERSION}）")
    if not str(header.get("id", "")).strip():
        raise SessionError("会话头缺少 id")
    if not parse_dt(header.get("timestamp")):
        raise SessionError("会话头缺少合法的 timestamp")
    if not isinstance(header.get("system_prompt"), str) or not header["system_prompt"].strip():
        raise SessionError("会话头缺少 system_prompt（本版本的会话必须存档系统提示词）")
    if not isinstance(header.get("model_preset"), str) or not header["model_preset"].strip():
        raise SessionError("会话头缺少 model_preset（v2 只存预设文件名，不存具体参数）")
    if not isinstance(header.get("thinking"), bool):
        raise SessionError("会话头缺少 thinking（应为本版本的思考开关）")

    entries: list[dict] = []
    seen: set[str] = set()
    for entry in raw_entries:
        entry_id = entry.get("id")
        if not isinstance(entry_id, str) or not entry_id:
            skipped += 1
            continue
        if entry_id in seen:
            skipped += 1
            continue
        if entry.get("type") not in {"message", "error", "leaf", "setting"}:
            continue
        seen.add(entry_id)
        entries.append(entry)

    if skipped:
        print(
            console.colorize(f"[警告] {path.name} 有 {skipped} 行/条记录无法解析，已跳过", console.YELLOW),
            file=sys.stderr,
        )

    session = Session(header, entries, path)

    leaf = _derive_leaf(entries)
    if leaf is not None and leaf not in session.by_id:
        print(
            console.colorize(f"[警告] {path.name} 的 leaf 指向不存在的节点 {leaf}，已回到空起点", console.YELLOW),
            file=sys.stderr,
        )
        leaf = None
    session.leaf = leaf

    # 按文件顺序叠加 setting 记录（后写的覆盖先写的；缺字段沿用上一个值）
    for entry in entries:
        if entry.get("type") != "setting":
            continue
        preset_name = entry.get("model_preset")
        if isinstance(preset_name, str) and preset_name.strip():
            session.model_preset = preset_name
        flag = entry.get("thinking")
        if isinstance(flag, bool):
            session.thinking = flag
        prompt = entry.get("system_prompt")
        if isinstance(prompt, str) and prompt.strip():
            # 只改内存 header：文件里的首行一个字节都不动。
            session._apply_prompt(prompt.strip())
    return session


def session_meta(path: Path) -> dict | None:
    """轻量读取：给 /resume 列表用，不构造完整 Session。

    token 有两个口径，展示时别混：
    - context_tokens：沿当前 leaf 回溯的分支上，最近一次有效请求的 prompt+completion，
      近似「此刻的上下文占用」
    - total_tokens：整份文件里所有请求的累加（含分支外，且历史被每轮重复计入），
      是「累计开销」，必然远大于上下文占用
    messages 同理只数当前分支上的消息。
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            first = fh.readline()
            try:
                header = json.loads(first)
            except json.JSONDecodeError:
                return None
            if not isinstance(header, dict) or header.get("type") != "session":
                return None
            if not isinstance(header.get("system_prompt"), str):
                return None
            total_tokens = 0
            first_user = ""
            # id -> (parentId, 该条消息进入上下文时的 prompt+completion；不进上下文的记 0)
            nodes: dict[str, tuple[str | None, int]] = {}
            leaf: str | None = None
            for line in fh:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                if entry.get("type") == "leaf":
                    leaf = entry.get("targetId")
                    continue
                if entry.get("type") != "message":
                    continue
                entry_id = entry.get("id")
                if not isinstance(entry_id, str) or not entry_id:
                    continue
                message = entry.get("message") or {}
                if message.get("role") == "user" and not first_user:
                    first_user = str(message.get("content") or "")
                usage = message.get("usage") or {}
                total_tokens += int(usage.get("total_tokens") or 0)
                leaf = entry_id
                # 与 Session.context_messages() 同口径：中断/异常、空回复都不进上下文
                entry_tokens = 0
                prompt_tokens = usage.get("prompt_tokens")
                in_context = not message.get("status") and bool(message.get("content"))
                if prompt_tokens is not None and in_context:
                    entry_tokens = int(prompt_tokens) + int(usage.get("completion_tokens") or 0)
                nodes[entry_id] = (entry.get("parentId"), entry_tokens)

            if leaf is not None and leaf not in nodes:
                leaf = None
            messages = 0
            context_tokens = 0
            seen: set[str] = set()
            current = leaf
            while current is not None and current in nodes and current not in seen:
                seen.add(current)
                messages += 1
                parent_id, tokens_here = nodes[current]
                if not context_tokens:
                    # 分支上最近一次请求的 prompt 已包含全部历史，取到就不用再累加
                    context_tokens = tokens_here
                current = parent_id if isinstance(parent_id, str) and parent_id else None
        mtime = datetime.fromtimestamp(path.stat().st_mtime)
    except (OSError, ValueError):
        return None
    return {
        "path": path,
        "header": header,
        "messages": messages,
        "context_tokens": context_tokens,
        "total_tokens": total_tokens,
        "first_user": first_user,
        "mtime": mtime,
    }


def find_session_by_prefix(value: str) -> Path:
    value = value.strip()
    if not value:
        raise SessionError("--session 需要一个文件名或会话 id 前缀")
    direct = Path(value)
    if direct.is_file():
        return direct

    matches: dict[str, Path] = {}
    for path in session_files():
        session_id = path.stem.rsplit("_", 1)[-1]
        if path.name == value or path.name.startswith(value) or session_id.startswith(value):
            matches[str(path)] = path

    if len(matches) == 1:
        return next(iter(matches.values()))
    if len(matches) > 1:
        listing = "\n".join(f"  {p.name}" for p in list(matches.values())[:10])
        raise SessionError(f"前缀 {value!r} 命中多个会话：\n{listing}")
    raise SessionError(
        f"找不到会话：{value!r}（{config.SESSIONS_DIR} 下没有匹配的文件或 id）"
    )


def pick_session(current: Session | None = None) -> Session | None:
    metas = [m for m in (session_meta(p) for p in session_files()) if m]
    if not metas:
        ui.current().notice("[提示] 没有可用的已保存会话", console.CYAN)
        return None

    # 浮层标题是上边框里的标签，必须是单行：换行符会把上边框右半截顶到下一行再被擦掉
    title = console.colorize("已保存的会话（按最后修改倒序）：", console.CYAN)
    rows: list[tuple[str, str]] = []
    for index, meta in enumerate(metas, 1):
        preview = console.truncate_display(meta["first_user"] or "(无用户消息)", 36)
        text = (
            f"  {index:>2}  {meta['mtime'].strftime('%Y-%m-%d %H:%M')}  "
            f"{meta['messages']:>3} 条  "
            f"上下文 {meta['context_tokens']:>6} token  "
            f"累计 {meta['total_tokens']:>7} token  {preview}"
        )
        if current is not None and current.path == meta["path"]:
            # 当前会话用标题同色标出：行尾“←当前”在长列表里太容易被忽略
            text = console.colorize(text, console.CYAN)
        rows.append((str(index), text))

    choice = ui.current().choose(
        title, rows, "选择会话编号（回车取消）> ", hint="选择一个要切换的会话"
    )
    if choice is None:
        return None
    try:
        return load_session(metas[int(choice) - 1]["path"])
    except SessionError as exc:
        ui.current().notice(f"[无法打开] {exc}", console.RED)
        return None
