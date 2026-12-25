from __future__ import annotations

import json
import os
import re
import tempfile
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlsplit


class ConfigError(Exception):
    pass


DEFAULTS = {
    "chat": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "responses": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "anthropic": ("https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta", "GEMINI_API_KEY"),
}
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*\Z")
ENV = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*\Z")


def key_path(key_id: str) -> Path:
    if not isinstance(key_id, str) or not re.fullmatch("[0-9a-f]{32}", key_id):
        raise ConfigError("本地密钥标识无效。")
    root = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
    return root / "leopard-code" / "keys" / key_id


@dataclass(frozen=True)
class Profile:
    api: str
    model: str
    base_url: str
    key_env: str
    stream: bool = True
    max_tokens: int | None = None
    effort: str | None = None
    timeout: float = 120
    key_id: str | None = None

    def key(self) -> str:
        if self.key_id:
            try:
                value = key_path(self.key_id).read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                value = ""
            if not value:
                raise ConfigError("无法读取本地密钥，请运行 leopard-code setup 重新配置。")
            return value
        if not self.key_env:
            return ""
        value = os.getenv(self.key_env, "").strip()
        if not value:
            raise ConfigError(f"缺少环境变量 {self.key_env}；请设置它，或用 /model 切换配置。")
        return value


@dataclass
class Config:
    default: str
    models: dict[str, Profile]
    instructions: str = ""
    workspace_root: str = "~/Documents/LeopardCode"


def config_path(override: str | None = None) -> Path:
    if raw := override or os.getenv("LEOPARD_CODE_CONFIG"):
        return Path(raw).expanduser().resolve()
    root = Path(os.getenv("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return root / "leopard-code" / "config.toml"


def make_profile(
    api: str, model: str, base_url: str | None = None, key_env: str | None = None,
    stream: bool = True, max_tokens: int | None = None,
    effort: str | None = None, timeout: float = 120, key_id: str | None = None,
) -> Profile:
    if not isinstance(api, str) or api not in DEFAULTS:
        raise ConfigError("api 必须是 chat、responses、anthropic 或 gemini。")
    if not isinstance(model, str) or not model.strip() or any(ord(c) < 32 for c in model):
        raise ConfigError("model 必须是服务商提供的模型 ID。")
    base, env = DEFAULTS[api]
    url = base if base_url is None else base_url
    if key_id is not None:
        key_path(key_id)
        if key_env:
            raise ConfigError("不能同时使用本地密钥和环境变量。")
        env = ""
    elif key_env is not None:
        env = key_env
    if not isinstance(url, str):
        raise ConfigError("base_url 必须是服务的 HTTP(S) API 根地址。")
    try:
        parsed = urlsplit(url)
        _ = parsed.port
        valid = (parsed.scheme in {"http", "https"} and parsed.hostname
                 and not parsed.username and not parsed.password and not parsed.query
                 and not parsed.fragment and all(ord(c) > 32 for c in url))
    except ValueError:
        valid = False
    if not valid:
        raise ConfigError("base_url 必须是 HTTP(S) API 根地址，不能包含账号、查询参数或片段。")
    if not isinstance(env, str) or (env and not ENV.fullmatch(env)):
        raise ConfigError("key_env 必须是环境变量名；无需密钥时设为空字符串。")
    if type(stream) is not bool:
        raise ConfigError("stream 必须是布尔值。")
    if max_tokens is not None and (type(max_tokens) is not int or max_tokens <= 0):
        raise ConfigError("max_tokens 必须是正整数。")
    if effort is not None and (api not in {"chat", "responses"} or effort not in
                               ("none", "minimal", "low", "medium", "high", "xhigh")):
        raise ConfigError("effort 仅适用于 chat 和 responses；模型也必须支持所选档位。")
    if type(timeout) not in (int, float) or not 1 <= timeout <= 3600:
        raise ConfigError("timeout 必须是 1–3600 秒。")
    return Profile(api, model.strip(), url.rstrip("/"), env, stream, max_tokens, effort, timeout, key_id)


def presets() -> Config:
    return Config("openai", {
        "openai": make_profile("responses", "gpt-5-mini"),
        "claude": make_profile("anthropic", "claude-sonnet-4-6"),
        "gemini": make_profile("gemini", "gemini-2.5-flash"),
        "ollama": make_profile("chat", "qwen3:8b", "http://127.0.0.1:11434/v1", ""),
    })


def validate_name(name: str) -> None:
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ConfigError("配置名须以字母或数字开头，可包含 . _ -。")


def load(path: Path) -> Config:
    if not path.exists():
        return presets()
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
        unknown = set(data) - {"default", "models", "instructions", "workspace_root"}
        if unknown:
            raise ConfigError(f"不认识的设置：{', '.join(sorted(unknown))}")
        raw = data.get("models")
        if not isinstance(raw, dict) or not raw:
            raise ConfigError("至少需要一个 [models.名称] 配置。")
        profiles = {}
        for name, entry in raw.items():
            validate_name(name)
            if not isinstance(entry, dict):
                raise ConfigError(f"{name}: 模型配置必须是 TOML 表。")
            try:
                profiles[name] = make_profile(**entry)
            except TypeError as exc:
                raise ConfigError(f"{name}: 缺少 api/model，或含有未知字段。") from exc
            except ConfigError as exc:
                raise ConfigError(f"{name}: {exc}") from exc
        default = data.get("default", next(iter(profiles)))
        if not isinstance(default, str) or default not in profiles:
            raise ConfigError(f"默认配置不存在：{default}")
        instructions = data.get("instructions", "")
        if not isinstance(instructions, str):
            raise ConfigError("instructions 必须是字符串。")
        root = data.get("workspace_root", Config.workspace_root)
        if not isinstance(root, str) or not root.strip() or not Path(root).expanduser().is_absolute():
            raise ConfigError("workspace_root 应为绝对路径或以 ~/ 开头的路径。")
        return Config(default, profiles, instructions, root)
    except (ValueError, OSError, ConfigError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def save(path: Path, config: Config) -> None:
    def literal(value: object) -> str:
        return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")

    lines = [
        "# Leopard Code — key_env 为环境变量名，key_id 为向导生成的本地密钥标识。",
        "# base_url 是 API 根地址；无需填写 /responses 或 /chat/completions。",
        f"default = {literal(config.default)}",
        f"workspace_root = {literal(config.workspace_root)}",
    ]
    if config.instructions:
        lines.append(f"instructions = {literal(config.instructions)}")
    for name, profile in config.models.items():
        lines += ["", f"[models.{literal(name)}]"]
        for key, value in asdict(profile).items():
            if value is not None:
                lines.append(f"{key} = {literal(value)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".leopard-", delete=False) as f:
            tmp = Path(f.name)
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
