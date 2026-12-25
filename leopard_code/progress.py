"""Bounded, transient progress from provider-supplied text."""
from __future__ import annotations

import re

from .terminal_text import single


class LatestLine:
    """Follow the newest nonempty line and retain only a bounded tail."""

    def __init__(self, publish=None):
        self.publish = publish
        self.raw = ""
        self.shown = ""
        self.done = publish is None

    def __call__(self, text):
        if self.done or not isinstance(text, str) or not text:
            return
        # A trailing or split CRLF keeps the last visible line in place until
        # another nonempty line arrives. Publish at most once per chunk.
        parts = re.split(r"[\r\n\v\f\x85\u2028\u2029]", text)
        parts[0] = self.raw + parts[0]
        self.raw = parts[-1][-512:]
        for line in reversed(parts):
            visible = single(line[-512:])
            if visible:
                if visible != self.shown:
                    self.shown = visible
                    self.publish(visible)
                break

    def chat(self, data):
        if self.done:
            return
        text = data.get("reasoning_content") or data.get("reasoning")
        if isinstance(text, str) and text:
            self(text)
            return
        for part in data.get("reasoning_details") or ():
            if isinstance(part, dict) and part.get("type") in ("reasoning.summary", "reasoning.text"):
                self(part.get("summary") or part.get("text"))

    def complete(self, api, native):
        if self.done or self.shown:
            return
        if api == "chat":
            self.chat(native)
            return
        for part in native:
            self.raw = ""
            if api == "responses" and part.get("type") == "reasoning":
                for summary in part.get("summary") or ():
                    if summary.get("type") == "summary_text":
                        self.raw = ""
                        self(summary.get("text"))
            elif api == "anthropic" and part.get("type") == "thinking":
                self(part.get("thinking"))
            elif api == "gemini" and part.get("thought"):
                self(part.get("text"))


class ChatText:
    """Some compatible endpoints wrap a thought in a leading <think> block."""

    def __init__(self, emit, preview):
        self.emit = emit
        self.preview = preview
        self.pending = ""
        self.mode = "start"
        self.answer = []

    def feed(self, text):
        if not text:
            return
        if self.mode == "start":
            self.pending += text
            prefix = self.pending.lstrip()
            if not prefix or ("<think>".startswith(prefix) and prefix != "<think>"):
                return
            if prefix.startswith("<think>"):
                self.mode = "thought"
                text = prefix[len("<think>"):]
            else:
                self.mode = "answer"
                text = self.pending
            self.pending = ""
        if self.mode == "thought":
            text = self.pending + text
            before, close, after = text.partition("</think>")
            if not close:
                # Buffer only a possible partial closing tag between chunks.
                start = text.rfind("<", max(0, len(text) - 7))
                if start >= 0 and "</think>".startswith(text[start:]):
                    self.pending = text[start:]
                    self.preview(text[:start])
                else:
                    self.pending = ""
                    self.preview(text)
                return
            self.preview(before)
            self.pending = ""
            self.mode = "after"
            text = after
        if self.mode == "after":
            text = text.lstrip()
            if not text:
                return
            self.mode = "answer"
        if text:
            self.answer.append(text)
            self.emit(text)

    def finish(self):
        if self.mode == "start" and self.pending:
            self.answer.append(self.pending)
            self.emit(self.pending)
        return "".join(self.answer)
