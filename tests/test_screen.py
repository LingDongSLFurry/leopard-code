"""Drive a real PTY, checking rendered rows after escape sequences and reflow."""
import fcntl
import base64
import json
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from leopard_code import __version__
from leopard_code.config import Config, make_profile, presets, save
from leopard_code.terminal_text import duration
from test_images import PNG

try:
    import pyte
except ImportError:
    pyte = None


@unittest.skipUnless(pyte, "Install pyte to run the terminal regression suite.")
class TerminalCase(unittest.TestCase):
    def config(self):
        return presets()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "会话目录"
        config = self.config()
        config.workspace_root = str(self.root)
        self.path = Path(self.tmp.name) / "test.toml"
        save(self.path, config)
        self.launch()

    def launch(self, *args):
        self.master, slave = pty.openpty()
        self.addCleanup(os.close, self.master)
        self.screen = pyte.Screen(76, 20)
        self.stream = pyte.ByteStream(self.screen)
        self.raw = bytearray()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("4H", 20, 76, 0, 0))
        entry = os.getenv("LEOPARD_TEST_APP")
        argv = [entry] if entry else [sys.executable, "-m", "leopard_code"]
        self.proc = subprocess.Popen(
            [*argv, *args], stdin=slave, stdout=slave, stderr=slave,
            env={**os.environ, "TERM": "xterm-256color", "PROMPT_TOOLKIT_NO_CPR": "1",
                 "LEOPARD_CODE_CONFIG": str(self.path), "XDG_STATE_HOME": self.tmp.name,
                 **getattr(self, "extra_env", {})},
        )
        os.close(slave)
        self.addCleanup(self.close)
        self.wait_for("描述任务")

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(timeout=3)

    @property
    def view(self):
        return "\n".join(self.screen.display)

    def send(self, text):
        os.write(self.master, text.encode())

    def wait_for(self, text, *, absent=()):
        def matches():
            return text in self.view and not any(item in self.view for item in absent)
        self.wait_until(matches, f"Expected {text!r} without {absent!r}")

    def wait_until(self, condition, message):
        end = time.monotonic() + 6
        while time.monotonic() < end:
            if condition():
                return
            if select.select([self.master], [], [], 0.1)[0]:
                try:
                    raw = os.read(self.master, 65536)
                except OSError:
                    break
                if not raw:
                    break
                self.raw.extend(raw)
                self.stream.feed(raw)
        self.fail(f"{message}:\n{self.view}")

    def resize(self, width, height):
        self.screen.resize(height, width)
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("4H", height, width, 0, 0))
        self.proc.send_signal(signal.SIGWINCH)

    def assert_bottom(self):
        self.assertEqual(self.screen.cursor.y, self.screen.lines - 1, self.view)


