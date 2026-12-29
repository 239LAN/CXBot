"""模型请求协议与思考参数适配。

按模型条目的 request_format 选择请求地址、请求头、请求体与响应解析，
按 thinking_style 决定思考参数写入请求体的方式，按 thinking_levels 做档位映射。
"""

from __future__ import annotations

import json
from typing import AsyncIterator

from config import DEFAULT_THINKING_LEVELS

FORMAT_OPENAI_CHAT = "openai_chat"
FORMAT_ANTHROPIC = "anthropic_messages"
FORMAT_OPENAI_RESPONSES = "openai_responses"

STYLE_AUTO = "auto"
STYLE_OPENAI = "openai"
STYLE_EFFORT = "effort"
STYLE_ANTHROPIC = "anthropic"
STYLE_OFF = "off"

_LEVEL_ORDER = ("low", "medium", "high", "xhigh", "max")
_LEVEL_ALIASES = {"minimal": "low"}
_THINKING_LEVELS = ("low", "medium", "high", "xhigh", "max")


def resolve_style(profile) -> str:
    """解析思考参数风格；未启用思考参数或 unknown 格式时返回 off。"""
    if not profile.thinking:
        return STYLE_OFF
    style = (profile.thinking_style or STYLE_AUTO).strip().lower()
    if style != STYLE_AUTO:
        return style
    if profile.request_format == FORMAT_ANTHROPIC:
        return STYLE_ANTHROPIC
    if profile.request_format == FORMAT_OPENAI_RESPONSES:
        return STYLE_EFFORT
    return STYLE_OPENAI


def style_can_disable(profile) -> bool:
    """只有 openai 写法支持显式关闭思考。"""
    return resolve_style(profile) == STYLE_OPENAI


def model_levels(profile) -> tuple[str, ...]:
    levels = tuple(profile.thinking_levels or DEFAULT_THINKING_LEVELS)
    return levels or DEFAULT_THINKING_LEVELS


def supported_levels(profile) -> list[str]:
    """模型对外可见的档位：支持关闭的模型包含 off。"""
    levels = list(model_levels(profile))
    return ["off"] + levels if style_can_disable(profile) else levels


def clamp_effort(profile, requested: str | None) -> str:
    """把请求档位映射到模型支持的最近档位，无法判断时取模型默认档。"""
    levels = model_levels(profile)
    effort = (requested or "").strip().lower()
    effort = _LEVEL_ALIASES.get(effort, effort)
    if effort not in _LEVEL_ORDER:
        effort = (profile.thinking_default or "").strip().lower()
    if effort in levels:
        return effort
    if effort not in _LEVEL_ORDER:
        return levels[-1]
    position = _LEVEL_ORDER.index(effort)
    for level in levels:
        if _LEVEL_ORDER.index(level) >= position:
            return level
    return levels[-1]


def apply_thinking(
    profile, payload: dict, *, enabled: bool, effort: str | None
) -> None:
    """按思考参数风格把思考开关与档位写入请求体。"""
    style = resolve_style(profile)
    if style == STYLE_OFF:
        return
    levels = model_levels(profile)
    if enabled:
        chosen = clamp_effort(profile, effort)
        if style == STYLE_OPENAI:
            payload["thinking"] = {"type": "enabled"}
            payload["reasoning_effort"] = chosen
        elif style == STYLE_EFFORT:
            payload["reasoning_effort"] = chosen
        elif style == STYLE_ANTHROPIC:
            payload["thinking"] = {"type": "adaptive"}
            payload["output_config"] = {"effort": chosen}
        return
    if style == STYLE_OPENAI:
        payload["thinking"] = {"type": "disabled"}
        return
    # 不支持关闭思考的模型改用最低可用档位
    lowest = levels[0]
    if style == STYLE_EFFORT:
        payload["reasoning_effort"] = lowest
    elif style == STYLE_ANTHROPIC:
        payload["thinking"] = {"type": "adaptive"}
        payload["output_config"] = {"effort": lowest}


# ---------- OpenAI Chat Completions ----------


