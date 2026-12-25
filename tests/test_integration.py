from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from leopard_code.agent import Agent
from leopard_code.api import ApiError
from leopard_code.config import Config, load, make_profile, presets, save
from leopard_code.shell import run

RESULT = "test-return-839c3"
CALL = "call_dev_1"
ARGS = {"cmd": f"printf '{RESULT}' > artifact.txt; cat artifact.txt"}
TEXT = "任务完成。"


def first(api):
    if api == "chat":
        return {"choices": [{"message": {"role": "assistant", "content": None, "reasoning_content": "hidden",
            "tool_calls": [{"id": CALL, "type": "function",
                            "function": {"name": "shell", "arguments": json.dumps(ARGS)}}]},
                             "finish_reason": "tool_calls"}]}
    if api == "responses":
        return {"status": "completed", "output": [
            {"id": "rs_1", "type": "reasoning", "summary": [], "encrypted_content": "mock"},
            {"id": "fc_1", "type": "function_call", "status": "completed", "name": "shell",
             "call_id": CALL, "arguments": json.dumps(ARGS)},
        ]}
    if api == "anthropic":
        return {"stop_reason": "tool_use", "content": [
            {"type": "thinking", "thinking": "hidden", "signature": "mock"},
            {"type": "tool_use", "id": CALL, "name": "shell", "input": ARGS},
        ]}
    return {"candidates": [{"content": {"role": "model", "parts": [
        {"functionCall": {"id": CALL, "name": "shell", "args": ARGS}, "thoughtSignature": "mock"},
    ]}, "finishReason": "STOP"}]}


def last(api):
    return {
        "chat": {"choices": [{"message": {"role": "assistant", "content": TEXT}, "finish_reason": "stop"}]},
        "responses": {"status": "completed", "output": [
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": TEXT}]},
        ]},
        "anthropic": {"stop_reason": "end_turn", "content": [{"type": "text", "text": TEXT}]},
        "gemini": {"candidates": [{"content": {"role": "model", "parts": [{"text": TEXT}]}, "finishReason": "STOP"}]},
    }[api]


def packets(api, tool):
    data = first(api) if tool else last(api)
    if api == "chat":
        if tool:
            function = data["choices"][0]["message"]["tool_calls"][0]["function"]
            return [
                {"choices": [{"delta": {"reasoning_content": "hidden"}}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": CALL,
                             "function": {"name": "shell", "arguments": function["arguments"][:8]}}]}}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0,
                             "function": {"arguments": function["arguments"][8:]}}]}}]},
                {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}, None,
            ]
        return [{"choices": [{"delta": {"content": s}}]} for s in (TEXT[:2], TEXT[2:])] + [
                {"choices": [{"delta": {}, "finish_reason": "stop"}]}, None]
    if api == "responses":
        return ([] if tool else [{"type": "response.output_text.delta", "delta": s} for s in (TEXT[:2], TEXT[2:])]) + [
            {"type": "response.completed", "response": data}]
    if api == "anthropic":
        blocks = data["content"]
        events = []
        for i, block in enumerate(blocks):
            if block["type"] == "tool_use":
                b = {**block, "input": {}}
                value = json.dumps(block["input"])
                deltas = [{"type": "input_json_delta", "partial_json": x} for x in (value[:8], value[8:])]
            elif block["type"] == "thinking":
                b = {"type": "thinking", "thinking": ""}
                deltas = [{"type": "thinking_delta", "thinking": "hidden"}, {"type": "signature_delta", "signature": "mock"}]
            else:
                b = {**block, "text": ""}
                deltas = [{"type": "text_delta", "text": x} for x in (TEXT[:2], TEXT[2:])]
            events += [{"type": "content_block_start", "index": i, "content_block": b}]
            events += [{"type": "content_block_delta", "index": i, "delta": delta} for delta in deltas]
            events += [{"type": "content_block_stop", "index": i}]
        return events + [{"type": "message_delta", "delta": {"stop_reason": data["stop_reason"]}}, {"type": "message_stop"}]
    if tool:
        return [data]
    return [{"candidates": [{"content": {"role": "model", "parts": [{"text": s}]}}]} for s in (TEXT[:2], TEXT[2:])] + [
            {"candidates": [{"finishReason": "STOP"}]}]


@contextlib.contextmanager
def mock(api, streaming, truncated=False, *, tool_rounds=1):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, dict(self.headers.items()), body))
            tool = len(seen) <= tool_rounds
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if streaming else "application/json")
            self.end_headers()
            if streaming:
                values = packets(api, tool)
                for item in values[:3] if truncated else values:
                    raw = "[DONE]" if item is None else json.dumps(item, ensure_ascii=False)
                    self.wfile.write(f": keepalive\r\ndata: {raw}\r\n\r\n".encode())
                    self.wfile.flush()
            else:
                response = first(api) if tool else last(api)
                if tool and tool_rounds > 1:
                    call = response["choices"][0]["message"]["tool_calls"][0]
                    call["id"] = f"step_{len(seen)}"
                    call["function"]["arguments"] = json.dumps({"cmd": "echo step >> steps.txt"})
                self.wfile.write(json.dumps(response).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True, kwargs={"poll_interval": 0.03})
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class Recorder:
    def __init__(self):
        self.stream = []

    def delta(self, value):
        self.stream.append(value)

    def __getattr__(self, _):
        return lambda *args: None


