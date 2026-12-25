"""Read the serving endpoint's context limits; never guess from model names."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.client import HTTPException
from urllib.parse import quote

from . import api
from .config import Profile, ConfigError


def capacity(info: dict) -> int | None:
    """Use reported runtime limits, not training lengths or output limits."""
    candidates = [info]
    for name in ("meta", "metadata", "limits", "capabilities", "top_provider", "config"):
        if isinstance(info.get(name), dict):
            candidates.append(info[name])
    limits = []
    for source in candidates:
        for key in ("n_ctx", "max_model_len", "context_window", "context_length",
                    "contextWindow", "contextLength", "max_context_length", "max_context_tokens",
                    "max_input_tokens", "inputTokenLimit", "input_token_limit"):
            value = source.get(key)
            if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 12:
                value = int(value)
            if type(value) is int and value > 0:
                limits.append(value)
    return min(limits) if limits else None


def match(data, model: str, detail: bool) -> int | None:
    if not isinstance(data, (dict, list)):
        return None
    if isinstance(data, dict):
        data = data.get("data", data.get("models", data))
    if isinstance(data, dict):
        records = [data]
    elif isinstance(data, list):
        records, detail = data, False
    else:
        return None
    for item in records:
        if not isinstance(item, dict):
            continue
        ids = [item.get("id"), item.get("name"), item.get("model")]
        if isinstance(item.get("aliases"), list):
            ids += item["aliases"]
        names = {x.removeprefix("models/") for x in ids if isinstance(x, str)}
        if not detail and model not in names:
            continue
        # The detail route may resolve an alias to a canonical model ID.
        value = capacity(item)
        if value:
            return value
    return None


def discover(profile: Profile) -> int | None:
    model = profile.model.removeprefix("models/") if profile.api == "gemini" else profile.model
    try:
        headers = api.request_headers(profile, stream=False)
    except ConfigError:
        return None
    opener = urllib.request.build_opener(api.NoRedirect)
    for detail in (True, False):
        suffix = "/" + quote(model, safe="") if detail else ""
        url = profile.base_url + "/models" + suffix
        req = urllib.request.Request(url, headers=headers)
        try:
            with opener.open(req, timeout=min(4, profile.timeout)) as response:
                value = match(json.load(response), model, detail)
                if value:
                    return value
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in (401, 403, 429):
                break
        except (ValueError, OSError, HTTPException):
            continue
    return None


@dataclass
class Windows:
    # Keep model metadata only for this running application; never persist keys.
    entries: dict[Profile, tuple[float, int | None]] = field(default_factory=dict)

    def get(self, profile: Profile) -> int | None:
        expiry, value = self.entries.get(profile, (0, None))
        if time.monotonic() >= expiry:
            value = discover(profile)
            self.entries[profile] = (time.monotonic() + (600 if value else 60), value)
        return value