class OpenAIChatFormat:
    name = FORMAT_OPENAI_CHAT

    def url(self, profile, model: str) -> str:
        return f"{profile.base_url.rstrip('/')}/chat/completions"

    def headers(self, profile, user_agent: str | None) -> dict:
        headers = {
            "Authorization": f"Bearer {profile.api_key}",
            "Content-Type": "application/json",
        }
        if user_agent:
            headers["User-Agent"] = user_agent
        return headers

    def build_payload(
        self,
        profile,
        model: str,
        *,
        system: str,
        history: list[dict],
        tools: list[dict] | None,
        max_tokens: int,
        stream: bool,
        temperature: float | None,
        thinking_enabled: bool,
        reasoning_effort: str | None,
    ) -> dict:
        messages = [{"role": "system", "content": system}]
        messages.extend(history)
        payload: dict = {
            "model": model,
            "messages": messages,
            "stream": stream,
            "max_tokens": max_tokens,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if stream:
            payload["stream_options"] = {"include_usage": True}
        if tools:
            payload["tools"] = tools
        apply_thinking(
            profile,
            payload,
            enabled=thinking_enabled,
            effort=reasoning_effort,
        )
        return payload

    def parse_response(self, data: dict) -> dict:
        message = data["choices"][0]["message"]
        content = message.get("content")
        if not isinstance(content, str):
            content = ""
        reasoning = message.get("reasoning_content") or message.get("reasoning")
        finish = data["choices"][0].get("finish_reason") or ""
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return {
            "content": content,
            "reasoning": str(reasoning or ""),
            "tool_calls": message.get("tool_calls") or [],
            "finish_reason": str(finish or ""),
            "usage": usage,
        }

    async def stream_events(self, resp) -> AsyncIterator[dict]:
        async for raw_line in resp.content:
            line = raw_line.decode("utf-8", "ignore").strip()
            if not line or line.startswith(":"):
                continue
            if not line.startswith("data:"):
                continue
            data = line[len("data:") :].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            error = chunk.get("error")
            if error:
                if isinstance(error, dict):
                    message = str(error.get("message") or error)
                else:
                    message = str(error)
                yield {"error": message}
                continue
            usage = chunk.get("usage")
            if isinstance(usage, dict) and usage:
                yield {"usage": usage}
            choices = chunk.get("choices") or []
            if not choices:
                continue
            choice = choices[0] if isinstance(choices[0], dict) else {}
            finish = choice.get("finish_reason")
            if finish:
                yield {"finish_reason": str(finish)}
            delta = choice.get("delta") or {}
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if reasoning:
                yield {"reasoning": str(reasoning)}
            for call in delta.get("tool_calls") or []:
                if isinstance(call, dict):
                    yield {"tool_call": call}
            content = delta.get("content")
            if content:
                yield {"content": str(content)}


# ---------- Anthropic Messages ----------


def _data_url_image(url: str) -> dict | None:
    if not isinstance(url, str) or not url.startswith("data:"):
        return None
    header, _, payload = url.partition(",")
    media_type = header[5:].split(";", 1)[0] or "image/jpeg"
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": media_type, "data": payload},
    }


def _anthropic_content_blocks(content) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[dict] = []
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                text = str(part.get("text") or "")
                if text:
                    blocks.append({"type": "text", "text": text})
            elif part.get("type") == "image_url":
                image = part.get("image_url") or {}
                url = image.get("url") if isinstance(image, dict) else ""
                converted = _data_url_image(str(url or ""))
                if converted:
                    blocks.append(converted)
    return blocks


def _anthropic_messages(history: list[dict]) -> list[dict]:
    converted: list[dict] = []
    for item in history:
        role = str(item.get("role") or "")
        if role == "assistant":
            blocks = _anthropic_content_blocks(item.get("content"))
            for call in item.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    try:
                        parsed = json.loads(arguments or "{}")
                    except ValueError:
                        parsed = {}
                else:
                    parsed = arguments or {}
                if not isinstance(parsed, dict):
                    parsed = {"value": parsed}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(call.get("id") or ""),
                        "name": str(function.get("name") or ""),
                        "input": parsed,
                    }
                )
            if not blocks:
                blocks = [{"type": "text", "text": " "}]
            converted.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            text = item.get("content")
            if not isinstance(text, str):
                text = json.dumps(text, ensure_ascii=False)
            converted.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": str(item.get("tool_call_id") or ""),
                            "content": text,
                        }
                    ],
                }
            )
        else:
            blocks = _anthropic_content_blocks(item.get("content"))
            if blocks:
                converted.append({"role": "user", "content": blocks})
    merged: list[dict] = []
    for item in converted:
        if merged and merged[-1]["role"] == item["role"]:
            merged[-1]["content"] = merged[-1]["content"] + item["content"]
        else:
            merged.append(item)
    return merged


