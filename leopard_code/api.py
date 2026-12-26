from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from urllib.parse import quote, urlsplit

from .config import Profile
from .progress import ChatText, LatestLine
from .shell import SHELL_TOOL
from .types import Call, Turn


class ApiError(Exception):
    pass


class ContextOverflow(ApiError):
    """Provider rejected the request before producing an answer."""


def is_overflow(message: str) -> bool:
    return bool(re.search(
        r"context_length_exceeded|exceed_context_size|maximum context length|prompt is too long|"
        r"input (?:is )?too long|too many input tokens|input token count.+exceeds|"
        r"(?:exceed\w*|larger than).{0,60}context (?:length|window|size)|"
        r"context (?:window|length|size).{0,40}(?:exceed|too small)|上下文.{0,15}(?:超出|过长|超过)",
        message, re.I | re.S))


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def object_args(call: Call) -> dict:
    try:
        args = json.loads(call.arguments)
        return args if isinstance(args, dict) else {}
    except ValueError:
        return {}


def call_from(name: str, args, ident: str | None = None) -> Call:
    args = args if isinstance(args, str) else encode(args if args is not None else {})
    return Call(name, args, ident, ident) if ident else Call(name, args)


def tool_definition(api: str) -> dict:
    name, description, params = (SHELL_TOOL[k] for k in ("name", "description", "parameters"))
    if api == "anthropic":
        return {"name": name, "description": description, "input_schema": params}
    if api == "gemini":
        return {"functionDeclarations": [{"name": name, "description": description, "parametersJsonSchema": params}]}
    base = {"name": name, "description": description, "parameters": params}
    return {"type": "function", "function": base} if api == "chat" else {"type": "function", "strict": False, **base}


def content(turn: Turn, wire: str):
    if not turn.images and wire in ("chat", "responses"):
        return turn.text
    if wire == "gemini":
        parts = [{"text": turn.text}]
    else:
        parts = [{"type": "input_text" if wire == "responses" else "text", "text": turn.text}]
    for image in turn.images:
        if wire == "gemini":
            parts.append({"inlineData": {"mimeType": image.mime, "data": image.data}})
        elif wire == "anthropic":
            parts.append({"type": "image", "source": {
                "type": "base64", "media_type": image.mime, "data": image.data}})
        else:
            url = f"data:{image.mime};base64,{image.data}"
            if wire == "chat":
                parts.append({"type": "image_url", "image_url": {"url": url}})
            else:
                parts.append({"type": "input_image", "image_url": url})
    return parts


def image_turns(history: list[Turn]):
    # Tool messages must be contiguous and some providers accept only text in
    # results. Present snapshots after the whole batch, never between call IDs.
    pending = []
    for turn in history:
        if pending and turn.role != "tool":
            yield Turn("user", "Shell images: " + ", ".join(i.name for i in pending), images=pending)
            pending = []
        yield turn
        if turn.role == "tool":
            pending.extend(turn.images)
    if pending:
        yield Turn("user", "Shell images: " + ", ".join(i.name for i in pending), images=pending)


def chat_messages(history: list[Turn], origin: str) -> list:
    output = []
    for turn in image_turns(history):
        if turn.role == "assistant" and turn.origin == origin:
            output.append(turn.native)
        elif turn.role == "assistant" and turn.calls:
            output.append({"role": "assistant", "content": turn.text or None, "tool_calls": [
                {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.arguments}}
                for call in turn.calls
            ]})
        elif turn.role == "tool":
            output.append({"role": "tool", "tool_call_id": turn.result_for.id, "content": turn.text})
        else:
            output.append({"role": turn.role, "content": content(turn, "chat")})
    return output


def response_items(history: list[Turn], origin: str) -> list:
    output = []
    for turn in image_turns(history):
        if turn.role == "assistant" and turn.origin == origin:
            output.extend(turn.native)
        elif turn.role == "assistant":
            if turn.text:
                output.append({"role": "assistant", "content": turn.text})
            output.extend({"type": "function_call", "name": c.name, "arguments": c.arguments, "call_id": c.id}
                          for c in turn.calls)
        elif turn.role == "tool":
            output.append({"type": "function_call_output", "call_id": turn.result_for.id, "output": turn.text})
        else:
            output.append({"role": "user", "content": content(turn, "responses")})
    return output