class ScreenTest(TerminalCase):
    def test_workspace_lifetime_and_bottom_composer(self):
        self.assert_bottom()
        first, = self.root.iterdir()
        self.send("!echo first > shared.txt\r")
        self.wait_for("退出 0")
        self.assertEqual((first / "shared.txt").read_text(), "first\n")
        self.send("\x0c")
        self.wait_for("已清屏")
        self.assertEqual(list(self.root.iterdir()), [first])
        self.assert_bottom()
        self.send("/new\r")
        self.wait_for("已开启新会话")
        second, = set(self.root.iterdir()) - {first}
        self.assertIn(second.name, self.view)
        self.send("!echo second > shared.txt\r")
        self.wait_for("退出 0")
        self.assertEqual((second / "shared.txt").read_text(), "second\n")
        self.send("/cd ..\r")
        self.wait_for("目录已切换")
        self.send("/workspace\r")
        self.wait_for(str(second))
        self.send("/clear\r")
        self.wait_for("已开启新会话", absent=[second.name, "退出 0"])
        third, = set(self.root.iterdir()) - {first, second}
        self.assertIn(third.name, self.view)
        self.assertFalse((third / "shared.txt").exists())
        self.assertEqual((first / "shared.txt").read_text(), "first\n")
        self.assertEqual((second / "shared.txt").read_text(), "second\n")
        self.send("第一行\x0a第二行")
        self.wait_for("第二行")
        self.assertIn("第一行", self.screen.display[-2])
        self.assertIn("第二行", self.screen.display[-1])
        self.assert_bottom()
        self.send("\x03/quit\r")
        self.assertEqual(self.proc.wait(timeout=4), 0)

    def test_clear_draft_resize_and_restore(self):
        self.send("!echo unique-sentinel\r")
        self.wait_for("退出 0")
        self.send("中文输入草稿\x0c")
        self.wait_for("已清屏", absent=["unique-sentinel"])
        self.assertIn("中文输入草稿", self.view)
        self.resize(34, 10)
        # Resizing pyte crops the old top rows before the app receives
        # SIGWINCH. Wait for its new header, not the surviving old footer.
        self.wait_for("Leopard Code", absent=["v" + __version__])
        self.assertIn("已清屏", self.view)
        self.assert_bottom()
        self.assertEqual(self.view.count("›"), 1)
        self.assertIn("中文输入草稿", self.view)
        self.send("\x03/clear\r/clear\r\x1b[A")
        self.wait_for("已开启新会话", absent=["中文输入草稿", "unique-sentinel", "/clear"])
        self.resize(76, 20)
        self.wait_for("v" + __version__)
        self.assertIn("描述任务，或输入 / 查看命令", self.screen.display[-1])
        self.assert_bottom()
        self.assertEqual(self.view.count("Leopard Code"), 1)
        self.assertEqual(self.view.count("›"), 1)
        self.send("/quit\r")
        self.assertEqual(self.proc.wait(timeout=4), 0)
        while select.select([self.master], [], [], 0.05)[0]:
            try:
                raw = os.read(self.master, 65536)
            except OSError:
                break
            if not raw:
                break
            self.raw.extend(raw)
        self.assertEqual(self.raw.count(b"\x1b[?1049h"), 1)
        self.assertEqual(self.raw.count(b"\x1b[?1049l"), 1)
        self.assertNotIn(b"\x1b[3J", self.raw)
        self.assertIn(b"\x1b[5 q", self.raw)
        self.assertNotIn(b"\x1b[?12l", self.raw)
        self.assertGreater(self.raw.rfind(b"\x1b[0 q"), self.raw.rfind(b"\x1b[5 q"))

    def test_status_scroll_and_clear_running_shell(self):
        self.send("!seq 1 65\r")
        self.wait_for("退出 0")
        self.send("\x1b[5~")
        self.wait_for("正在浏览历史", absent=["退出 0"])
        self.assert_bottom()
        self.send("\x1b[F")
        self.wait_for("退出 0")
        self.send("!sleep 8\r")
        self.wait_for("运行命令")
        self.assertIn("描述任务，或输入 / 查看命令", self.screen.display[-1])
        self.assert_bottom()
        self.wait_until(lambda: self.screen.cursor.hidden, "Cursor should blink during a running command")
        self.wait_until(lambda: not self.screen.cursor.hidden, "Cursor should become visible again")
        self.assert_bottom()
        self.send("排队的补充消息\r")
        self.wait_for("命令结束后发送")
        self.send("/clear\r")
        self.wait_for("已开启新会话", absent=["sleep 8", "退出 0", "排队的补充消息"])
        self.send("/model\r")
        self.wait_for("ollama")
        self.assert_bottom()
        self.send("\x1b[A\r")
        self.wait_for("当前模型：ollama")
        self.send("!echo ready\r")
        self.wait_for("退出 0", absent=["sleep 8"])
        self.assertIn("│ ready", self.view)
        self.send("/quit\r")
        self.assertEqual(self.proc.wait(timeout=4), 0)


class TimerTest(unittest.TestCase):
    def test_minutes_hours_and_subsecond_commands(self):
        self.assertEqual(duration(0.07), "0.07s")
        for seconds, label in [(59.99, "59s"), (60, "1m 00s"), (192, "3m 12s"),
                               (3599, "59m 59s"), (3600, "1h 00m 00s"), (3845, "1h 04m 05s")]:
            self.assertEqual(duration(seconds, live=True), label)