def _anthropic_tools(tools: list[dict] | None) -> list[dict]:
    result: list[dict] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") or {}
        if not isinstance(function, dict):
            continue
        result.append(
            {
                "name": str(function.get("name") or ""),
                "description": str(function.get("description") or ""),
                "input_schema": function.get("parameters")
                or {"type": "object", "properties": {}},
            }
        )
    return result


class AnthropicMessagesFormat:
    name = FORMAT_ANTHROPIC

    def url(self, profile, model: str) -> str:
        base = profile.base_url.rstrip("/")
        if base.endswith("/v1"):
            return f"{base}/messages"
        return f"{base}/v1/messages"

    def headers(self, profile, user_agent: str | None) -> dict:
        headers = {
            "x-api-key": profile.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        if user_agent:
            headers["User-Agent"] = user_agent
        return headers

    def build_payload(
        self,
        profile,
        model: str,
        *,
        system: str,
        history: list[dict],
        tools: list[dict] | None,
        max_tokens: int,
        stream: bool,
        temperature: float | None,
        thinking_enabled: bool,
        reasoning_effort: str | None,
    ) -> dict:
        payload: dict = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": _anthropic_messages(history),
            "stream": stream,
        }
        if temperature is not None:
            payload["temperature"] = min(1.0, max(0.0, float(temperature)))
        converted_tools = _anthropic_tools(tools)
        if converted_tools:
            payload["tools"] = converted_tools
        apply_thinking(
            profile,
            payload,
            enabled=thinking_enabled,
            effort=reasoning_effort,
        )
        if "reasoning_effort" in payload:
            effort_value = payload.pop("reasoning_effort")
            output_config = payload.setdefault("output_config", {})
            if isinstance(output_config, dict):
                output_config.setdefault("effort", effort_value)
        return payload

    def parse_response(self, data: dict) -> dict:
        texts: list[str] = []
        reasoning: list[str] = []
        calls: list[dict] = []
        for block in data.get("content") or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                texts.append(str(block.get("text") or ""))
            elif kind == "thinking":
                reasoning.append(str(block.get("thinking") or ""))
            elif kind == "tool_use":
                calls.append(
                    {
                        "id": str(block.get("id") or ""),
                        "type": "function",
                        "function": {
                            "name": str(block.get("name") or ""),
                            "arguments": json.dumps(
                                block.get("input") or {}, ensure_ascii=False
                            ),
                        },
                    }
                )
        stop = str(data.get("stop_reason") or "")
        if calls:
            finish = "tool_calls"
        elif stop == "max_tokens":
            finish = "length"
        else:
            finish = "stop"
        usage_data = data.get("usage") or {}
        usage = {
            "prompt_tokens": int(usage_data.get("input_tokens") or 0),
            "completion_tokens": int(usage_data.get("output_tokens") or 0),
        }
        return {
            "content": "".join(texts),
            "reasoning": "".join(reasoning),
            "tool_calls": calls,
            "finish_reason": finish,
            "usage": usage,
        }

    async def stream_events(self, resp) -> AsyncIterator[dict]:
        usage_in = 0
        usage_out = 0
        async for raw_line in resp.content:
            line = raw_line.decode("utf-8", "ignore").strip()
            if not line or line.startswith("event:"):
                continue
            if not line.startswith("data:"):
                continue
            data = line[len("data:") :].strip()
            if not data:
                continue
            try:
                event = json.loads(data)
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "error":
                message = event.get("error") or {}
                if isinstance(message, dict):
                    yield {"error": str(message.get("message") or message)}
                else:
                    yield {"error": str(message)}
                continue
            if kind == "message_start":
                message = event.get("message") or {}
                usage_data = message.get("usage") or {}
                usage_in = int(usage_data.get("input_tokens") or 0)
                continue
            if kind == "content_block_start":
                block = event.get("content_block") or {}
                if block.get("type") == "tool_use":
                    yield {
                        "tool_call": {
                            "index": int(event.get("index") or 0),
                            "id": str(block.get("id") or ""),
                            "function": {
                                "name": str(block.get("name") or ""),
                                "arguments": "",
                            },
                        }
                    }
                continue
            if kind == "content_block_delta":
                delta = event.get("delta") or {}
                delta_type = delta.get("type")
                if delta_type == "text_delta":
                    yield {"content": str(delta.get("text") or "")}
                elif delta_type == "thinking_delta":
                    yield {"reasoning": str(delta.get("thinking") or "")}
                elif delta_type == "input_json_delta":
                    yield {
                        "tool_call": {
                            "index": int(event.get("index") or 0),
                            "function": {
                                "arguments": str(delta.get("partial_json") or "")
                            },
                        }
                    }
                continue
            if kind == "message_delta":
                delta = event.get("delta") or {}
                usage_data = event.get("usage") or {}
                if usage_data.get("output_tokens") is not None:
                    usage_out = int(usage_data.get("output_tokens") or 0)
                    yield {
                        "usage": {
                            "prompt_tokens": usage_in,
                            "completion_tokens": usage_out,
                        }
                    }
                stop = str(delta.get("stop_reason") or "")
                if stop:
                    if stop == "max_tokens":
                        yield {"finish_reason": "length"}
                    elif stop == "tool_use":
                        yield {"finish_reason": "tool_calls"}
                    else:
                        yield {"finish_reason": "stop"}