def block_messages(history: list[Turn], origin: str, gemini: bool) -> list:
    output = []
    provider_calls = set()
    for turn in image_turns(history):
        if turn.role == "assistant":
            role = "model" if gemini else "assistant"
            if turn.origin == origin:
                blocks = turn.native
                provider_calls.update(c.id for c in turn.calls if c.provider_id)
            elif gemini:
                blocks = ([{"text": turn.text}] if turn.text else []) + [
                    {"functionCall": {"name": c.name, "args": object_args(c)}} for c in turn.calls
                ]
            else:
                blocks = ([{"type": "text", "text": turn.text}] if turn.text else []) + [
                    {"type": "tool_use", "id": c.id, "name": c.name, "input": object_args(c)} for c in turn.calls
                ]
        else:
            role = "user"
            if turn.role != "tool":
                blocks = content(turn, "gemini" if gemini else "anthropic")
            else:
                call = turn.result_for
                if gemini:
                    block = {"name": call.name, "response": json.loads(turn.text)}
                    if call.id in provider_calls:
                        block["id"] = call.provider_id
                    blocks = [{"functionResponse": block}]
                else:
                    blocks = [{"type": "tool_result", "tool_use_id": call.id, "content": turn.text}]
                    if "error" in json.loads(turn.text):
                        blocks[0]["is_error"] = True
        key = "parts" if gemini else "content"
        if blocks:
            if output and output[-1]["role"] == role:
                output[-1][key] = output[-1][key] + blocks
            else:
                output.append({"role": role, key: blocks})
    return output


def request_headers(profile: Profile, *, stream: bool) -> dict:
    api = profile.api
    key = profile.key()
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream" if stream else "application/json",
               "User-Agent": "Leopard-Code/1.0"}
    if key:
        if api == "anthropic":
            headers["x-api-key"] = key
        elif api == "gemini":
            headers["x-goog-api-key"] = key
        else:
            headers["Authorization"] = f"Bearer {key}"
    if api == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
    return headers


def request_spec(profile: Profile, origin: str, system: str, history: list[Turn], tools: bool) -> tuple:
    api = profile.api
    headers = request_headers(profile, stream=profile.stream)
    if api == "gemini":
        method = "streamGenerateContent?alt=sse" if profile.stream else "generateContent"
        model = profile.model.removeprefix("models/")
        url = f"{profile.base_url}/models/{quote(model, safe='')}:{method}"
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": block_messages(history, origin, True)}
        if profile.max_tokens is not None:
            body["generationConfig"] = {"maxOutputTokens": profile.max_tokens}
    else:
        body = {"model": profile.model, "stream": profile.stream}
        if api == "chat":
            url = profile.base_url + "/chat/completions"
            body["messages"] = [{"role": "system", "content": system}] + chat_messages(history, origin)
            if profile.max_tokens is not None:
                cap = "max_completion_tokens" if urlsplit(profile.base_url).hostname == "api.openai.com" else "max_tokens"
                body[cap] = profile.max_tokens
            if profile.effort is not None:
                body["reasoning_effort"] = profile.effort
        elif api == "responses":
            url = profile.base_url + "/responses"
            body.update(instructions=system, input=response_items(history, origin), store=False)
            if urlsplit(profile.base_url).hostname == "api.openai.com":
                body["include"] = ["reasoning.encrypted_content"]
            if profile.effort:
                body["reasoning"] = {"effort": profile.effort}
            if profile.max_tokens is not None:
                body["max_output_tokens"] = profile.max_tokens
        else:
            url = profile.base_url + "/messages"
            body.update(system=system, messages=block_messages(history, origin, False),
                        max_tokens=profile.max_tokens or 8192)
    if tools:
        body["tools"] = [tool_definition(api)]
    return url, headers, body, profile.key()