class SteeringTest(TerminalCase):
    def config(self):
        # Keep the PTY independent of desktop packages and the user's clipboard.
        helper = Path(self.tmp.name) / "wl-paste"
        helper.write_text("#!/bin/sh\nprintf '%s' " + PNG + " | base64 -d\n")
        helper.chmod(0o755)
        self.extra_env = {"PATH": self.tmp.name + os.pathsep + os.environ["PATH"], "WAYLAND_DISPLAY": "test"}
        self.seen = []
        self.release = threading.Event()
        case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"context_length": 16384}')

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                case.seen.append(body["messages"][1:])
                if len(case.seen) == 1 and case.mode == "blocked":
                    case.release.wait(10)
                    return
                self.send_response(200)
                if len(case.seen) == 1 and case.mode == "stream":
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(b'data: {"choices":[{"delta":{"content":"option A, option B"}}]}\n\n')
                    self.wfile.flush()
                    case.release.wait(10)
                    return
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                message = {"role": "assistant", "content": "已按新要求完成"}
                if len(case.seen) == 1 and case.mode == "shell":
                    commands = ["while [ ! -f go ]; do sleep 0.05; done; echo once >> ran", "touch obsolete"]
                    message = {"role": "assistant", "content": None, "tool_calls": [
                        {"id": str(i), "type": "function", "function": {
                            "name": "shell", "arguments": json.dumps({"cmd": cmd, "timeout": 8})}}
                        for i, cmd in enumerate(commands)]}
                self.wfile.write(json.dumps({"choices": [{"message": message}]}).encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.release.set)
        url = f"http://127.0.0.1:{server.server_port}/v1"
        return Config("test", {"test": make_profile("chat", "fixture", url, "", timeout=15)})

    def test_paste_shortcut_and_image_steering(self):
        self.mode = "blocked"
        self.send("先看这张图\x16")
        self.wait_for("[粘贴图片 1]")
        self.assertFalse(self.seen)
        self.assert_bottom()
        self.send("\r")
        self.wait_until(lambda: bool(self.seen), "Missing pasted image")
        self.assertTrue(self.seen[0][-1]["content"][-1]["image_url"]["url"].endswith(PNG))
        self.send("/paste\r")
        self.wait_for("[粘贴图片 2]")
        self.send("按这个改\r")
        self.wait_for("已按新要求完成")
        self.assertEqual(len(self.seen[1]), 2)
        self.assertIn("按这个改", self.seen[1][-1]["content"][0]["text"])
        self.assertTrue(self.seen[1][-1]["content"][1]["image_url"]["url"].endswith(PNG))
        self.assertNotIn(PNG.encode(), self.raw)
        self.assert_bottom()

    def test_missing_image_can_be_corrected_without_losing_draft(self):
        self.mode = "normal"
        self.send("@图.png 检查布局\r")
        self.wait_for("找不到图片")
        self.assertIn("检查布局", self.screen.display[-1])
        self.assertFalse(self.seen)
        workspace, = self.root.iterdir()
        (workspace / "图.png").write_bytes(base64.b64decode(PNG))
        self.send("\r")
        self.wait_for("已按新要求完成")
        self.assertEqual(len(self.seen), 1)
        self.assertTrue(self.seen[0][-1]["content"][1]["image_url"]["url"].endswith(PNG))

    def test_setup_inside_chat_preserves_conversation_and_updates_model(self):
        self.mode = "normal"
        self.send("旧会话内容\r")
        self.wait_for("已按新要求完成", absent=["思考中", "正在回复"])
        self.send("/setup\r")
        self.wait_for("选择服务")
        from leopard_code.config import load
        url = load(self.path).models["test"].base_url
        self.send(f"1\r{url}\r1\r")
        self.wait_for("模型 ID")
        self.send("updated-id\rupdated\ry\rn\r")
        self.wait_for("当前模型：updated")
        self.assertIn("旧会话内容", self.view)
        self.assertIn("updated-id", self.view)
        self.assert_bottom()
        self.assertEqual(load(self.path).default, "updated")
        self.assertEqual(len(self.seen), 1)

    def test_redirect_before_response_headers(self):
        self.mode = "blocked"
        self.send("原始目标\r")
        self.wait_until(lambda: bool(self.seen), "First request not received")
        self.send("补充限制\r")
        self.wait_for("已按新要求完成")
        self.assertEqual(self.seen[1], [
            {"role": "user", "content": "原始目标"},
            {"role": "user", "content": "补充限制"},
        ])

    def test_resume_picker_and_restart_restore_the_same_conversation(self):
        self.mode = "normal"
        self.send("项目名称是青竹\r")
        self.wait_for("已按新要求完成", absent=["正在回复", "思考中"])
        first, = self.root.iterdir()
        (first / "src").mkdir()
        self.send("/cd src\r")
        self.wait_for("目录已切换")
        self.send("/new\r")
        self.wait_for("已开启新会话")
        self.send("另一个项目叫白云\r")
        self.wait_for("另一个项目叫白云")
        self.wait_for("Enter 发送")
        self.send("/clear\r")
        self.wait_for("已开启新会话", absent=["青竹", "白云"])
        self.send("/resume\r")
        self.wait_for("输入关键词筛选")
        self.assertIn("青竹", self.view)
        self.assertIn("白云", self.view)
        self.assert_bottom()
        self.send("青竹\r")
        self.wait_for("已恢复会话", absent=["白云"])
        self.assertIn("项目名称是青竹", self.view)
        self.assertIn(first.name + "/src", self.view)
        self.assertEqual(len(self.seen), 2)
        self.send("继续这个项目\r")
        self.wait_for("继续这个项目")
        self.wait_for("Enter 发送")
        self.assertEqual([m["content"] for m in self.seen[2]],
                         ["项目名称是青竹", "已按新要求完成", "继续这个项目"])
        self.send("/quit\r")
        self.assertEqual(self.proc.wait(timeout=4), 0)
        before = set(self.root.iterdir())
        self.launch("resume", "--last")
        self.wait_for("已恢复会话")
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertIn("继续这个项目", self.view)
        self.assertIn(first.name + "/src", self.view)
        self.assertNotIn("白云", self.view)
        self.assertEqual(len(self.seen), 3)
        self.assert_bottom()
        self.send("\x1b[A")
        self.wait_until(lambda: "继续这个项目" in self.screen.display[-1], "Missing input history")
        self.send("\x03/quit\r")
        self.assertEqual(self.proc.wait(timeout=4), 0)

    def test_redirect_stalled_stream_immediately_and_retain_history(self):
        self.mode = "stream"
        self.send("列出两个选项\r")
        self.wait_for("option A, option B")
        self.assertIn("描述任务，或输入 / 查看命令", self.screen.display[-1])
        self.send("直接选第二个\r")
        self.wait_for("已按新要求完成", absent=["正在回复", "思考中"])
        self.assert_bottom()
        self.assertEqual(self.view.count("直接选第二个"), 1)
        self.assertEqual(self.seen[1], [
            {"role": "user", "content": "列出两个选项"},
            {"role": "assistant", "content": "option A, option B"},
            {"role": "user", "content": "直接选第二个"},
        ])
        self.send("检查历史\r")
        self.wait_for("检查历史")
        self.wait_for("Enter 发送")
        self.assertEqual(self.seen[2][:-2], self.seen[1])
        self.assertEqual(self.seen[2][-1]["content"], "检查历史")

    def test_guidance_between_calls_skips_stale_work_and_preserves_pairs(self):
        self.mode = "shell"
        self.send("执行两条命令\r")
        self.wait_for("运行命令")
        workspace, = self.root.iterdir()
        self.send("跳过第二条\r改成只读检查\r")
        self.wait_for("命令结束后发送 · 2 条")
        self.assert_bottom()
        self.assertIn("描述任务，或输入 / 查看命令", self.screen.display[-1])
        (workspace / "go").touch()
        self.wait_for("已按新要求完成")
        self.assertEqual((workspace / "ran").read_text(), "once\n")
        self.assertFalse((workspace / "obsolete").exists())
        self.assertEqual(len(self.seen), 2)
        history = self.seen[1]
        self.assertEqual([m["role"] for m in history], ["user", "assistant", "tool", "tool", "user", "user"])
        self.assertEqual([m["tool_call_id"] for m in history[2:4]], ["0", "1"])
        self.assertEqual(json.loads(history[2]["content"])["exit_code"], 0)
        self.assertIn("Skipped", json.loads(history[3]["content"])["error"])
        self.assertEqual([m["content"] for m in history[-2:]], ["跳过第二条", "改成只读检查"])

    def test_cancellation_drops_pending_guidance(self):
        self.mode = "shell"
        self.send("开始工作\r")
        self.wait_for("运行命令")
        self.send("不应发送\r")
        self.wait_for("命令结束后发送")
        self.send("\x03")
        self.wait_for("已中断。")
        self.send("单独的新任务\r")
        self.wait_for("已按新要求完成")
        self.assertEqual(len(self.seen), 2)
        self.assertNotIn("不应发送", json.dumps(self.seen[1], ensure_ascii=False))
        self.assertEqual(self.seen[1][-1]["content"], "单独的新任务")
