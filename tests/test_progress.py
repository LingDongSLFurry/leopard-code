"""Protocol fixtures for the transient rolling status."""
import unittest
from io import BytesIO
from unittest.mock import patch

from leopard_code import api
from leopard_code.config import make_profile
from leopard_code.progress import LatestLine


class Reply(BytesIO):
    def __init__(self, packets, streaming):
        self.headers = {"Content-Type": "text/event-stream" if streaming else "application/json"}
        if streaming:
            data = "".join(f"data: {api.encode(item)}\n\n" for item in packets)
        else:
            data = api.encode(packets)
        super().__init__(data.encode())


class Progress(unittest.TestCase):
    def check_reply(self, wire, packets, stream=True):
        profile = make_profile(wire, "test", "http://localhost/v1", "", stream=stream)
        statuses, answer = [], []
        with patch("leopard_code.api.urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = Reply(packets, stream)
            result = api.generate(profile, "test", "test", [], answer.append, on_preview=statuses.append)
        self.assertEqual(result.text, "最终回答")
        self.assertEqual("".join(answer), "最终回答")
        self.assertTrue(statuses)
        self.assertEqual(statuses[-1], "第二行")
        self.assertTrue(all("\n" not in s and "\r" not in s for s in statuses))
        self.assertFalse(any("signature" in s or "最终回答" in s for s in statuses))

    def test_streaming_tracks_latest_visible_line(self):
        def chat(delta, finish=None):
            return {"choices": [{"delta": delta, "finish_reason": finish}]}
        self.check_reply("chat", [
            chat({"reasoning_content": "\n首行"}), chat({"reasoning_content": "预览\r"}),
            chat({"reasoning_content": "\n第二行"}), chat({"content": "最终回答"}, "stop"),
        ])
        self.check_reply("chat", [chat({"content": s}) for s in (
            "  <th", "ink>首行", "预览\n第二行</thi", "nk>\n最", "终回答",
        )] + [chat({}, "stop")])
        self.check_reply("responses", [
            {"type": "response.reasoning_summary_text.delta", "delta": "首行预览\n第二行"},
            {"type": "response.output_text.delta", "delta": "最终回答"},
            {"type": "response.completed", "response": {"output": [
                {"type": "message", "content": [{"type": "output_text", "text": "最终回答"}]}]}},
        ])
        self.check_reply("anthropic", [
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "首行预览\n第二行"}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "signature"}},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": "最终回答"}},
            {"type": "message_stop"},
        ])
        self.check_reply("gemini", [{"candidates": [{"content": {"parts": [
            {"thought": True, "text": "首行预览\n第二行", "thoughtSignature": "signature"},
            {"text": "最终回答"},
        ]}, "finishReason": "STOP"}]}])

    def test_partial_newlines_long_tail_and_blank_lines(self):
        statuses = []
        update = LatestLine(statuses.append)
        for piece in ("A", "B\r", "\n", "C", "D\n\n", "  ", "末", "行", "\n"):
            update(piece)
        self.assertEqual(statuses, ["A", "AB", "C", "CD", "末", "末行"])
        update("长" * 5000 + "最后部分")
        self.assertTrue(statuses[-1].endswith("最后部分"))
        self.assertLessEqual(len(statuses[-1]), 512)
        update("\n下一段\n最后一行\n  ")
        self.assertEqual(statuses[-1], "最后一行")

    def test_nonstream_preview_separate_from_answer(self):
        self.check_reply("chat", {"choices": [{"message": {
            "reasoning": "  首行预览\n第二行", "content": "最终回答",
        }, "finish_reason": "stop"}]}, False)