def sse(response):
    event = ""
    lines = []
    for raw in response:
        line = raw.decode("utf-8").rstrip("\r\n")
        if not line:
            if lines:
                value = "\n".join(lines)
                yield event, None if value == "[DONE]" else json.loads(value)
            event, lines = "", []
            continue
        key, sep, value = line.partition(":")
        if not sep:
            continue
        value = value.removeprefix(" ")
        if key == "data":
            lines.append(value)
        elif key == "event":
            event = value
    if lines:
        value = "\n".join(lines)
        yield event, None if value == "[DONE]" else json.loads(value)


def api_message(value) -> str:
    if isinstance(value, dict):
        error = value.get("error") or value.get("message") or value.get("incomplete_details") or value
        if isinstance(error, dict):
            detail = str(error.get("message") or error.get("reason") or error.get("type") or encode(error))
            code = error.get("code") or error.get("type")
            if code and is_overflow(str(code)):
                return f"{code}: {detail}"[:800]
            return detail[:800]
        return str(error)[:800]
    return str(value)[:800]


def check_finish(reason: str | None) -> None:
    if reason in {"length", "max_tokens", "MAX_TOKENS", "model_context_window_exceeded"}:
        raise ApiError("模型输出达到限制。可调大配置的 max_tokens，或把任务拆小。")
    if reason in {"content_filter", "refusal", "SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT",
                  "SPII", "MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL", "IMAGE_SAFETY",
                  "PAUSE_TURN", "pause_turn"}:
        raise ApiError(f"服务结束响应：{reason}")


def chat_turn(message: dict, origin: str, reason: str | None) -> Turn:
    check_finish(reason)
    native = {"role": "assistant", "content": message.get("content")}
    calls = []
    for item in message.get("tool_calls") or []:
        function = item["function"]
        call = call_from(function["name"], function.get("arguments"), item.get("id"))
        calls.append(call)
        native.setdefault("tool_calls", []).append({"id": call.id, "type": "function", "function": {
            "name": call.name, "arguments": call.arguments,
        }})
        if "extra_content" in item:
            native["tool_calls"][-1]["extra_content"] = item["extra_content"]
    for k in ("reasoning_content", "reasoning", "reasoning_details"):
        if k in message and message[k] is not None:
            native[k] = message[k]
    return Turn("assistant", message.get("content") or message.get("refusal") or "", calls, native=native, origin=origin)


def responses_turn(response: dict, origin: str) -> Turn:
    status = response.get("status", "completed")
    if status != "completed":
        check_finish((response.get("incomplete_details") or {}).get("reason"))
        raise ApiError(f"Responses 返回 {status}：{api_message(response)}")
    parts = response.get("output") or []
    words, calls = [], []
    for part in parts:
        if part["type"] == "message":
            words += [c.get("text", c.get("refusal", "")) for c in part.get("content", [])
                      if c.get("type") in {"output_text", "refusal"}]
        elif part["type"] == "function_call":
            calls.append(call_from(part["name"], part.get("arguments"), part["call_id"]))
    return Turn("assistant", "".join(words), calls, native=parts, origin=origin)


def anthropic_turn(blocks: list, origin: str, reason: str | None) -> Turn:
    check_finish(reason)
    words = [part["text"] for part in blocks if part["type"] == "text"]
    calls = [call_from(part["name"], part.get("input"), part["id"]) for part in blocks if part["type"] == "tool_use"]
    return Turn("assistant", "".join(words), calls, native=blocks, origin=origin)


def gemini_turn(parts: list, origin: str, reason: str | None) -> Turn:
    if reason and reason not in {"STOP", "FINISH_REASON_UNSPECIFIED"}:
        check_finish(reason)
        raise ApiError(f"Gemini 结束响应：{reason}")
    words = [p.get("text", "") for p in parts if not p.get("thought")]
    calls = [call_from(f["name"], f.get("args"), f.get("id"))
             for p in parts if (f := p.get("functionCall"))]
    return Turn("assistant", "".join(words), calls, native=parts, origin=origin)


