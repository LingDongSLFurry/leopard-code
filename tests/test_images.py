"""Check actual multimodal payloads, tool pairing, and image snapshots after restart."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from leopard_code import api
from leopard_code.agent import Agent
from leopard_code.compact import compact, excerpts, turn_size
from leopard_code.config import Config, make_profile, save
from leopard_code.images import ImageError, prompt_turn
from leopard_code.sessions import pack, unpack
from leopard_code.types import Call, Image, Turn
from test_integration import Recorder, mock, TEXT

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
GIF = "R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="


class ImageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "图 1.png").write_bytes(base64.b64decode(PNG))
        (self.root / "second.gif").write_bytes(base64.b64decode(GIF))

    def cli(self, *args):
        entry = os.getenv("LEOPARD_TEST_APP")
        argv = [entry] if entry else [sys.executable, "-m", "leopard_code"]
        return subprocess.run([*argv, "--config", str(self.root / "settings.toml"), *args],
                              capture_output=True, text=True, input="", timeout=12,
                              env={**os.environ, "XDG_STATE_HOME": str(self.root)})

    def test_multiple_images_over_http_all_protocols(self):
        for wire in ("chat", "responses", "anthropic", "gemini"):
            with self.subTest(wire=wire), mock(wire, True, tool_rounds=0) as (url, seen):
                profile = make_profile(wire, "vision", url, "")
                result = Agent(self.root).submit('比较@"图 1.png" 和 @second.gif', "vis", profile, Recorder())
                self.assertEqual(result, TEXT)
                body = seen[0][2]
                self.assertEqual(len(body["tools"]), 1)
                if wire == "gemini":
                    parts = body["contents"][-1]["parts"]
                    values = [(p["inlineData"]["mimeType"], p["inlineData"]["data"]) for p in parts[1:]]
                elif wire == "anthropic":
                    parts = body["messages"][-1]["content"]
                    values = [(p["source"]["media_type"], p["source"]["data"]) for p in parts[1:]]
                else:
                    parts = body["input" if wire == "responses" else "messages"][-1]["content"]
                    self.assertEqual(parts[0]["type"], "input_text" if wire == "responses" else "text")
                    self.assertEqual(parts[1]["type"], "input_image" if wire == "responses" else "image_url")
                    values = []
                    for p in parts[1:]:
                        data = p["image_url"] if wire == "responses" else p["image_url"]["url"]
                        values.append(tuple(data.removeprefix("data:").split(";base64,")))
                self.assertEqual(values, [("image/png", PNG), ("image/gif", GIF)])
                self.assertIn("比较", parts[0]["text"])
                self.assertNotIn(PNG, parts[0]["text"])

    def test_attachments_survive_restart_and_original_removal(self):
        with mock("chat", False, tool_rounds=0) as (url, seen):
            profile = make_profile("chat", "fixture", url, "", stream=False)
            save(self.root / "settings.toml", Config("test", {"test": profile}, workspace_root=str(self.root)))
            first = self.cli("-C", str(self.root), "-i", "图 1.png", "exec", "-i", "second.gif", "比较")
            self.assertEqual(first.returncode, 0, first.stderr)
            for name in ("图 1.png", "second.gif"):
                (self.root / name).unlink()
            view = self.cli("resume", "--last")
            self.assertIn("图 1.png", view.stdout)
            self.assertNotIn(PNG, view.stdout)
            again = self.cli("resume", "--last", "继续")
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual(len(seen), 2)
            for _, _, body in seen:
                data = body["messages"][1]["content"]
                self.assertEqual([p["image_url"]["url"].split(",")[1] for p in data[1:]], [PNG, GIF])
            self.assertEqual(seen[1][2]["messages"][-1]["content"], "继续")

    def test_shell_inspects_after_execution_and_keeps_parallel_results_together(self):
        profile = make_profile("chat", "vision", "http://localhost/v1", "")
        calls = [Call("shell", api.encode({"cmd": "cp second.gif product.gif", "images": ["product.gif"]})),
                 Call("shell", api.encode({"cmd": "echo ok"}))]
        agent = Agent(self.root)
        with patch("leopard_code.capacity.discover", return_value=8192), patch(
                "leopard_code.api.generate", side_effect=[Turn("assistant", calls=calls), Turn("assistant", "done")]):
            agent.submit("inspect", "vis", profile, Recorder())
        restored = unpack(pack(agent.history))
        self.assertEqual(restored[2].images[0].data, GIF)
        self.assertNotIn(GIF, restored[2].text)
        messages = api.chat_messages(restored, "test")
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "tool", "tool", "user", "assistant"])
        self.assertEqual([m["tool_call_id"] for m in messages[2:4]], [call.id for call in calls])
        self.assertTrue(messages[4]["content"][1]["image_url"]["url"].endswith(GIF))
        for gemini in (True, False):
            parts = api.block_messages(restored, "test", gemini)[-2]["parts" if gemini else "content"]
            self.assertIn("functionResponse" if gemini else "tool_use_id", parts[1])
            self.assertIn(GIF, api.encode(parts[-1]))
        self.assertIn(GIF, api.encode(api.response_items(restored, "test")[-2]))

    def test_compression_keeps_unseen_screenshot_with_its_tool_call(self):
        call = Call("shell", '{"cmd":"render","images":["page.png"]}')
        picture = Image("page.png", "image/png", PNG, tokens=2100)
        history = [
            Turn("user", "检查页面"),
            Turn("assistant", "a long progress report " * 400),
            Turn("assistant", calls=[call]),
            Turn("tool", api.encode({"output": "build output " * 1200}),
                 result_for=call, images=[picture]),
        ]
        result, _ = compact(make_profile("chat", "fixture"), "test", "sys", history, Recorder(),
                            window=5000, allow_summary=False)
        self.assertLess(len(result[-1].text), len(history[-1].text))
        self.assertEqual(result[-2].calls, [call])
        self.assertEqual(result[-1].result_for, call)
        self.assertEqual(result[-1].images, [picture])

    def test_bad_input_stays_local_and_compression_omits_base64(self):
        (self.root / "fake.jpg").write_text("not really an image")
        with patch("leopard_code.capacity.discover") as metadata:
            for path in ("@missing.png", "@fake.jpg"):
                with self.assertRaises(ImageError):
                    Agent(self.root).submit(path, "x", make_profile("chat", "fixture"), Recorder())
            metadata.assert_not_called()
        plain = prompt_turn("a@domain.png @script.py", self.root)
        self.assertFalse(plain.images)
        current = prompt_turn('@"图 1.png" 分析', self.root)
        self.assertGreater(turn_size(current), 100)
        self.assertNotIn(PNG, excerpts([current], 4096))
        history = [Turn("user", "before"), Turn("assistant", "abc " * 7000), current]
        result, _ = compact(make_profile("chat", "fixture"), "test", "sys", history, Recorder(),
                            window=5000, allow_summary=False)
        self.assertIsNot(result, history)
        self.assertEqual(result[-1].images[0].data, PNG)
        self.assertFalse(unpack('[{"role":"user","text":"old session","calls":[],"result_for":null}]')[0].images)