# ---------- OpenAI Responses ----------


def _responses_input(history: list[dict]) -> list[dict]:
    items: list[dict] = []
    for item in history:
        role = str(item.get("role") or "")
        content = item.get("content")
        if role == "assistant":
            text = content if isinstance(content, str) else ""
            if text.strip():
                items.append({"role": "assistant", "content": text})
            for call in item.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                arguments = function.get("arguments")
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments or {}, ensure_ascii=False)
                items.append(
                    {
                        "type": "function_call",
                        "call_id": str(call.get("id") or ""),
                        "name": str(function.get("name") or ""),
                        "arguments": arguments,
                    }
                )
        elif role == "tool":
            text = content if isinstance(content, str) else json.dumps(
                content, ensure_ascii=False
            )
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": str(item.get("tool_call_id") or ""),
                    "output": text,
                }
            )
        else:
            if isinstance(content, str):
                items.append({"role": "user", "content": content})
            elif isinstance(content, list):
                parts: list[dict] = []
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "text":
                        parts.append(
                            {"type": "input_text", "text": str(part.get("text") or "")}
                        )
                    elif part.get("type") == "image_url":
                        image = part.get("image_url") or {}
                        url = image.get("url") if isinstance(image, dict) else ""
                        if url:
                            parts.append({"type": "input_image", "image_url": str(url)})
                if parts:
                    items.append({"role": "user", "content": parts})
    return items


def _responses_tools(tools: list[dict] | None) -> list[dict]:
    result: list[dict] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") or {}
        if not isinstance(function, dict):
            continue
        result.append(
            {
                "type": "function",
                "name": str(function.get("name") or ""),
                "description": str(function.get("description") or ""),
                "parameters": function.get("parameters")
                or {"type": "object", "properties": {}},
            }
        )
    return result


