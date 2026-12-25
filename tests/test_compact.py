"""Provider-neutral compaction: preserve user goals and complete tool exchanges."""
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from leopard_code.capacity import Windows, discover
from leopard_code.agent import Agent
from leopard_code.compact import NOTE, budget, usage
from leopard_code.config import make_profile
from leopard_code.types import Call, Turn
from test_integration import Recorder, last, TEXT
from test_progress import Reply


def profile(wire="chat"):
    return make_profile(wire, "fixture", "http://localhost/v1", "", stream=False)


def old_turns():
    return [Turn("user", "Keep feature BLUE, use public function demo()."),
            Turn("assistant", "Details " + "large log content " * 1400, native={"private": "HIDDEN-METADATA"})]


class Compaction(unittest.TestCase):
    def test_switch_to_smaller_window_all_providers(self):
        for wire in ("chat", "responses", "anthropic", "gemini"):
            with self.subTest(wire=wire), tempfile.TemporaryDirectory() as tmp:
                agent = Agent(Path(tmp), history=old_turns())
                big = replace(profile(wire), model="big")
                small = profile(wire)
                requests = []
                def answer(req, **kwargs):
                    if req.get_method() == "GET":
                        if req.full_url.endswith("/big"):
                            return Reply({"id": "big", "context_length": 100000}, False)
                        info = {"chat": {"max_model_len": 8192}, "responses": {"context_window": 8192},
                                "anthropic": {"max_input_tokens": 8192}, "gemini": {"inputTokenLimit": 8192}}
                        return Reply(info[wire], False)
                    body = json.loads(req.data)
                    requests.append(body)
                    result = last(wire)
                    if "tools" not in body:
                        result = json.loads(json.dumps(result).replace(json.dumps(TEXT), '"Retain BLUE and demo()."'))
                    return Reply(result, False)
                with patch("leopard_code.api.urllib.request.build_opener") as opener:
                    opener.return_value.open.side_effect = answer
                    agent.submit("Before switching", "big", big, Recorder())
                    self.assertEqual(len(requests), 1)
                    self.assertEqual(agent.submit("Continue current request", "small", small, Recorder()), TEXT)
                self.assertEqual(len(requests), 3)
                self.assertNotIn("tools", requests[1])
                self.assertNotIn("HIDDEN-METADATA", json.dumps(requests[1]))
                self.assertIn("BLUE", json.dumps(requests[1]))
                self.assertIn("Retain BLUE", json.dumps(requests[2]))
                self.assertNotIn("large log content", json.dumps(requests[2]))
                self.assertIn("Continue current request", json.dumps(requests[2]))
                self.assertEqual(agent.compressions, 1)
                self.assertLess(usage(agent.system_prompt(), agent.history), budget(small, 8192))

    def test_mid_task_compaction_keeps_tool_pairs_and_no_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agent = Agent(root)
            calls = [Call("shell", json.dumps({"cmd": cmd})) for cmd in
                     ("echo once >> marker; head -c 22000 /dev/zero | tr '\\0' Z; echo tail", "echo second")]
            records = []
            def generate(p, origin, system, history, emit, **kw):
                records.append(list(history))
                if len(records) == 1:
                    return Turn("assistant", calls=calls)
                self.assertEqual(history[0].text, "Original request")
                self.assertEqual(history[1].calls, calls)
                self.assertEqual([t.result_for.id for t in history[2:]], [c.id for c in calls])
                self.assertIn("tail", json.loads(history[2].text)["output"])
                self.assertIn("second", json.loads(history[3].text)["output"])
                self.assertLess(usage(system, history), budget(p, 8192))
                return Turn("assistant", "done")
            with patch("leopard_code.capacity.discover", return_value=8192), patch("leopard_code.api.generate", side_effect=generate):
                self.assertEqual(agent.submit("Original request", "test", profile(), Recorder()), "done")
            self.assertEqual(len(records), 2)
            self.assertEqual((root / "marker").read_text(), "once\n")
            self.assertEqual(agent.compressions, 1)

    def test_context_rejection_retries_once_with_local_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = Agent(Path(tmp), history=old_turns())
            sent = []
            def answer(req, **kw):
                if req.get_method() == "GET":
                    return Reply({"id": "fixture", "max_output_tokens": 300, "n_ctx_train": 40000}, False)
                b = json.loads(req.data)
                sent.append(b)
                if len(sent) == 1:
                    return Reply({"error": {"message": "prompt is too long"}}, False)
                if "tools" not in b:
                    return Reply({"error": {"message": "Summary unavailable"}}, False)
                return Reply(last("chat"), False)
            with patch("leopard_code.api.urllib.request.build_opener") as opener:
                opener.return_value.open.side_effect = answer
                agent.submit("Continue", "test", profile(), Recorder())
            self.assertEqual(len(sent), 3)
            self.assertLess(len(json.dumps(sent[-1])), len(json.dumps(sent[0])) // 2)
            self.assertIn("BLUE", json.dumps(sent[-1]))
            self.assertTrue(agent.history[0].text.startswith(NOTE))
            self.assertEqual(sent[-1]["messages"][-1]["content"], "Continue")
            self.assertEqual(agent.compressions, 1)

    def test_interrupt_during_summary_leaves_original_messages(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = old_turns()
            agent = Agent(Path(tmp), history=list(previous))
            with patch("leopard_code.capacity.discover", return_value=8192), patch("leopard_code.api.generate", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    agent.submit("Continue", "test", profile(), Recorder())
            self.assertEqual(agent.history, previous)
            self.assertEqual(agent.compressions, 0)

    def test_server_threshold_and_user_limit(self):
        p = make_profile("chat", "any", key_env="")
        self.assertEqual(budget(p, 16384), 12288)
        agent = Agent(Path("/tmp"), history=old_turns(), max_steps=1)
        with patch("leopard_code.capacity.discover", return_value=8192), patch("leopard_code.api.generate", return_value=Turn("assistant", "done")) as request:
            agent.submit("Continue", "test", profile(), Recorder())
        self.assertEqual(request.call_count, 1)
        self.assertIn("BLUE", agent.history[0].text)


class Discovery(unittest.TestCase):
    def test_model_list_matching_and_cache_per_endpoint(self):
        p = profile()
        other = replace(p, base_url="http://localhost/other")
        seen = []
        def response(req, **kwargs):
            seen.append(req.full_url)
            if req.full_url.endswith("/fixture"):
                return Reply({"id": "fixture", "max_output_tokens": 100}, False)
            if "/other/" in req.full_url:
                return Reply({"data": [{"id": "fixture", "limits": {"context_length": "7200"}}]}, False)
            return Reply({"data": [
                {"id": "wrong", "meta": {"n_ctx": 500}},
                {"id": "fixture", "meta": {"n_ctx": 9200, "n_ctx_train": 900000}},
            ]}, False)
        with patch("leopard_code.api.urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = response
            cache = Windows()
            self.assertEqual(cache.get(p), 9200)
            self.assertEqual(cache.get(p), 9200)
            self.assertEqual(cache.get(other), 7200)
            self.assertEqual(len(seen), 4)

    def test_no_invented_default_when_metadata_is_absent(self):
        def response(req, **kwargs):
            return Reply({"id": "fixture", "meta": {"n_ctx_train": 40000},
                          "max_tokens": 123, "max_output_tokens": 2048}, False)
        with patch("leopard_code.api.urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = response
            self.assertIsNone(discover(profile()))
