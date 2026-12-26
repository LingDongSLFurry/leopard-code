"""Leopard Code's single-screen terminal interface."""
from __future__ import annotations

import asyncio
import shlex
import sys
import time
from pathlib import Path

from prompt_toolkit import Application
from prompt_toolkit.application import run_in_terminal
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.cursor_shapes import CursorShape
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import BufferControl, HSplit, Layout, Window
from prompt_toolkit.layout.controls import UIContent, UIControl
from prompt_toolkit.layout.processors import AfterInput, ConditionalProcessor
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_bell_environment_variable, get_term_environment_variable

from . import TRUST_NOTICE, __version__
from .agent import Agent
from .composer import SLASH, INLINE, parse_command
from .config import Config, ConfigError
from .images import ImageError, check_size, clipboard_image, prompt_turn
from .job import Job
from .sessions import SessionError, Sessions
from .terminal_text import Row, Transcript, cells, duration, fit, pair, single, span
from .tui import short_path, key_status
from .types import Turn
from .wizard import wizard

PALETTE = {
    "brand": "bold #e5a54b", "accent": "bold #37b5b0", "strong": "bold",
    "muted": "#8997aa", "line": "#68788b", "code": "#56b5d6",
    "ok": "#4ab78e", "error": "#ef7777", "picked": "bold reverse",
}
MONO = {"brand": "bold", "accent": "bold", "strong": "bold", "picked": "reverse", "error": "bold"}


class TerminalOutput(Vt100_Output):
    def show_cursor(self):
        # prompt_toolkit normally disables blinking every time it paints a frame.
        if not self._cursor_visible:
            self._cursor_visible = True
            self.write_raw("\x1b[?25h")


class Rows(UIControl):
    def __init__(self):
        self.rows: list[Row] = []

    def create_content(self, width, height):
        return UIContent(get_line=self.rows.__getitem__, line_count=len(self.rows), show_cursor=False)