class OpenAIResponsesFormat:
    name = FORMAT_OPENAI_RESPONSES

    def url(self, profile, model: str) -> str:
        base = profile.base_url.rstrip("/")
        if base.endswith("/v1"):
            return f"{base}/responses"
        return f"{base}/v1/responses"

    def headers(self, profile, user_agent: str | None) -> dict:
        headers = {
            "Authorization": f"Bearer {profile.api_key}",
            "Content-Type": "application/json",
        }
        if user_agent:
            headers["User-Agent"] = user_agent
        return headers

    def build_payload(
        self,
        profile,
        model: str,
        *,
        system: str,
        history: list[dict],
        tools: list[dict] | None,
        max_tokens: int,
        stream: bool,
        temperature: float | None,
        thinking_enabled: bool,
        reasoning_effort: str | None,
    ) -> dict:
        payload: dict = {
            "model": model,
            "instructions": system,
            "input": _responses_input(history),
            "max_output_tokens": max_tokens,
            "stream": stream,
        }
        converted_tools = _responses_tools(tools)
        if converted_tools:
            payload["tools"] = converted_tools
        apply_thinking(
            profile,
            payload,
            enabled=thinking_enabled,
            effort=reasoning_effort,
        )
        if "reasoning_effort" in payload:
            effort_value = payload.pop("reasoning_effort")
            payload["reasoning"] = {"effort": effort_value}
        return payload

    def parse_response(self, data: dict) -> dict:
        texts: list[str] = []
        reasoning: list[str] = []
        calls: list[dict] = []
        for item in data.get("output") or []:
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind == "message":
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("type") in (
                        "output_text",
                        "text",
                    ):
                        texts.append(str(part.get("text") or ""))
            elif kind == "reasoning":
                for part in item.get("summary") or []:
                    if isinstance(part, dict) and part.get("text"):
                        reasoning.append(str(part.get("text") or ""))
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("text"):
                        reasoning.append(str(part.get("text") or ""))
            elif kind == "function_call":
                calls.append(
                    {
                        "id": str(item.get("call_id") or item.get("id") or ""),
                        "type": "function",
                        "function": {
                            "name": str(item.get("name") or ""),
                            "arguments": str(item.get("arguments") or "{}"),
                        },
                    }
                )
        status = str(data.get("status") or "")
        if calls:
            finish = "tool_calls"
        elif status == "incomplete":
            finish = "length"
        else:
            finish = "stop"
        usage_data = data.get("usage") or {}
        usage = {
            "prompt_tokens": int(usage_data.get("input_tokens") or 0),
            "completion_tokens": int(usage_data.get("output_tokens") or 0),
        }
        return {
            "content": "".join(texts),
            "reasoning": "".join(reasoning),
            "tool_calls": calls,
            "finish_reason": finish,
            "usage": usage,
        }

    async def stream_events(self, resp) -> AsyncIterator[dict]:
        call_slots: dict[int, dict] = {}
        async for raw_line in resp.content:
            line = raw_line.decode("utf-8", "ignore").strip()
            if not line or line.startswith(":"):
                continue
            if not line.startswith("data:"):
                continue
            data = line[len("data:") :].strip()
            if not data or data == "[DONE]":
                continue
            try:
                event = json.loads(data)
            except ValueError:
                continue
            kind = str(event.get("type") or "")
            if kind in ("response.output_text.delta", "response.content_part.delta"):
                delta = event.get("delta")
                if isinstance(delta, dict):
                    delta = delta.get("text")
                if delta:
                    yield {"content": str(delta)}
                continue
            if kind in (
                "response.reasoning_summary_text.delta",
                "response.reasoning_text.delta",
            ):
                delta = event.get("delta")
                if delta:
                    yield {"reasoning": str(delta)}
                continue
            if kind == "response.output_item.added":
                item = event.get("item") or {}
                if item.get("type") == "function_call":
                    index = int(event.get("output_index") or 0)
                    call_slots[index] = {
                        "index": index,
                        "id": str(item.get("call_id") or item.get("id") or ""),
                        "function": {
                            "name": str(item.get("name") or ""),
                            "arguments": "",
                        },
                    }
                    yield {"tool_call": call_slots[index]}
                elif item.get("type") == "reasoning":
                    pass
                continue
            if kind == "response.function_call_arguments.delta":
                index = int(event.get("output_index") or 0)
                delta = str(event.get("delta") or "")
                if delta:
                    yield {
                        "tool_call": {
                            "index": index,
                            "function": {"arguments": delta},
                        }
                    }
                continue
            if kind == "response.error":
                message = event.get("error") or {}
                if isinstance(message, dict):
                    yield {"error": str(message.get("message") or message)}
                else:
                    yield {"error": str(message)}
                continue
            if kind == "response.completed":
                response = event.get("response") or {}
                usage_data = response.get("usage") or {}
                usage = {
                    "prompt_tokens": int(usage_data.get("input_tokens") or 0),
                    "completion_tokens": int(usage_data.get("output_tokens") or 0),
                }
                if usage["prompt_tokens"] or usage["completion_tokens"]:
                    yield {"usage": usage}
                status = str(response.get("status") or "")
                has_call = any(
                    isinstance(item, dict) and item.get("type") == "function_call"
                    for item in (response.get("output") or [])
                )
                if has_call:
                    yield {"finish_reason": "tool_calls"}
                elif status == "incomplete":
                    yield {"finish_reason": "length"}
                else:
                    yield {"finish_reason": "stop"}
                continue


FORMATS = {
    FORMAT_OPENAI_CHAT: OpenAIChatFormat(),
    FORMAT_ANTHROPIC: AnthropicMessagesFormat(),
    FORMAT_OPENAI_RESPONSES: OpenAIResponsesFormat(),
}


def adapter_for(profile):
    """取模型条目对应的协议适配器，缺省用 OpenAI Chat Completions。"""
    return FORMATS.get(getattr(profile, "request_format", "") or "", FORMATS[FORMAT_OPENAI_CHAT])
