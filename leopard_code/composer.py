"""Subset of the Codex CLI slash-command parser and catalog.

Adapted from codex-rs/tui/src/{slash_command.rs,bottom_pane/prompt_args.rs,
bottom_pane/chat_composer/slash_input.rs}; Copyright 2025 OpenAI.
Ported to Python and simplified for Leopard Code under Apache-2.0.
"""

SLASH = {
    "model": "查看或切换模型",
    "setup": "打开模型配置向导",
    "paste": "从剪贴板添加图片 · Ctrl+V",
    "new": "新建会话和工作目录，保留屏幕内容",
    "resume": "查找并继续之前的会话",
    "status": "显示当前模型、目录和配置文件",
    "cd": "切换工作目录",
    "pwd": "显示工作目录",
    "workspace": "回到本会话的独立目录",
    "quit": "退出 Leopard Code",
    "clear": "清屏并新建会话和工作目录",
    "help": "查看交互帮助",
}
ALIASES = {"exit": "quit", "cwd": "pwd", "models": "model", "sessions": "resume", "?": "help"}
INLINE = {"model", "cd", "resume"}


def parse_slash_name(line: str) -> tuple[str, str, int] | None:
    """Return the command, left-trimmed arguments and their character offset."""
    if not line.startswith("/"):
        return None
    stripped = line[1:]
    name_end = len(stripped)
    for index, ch in enumerate(stripped):
        if ch.isspace():
            name_end = index
            break
    if not name_end:
        return None
    name = stripped[:name_end]
    tail = stripped[name_end:]
    rest = tail.lstrip()
    return name, rest, 1 + name_end + len(tail) - len(rest)


def parse_command(line: str) -> tuple[str, str] | None:
    """Allow a leading space or absolute path to bypass command dispatch."""
    if (parsed := parse_slash_name(line)) is None or "/" in parsed[0]:
        return None
    name, rest, _ = parsed
    return ALIASES.get(name, name), rest.rstrip()
