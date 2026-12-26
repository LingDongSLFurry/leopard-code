"""Local conversation library. Listing sessions never loads their model contexts."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from .agent import Agent
from .config import Config
from .terminal_text import single
from .types import Call, Image, Turn


class SessionError(Exception):
    pass


@dataclass(frozen=True)
class Entry:
    id: str
    updated: int
    model: str
    title: str

    @property
    def date(self):
        return datetime.fromtimestamp(self.updated / 1e9).strftime("%m-%d %H:%M")

    def label(self):
        return f"{self.id}  {self.date}  {self.model}  {self.title}"


def pack(history: list[Turn]) -> str:
    # Plain answers need only visible text. Preserve native tool blocks for
    # providers that require signed/encrypted data to accompany their calls.
    turns = [Turn("assistant", t.text) if t.role == "assistant" and not t.calls else t
             for t in history]
    return json.dumps(turns, default=vars, ensure_ascii=False, separators=(",", ":"))


def unpack(raw: str) -> list[Turn]:
    history, waiting = [], []
    for data in json.loads(raw):
        data["images"] = [Image(**image) for image in data.get("images", [])]
        data["calls"] = [Call(**c) for c in data["calls"]]
        if data["result_for"] is not None:
            data["result_for"] = Call(**data["result_for"])
        turn = Turn(**data)
        if not isinstance(turn.text, str) or turn.role not in ("user", "assistant", "tool"):
            raise ValueError("无效的会话消息")
        if turn.role == "tool":
            if not waiting or turn.result_for != waiting.pop(0):
                raise ValueError("工具调用和结果不匹配")
        elif waiting:
            raise ValueError("缺少工具结果")
        elif turn.calls:
            waiting = list(turn.calls)
        history.append(turn)
    if waiting:
        raise ValueError("缺少工具结果")
    return history


class Sessions:
    def __init__(self, config_path: Path):
        root = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
        self.path = root / "leopard-code" / "sessions.sqlite3"
        self.scope = str(config_path.resolve())
        self.new()

    def new(self):
        self.id = uuid4().hex[:12]
        self.revision = 0
        self.pending: list[tuple[str, str]] = []
        self.restored: list[tuple[str, str]] = []
        self.notice = ""

    @contextmanager
    def database(self):
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not self.path.exists():
                self.path.touch(mode=0o600, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
                db.execute("""CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, scope TEXT, updated INTEGER, title TEXT, model TEXT,
                    workspace TEXT, cwd TEXT, compressions INTEGER, context TEXT, revision INTEGER)""")
                db.execute("""CREATE TABLE IF NOT EXISTS messages (
                    session TEXT, role TEXT, body TEXT)""")
                db.execute("CREATE INDEX IF NOT EXISTS by_session ON messages(session)")
                yield db
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            raise SessionError(f"无法访问会话：{exc}") from exc

    def entries(self) -> list[Entry]:
        if not self.path.exists():
            return []
        with self.database() as db:
            rows = db.execute("""SELECT id, updated, model, title FROM sessions
                                 WHERE scope=? ORDER BY updated DESC""", (self.scope,))
            return [Entry(*row) for row in rows]

    def save(self, agent: Agent, model: str):
        if not self.revision and not self.pending:
            return  # Do not clutter the picker with empty sessions or !commands.
        with self.database() as db:
            state = (time.time_ns(), model, str(agent.workspace), str(agent.cwd),
                     agent.compressions, pack(agent.history))
            if self.revision:
                result = db.execute("""UPDATE sessions SET updated=?, model=?, workspace=?, cwd=?,
                    compressions=?, context=?, revision=revision+1
                    WHERE id=? AND scope=? AND revision=?""",
                                    (*state, self.id, self.scope, self.revision))
                if result.rowcount != 1:
                    raise SessionError("此会话已在其他终端更新，为避免覆盖，本次更改未保存。")
            else:
                title = single(self.pending[0][1])[:120] or "未命名会话"
                db.execute("""INSERT INTO sessions
                    (id, scope, title, updated, model, workspace, cwd, compressions, context, revision)
                    VALUES (?,?,?,?,?,?,?,?,?,1)""", (self.id, self.scope, title, *state))
            db.executemany("INSERT INTO messages VALUES (?,?,?)",
                           ((self.id, role, text) for role, text in self.pending))
        self.revision += 1
        self.pending.clear()

    def restore(self, selector: str, agent: Agent, config: Config, *,
                model: str | None = None, cwd: Path | None = None) -> str:
        entries = self.entries()
        if not entries:
            raise SessionError("暂无已保存的会话。")
        if selector in {"last", "--last"}:
            entry = entries[0]
        else:
            matches = [e for e in entries if e.id.startswith(selector.lower())]
            if len(matches) != 1:
                raise SessionError("会话 ID 不唯一，请输入更多字符。" if matches else "找不到该会话。")
            entry = matches[0]
        # Read context and visible dialogue from one consistent snapshot.
        with self.database() as db:
            db.execute("BEGIN")
            row = db.execute("""SELECT revision, model, workspace, cwd, compressions, context
                                FROM sessions WHERE id=? AND scope=?""", (entry.id, self.scope)).fetchone()
            if not row:
                raise SessionError("找不到该会话。")
            revision, saved_model, workspace, saved_cwd, compressions, raw = row
            history = unpack(raw)
            messages = db.execute("SELECT role, body FROM messages WHERE session=? ORDER BY rowid",
                                  (entry.id,)).fetchall()
        workspace = Path(workspace)
        directory = cwd or Path(saved_cwd)
        notes = []
        if not workspace.is_dir():
            raise SessionError(f"原会话目录不存在：{workspace}")
        if not directory.is_dir():
            directory = workspace
            notes.append("原工作路径不可用，已回到会话目录")
        active = model or saved_model
        if active not in config.models:
            if model:
                raise SessionError(f"未知模型配置：{model}")
            raise SessionError(f"配置 {saved_model} 已移除，请用 leopard-code resume {entry.id} -m 配置名 恢复。")
        # Do not change the live conversation until all reads and checks succeeded.
        self.id, self.revision = entry.id, revision
        self.pending.clear()
        self.restored = messages
        self.notice = " · ".join([f"已恢复会话 {entry.id}", *notes])
        agent.workspace, agent.cwd = workspace, directory
        agent.history, agent.compressions = history, compressions
        return active
