"""Terminal text, measured in display cells rather than Python characters."""
from __future__ import annotations

import re
from dataclasses import dataclass

from wcwidth import wcwidth

# CSI (including SGR), OSC, DCS, and two-byte escapes. A partial sequence at
# the end of a streaming line is hidden until we have the rest of the line.
ESCAPE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*(?:[@-~]|$)"
    r"|(?:\x1b\]|\x9d)[^\x07\x1b]*(?:\x07|\x1b\\|$)"
    r"|\x1b[PX^_][^\x1b]*(?:\x1b\\|$)|\x1b[ -/]*[@-~]"
    r"|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)


def clean(text: str) -> str:
    return ESCAPE.sub("", text)


def single(text: str) -> str:
    return " ".join(clean(text).split())


def duration(seconds: float, *, live: bool = False) -> str:
    """Show whole seconds on the running clock; keep short command timings precise."""
    seconds = max(0, seconds)
    if seconds < 60:
        return f"{int(seconds)}s" if live else f"{seconds:g}s"
    minutes, sec = divmod(int(seconds), 60)
    hours, minute = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minute:02}m {sec:02}s"
    return f"{minute}m {sec:02}s"


def cells(text: str) -> int:
    return sum(max(0, wcwidth(c)) for c in text)


def fit(text: str, width: int, *, tail: bool = False) -> str:
    if width < 1:
        return ""
    if cells(text) <= width:
        return text
    used = 1
    chars = []
    for c in reversed(text) if tail else text:
        used += max(0, wcwidth(c))
        if used > width:
            break
        chars.append(c)
    return "…" + "".join(reversed(chars)) if tail else "".join(chars) + "…"


Row = list[tuple[str, str]]


def span(role: str, text: str) -> tuple[str, str]:
    return ("class:" + role if role else "", text)


def pair(left: Row, right: Row, width: int) -> Row:
    space = width - sum(cells(s) for _, s in left + right)
    if space >= 2:
        return left + [("", " " * space)] + right
    return left


def wrapped(prefix: Row, body: Row, width: int) -> list[Row]:
    indent = sum(cells(s) for _, s in prefix)
    if width - indent < 3:
        indent, prefix = 0, []
    rows = [list(prefix)]
    column = indent
    for style, text in body:
        start = 0
        for i, ch in enumerate(text):
            size = max(0, wcwidth(ch))
            if column + size > width and column > indent:
                if i > start:
                    rows[-1].append((style, text[start:i]))
                rows.append([("", " " * indent)])
                start = i
                column = indent
            column += size
        if start < len(text):
            rows[-1].append((style, text[start:]))
    return rows


INLINE = re.compile(r"(`[^`\n]+`|\*\*[^*\n]+\*\*)")


def markdown(text: str) -> Row:
    if re.match(r"^#{1,6}\s", text):
        return [span("strong", text.lstrip("#").lstrip())]
    result = []
    for pos, part in enumerate(INLINE.split(text)):
        if pos % 2 == 0:
            result.append(("", part))
        elif part.startswith("`"):
            result.append(span("code", part[1:-1]))
        else:
            result.append(span("strong", part[2:-2]))
    return result


@dataclass
class Line:
    prefix: Row
    body: Row


class Transcript:
    """Keep logical lines for reflow; only wrap newly committed lines per frame."""

    def __init__(self):
        self.lines: list[Line] = []
        self.width = 0
        self.cache: list[Row] = []
        self.index = 0
        self.partial = ""
        self.first = True
        self.code = False
        self.top: int | None = None
        self.page_size = 1
        self.overflow = False

    def clear(self) -> None:
        self.__init__()

    def gap(self) -> None:
        if self.lines and (self.lines[-1].prefix or self.lines[-1].body):
            self.lines.append(Line([], []))

    def add(self, text: str, role: str = "", mark: str = "  ", accent: str = "muted") -> None:
        for n, line in enumerate(clean(text).expandtabs(4).split("\n")):
            prefix = " " * cells(mark) if n else mark
            self.lines.append(Line([span(accent, prefix)], [span(role, line)]))

    def _answer(self, text: str) -> Line:
        text = clean(text).expandtabs(4)
        marker = "● " if self.first else "  "
        if text.lstrip().startswith("```"):
            name = text.lstrip()[3:].strip()
            body = [span("muted", "╰─" if self.code else ("╭─ " + name).rstrip())]
        elif self.code:
            body = [span("muted", "│ "), span("code", text)]
        else:
            body = markdown(text)
        return Line([span("accent", marker)], body)

    def delta(self, chunk: str) -> None:
        parts = (self.partial + chunk).split("\n")
        self.partial = parts.pop()
        for text in parts:
            self.lines.append(self._answer(text))
            self.first = False
            if clean(text).lstrip().startswith("```"):
                self.code = not self.code

    def finish(self) -> None:
        if self.partial:
            self.lines.append(self._answer(self.partial))
        self.partial, self.first, self.code = "", True, False

    def scroll(self, direction: int) -> None:
        if not self.overflow:
            return
        start = self.top if self.top is not None else self.last_top
        self.top = max(0, start + direction * max(1, self.page_size - 1))
        if self.top >= self.last_top:
            self.top = None

    def visible(self, width: int, height: int) -> list[Row]:
        self.page_size = max(1, height)
        if self.width != width:
            self.width, self.index, self.cache = width, 0, []
        for line in self.lines[self.index:]:
            self.cache.extend(wrapped(line.prefix, line.body, width))
        self.index = len(self.lines)
        partial = []
        if self.partial:
            line = self._answer(self.partial)
            partial = wrapped(line.prefix, line.body, width)
        self.last_top = max(0, len(self.cache) + len(partial) - height)
        self.overflow = self.last_top > 0
        if self.top is not None and self.top >= self.last_top:
            self.top = None
        start = self.last_top if self.top is None else self.top
        if height <= 0:
            return []
        rows = self.cache[start:start + height]
        if len(rows) < height:
            offset = max(0, start - len(self.cache))
            rows += partial[offset:offset + height - len(rows)]
        return rows
