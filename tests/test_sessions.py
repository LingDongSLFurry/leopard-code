"""Restart a real CLI and check that resuming is read-only until the next prompt."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from leopard_code import api
from leopard_code.agent import Agent
from leopard_code.compact import NOTE
from leopard_code.config import Config, make_profile, save
from leopard_code.sessions import SessionError, Sessions
from leopard_code.types import Turn
from test_integration import CALL, TEXT, Recorder, first, mock


class SessionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "test.toml"
        self.scope = patch.dict(os.environ, {"XDG_STATE_HOME": tmp.name})
        self.scope.start()
        self.addCleanup(self.scope.stop)
        self.book = Sessions(self.config)
        self.profile = make_profile("chat", "demo", "http://localhost/v1", "")
        self.cfg = Config("demo", {"demo": self.profile}, workspace_root=str(self.root / "projects"))

    def cli(self, *args):
        entry = os.getenv("LEOPARD_TEST_APP")
        argv = [entry] if entry else [sys.executable, "-m", "leopard_code"]
        proc = subprocess.run([*argv, "--config", str(self.config), *args],
                              input="", text=True, capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_cli_list_replay_and_continue_with_tools_without_reexecution(self):
        with mock("chat", True) as (url, seen):
            self.cfg.models["demo"] = make_profile("chat", "demo", url, "")
            save(self.config, self.cfg)
            self.assertIn("暂无", self.cli("sessions"))
            self.assertEqual(self.cli("exec", "-q", "保留青竹项目").strip(), TEXT)
            self.assertIn("Use curl, wget, Python, or available search tools", seen[0][2]["messages"][0]["content"])
            self.assertEqual(self.book.path.stat().st_mode & 0o777, 0o600)
            listing = self.cli("sessions")
            self.assertIn("保留青竹项目", listing)
            ident = listing.split()[0]
            workspace, = (self.root / "projects").iterdir()
            artifact = workspace / "artifact.txt"
            artifact.write_text("changed since the original command")
            replay = self.cli("resume", "--last")
            self.assertIn(TEXT, replay)
            self.assertIn("保留青竹项目", replay)
            self.assertNotIn("hidden", replay)
            self.assertEqual(len(seen), 2)
            self.assertEqual(self.cli("resume", ident[:8], "下一步").strip(), TEXT)
            self.assertEqual(len(seen), 3)
            body = seen[2][2]["messages"]
            self.assertEqual(body[1]["content"], "保留青竹项目")
            self.assertEqual(body[3]["tool_call_id"], CALL)
            self.assertEqual(body[-1]["content"], "下一步")
            self.assertIn(str(workspace), body[0]["content"])
            self.assertEqual(artifact.read_text(), "changed since the original command")
            self.assertEqual(list((self.root / "projects").iterdir()), [workspace])
            self.assertEqual(len(self.book.entries()), 1)
            self.assertEqual(self.book.entries()[0].id, ident)

    def test_context_compaction_retains_original_visible_conversation(self):
        agent = Agent(self.root)
        large = "首轮回答原文 " * 2500
        with (patch("leopard_code.capacity.discover", return_value=5500),
              patch("leopard_code.api.generate", side_effect=[
                  Turn("assistant", large), Turn("assistant", "保留代号 ZINC"), Turn("assistant", "完成")])):
            for prompt in ("项目代号 ZINC", "接着做"):
                agent.submit(prompt, "demo", self.profile, Recorder(), dialogue=self.book.pending)
                self.book.save(agent, "demo")
        after = Sessions(self.config)
        loaded = Agent(self.root)
        after.restore("last", loaded, self.cfg)
        self.assertEqual(loaded.compressions, 1)
        self.assertTrue(loaded.history[0].text.startswith(NOTE))
        self.assertNotIn(large, [t.text for t in loaded.history])
        self.assertEqual(after.restored, [("user", "项目代号 ZINC"), ("assistant", large),
                                          ("user", "接着做"), ("assistant", "完成")])

    def test_tool_history_round_trip_across_all_protocols(self):
        for wire in ("chat", "responses", "anthropic", "gemini"):
            with self.subTest(wire=wire):
                profile = make_profile(wire, wire, "http://localhost/v1", "")
                cfg = Config(wire, {wire: profile})
                turn = api.decode_nonstream(wire, first(wire), wire)
                tool = Turn("tool", json.dumps({"exit_code": 0, "output": "test"}), result_for=turn.calls[0])
                agent = Agent(self.root, history=[Turn("user", "keep"), turn, tool])
                self.book.new()
                self.book.pending.append(("user", "keep"))
                self.book.save(agent, wire)
                restored = Agent(self.root)
                after = Sessions(self.config)
                self.assertEqual(after.restore("last", restored, cfg), wire)
                expected = api.request_spec(profile, wire, "system", agent.history, True)[2]
                actual = api.request_spec(profile, wire, "system", restored.history, True)[2]
                self.assertEqual(actual, expected)
                self.assertEqual(after.restored, [("user", "keep")])

    def test_stale_terminal_and_unknown_ids_cannot_overwrite_history(self):
        agent = Agent(self.root, history=[Turn("user", "first")])
        self.book.pending.append(("user", "first"))
        self.book.save(agent, "demo")
        stale = Sessions(self.config)
        other = Agent(self.root)
        stale.restore("last", other, self.cfg)
        agent.history.append(Turn("assistant", "latest"))
        self.book.pending.append(("assistant", "latest"))
        self.book.save(agent, "demo")
        with self.assertRaises(SessionError):
            stale.save(other, "demo")
        with self.assertRaises(SessionError):
            stale.restore("../fake", other, self.cfg)
        self.assertEqual(len(other.history), 1)
        self.assertEqual(Sessions(self.root / "other.toml").entries(), [])
        self.book.restore("last", agent, self.cfg)
        self.assertEqual(agent.history[-1].text, "latest")