class Screen:
    def __init__(self, config: Config, active: str, agent: Agent, path: Path, color: bool, sessions: Sessions):
        self.config, self.active, self.agent, self.path = config, active, agent, path
        self.sessions = sessions
        self.library = None
        self.log = Transcript()
        self.above = Rows()
        self.menu_index = 0
        self.dismissed = False
        self.job: Job | None = None
        self.phase = ""
        self.preview = ""
        self.brief = ""
        self.clear_pending = False
        self.pasted = {}
        self.clip_id = 0
        self.pasting = False
        self.started = 0.0
        self.last_key = time.monotonic()
        self.notice = ""
        self.editor = Buffer(multiline=True, history=InMemoryHistory(), on_text_changed=self.edited)
        self.control = BufferControl(buffer=self.editor, input_processors=[
            ConditionalProcessor(AfterInput(self.placeholder), Condition(lambda: not self.editor.text))
        ])
        self.editor_height = 1
        self.columns = 80
        editor = Window(self.control, wrap_lines=True, height=lambda: self.editor_height,
                        get_line_prefix=self.prefix, always_hide_cursor=Condition(self.blink_off))
        layout = HSplit([
            Window(self.above, height=lambda: len(self.above.rows)),
            editor,
        ])
        self.app = Application(
            layout=Layout(layout, focused_element=editor), key_bindings=self.bindings(),
            cursor=CursorShape.BLINKING_BEAM,
            output=TerminalOutput.from_pty(sys.stdout, term=get_term_environment_variable(),
                                           default_color_depth=ColorDepth.from_env(),
                                           enable_bell=get_bell_environment_variable()),
            full_screen=True, erase_when_done=True, before_render=self.frame,
            style=Style.from_dict(PALETTE if color else MONO), include_default_pygments_style=False,
            color_depth=None if color else ColorDepth.DEPTH_1_BIT, min_redraw_interval=1 / 35,
        )
        self.app.ttimeoutlen = 0.08
        self.app.timeoutlen = 0.18
        self.app.key_processor.before_key_press += self.key_pressed

    def key_pressed(self, _):
        self.last_key = time.monotonic()

    def blink_off(self):
        # Idle terminals blink natively. Rapid spinner/stream redraws reset
        # many terminals' blink timers, so keep the phase across busy frames.
        return self.job is not None and (time.monotonic() - self.last_key) % 1.1 >= 0.55

    @property
    def profile(self):
        return self.config.models[self.active]

    def edited(self, _):
        self.menu_index, self.dismissed = 0, False
        self.notice = ""
        self.brief = ""
        if not self.editor.text:
            self.pasted.clear()
        if not self.editor.text.startswith("/resume "):
            self.library = None

    def prefix(self, line, wrap):
        if self.columns < 6:
            return []
        return [span("brand", "  › " if not line and not wrap else "    ")]

    def placeholder(self):
        return [span("muted", fit("描述任务，或输入 / 查看命令", self.columns - 5))]

    def options(self):
        text = self.editor.text
        if self.dismissed or "\n" in text or self.editor.cursor_position != len(text):
            return []
        if text.startswith("/resume ") and not self.job:
            token = text[8:].strip().casefold()
            if token in {"last", "--last"}:
                return []
            if self.library is None:
                try:
                    self.library = self.sessions.entries()
                except SessionError as exc:
                    self.notice = str(exc)
                    return []
            return [(f"/resume {e.id}", e.id, f"{e.title}  ·  {e.date}  ·  {e.model}")
                    for e in self.library if token in e.label().casefold()]
        if text.startswith("/model "):
            token = text[7:].lstrip()
            return [(f"/model {name}", ("● " if name == self.active else "  ") + name,
                     f"{single(p.model)} · {key_status(p)}") for name, p in self.config.models.items()
                    if name.startswith(token)]
        if text.startswith("/") and not any(c.isspace() for c in text):
            return [("/" + name, "/" + name, hint) for name, hint in SLASH.items()
                    if ("/" + name).startswith(text)]
        return []

    def choices(self, options, count: int, width: int) -> list[Row]:
        if not count:
            return []
        self.menu_index %= len(options)
        first = max(0, min(self.menu_index - count // 2, len(options) - count))
        col = min(max(cells(label) for _, label, _ in options) + 2, max(9, width // 3))
        lines = []
        for i in range(first, first + count):
            _, label, hint = options[i]
            chosen = i == self.menu_index
            name = fit(label, col - 1)
            padding = " " * max(1, col - cells(name))
            lines.append([span("brand", "  › " if chosen else "    "),
                          span("picked" if chosen else "strong", name), ("", padding),
                          span("muted", fit(hint, width - col - 5))])
        return lines

    def header(self, width: int, height: int) -> list[Row]:
        if height < 5:
            return []
        brand = [span("brand", fit("  ◆ Leopard Code", width))]
        if width >= 48:
            brand.append(span("muted", f"  v{__version__}"))
        space = width - sum(cells(text) for _, text in brand) - 3
        model = single(self.profile.model)
        label = self.active + " · " + model if cells(self.active + model) + 3 <= space else self.active
        top = pair(brand, [span("accent", fit(label, space)), ("", " ")], width)
        result = [top]
        if height >= 9:
            directory = fit(single(short_path(self.agent.cwd)), width - 4, tail=True)
            result.append([span("muted", "  " + directory)])
        if height >= 14:
            result.append([])
        return result

    def footer(self, width: int, options) -> Row:
        if self.job:
            elapsed = time.monotonic() - self.started
            spinner = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[int(elapsed * 8) % 10]
            clock = duration(elapsed, live=True)
            phase = self.notice or self.phase
            if self.job.pending and not self.notice:
                phase = ("命令结束后发送" if self.phase == "运行命令" else "正在补充指令")
                if len(self.job.pending) > 1:
                    phase += f" · {len(self.job.pending)} 条"
            label = fit(phase, width - cells(clock) - 8)
            left = f"{spinner} {label} · {clock}" if label else f"{spinner} {clock}"
            right = "Esc 停止" if width >= 34 else ""
            if self.preview and not self.notice:
                if width < 30:
                    head = f"{spinner} {clock} "
                    return [span("accent", fit(head, width)),
                            span("", fit(self.preview, width - cells(head), tail=True))]
                if width < 48:
                    right = ""
                preview_width = width - cells(left) - cells(right) - 10
                if preview_width >= 3:
                    return pair([span("accent", "  " + left), span("muted", "  ·  "),
                                 span("", fit(self.preview, preview_width, tail=True))],
                                [span("muted", right + " ")], width)
        elif self.notice:
            left, right = self.notice, ""
        elif self.log.top is not None:
            left, right = "正在浏览历史", "End 回到底部"
        elif options:
            if self.editor.text.startswith("/resume "):
                left = "输入关键词筛选  ·  ↑↓ 选择  ·  Enter 继续" if width >= 50 else "↑↓ 选择 · Enter 继续"
            else:
                left = "↑↓ 选择  ·  Enter 确定  ·  Esc 收起" if width >= 44 else "↑↓ 选择 · Enter 确定"
            right = f"{self.menu_index + 1}/{len(options)}"
        elif self.editor.text.startswith("/resume "):
            left, right = "没有匹配的会话", "Esc 返回"
        elif self.brief:
            left, right = "思考预览 · " + fit(self.brief, width - 14, tail=True), ""
        elif key_status(self.profile).startswith("缺 "):
            left, right = key_status(self.profile), "/model 切换"
        else:
            left = "Enter 发送  ·  Alt+Enter 换行" if width >= 47 else "Enter 发送"
            right = "PgUp 翻页  ·  Ctrl+L 清屏" if self.log.overflow and width >= 57 else "Ctrl+L 清屏"
        if width < 27 and not self.job:
            left, right = self.notice or ("↑↓ 选择" if options else self.active), ""
        return pair([span("accent" if self.job else "muted", "  " + fit(left, width - 3))],
                    [span("muted", right + " ")], width)

    def frame(self, app):
        size = app.output.get_size()
        self.columns = max(1, size.columns)
        height, width = max(1, size.rows), max(1, self.columns - 1)
        above = self.header(width, height)
        rule = [span("line", " " + "─" * max(0, width - 1))]
        divider, footer = height >= 8, height >= 3
        room = height - len(above) - int(footer) - int(divider)
        cap = max(1, min(room - 1, height // 3, 10))
        self.editor_height = max(1, self.control.preferred_height(self.columns, cap, True, self.prefix))
        room -= self.editor_height
        options = self.options()
        count = min(len(options), max(0, room - 1), 6)
        menu = self.choices(options, count, width)
        room -= len(menu)
        body = self.log.visible(width, room)
        # All variable-height surfaces live above the editor. Its final row
        # stays on the last terminal row, including after clear or resize.
        above.extend(body)
        above.extend([] for _ in range(room - len(body)))
        above.extend(menu)
        if footer:
            above.append(self.footer(width, options))
        if divider:
            above.append(rule)
        self.above.rows = above

    def bindings(self):
        kb = KeyBindings()

        @kb.add("enter")
        def enter(event):
            if self.pasting:
                self.notice = "正在读取剪贴板，请稍候"
                return
            choices = self.options()
            line = self.editor.text.rstrip()
            if choices and (self.menu_index or line == "/" or self.editor.text.startswith(("/model ", "/resume "))
                            or parse_command(line)[0] not in SLASH):
                line = choices[self.menu_index % len(choices)][0]
                if line == "/cd":
                    self.set_text("/cd ")
                    return
            if line == "/paste":
                self.editor.reset()
                self.paste()
                return
            if line.strip() and not line.startswith("!") and not parse_command(line):
                if self.job and self.job.cancelled:
                    return
                try:
                    turn = prompt_turn(line.strip(), self.agent.cwd, pasted=self.pasted)
                except ImageError as exc:
                    self.notice = single(str(exc))
                    self.log.add(str(exc), "error", "  × ")
                    return
                self.editor.reset(append_to_history=True)
                self.edited(None)
                self.preview = ""
                self.log.top = None
                self.log.finish()
                self.log.gap()
                self.log.add(turn.text, "strong", "› ", "brand")
                if self.job:
                    self.job.steer(turn)
                else:
                    self.start(turn, False)
                return
            if self.job:
                if line == "/clear" and self.reset_session(clear=True):
                    self.clear_pending = True
                    self.cancel()
                elif line == "!clear":
                    self.editor.reset()
                    self.clear_view()
                elif self.job.cancelled or not line.strip():
                    return
                else:
                    self.notice = "请在任务结束后执行此命令"
                return
            self.editor.reset(append_to_history=bool(line.strip()))
            self.edited(None)
            self.dispatch(line)

        @kb.add("c-v")
        def paste(event):
            self.paste()

        @kb.add("tab")
        def tab(event):
            choices = self.options()
            if choices:
                value = choices[self.menu_index % len(choices)][0]
                self.set_text(value + (" " if value in {"/model", "/cd", "/resume"} else ""))
            elif self.editor.text:
                self.editor.insert_text("    ")

        @kb.add("up")
        @kb.add("down")
        def move(event):
            step = -1 if event.key_sequence[-1].key == "up" else 1
            if choices := self.options():
                self.menu_index = (self.menu_index + step) % len(choices)
            elif step == -1:
                self.editor.auto_up()
            else:
                self.editor.auto_down()

        @kb.add("c-j")
        @kb.add("escape", "enter")
        def newline(event):
            self.editor.insert_text("\n")

        @kb.add("pageup")
        @kb.add("pagedown")
        def page(event):
            self.log.scroll(-1 if event.key_sequence[-1].key == "pageup" else 1)

        @kb.add("end", filter=Condition(lambda: self.log.top is not None))
        def bottom(event):
            self.log.top = None

        @kb.add("c-l")
        def clear_view(event):
            self.clear_view()

        @kb.add("escape")
        def escape(event):
            if not self.job and self.editor.text.startswith("/resume "):
                self.editor.reset()
                self.edited(None)
            elif self.options():
                self.dismissed = True
            elif self.job:
                self.cancel()
            else:
                self.log.top = None

        @kb.add("c-c")
        @kb.add("<sigint>")
        def stop(event):
            if self.job:
                self.cancel()
            elif self.editor.text:
                self.editor.reset()
                self.edited(None)
            else:
                self.notice = "Ctrl+D 退出 · Ctrl+L 清屏"

        @kb.add("c-d", filter=Condition(lambda: not self.editor.text))
        def exit_app(event):
            if self.job:
                self.cancel()
            else:
                event.app.exit()

        return kb

    def set_text(self, text: str):
        self.editor.document = Document(text, len(text))

    def paste(self):
        if not self.pasting:
            self.pasting = True
            self.notice = "正在读取剪贴板"
            self.app.create_background_task(self.read_clipboard())

    async def read_clipboard(self):
        try:
            image = await asyncio.to_thread(clipboard_image)
            self.pasted = {key: value for key, value in self.pasted.items()
                           if f"[粘贴图片 {key}]" in self.editor.text}
            check_size([*self.pasted.values(), image])
            self.clip_id += 1
            self.pasted[str(self.clip_id)] = image
            self.editor.insert_text(f"[粘贴图片 {self.clip_id}] ")
        except ImageError as exc:
            self.notice = single(str(exc))
        finally:
            self.pasting = False
            self.app.invalidate()

    def clear_view(self):
        self.log.clear()
        self.preview = self.brief = ""
        self.dismissed = True
        self.notice = "" if self.job else "已清屏 · 保留会话"

    def save_session(self):
        try:
            self.sessions.save(self.agent, self.active)
            self.library = None
            return True
        except SessionError as exc:
            self.log.add(f"会话未保存：{exc}", "error", "  × ")
            return False

    def replay(self):
        self.log.clear()
        prompts = []
        for role, body in self.sessions.restored:
            if role == "user":
                self.log.gap()
                self.log.add(body, "strong", "› ", "brand")
                prompts.append(body)
            elif role == "assistant":
                self.log.delta(body)
                self.log.finish()
        self.editor.history = InMemoryHistory(prompts)
        self.editor.reset()
        self.edited(None)
        self.notice = self.sessions.notice

    def resume(self, arg):
        if self.sessions.pending and not self.save_session():
            return
        try:
            if not arg:
                self.library = self.sessions.entries()
                if self.library:
                    self.set_text("/resume ")
                else:
                    self.notice = "暂无已保存的会话。"
                return
            self.active = self.sessions.restore(arg, self.agent, self.config)
            self.replay()
        except SessionError as exc:
            self.log.add(str(exc), "error", "  × ")

    def reset_session(self, *, clear) -> bool:
        if self.sessions.pending and not self.save_session():
            return False
        try:
            self.agent.reset(Path(self.config.workspace_root).expanduser().resolve())
            self.sessions.new()
        except OSError as exc:
            self.log.add(f"无法新建工作目录：{exc}", "error")
            return False
        self.editor.history = InMemoryHistory()
        self.editor.reset()
        self.edited(None)
        if clear:
            self.log.clear()
        else:
            self.log.gap()
            self.log.add(f"新会话 · {self.agent.workspace.name}", "accent", "─ ")
        self.notice = "已开启新会话。"
        return True

    def cancel(self):
        self.notice = ""
        self.preview = self.brief = ""
        self.job.cancel()
        self.phase = "正在停止"

    def dispatch(self, line):
        if not line.strip():
            return
        self.log.top = None
        if line == "!clear":
            self.clear_view()
            return
        parsed = parse_command(line)
        if not parsed:
            text = line[1:].lstrip()
            if text:
                self.log.gap()
                self.log.add(text, "strong", "$ ", "brand")
                self.start(text, True)
            return
        word, arg = parsed
        if arg and word in SLASH and word not in INLINE:
            self.log.add(f"/{word} 不接受参数。", "error")
        elif word == "quit":
            self.app.exit()
        elif word in {"clear", "new"}:
            self.reset_session(clear=word == "clear")
        elif word == "resume":
            self.resume(arg)
        elif word == "setup":
            self.app.create_background_task(self.configure())
        elif word == "model":
            if not arg:
                self.set_text("/model ")
                self.menu_index = list(self.config.models).index(self.active)
            elif arg in self.config.models:
                self.active = arg
                self.save_session()
                self.notice = f"当前模型：{arg} · {single(self.profile.model)}"
            else:
                self.log.add(f"未知模型配置 {arg}，用 /model 查看可选配置。", "error")
        elif word == "help":
            self.log.gap()
            for name, hint in SLASH.items():
                self.log.add(hint, "", f"  /{name:<8} ", "accent")
            self.log.add("直接执行本地 Bash", "", "  !命令      ", "accent")
            self.log.add('用 @截图.png 或 @"含空格的路径.png" 附图，可一次发送多张。', "muted")
            self.log.add("任务运行时按 Enter 可补充指令", "muted")
            self.log.add("Ctrl+L 只清屏 · Ctrl+C 停止任务 · Ctrl+D 退出", "muted")
            self.log.add("PgUp / PgDn 翻页 · End 回到底部", "muted")
        elif word == "status":
            self.log.gap()
            for label, value in [
                ("模型", f"{self.active} · {self.profile.model} · {self.profile.api}"),
                ("会话 ID", self.sessions.id),
                ("会话目录", str(self.agent.workspace)), ("当前目录", str(self.agent.cwd)),
                ("配置", str(self.path)),
                ("会话", f"{len(self.agent.history)} 条消息 · {key_status(self.profile)}"),
            ]:
                self.log.add(value, "", "  " + label + "  ", "accent")
            self.app.create_background_task(self.show_context(self.profile, self.active, self.agent.workspace))
        elif word == "workspace":
            self.agent.cwd = self.agent.workspace
            self.save_session()
            self.log.add(str(self.agent.cwd))
        elif word == "pwd" or (word == "cd" and not arg):
            self.log.add(str(self.agent.cwd))
        elif word == "cd":
            try:
                values = shlex.split(arg)
                if len(values) != 1:
                    raise ValueError("目录含空格时，请用引号括起路径。")
                cwd = (self.agent.cwd / Path(values[0]).expanduser()).resolve(strict=True)
                if not cwd.is_dir():
                    raise ValueError(f"不是目录：{cwd}")
                self.agent.cwd = cwd
                self.save_session()
                self.notice = "目录已切换"
            except (ValueError, RuntimeError, OSError) as exc:
                self.log.add(str(exc), "error")
        else:
            self.log.add(f"未知命令 /{word}，用 /help 查看命令。", "error")

    async def configure(self):
        try:
            result = await run_in_terminal(lambda: wizard(self.path))
            if result:
                self.config, self.active = result
                self.save_session()
                self.notice = f"当前模型：{self.active} · {single(self.profile.model)}"
            else:
                self.notice = "已取消配置"
        except (OSError, ConfigError) as exc:
            self.log.add(str(exc), "error", "  × ")
        self.app.invalidate()

    async def show_context(self, profile, name, workspace):
        # Metadata lookup must never block input, cancellation, or resize.
        generation = self.log.lines
        text = await asyncio.to_thread(self.agent.context_status, profile)
        if self.active == name and self.agent.workspace == workspace and self.log.lines is generation:
            self.log.add(text, "", "  上下文  ", "accent")
            self.app.invalidate()

    async def tick(self, job):
        while self.job is job:
            self.app.invalidate()
            await asyncio.sleep(0.14)

    def start(self, text, local, *, continuing=False):
        self.preview = self.brief = ""
        self.phase = "运行命令" if local else "思考中"
        if not continuing:
            self.started = time.monotonic()
        try:
            self.job = Job(self.update, self.agent, self.active, self.profile, text, local)
        except OSError as exc:
            self.log.add(str(exc), "error")
            return
        self.app.create_background_task(self.tick(self.job))

    def result(self, result, local):
        if "error" in result:
            self.log.add(result["error"], "error", "  × ")
            return
        lines = result["output"].rstrip().splitlines()
        shown = lines if local else lines[:4]
        for line in shown:
            self.log.add(line, "", "  │ ")
        if len(shown) < len(lines):
            self.log.add(f"另有 {len(lines) - len(shown)} 行", "muted", "  … ")
        ok = not result["timed_out"] and result["exit_code"] == 0
        status = "超时" if result["timed_out"] else f"退出 {result['exit_code']}"
        self.log.add(f"{status} · {duration(result['duration_s'])}", "muted",
                     "  ✓ " if ok else "  × ", "ok" if ok else "error")
        for name in result.get("images", []):
            self.log.add(name, "muted", "  ↳ 图片 · ")
        for error in result.get("image_errors", []):
            self.log.add(error, "error", "  × ")

    def hide_brief(self, line):
        if self.brief == line:
            self.brief = ""
            self.app.invalidate()

    def update(self, action, value):
        if action in {"delta", "preview"} and self.job.pending:
            return  # A superseded stream must not print below the new message.
        if action in {"wait", "delta", "end", "command", "done", "compression"}:
            self.preview = ""
        if action == "compression":
            self.phase = value
            self.brief = ""
            if value.startswith("上下文已压缩"):
                self.log.add(value, "muted", "  ↳ ")
        elif action in {"wait", "steered"}:
            self.phase = "思考中"
            self.brief = ""
        elif action == "preview":
            self.preview = value
            if not self.profile.stream:
                self.brief = value
        elif action == "delta":
            self.phase = "正在回复"
            self.log.delta(value)
        elif action == "end":
            self.log.finish()
        elif action == "command":
            cmd, cwd = value
            self.phase = "运行命令"
            if cwd:
                self.log.add(short_path(cwd), "muted")
            self.log.add(cmd, "code", "  $ ", "accent")
        elif action in {"result", "local"}:
            self.result(value, action == "local")
        elif action == "done":
            error, patch = value
            job = self.job
            self.job = None
            self.notice = ""
            if self.clear_pending:
                self.clear_pending = False
                self.notice = "已开启新会话。"
                self.app.invalidate()
                return
            if patch is not None:
                turns, changed, self.agent.compressions, self.agent.windows, dialogue = patch
                if changed:
                    self.agent.history = turns
                else:
                    self.agent.history.extend(turns)
                if dialogue or changed or turns:
                    self.sessions.pending.extend(dialogue)
                    self.save_session()
            self.log.finish()
            if error == "cancelled":
                self.log.add("已中断。", "muted")
            elif error:
                self.log.add(error, "error", "× ", "error")
            if error:
                self.brief = ""
                if job.pending:
                    self.log.add("补充消息未发送，可用 ↑ 调出。", "muted")
            elif job.pending:
                # A local !command has no model loop. A model may also finish
                # just as Enter is pressed, before it can pull the last batch.
                followup = Turn("user", "\n\n".join(t.text for t in job.pending),
                                images=[im for t in job.pending for im in t.images])
                self.start(followup, False, continuing=not job.local)
            elif self.brief:
                asyncio.get_running_loop().call_later(3, self.hide_brief, self.brief)
        self.app.invalidate()

    def run(self, initial):
        def start():
            if self.sessions.revision:
                self.replay()
            else:
                self.log.add(TRUST_NOTICE, "muted", "  ! ", "brand")
            if initial:
                self.log.gap()
                self.log.add(initial.text, "strong", "› ", "brand")
                self.start(initial, False)

        try:
            self.app.run(pre_run=start)
        finally:
            if self.job:
                self.job.cancel()
                self.job.close()
        return 0