def decode_nonstream(api: str, data: dict, origin: str) -> Turn:
    if data.get("error") is not None:
        raise ApiError(api_message(data))
    if api == "chat":
        choice = data["choices"][0]
        return chat_turn(choice["message"], origin, choice.get("finish_reason"))
    if api == "responses":
        return responses_turn(data, origin)
    if api == "anthropic":
        return anthropic_turn(data["content"], origin, data.get("stop_reason"))
    if not data.get("candidates"):
        raise ApiError(f"Gemini 未返回内容：{api_message(data.get('promptFeedback') or data)}")
    candidate = data["candidates"][0]
    return gemini_turn((candidate.get("content") or {}).get("parts", []), origin, candidate.get("finishReason"))


def decode_stream(api: str, events, origin: str, emit, preview: LatestLine) -> Turn:
    if api == "chat":
        message, calls, reason, ended = {}, {}, None, False
        for event, data in events:
            if data is None:
                break
            if data.get("error") or event == "error":
                raise ApiError(api_message(data))
            for choice in data.get("choices") or []:
                if choice.get("index", 0) != 0:
                    continue
                delta = choice.get("delta") or {}
                preview.chat(delta)
                for key in ("content", "refusal", "reasoning_content", "reasoning"):
                    if isinstance(delta.get(key), str):
                        message[key] = message.get(key, "") + delta[key]
                        if key in {"content", "refusal"}:
                            emit(delta[key])
                if delta.get("reasoning_details"):
                    message.setdefault("reasoning_details", []).extend(delta["reasoning_details"])
                for item in delta.get("tool_calls") or []:
                    slot = calls.setdefault(item.get("index", 0), {"function": {"name": "", "arguments": ""}})
                    if item.get("id"):
                        slot["id"] = item["id"]
                    for k, v in (item.get("function") or {}).items():
                        if k in ("name", "arguments") and v is not None:
                            slot["function"][k] += v
                    if "extra_content" in item:
                        slot["extra_content"] = item["extra_content"]
                if choice.get("finish_reason") is not None:
                    reason, ended = choice["finish_reason"], True
        if ended:
            message["tool_calls"] = [calls[i] for i in sorted(calls)]
            return chat_turn(message, origin, reason)
    elif api == "responses":
        for event, data in events:
            if data is None:
                break
            kind = data.get("type") or event
            if kind in {"response.output_text.delta", "response.refusal.delta"}:
                emit(data["delta"])
            elif kind == "response.reasoning_summary_part.added":
                preview.raw = ""
            elif kind == "response.reasoning_summary_text.delta":
                preview(data.get("delta"))
            elif kind == "response.reasoning_summary_text.done":
                preview.raw = ""
                preview(data.get("text"))
            elif kind in {"response.completed", "response.incomplete", "response.failed"}:
                return responses_turn(data["response"], origin)
            elif kind == "error" or data.get("error"):
                raise ApiError(api_message(data))
    elif api == "anthropic":
        blocks, inputs, reason = {}, {}, None
        for event, data in events:
            if data is None:
                break
            kind = data.get("type") or event
            if kind == "error" or data.get("error"):
                raise ApiError(api_message(data))
            if kind == "content_block_start":
                i = data["index"]
                blocks[i] = data["content_block"].copy()
                if blocks[i].get("type") == "thinking":
                    preview.raw = ""
                    preview(blocks[i].get("thinking"))
                if blocks[i].get("text"):
                    emit(blocks[i]["text"])
            elif kind == "content_block_delta":
                i, delta = data["index"], data["delta"]
                dtype = delta["type"]
                if dtype == "input_json_delta":
                    inputs[i] = inputs.get(i, "") + delta["partial_json"]
                else:
                    field = {"text_delta": "text", "thinking_delta": "thinking", "signature_delta": "signature"}.get(dtype)
                    if field and isinstance(delta.get(field), str):
                        blocks[i][field] = blocks[i].get(field, "") + delta[field]
                        if field == "text":
                            emit(delta[field])
                        elif field == "thinking":
                            preview(delta[field])
            elif kind == "content_block_stop" and data["index"] in inputs:
                i = data["index"]
                blocks[i]["input"] = json.loads(inputs[i])
            elif kind == "message_delta":
                reason = data["delta"].get("stop_reason") or reason
            elif kind == "message_stop":
                return anthropic_turn([blocks[i] for i in sorted(blocks)], origin, reason)
    else:
        parts, reason = [], None
        for event, data in events:
            if data is None:
                break
            if data.get("error") or event == "error":
                raise ApiError(api_message(data))
            if (data.get("promptFeedback") or {}).get("blockReason") and not data.get("candidates"):
                raise ApiError(f"Gemini 拒绝了输入：{api_message(data['promptFeedback'])}")
            for candidate in data.get("candidates") or []:
                if candidate.get("index", 0) != 0:
                    continue
                for part in (candidate.get("content") or {}).get("parts", []):
                    if part.get("thought"):
                        preview(part.get("text"))
                    elif part.get("text"):
                        emit(part["text"])
                    if parts and set(part) == {"text"} and set(parts[-1]) == {"text"}:
                        parts[-1] = {"text": parts[-1]["text"] + part["text"]}
                    else:
                        parts.append(part)
                reason = candidate.get("finishReason") or reason
        if reason:
            return gemini_turn(parts, origin, reason)
    raise ApiError("API 流在收到完整响应前断开。未执行这次响应里的任何工具。")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def generate(profile: Profile, origin: str, system: str, history: list[Turn], emit, *,
             tools: bool = True, on_preview=None) -> Turn:
    url, headers, body, key = request_spec(profile, origin, system, history, tools)
    req = urllib.request.Request(url, encode(body).encode(), headers, method="POST")
    opener = urllib.request.build_opener(NoRedirect)
    emitted = False
    preview = LatestLine(on_preview)

    def push(text):
        nonlocal emitted
        if text:
            emitted = True
            preview.done = True
            emit(text)

    def scrub(message: str) -> str:
        if key:
            message = message.replace(key, "[API key]")
        if any(t.images for t in history):
            message = re.sub(r"data:image/[^\s\"']+|[A-Za-z0-9+/]{100,}={0,2}", "[图片]", message)
            if re.search(r"image|multimodal|vision|图片|多模态", message, re.I):
                message += "。请确认模型支持图片输入，并检查图片格式和大小。"
        return message

    chat = ChatText(push, preview) if profile.api == "chat" else None
    try:
        with opener.open(req, timeout=profile.timeout) as response:
            content_type = response.headers.get("Content-Type", "").lower()
            streamed = "text/event-stream" in content_type or (profile.stream and "json" not in content_type)
            if streamed:
                turn = decode_stream(profile.api, sse(response), origin, chat.feed if chat else push, preview)
            else:
                turn = decode_nonstream(profile.api, json.load(response), origin)
            preview.complete(profile.api, turn.native)
            if chat:
                if not streamed:
                    chat.feed(turn.text)
                turn.text = chat.finish()
            if not turn.text.strip() and not turn.calls:
                raise ApiError("模型未返回文本或工具调用。")
            if not emitted and turn.text:
                push(turn.text)
            return turn
    except urllib.error.HTTPError as exc:
        with exc:
            raw = exc.read(4096).decode("utf-8", "replace")
        try:
            detail = api_message(json.loads(raw))
        except ValueError:
            detail = raw.strip()[:600]
        if 300 <= exc.code < 400:
            detail = "API 地址发生跳转，请把 base_url 改成目标 API 根地址。"
        failure = ContextOverflow if not emitted and is_overflow(raw) else ApiError
        raise failure(scrub(f"HTTP {exc.code}：{detail or exc.reason}")) from None
    except ApiError as exc:
        failure = ContextOverflow if not emitted and is_overflow(str(exc)) else ApiError
        raise failure(scrub(str(exc))) from None
    except (OSError, urllib.error.URLError) as exc:
        raise ApiError(scrub(f"API 连接失败：{exc}")) from None
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ApiError(scrub(f"API 响应不符合 {profile.api} 格式：{exc}")) from None