class Integration(unittest.TestCase):
    def test_cli_continues_past_forty_turns_and_respects_explicit_limit(self):
        entry = os.getenv("LEOPARD_TEST_APP")
        argv = [entry] if entry else [sys.executable, "-m", "leopard_code"]
        for options, expected, success in [([], 42, True), (["--max-steps", "2"], 2, False)]:
            with (self.subTest(options=options), tempfile.TemporaryDirectory() as tmp,
                  mock("chat", False, tool_rounds=41) as (url, seen)):
                root = Path(tmp)
                path = root / "config.toml"
                profile = make_profile("chat", "test", url, "", stream=False, timeout=3)
                save(path, Config("test", {"test": profile}, workspace_root=str(root / "sessions")))
                proc = subprocess.run([*argv, "--config", str(path), "exec", *options, "Run the task"],
                                      capture_output=True, text=True, timeout=25,
                                      env={**os.environ, "XDG_STATE_HOME": tmp})
                self.assertEqual(proc.returncode, 0 if success else 1, proc.stderr)
                self.assertEqual(len(seen), expected)
                steps, = (root / "sessions").glob("*/steps.txt")
                self.assertEqual(len(steps.read_text().splitlines()), min(41, expected))
                if success:
                    self.assertEqual(proc.stdout.strip(), TEXT)
                    self.assertEqual(seen[-1][2]["messages"][-1]["tool_call_id"], "step_41")
                else:
                    self.assertIn("已达到 2 轮", proc.stderr)

    def test_shell_roundtrip_all_provider_formats(self):
        expected_paths = {
            "chat": "/v1/chat/completions", "responses": "/v1/responses", "anthropic": "/v1/messages",
            "gemini": "/v1/models/test:streamGenerateContent?alt=sse",
        }
        for wire in expected_paths:
            for streaming in (True, False):
                with self.subTest(wire=wire, streaming=streaming):
                    with (tempfile.TemporaryDirectory() as path, mock(wire, streaming) as (url, seen),
                          unittest.mock.patch.dict(os.environ, {"TEST_TOKEN": "mock-key"})):
                        p = Path(path)
                        ui = Recorder()
                        profile = make_profile(wire, "test", url, "TEST_TOKEN", stream=streaming, timeout=3)
                        result = Agent(p).submit("Test shell", "test", profile, ui)
                        self.assertEqual(result, TEXT)
                        self.assertEqual("".join(ui.stream), TEXT)
                        self.assertEqual((p / "artifact.txt").read_text(), RESULT)
                        self.assertEqual(len(seen), 2)
                        expected = expected_paths[wire]
                        if wire == "gemini" and not streaming:
                            expected = "/v1/models/test:generateContent"
                        self.assertEqual(seen[0][0], expected)
                        head = {k.casefold(): v for k, v in seen[0][1].items()}
                        body = seen[1][2]
                        self.assertEqual(len(seen[0][2]["tools"]), 1)
                        if wire == "chat":
                            self.assertEqual(head["authorization"], "Bearer mock-key")
                            self.assertEqual(body["messages"][-1]["tool_call_id"], CALL)
                            self.assertEqual(body["messages"][-2]["reasoning_content"], "hidden")
                            result = json.loads(body["messages"][-1]["content"])
                        elif wire == "responses":
                            self.assertEqual(head["authorization"], "Bearer mock-key")
                            self.assertFalse(body["store"])
                            self.assertEqual(body["input"][-1]["call_id"], CALL)
                            self.assertEqual(body["input"][-3]["encrypted_content"], "mock")
                            result = json.loads(body["input"][-1]["output"])
                        elif wire == "anthropic":
                            self.assertEqual(head["x-api-key"], "mock-key")
                            self.assertEqual(body["messages"][-1]["content"][0]["tool_use_id"], CALL)
                            self.assertEqual(body["messages"][-2]["content"][0]["signature"], "mock")
                            result = json.loads(body["messages"][-1]["content"][0]["content"])
                        else:
                            self.assertEqual(head["x-goog-api-key"], "mock-key")
                            response = body["contents"][-1]["parts"][0]["functionResponse"]
                            self.assertEqual(response["id"], CALL)
                            self.assertEqual(body["contents"][-2]["parts"][0]["thoughtSignature"], "mock")
                            result = response["response"]
                        self.assertEqual(result["exit_code"], 0)
                        self.assertEqual(result["output"], RESULT)

    def test_disconnect_before_finish_cannot_run_command(self):
        with tempfile.TemporaryDirectory() as path, mock("chat", True, truncated=True) as (url, _):
            p = Path(path)
            agent = Agent(p)
            with self.assertRaisesRegex(ApiError, "断开"):
                agent.submit("Test shell", "chat", make_profile("chat", "test", url, ""), Recorder())
            self.assertFalse((p / "artifact.txt").exists())
            self.assertEqual(agent.history, [])

    def test_timeout_terminates_children_and_large_output_preserves_tail(self):
        with tempfile.TemporaryDirectory() as path:
            p = Path(path)
            result = run("(sleep 1.8; touch should-not-exist) & wait", p, 1)
            self.assertTrue(result["timed_out"])
            self.assertNotEqual(result["exit_code"], 0)
            import time
            time.sleep(0.9)
            self.assertFalse((p / "should-not-exist").exists())
            capture = run("printf HEAD; head -c 30000 /dev/zero | tr '\\0' 'a'; printf TAIL", p, 4)["output"]
            self.assertTrue(capture.startswith("HEAD"))
            self.assertTrue(capture.endswith("TAIL"))
            self.assertIn("bytes omitted", capture)

    def test_config_file_roundtrip(self):
        with tempfile.TemporaryDirectory() as path:
            target = Path(path) / "config.toml"
            before = presets()
            before.instructions = "中文\nUse a \"quoted\" instruction."
            save(target, before)
            self.assertEqual(load(target), before)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
