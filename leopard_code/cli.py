from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from . import TRUST_NOTICE, __version__, api
from .agent import Agent, AgentError, new_workspace
from .capacity import discover
from .config import (
    DEFAULTS, ConfigError, config_path, load, make_profile, presets, save, validate_name,
)
from .images import prompt_turn
from .sessions import SessionError, Sessions
from .tui import Display, clean, interactive, show_models, show_sessions
from .types import Turn
from .wizard import wizard


def nonnegative(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("必须是非负整数")
    return number


OPTIONS_WITH_VALUES = {"--config", "-m", "--model", "-C", "--cd", "--max-steps", "--shell-timeout", "-i", "--image"}
COMMANDS = {"chat", "exec", "e", "models", "config", "doctor", "sessions", "resume", "setup"}


def global_options(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument("--config", help="使用指定 TOML 配置")
    parser.add_argument("-m", "--model", help="使用指定模型配置名")
    parser.add_argument("-C", "--cd", help="本次启动时直接进入已有项目目录")
    parser.add_argument("--max-steps", type=nonnegative, help="单次任务最大模型调用轮数（默认 0，不限轮数）")
    parser.add_argument("--shell-timeout", type=nonnegative, help="默认 Bash 超时秒数（默认 300；0 不限）")
    parser.add_argument("--no-color", action="store_true", help="关闭彩色输出")
    return parser


def parse_args(argv: list[str]) -> argparse.Namespace:
    common = global_options(argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS))
    root = argparse.ArgumentParser(
        prog="leopard-code", parents=[common], allow_abbrev=False,
        usage="%(prog)s [选项] [提示词]\n       %(prog)s [选项] 命令 [参数]",
        description="Leopard Code：在终端里与可调用 Bash 的 AI 模型协作。",
        epilog=TRUST_NOTICE,
    )
    root.add_argument("-V", "--version", action="version", version=f"Leopard Code {__version__}")
    root.add_argument("-i", "--image", action="append", default=[], metavar="PATH", help="附加图片，可多次使用")
    subs = root.add_subparsers(dest="action", title="命令")
    chat = subs.add_parser("chat", parents=[common], allow_abbrev=False, help="进入交互界面（默认）")
    chat.add_argument("prompt", nargs="*", help="可选初始提示词")
    subs.add_parser("sessions", parents=[common], allow_abbrev=False, help="按更新时间列出已保存的会话")
    resume = subs.add_parser("resume", parents=[common], allow_abbrev=False, help="按 ID 继续会话（默认最近一次）")
    resume.add_argument("--last", action="store_true", help="继续最近一次会话")
    resume.add_argument("prompt", nargs="*", metavar="ID或消息", help="会话 ID 和可选消息；--last 后可直接写消息")
    run = subs.add_parser("exec", aliases=["e"], parents=[common], allow_abbrev=False, help="运行一次任务")
    run.add_argument("-q", "--quiet", action="store_true", help="只输出最终回复和错误")
    run.add_argument("prompt", nargs="*", help="提示词；- 从标准输入读取")
    for command in (chat, resume, run):
        command.add_argument("-i", "--image", dest="attachments", action="append", default=[],
                             metavar="PATH", help="附加图片，可多次使用")
    subs.add_parser("models", parents=[common], allow_abbrev=False, help="列出模型配置")
    subs.add_parser("setup", parents=[common], allow_abbrev=False, help="打开模型配置向导")
    doctor = subs.add_parser("doctor", parents=[common], allow_abbrev=False, help="检查安装和模型配置")
    doctor.add_argument("--live", action="store_true", help="实际向选中的模型发送一条测试请求")
    cfg = subs.add_parser("config", parents=[common], allow_abbrev=False, help="管理 TOML 配置")
    cs = cfg.add_subparsers(dest="config_action", required=True, title="配置命令")
    cs.add_parser("path", help="显示配置文件路径")
    cs.add_parser("init", help="创建配置模板")
    cs.add_parser("wizard", aliases=["setup"], help="打开模型配置向导")
    workspace = cs.add_parser("workspace", help="显示或设置会话总目录")
    workspace.add_argument("directory", nargs="?", help="新会话的父目录")
    window = cs.add_parser("context", help="查询模型 API 报告的上下文窗口")
    window.add_argument("name", nargs="?", help="模型配置名，省略时使用默认模型")
    choose = cs.add_parser("use", help="设置默认模型")
    choose.add_argument("name")
    add = cs.add_parser("add", help="添加模型配置")
    add.add_argument("name")
    add.add_argument("--api", choices=tuple(DEFAULTS), required=True)
    add.add_argument("--model", required=True, help="服务端真正使用的模型 ID")
    add.add_argument("--base-url", help="API 根地址，例如 http://localhost:11434/v1")
    key = add.add_mutually_exclusive_group()
    key.add_argument("--key-env", help="读取 API 密钥的环境变量名")
    key.add_argument("--no-key", action="store_true", help="服务无需 API 密钥")
    add.add_argument("--stream", action=argparse.BooleanOptionalAction, default=True)
    add.add_argument("--max-tokens", type=int)
    add.add_argument("--effort", choices=("none", "minimal", "low", "medium", "high", "xhigh"))
    add.add_argument("--timeout", type=float, default=120, help="API 读取超时秒数（默认 120）")
    add.add_argument("--default", action="store_true", help="设置为默认模型")
    add.add_argument("--replace", action="store_true", help="覆盖同名配置")
    remove = cs.add_parser("remove", help="删除模型配置")
    remove.add_argument("name")

    for cfg_parser in (choose, add, remove, workspace, window, *[cs.choices[x] for x in ("path", "init", "wizard")]):
        cfg_parser.add_argument("--config", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    argv = list(argv)
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg in {"--help", "-h", "-V", "--version"}:
            break
        if arg == "--" or arg == "-" or not arg.startswith("-"):
            if arg not in COMMANDS:
                argv.insert(idx, "chat")
            break
        idx += 2 if arg in OPTIONS_WITH_VALUES else 1
    args = root.parse_args(argv)
    args.image.extend(getattr(args, "attachments", []))
    if args.action is None:
        args.action, args.prompt = "chat", []
    return args


def config_command(args, path: Path) -> int:
    action = args.config_action
    if action == "path":
        print(path)
        return 0
    if action == "init":
        if path.exists():
            print(f"已存在：{path}")
        else:
            save(path, presets())
            print(f"已创建：{path}")
        return 0
    cfg = load(path)
    if action == "workspace":
        if args.directory is not None:
            root = Path(args.directory).expanduser().resolve()
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            cfg.workspace_root = str(root)
            save(path, cfg)
        print(Path(cfg.workspace_root).expanduser())
        return 0
    name = args.name or cfg.default
    validate_name(name)
    if action == "add":
        if name in cfg.models and not args.replace:
            raise ConfigError(f"模型配置 {name} 已存在；用 --replace 明确覆盖。")
        cfg.models[name] = make_profile(args.api, args.model, args.base_url,
                                        "" if args.no_key else args.key_env, args.stream,
                                        args.max_tokens, args.effort, args.timeout)
        if args.default:
            cfg.default = name
    else:
        if name not in cfg.models:
            raise ConfigError(f"未知模型配置：{name}")
        if action == "context":
            cfg.models[name].key()
            size = discover(cfg.models[name])
            print(f"{name} · " + (f"{size:,} tokens" if size else "未获取到 API 窗口容量"))
            return 0
        if action == "use":
            cfg.default = name
        else:
            if len(cfg.models) == 1:
                raise ConfigError("至少要保留一个模型配置。")
            del cfg.models[name]
            if cfg.default == name:
                cfg.default = next(iter(cfg.models))
    save(path, cfg)
    print(f"当前默认：{cfg.default} · {path}")
    return 0


def doctor(args, path, cfg, name) -> int:
    profile = cfg.models[name]
    bash = shutil.which("bash")
    print(f"Leopard Code {__version__} · Python {sys.version.split()[0]}")
    print(f"Bash：{bash or '未找到'}")
    print(f"配置：{path}{'' if path.exists() else '（内置模板）'}")
    print(f"会话总目录：{clean(str(Path(cfg.workspace_root).expanduser()))}")
    print(f"模型：{name} · {clean(profile.model)} · {profile.api}")
    print(f"API：{clean(profile.base_url)}")
    profile.key()
    if not bash:
        raise ConfigError("需要 Bash 在 PATH 中。")
    if args.live:
        size = discover(profile)
        print("上下文窗口：" + (f"{size:,} tokens" if size else "API 未提供"))
        api.generate(profile, name, "This is a connectivity check.", [Turn("user", "Reply OK.")],
                     lambda _: None, tools=False)
        print("API 实测通过。")
    else:
        print("本地配置检查通过。")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    display = Display(quiet=getattr(args, "quiet", False), no_color=getattr(args, "no_color", False))
    try:
        path = config_path(getattr(args, "config", None))
        if args.action == "setup" or getattr(args, "config_action", None) in {"wizard", "setup"}:
            wizard(path)
            return 0
        if args.action == "config":
            return config_command(args, path)
        cfg = load(path)
        terminal = sys.stdin.isatty() and sys.stdout.isatty()
        if (args.action == "chat" and terminal and not path.exists() and not hasattr(args, "model")
                and args.prompt != ["-"]):
            try:
                cfg.models[cfg.default].key()
            except ConfigError:
                result = wizard(path)
                if not result:
                    return 0
                cfg, _ = result
        name = getattr(args, "model", None) or cfg.default
        if name not in cfg.models:
            raise ConfigError(f"未知模型配置：{name}。用 leopard-code models 查看。")
        if args.action == "models":
            show_models(cfg, name, Display(interactive=True, no_color=getattr(args, "no_color", False)))
            return 0
        if args.action == "doctor":
            return doctor(args, path, cfg, name)

        sessions = Sessions(path)
        if args.action == "sessions":
            show_sessions(sessions, Display(interactive=True))
            return 0
        resume = args.action == "resume"
        selector = args.prompt.pop(0) if resume and not args.last and args.prompt else "last"
        prompt = " ".join(args.prompt).strip()
        images = args.image
        chat = args.action in {"chat", "resume"} and terminal and prompt != "-"
        if prompt == "-" or (not prompt and not images and not sys.stdin.isatty()):
            prompt = sys.stdin.read().strip()
        if not chat and not prompt and not images and not resume:
            raise ConfigError("请提供提示词，或用 leopard-code exec - 从标准输入读取。")
        project = Path(args.cd).expanduser().resolve(strict=True) if hasattr(args, "cd") else None
        if project is not None and not project.is_dir():
            raise ConfigError(f"不是目录：{project}")
        root = Path(cfg.workspace_root).expanduser().resolve()
        workspace = root if resume else new_workspace(root)
        agent = Agent(workspace, shell_timeout=getattr(args, "shell_timeout", 300), instructions=cfg.instructions)
        if hasattr(args, "max_steps"):
            agent.max_steps = args.max_steps
        if resume:
            name = sessions.restore(selector, agent, cfg, model=getattr(args, "model", None), cwd=project)
        elif project is not None:
            agent.cwd = project
        first = prompt_turn(prompt, project or Path.cwd(), paths=images) if prompt or images else None
        if chat:
            return interactive(cfg, name, agent, path, first, getattr(args, "no_color", False), sessions)
        if not first:
            Display(interactive=True).replay(sessions)
            return 0
        if not display.quiet:
            display.print(f"工作目录：{clean(str(agent.cwd))}")
            if sessions.notice:
                display.print(sessions.notice)
        try:
            agent.submit(first, name, cfg.models[name], display, dialogue=sessions.pending)
        finally:
            if sessions.pending:
                sessions.save(agent, name)
        return 0
    except KeyboardInterrupt:
        display.error("已中断。")
        return 130
    except (ApiError, AgentError, ConfigError, SessionError, OSError, RuntimeError, ValueError) as exc:
        display.error(exc)
        return 1
