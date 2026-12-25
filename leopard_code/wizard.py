"""Interactive model setup, shared by the installer, CLI and chat screen."""
from __future__ import annotations

import getpass
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import replace
from http.client import HTTPException
from pathlib import Path
from uuid import uuid4

from . import TRUST_NOTICE, api
from .config import DEFAULTS, Config, ConfigError, Profile, key_path, load, make_profile, save, validate_name
from .terminal_text import clean, single
from .types import Turn

PROVIDERS = [
    ("本地模型 · Ollama / LM Studio / vLLM", "local", "chat", "http://127.0.0.1:11434/v1"),
    ("OpenAI 兼容 · Chat Completions", "chat", "chat", DEFAULTS["chat"][0]),
    ("OpenAI Responses", "openai", "responses", DEFAULTS["responses"][0]),
    ("Anthropic Messages", "claude", "anthropic", DEFAULTS["anthropic"][0]),
    ("Gemini GenerateContent", "gemini", "gemini", DEFAULTS["gemini"][0]),
]


def ask(label: str, default: str = "") -> str:
    hint = f" [{default}]" if default else ""
    while True:
        value = input(f"  {label}{hint}：").strip() or default
        if value == "/quit":
            raise EOFError
        if value:
            return value
        print("  请输入一个值。")


def choice(label: str, default: int, count: int) -> int:
    while True:
        text = ask(label, str(default))
        if text in map(str, range(1, count + 1)):
            return int(text)
        print(f"  请输入 1 到 {count} 之间的序号。")


def yes(label: str, default=True) -> bool:
    while True:
        text = ask(label + " (y/n)", "y" if default else "n").casefold()
        if text in {"yes", "y", "是"}:
            return True
        if text in {"no", "n", "否"}:
            return False
        print("  请输入 y 或 n。")


def list_models(profile: Profile) -> list[str]:
    headers = api.request_headers(profile, stream=False)
    req = urllib.request.Request(profile.base_url + "/models", headers=headers)
    try:
        with urllib.request.build_opener(api.NoRedirect).open(req, timeout=5) as response:
            data = json.loads(response.read(4 * 1024 * 1024))
    except urllib.error.HTTPError as exc:
        exc.close()
        print(f"  模型列表请求返回 HTTP {exc.code}。")
        return []
    except (OSError, ValueError, HTTPException):
        return []
    if isinstance(data, dict):
        data = data.get("data", data.get("models"))
    names = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                methods = item.get("supportedGenerationMethods")
                if profile.api == "gemini" and isinstance(methods, list) and "generateContent" not in methods:
                    continue
                item = item.get("id") or item.get("name") or item.get("model")
            if isinstance(item, str) and item and single(item) == item:
                names.append(item.removeprefix("models/") if profile.api == "gemini" else item)
    return list(dict.fromkeys(names))


def select_model(profile: Profile) -> str:
    print("\n  正在读取可用模型…", flush=True)
    names = list_models(profile)
    if not names:
        print("  未获取到模型列表，仍可手动填写。")
    for pos in range(0, len(names), 10):
        for i, name in enumerate(names[pos:pos + 10], pos + 1):
            print(f"  {i:>2}  {name}")
        more = pos + 10 < len(names)
        text = ask("输入序号或模型 ID" + ("，n 查看更多" if more else ""), str(pos + 1))
        if more and text.lower() == "n":
            continue
        if text.isascii() and text.isdigit() and len(text) < 8 and 1 <= int(text) <= len(names):
            return names[int(text) - 1]
        return text
    return ask("模型 ID")


def authenticate(profile: Profile, local: bool) -> Profile:
    print("\n  1  免密    2  输入 API Key（隐藏输入，本机保存）    3  环境变量")
    endpoint, env = DEFAULTS[profile.api]
    known_env = profile.base_url == endpoint and os.getenv(env)
    method = choice("认证方式", 1 if local else (3 if known_env else 2), 3)
    if method == 1:
        return profile
    if method == 3:
        while True:
            name = ask("密钥环境变量名", env)
            try:
                result = make_profile(profile.api, profile.model, profile.base_url, name)
                result.key()
                return result
            except ConfigError as exc:
                print("  " + str(exc))
    if not sys.stdin.isatty():
        raise ConfigError("隐藏输入需要交互终端；也可选择环境变量。")
    while True:
        secret = getpass.getpass("  API Key：").strip()
        if secret == "/quit":
            raise EOFError
        if secret and secret.isascii() and secret.isprintable() and " " not in secret:
            break
        print("  请填写有效的 API Key。")
    key_id = uuid4().hex
    target = key_path(key_id)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
        f.write(secret)
    return replace(profile, key_id=key_id)


def wizard(path: Path) -> tuple[Config, str] | None:
    print("\n  ◆ Leopard Code  ·  模型配置向导")
    print("  " + TRUST_NOTICE)
    print("  回车接受方括号中的默认值，输入 /quit 取消。\n")
    cfg = load(path) if path.exists() else Config("", {})
    profile = None
    saved = False
    try:
        for i, (title, *_) in enumerate(PROVIDERS, 1):
            print(f"  {i}  {title}")
        selected = choice("选择服务", 1, len(PROVIDERS))
        _, alias, wire, base = PROVIDERS[selected - 1]
        while True:
            url = ask("API 根地址", base).rstrip("/")
            for suffix in ("/chat/completions", "/responses", "/messages", "/models"):
                if url.endswith(suffix):
                    url = url.removesuffix(suffix)
                    break
            try:
                endpoint = make_profile(wire, "setup", url, "")
                print(f"  使用根地址：{clean(url)}")
                break
            except ConfigError as exc:
                print("  " + str(exc))
        profile = authenticate(endpoint, selected == 1)
        while True:
            try:
                model = select_model(profile)
                profile = make_profile(wire, model, url, profile.key_env, key_id=profile.key_id)
                break
            except ConfigError as exc:
                print("  " + str(exc))
        suggested, number = alias, 2
        while suggested in cfg.models:
            suggested = f"{alias}-{number}"
            number += 1
        while True:
            name = ask("配置名称", suggested)
            try:
                validate_name(name)
            except ConfigError as exc:
                print("  " + str(exc))
                continue
            if name not in cfg.models or yes(f"替换已有配置 {name}？", False):
                break
        default = not cfg.models or name == cfg.default or yes("设为默认模型？")
        if yes("发送一条简短消息测试连接？"):
            while True:
                try:
                    api.generate(replace(profile, timeout=15), name, "Connectivity check.",
                                 [Turn("user", "Reply OK.")], lambda _: None, tools=False)
                    print("  ✓ 连接正常")
                    break
                except (api.ApiError, HTTPException) as exc:
                    print(f"  连接测试失败：{single(str(exc))}")
                    if profile.stream and yes("关闭流式响应再试一次？", False):
                        profile = replace(profile, stream=False)
                        continue
                    if not yes("仍然保存此配置？", False):
                        raise EOFError
                    break
        cfg.models[name] = profile
        if default:
            cfg.default = name
        save(path, cfg)
        saved = True
        print(f"\n  ✓ 已保存 {name} · {single(profile.model)}  |  默认：{cfg.default}")
        print("  启动：leopard-code" + ("" if default else f" -m {name}"))
        return cfg, name
    except (EOFError, KeyboardInterrupt):
        print("\n  已取消，原配置未更改。")
        return None
    finally:
        if not saved and profile and profile.key_id:
            key_path(profile.key_id).unlink(missing_ok=True)
