from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

from . import TRUST_NOTICE, __version__, shell
from .agent import Agent, AgentError
from .api import ApiError
from .config import Config, ConfigError
from .composer import INLINE, SLASH, parse_command
from .images import ImageError, clipboard_image, prompt_turn
from .sessions import SessionError, Sessions
from .terminal_text import clean, duration, fit
from .wizard import wizard
from .types import Turn


def key_status(profile):
    if profile.key_id:
        return "本地密钥"
    if not profile.key_env:
        return "免密"
    return "已配置密钥" if os.getenv(profile.key_env, "").strip() else f"缺 {profile.key_env}"


def short_path(path: Path) -> str:
    try:
        return str(Path("~") / path.relative_to(Path.home()))
    except ValueError:
        return str(path)


class Display:
    def __init__(self, *, interactive: bool = False, quiet: bool = False, no_color: bool = False):
        self.interactive = interactive
        self.quiet = quiet
        self.output = sys.stdout if interactive else sys.stderr
        self.color = self.output.isatty() and not no_color and "NO_COLOR" not in os.environ
        self.has_text = False
        self.line_ended = True
        self.preview_live = False
        self.live = not quiet and self.output.isatty() and os.getenv("TERM", "") not in {"", "dumb", "unknown"}

    def style(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def print(self, text: str = "") -> None:
        print(text, file=self.output, flush=True)

    def replay(self, sessions: Sessions):
        for role, body in sessions.restored:
            self.print(("› " if role == "user" else "● ") + clean(body))
        if sessions.notice:
            self.print(sessions.notice)

    def banner(self, name: str, model: str, cwd: Path) -> None:
        self.print(self.style("36", "╭─") + " " + self.style("1;36", "Leopard Code") + f"  v{__version__}")
        self.print(self.style("36", "│ ") + f"model    {clean(name)}  ·  {clean(model)}")
        self.print(self.style("36", "│ ") + f"workdir  {clean(short_path(cwd))}")
        self.print(self.style("36", "╰─") + " " + self.style("2", "/help 帮助 · /model 切换模型"))
        self.print()

    def wait(self, name: str) -> None:
        self.preview("")

    def compression(self, status: str) -> None:
        if not self.quiet:
            self.hide_preview()
            self.print(self.style("2", status))

    def preview(self, line: str) -> None:
        if self.live:
            width = os.get_terminal_size(self.output.fileno()).columns
            text = "思考中" + (" · " + fit(line, width - 10, tail=True) if line else "")
            self.output.write("\r\033[2K" + fit(text, width - 1))
            self.output.flush()
            self.preview_live = True

    def hide_preview(self) -> None:
        if self.preview_live:
            self.output.write("\r\033[2K")
            self.output.flush()
            self.preview_live = False

    def delta(self, text: str) -> None:
        self.hide_preview()
        if not self.interactive:
            return
        if not self.has_text:
            self.output.write(self.style("36", "● "))
        visible = clean(text)
        if visible:
            self.output.write(visible)
            self.output.flush()
            self.line_ended = visible.endswith("\n")
        self.has_text = True

    def end_reply(self) -> None:
        self.hide_preview()
        if self.has_text:
            if not self.line_ended:
                self.print()
            self.print()
        self.has_text = False
        self.line_ended = True

    def command(self, cmd: str, cwd: Path, workspace: Path) -> None:
        if self.quiet:
            return
        head = clean(cmd.splitlines()[0])
        if len(head) > 140 or "\n" in cmd:
            head = head[:140] + "…"
        place = f"  ({clean(short_path(cwd))})" if cwd != workspace else ""
        self.print(self.style("36", "  ↳ $ ") + head + place)

    def command_done(self, result: dict) -> None:
        if self.quiet:
            return
        if "error" in result:
            self.print(self.style("31", "    " + clean(result["error"])))
            return
        status = "超时" if result["timed_out"] else f"退出 {result['exit_code']}"
        self.print(self.style("2", f"    {status} · {duration(result['duration_s'])}"))
        for name in result.get("images", []):
            self.print("    图片 · " + clean(name))
        for error in result.get("image_errors", []):
            self.print(self.style("31", "    " + clean(error)))
        if self.interactive:
            lines = clean(result["output"]).rstrip().splitlines()
            for line in lines[:3]:
                self.print(self.style("2", "    │ ") + line[:160] + ("…" if len(line) > 160 else ""))
            if len(lines) > 3:
                self.print(self.style("2", f"    │ … 另有 {len(lines) - 3} 行"))
            self.print()

    def final(self, text: str) -> None:
        if not self.interactive:
            print(clean(text), flush=True)

    def error(self, error) -> None:
        self.end_reply()
        print(self.style("31", "错误：") + clean(str(error)), file=sys.stderr, flush=True)


def show_models(config: Config, active: str, display: Display) -> None:
    for name, profile in config.models.items():
        mark = display.style("36", "●") if name == active else " "
        key = key_status(profile)
        display.print(f"{mark} {name:<16} {profile.api:<11} {clean(profile.model)}  [{key}]")


def show_sessions(sessions: Sessions, display: Display):
    entries = sessions.entries()
    if not entries:
        display.print("暂无已保存的会话。")
    for entry in entries:
        display.print(clean(entry.label()))


def interactive(config: Config, active: str, agent: Agent, path: Path, first: Turn | None,
                no_color: bool, sessions: Sessions) -> int:
    display = Display(interactive=True, no_color=no_color)
    if os.getenv("TERM", "") not in {"dumb", "unknown"}:
        from .screen import Screen
        return Screen(config, active, agent, path, display.color, sessions).run(first)

    # Plain, line-oriented interface for terminals without cursor addressing.
    display.color = False
    display.banner(active, config.models[active].model, agent.cwd)
    display.print(TRUST_NOTICE)
    display.replay(sessions)
    try:
        config.models[active].key()
    except ConfigError:
        display.print(display.style("2", "用 /setup 配置密钥，或用 /model 选择其他配置。"))

    def save_session():
        try:
            sessions.save(agent, active)
        except SessionError as exc:
            display.error(exc)
            return False
        return True

    def send(prompt: str | Turn) -> None:
        try:
            agent.submit(prompt, active, config.models[active], display, dialogue=sessions.pending)
        except KeyboardInterrupt:
            display.end_reply()
            display.print("已中断。")
        except (ApiError, AgentError, ConfigError, ImageError) as exc:
            display.error(exc)
        finally:
            if sessions.pending:
                save_session()

    if first:
        display.print("› " + clean(first.text))
        send(first)

    while True:
        try:
            line = input("› ").rstrip()
        except EOFError:
            return 0
        except KeyboardInterrupt:
            continue
        if not line.strip():
            continue
        if line.startswith("!"):
            cmd = line[1:].lstrip()
            if cmd:
                try:
                    result = shell.run(cmd, agent.cwd, agent.shell_timeout)
                    display.print(clean(result["output"]).rstrip())
                    display.print(display.style("2", f"退出 {result['exit_code']} · {duration(result['duration_s'])}"))
                except KeyboardInterrupt:
                    display.print("已中断。")
                except OSError as exc:
                    display.error(exc)
            continue
        parsed = parse_command(line)
        if parsed is None:
            send(line.strip())
            continue
        word, arg = parsed
        if arg and word in SLASH and word not in INLINE:
            display.error(f"/{word} 不接受参数。")
            continue
        if word == "quit":
            return 0
        if word == "help":
            for name, hint in SLASH.items():
                display.print(f"  /{name:<8} {hint}")
            display.print("  !命令 在本地执行 Bash；Ctrl+C 停止当前操作。")
            display.print('  @截图.png 或 @"含空格的路径.png" 添加图片。')
        elif word == "paste":
            try:
                image = clipboard_image()
                caption = input("已添加剪贴板图片，输入说明后回车发送：")
                send(prompt_turn("[粘贴图片 1] " + caption, agent.cwd, pasted={"1": image}))
            except ImageError as exc:
                display.error(exc)
            except (EOFError, KeyboardInterrupt):
                display.print("已取消。")
        elif word in {"new", "clear"}:
            if sessions.pending and not save_session():
                continue
            try:
                agent.reset(Path(config.workspace_root).expanduser().resolve())
                sessions.new()
            except OSError as exc:
                display.error(f"无法新建工作目录：{exc}")
                continue
            display.print(f"已开启新会话。工作目录：{clean(str(agent.cwd))}")
        elif word == "resume":
            try:
                if not arg:
                    show_sessions(sessions, display)
                elif not sessions.pending or save_session():
                    active = sessions.restore(arg, agent, config)
                    display.banner(active, config.models[active].model, agent.cwd)
                    display.replay(sessions)
            except SessionError as exc:
                display.error(exc)
        elif word == "setup":
            try:
                if result := wizard(path):
                    config, active = result
                    save_session()
            except (OSError, ConfigError) as exc:
                display.error(exc)
        elif word == "model":
            if not arg:
                show_models(config, active, display)
            elif arg in config.models:
                active = arg
                save_session()
                display.print(f"当前模型：{active} · {clean(config.models[active].model)}")
            else:
                display.error(f"未知模型配置 {arg}（用 /model 列出配置）。")
        elif word == "status":
            display.banner(active, config.models[active].model, agent.cwd)
            display.print(f"会话 ID：{sessions.id}")
            display.print(f"会话目录：{clean(str(agent.workspace))}")
            display.print("上下文：" + agent.context_status(config.models[active]))
            display.print(f"配置：{clean(str(path))} · 会话消息：{len(agent.history)}")
        elif word == "workspace":
            agent.cwd = agent.workspace
            save_session()
            display.print(clean(str(agent.cwd)))
        elif word == "pwd":
            display.print(clean(str(agent.cwd)))
        elif word == "cd":
            if not arg:
                display.print(clean(str(agent.cwd)))
                continue
            try:
                values = shlex.split(arg)
                if len(values) != 1:
                    raise ValueError("目录含空格时，请用引号括起路径。")
                directory = (agent.cwd / Path(values[0]).expanduser()).resolve(strict=True)
                if not directory.is_dir():
                    raise ValueError(f"不是目录：{directory}")
                agent.cwd = directory
                save_session()
                display.print(clean(str(agent.cwd)))
            except (ValueError, RuntimeError, OSError) as exc:
                display.error(exc)
        else:
            display.error(f"未知命令 /{word}（用 /help 查看）。")
