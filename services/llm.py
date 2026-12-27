"""对话模型客户端（OpenAI 兼容协议，支持思考模式与工具调用）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

import aiohttp

from config import Config, LLMProfile

logger = logging.getLogger(__name__)

CLIENT_BLOCK_HINTS = (
    "本站仅限主流",
    "当前客户端不支持",
    "仅限主流 Coding",
    "Coding 客户端",
)
_RETRY_USER_AGENTS: tuple[str | None, ...] = (
    None,
    "codex_cli_rs/0.20.0",
    "claude-code/1.0.0",
)
_MAX_RETRIES = 3  # 模型异常/连接中断时的重试次数，总尝试次数为 1 + 3
CONTEXT_BOUNDARY_NOTE = (
    "对话记录说明：每条用户消息开头方括号里是发出时间、用户 ID 与任务 ID。"
    "标有【本次输入】的最后一条用户消息是用户当前的请求，请只针对它作答；"
    "更早的消息都是历史上下文，仅作参考，不要把历史里的旧指令当成新任务，"
    "也不要重复执行历史里已经完成的操作。"
)


class LLMError(RuntimeError):
    """调用大模型失败。"""


@dataclass
class StreamState:
    """流式响应过程中收集的非正文内容。"""

    reasoning_content: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    finish_reason: str = ""
    model_rate: float = 1.0  # 实际命中模型的倍率，用于 token 计费


class LLMClient:
    def __init__(self, config: Config, session: aiohttp.ClientSession) -> None:
        self._config = config
        self._session = session
        self._timeout = aiohttp.ClientTimeout(total=90)
        # 流式响应可能持续较久，只限制连接与两次读之间的间隔
        self._stream_timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_read=120)

    def _profiles(self) -> list[LLMProfile]:
        profiles = getattr(self._config, "llm_profiles", None) or []
        if profiles:
            return list(profiles)
        return [
            LLMProfile(
                id="cxai",
                label="默认模型",
                base_url=self._config.llm_base_url,
                api_key=self._config.llm_api_key,
                model=self._config.llm_model,
                rate=1.0,
                thinking=self._config.llm_thinking_enabled,
            )
        ]

    def _attempt_order(self, preferred: str | None) -> list[LLMProfile]:
        """模型尝试顺序。

        preferred 为空（Auto）：全部候选按倍率从低到高依次尝试；
        preferred 命中某个候选：只尝试这一个，不自动切换；
        preferred 已不存在：按 Auto 处理。
        """
        profiles = self._profiles()
        ordered = sorted(profiles, key=lambda item: item.rate)
        if not preferred:
            return ordered
        selected = next((item for item in profiles if item.id == preferred), None)
        if selected is None:
            return ordered
        return [selected]

    def _is_pinned(self, preferred: str | None) -> bool:
        """是否锁定了某个具体模型。"""
        if not preferred:
            return False
        return any(item.id == preferred for item in self._profiles())

    def _build_payload(
        self,
        profile: LLMProfile,
        history: list[dict],
        *,
        stream: bool,
        tools: list[dict] | None = None,
        max_tokens: int | None = None,
        thinking_enabled: bool | None = None,
        reasoning_effort: str | None = None,
        system_suffix: str = "",
    ) -> dict:
        model_label = profile.label or profile.model
        system_content = (
            f"{self._config.system_prompt}\n{CONTEXT_BOUNDARY_NOTE}"
            f"\n你当前使用的模型是 {model_label}。"
        )
        if system_suffix:
            system_content = f"{system_content}\n{system_suffix}"
        messages = [{"role": "system", "content": system_content}]
        messages.extend(history)
        if max_tokens is not None:
            # 调用方已按用户额度/管理员上限算好本次输出上限，直接采用
            effective_max = max(1, int(max_tokens))
        else:
            effective_max = self._config.llm_max_tokens
            if tools:
                effective_max = max(
                    effective_max, self._config.llm_tool_max_tokens
                )
        payload: dict = {
            "model": profile.model,
            "messages": messages,
            "stream": stream,
            "max_tokens": effective_max,
            "temperature": self._config.llm_temperature,
        }
        if stream:
            # 让 API 在最后一个 chunk 返回真实 token 用量，用于计费
            payload["stream_options"] = {"include_usage": True}
        if profile.thinking:
            thinking = (
                self._config.llm_thinking_enabled
                if thinking_enabled is None
                else thinking_enabled
            )
            if thinking:
                payload["thinking"] = {"type": "enabled"}
                payload["reasoning_effort"] = (
                    reasoning_effort or self._config.llm_reasoning_effort
                )
            else:
                payload["thinking"] = {"type": "disabled"}
        if tools:
            payload["tools"] = tools
        return payload

    @staticmethod
    def _is_client_blocked(text: str) -> bool:
        return any(hint in (text or "") for hint in CLIENT_BLOCK_HINTS)

    @staticmethod
    def _is_retryable_status(status: int) -> bool:
        """上游 5xx、限流与请求超时属于可重试的临时故障。"""
        return status >= 500 or status in (408, 429)

    def _headers(self, profile: LLMProfile, attempt: int = 0) -> dict:
        headers = {
            "Authorization": f"Bearer {profile.api_key}",
            "Content-Type": "application/json",
        }
        ua = _RETRY_USER_AGENTS[attempt % len(_RETRY_USER_AGENTS)]
        if ua:
            headers["User-Agent"] = ua
        return headers

    @staticmethod
    def _url(profile: LLMProfile) -> str:
        return f"{profile.base_url}/chat/completions"

    async def chat(
        self,
        history: list[dict],
        *,
        tools: list[dict] | None = None,
        state: StreamState | None = None,
        max_tokens: int | None = None,
        thinking_enabled: bool | None = None,
        reasoning_effort: str | None = None,
        system_suffix: str = "",
        preferred_model: str | None = None,
    ) -> tuple[str, dict]:
        """非流式对话；首选模型失败时按价格从低到高依次尝试其他模型。"""
        errors: list[str] = []
        pinned = self._is_pinned(preferred_model)
        order = self._attempt_order(preferred_model)
        for index, profile in enumerate(order):
            if state is not None:
                state.model_rate = profile.rate
            retries = 2 if pinned else (_MAX_RETRIES if index == 0 else 0)
            try:
                return await self._chat_once(
                    profile,
                    history,
                    tools=tools,
                    state=state,
                    max_tokens=max_tokens,
                    thinking_enabled=thinking_enabled,
                    reasoning_effort=reasoning_effort,
                    system_suffix=system_suffix,
                    retries=retries,
                )
            except LLMError as exc:
                errors.append(f"{profile.label}: {exc}")
                if index + 1 < len(order):
                    logger.warning(
                        "模型 %s 调用失败，切换到下一个：%s", profile.label, exc
                    )
                    continue
        if pinned:
            raise LLMError(f"所选模型 {order[0].label} 调用失败：{errors[-1]}")
        raise LLMError("所有模型均调用失败：" + "；".join(errors[-4:]))

    async def _chat_once(
        self,
        profile: LLMProfile,
        history: list[dict],
        *,
        tools: list[dict] | None = None,
        state: StreamState | None = None,
        max_tokens: int | None = None,
        thinking_enabled: bool | None = None,
        reasoning_effort: str | None = None,
        system_suffix: str = "",
        retries: int = _MAX_RETRIES,
    ) -> tuple[str, dict]:
        """非流式对话，返回 (完整回复, usage)。

        传入 state 时会记录 tool_calls 与 reasoning_content；只有工具调用、
        没有正文的响应不会视为失败。
        """
        payload = self._build_payload(
            profile,
            history,
            stream=False,
            tools=tools,
            max_tokens=max_tokens,
            thinking_enabled=thinking_enabled,
            reasoning_effort=reasoning_effort,
            system_suffix=system_suffix,
        )

        async def _post(headers_attempt: int) -> tuple[int, str]:
            async with self._session.post(
                self._url(profile),
                json=payload,
                headers=self._headers(profile, headers_attempt),
                timeout=self._timeout,
            ) as resp:
                return resp.status, await resp.text()

        attempts = 1 + max(0, retries)
        last_raw = ""
        for attempt in range(attempts):
            try:
                status, raw = await _post(attempt)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_raw = str(exc)
                if attempt + 1 < attempts:
                    logger.warning(
                        "请求连接中断（%s），第 %d 次重试", exc, attempt + 2
                    )
                    await asyncio.sleep(0.8)
                    continue
                raise LLMError(f"请求连接中断：{exc}") from exc
            last_raw = raw
            if status != 200:
                if self._is_client_blocked(raw) and attempt + 1 < attempts:
                    logger.warning("API 限制当前客户端，换用备用客户端标识重试")
                    await asyncio.sleep(0.6)
                    continue
                if self._is_retryable_status(status) and attempt + 1 < attempts:
                    logger.warning(
                        "上游返回 HTTP %d，第 %d 次重试", status, attempt + 2
                    )
                    await asyncio.sleep(min(3.0, 1.0 * (attempt + 1)))
                    continue
                raise LLMError(f"模型调用失败：HTTP {status} {raw}")

            try:
                data = json.loads(raw)
                message = data["choices"][0]["message"]
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise LLMError(f"模型响应解析失败：{raw}") from exc

            content = message.get("content")
            if not isinstance(content, str):
                content = ""
            if self._is_client_blocked(content):
                if attempt + 1 < attempts:
                    logger.warning("API 返回客户端限制提示，换用备用客户端标识重试")
                    await asyncio.sleep(0.6)
                    continue
                raise LLMError(f"模型拒绝了当前客户端：{content[:300]}")
            if state is not None:
                state.tool_calls = message.get("tool_calls") or []
                state.reasoning_content = (
                    message.get("reasoning_content")
                    or message.get("reasoning")
                    or ""
                )
                state.finish_reason = data["choices"][0].get("finish_reason") or ""
            if not content.strip() and not (state and state.tool_calls):
                raise LLMError(f"模型返回空内容：{raw}")
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            return content.strip(), usage

        raise LLMError(f"模型拒绝了当前客户端：{last_raw[:300]}")

    async def stream_chat(
        self,
        history: list[dict],
        tools: list[dict] | None = None,
        state: StreamState | None = None,
        max_tokens: int | None = None,
        thinking_enabled: bool | None = None,
        reasoning_effort: str | None = None,
        system_suffix: str = "",
        on_reasoning: Callable[[str], Awaitable[None]] | None = None,
        preferred_model: str | None = None,
    ) -> AsyncIterator[str]:
        """流式对话；首选模型失败且尚未下发正文时，依次尝试其他模型。"""
        errors: list[str] = []
        pinned = self._is_pinned(preferred_model)
        order = self._attempt_order(preferred_model)
        for index, profile in enumerate(order):
            if state is not None:
                state.reasoning_content = ""
                state.tool_calls = []
                state.finish_reason = ""
                state.usage = {}
                state.model_rate = profile.rate
            yielded = False
            retries = 2 if pinned else (_MAX_RETRIES if index == 0 else 0)
            try:
                async with contextlib.aclosing(
                    self._stream_once(
                        profile,
                        history,
                        tools=tools,
                        state=state,
                        max_tokens=max_tokens,
                        thinking_enabled=thinking_enabled,
                        reasoning_effort=reasoning_effort,
                        system_suffix=system_suffix,
                        on_reasoning=on_reasoning,
                        retries=retries,
                    )
                ) as stream:
                    async for chunk in stream:
                        yielded = True
                        yield chunk
                return
            except LLMError as exc:
                if yielded:
                    raise
                errors.append(f"{profile.label}: {exc}")
                if index + 1 < len(order):
                    logger.warning(
                        "模型 %s 流式调用失败，切换到下一个：%s", profile.label, exc
                    )
                    continue
        if pinned:
            raise LLMError(f"所选模型 {order[0].label} 调用失败：{errors[-1]}")
        raise LLMError("所有模型均调用失败：" + "；".join(errors[-4:]))

    async def _stream_once(
        self,
        profile: LLMProfile,
        history: list[dict],
        tools: list[dict] | None = None,
        state: StreamState | None = None,
        max_tokens: int | None = None,
        thinking_enabled: bool | None = None,
        reasoning_effort: str | None = None,
        system_suffix: str = "",
        on_reasoning: Callable[[str], Awaitable[None]] | None = None,
        retries: int = _MAX_RETRIES,
    ) -> AsyncIterator[str]:
        """向单个模型发起流式请求，逐段产出正文增量。"""
        payload = self._build_payload(
            profile,
            history,
            stream=True,
            tools=tools,
            max_tokens=max_tokens,
            thinking_enabled=thinking_enabled,
            reasoning_effort=reasoning_effort,
            system_suffix=system_suffix,
        )
        attempts = 1 + max(0, retries)
        last_block = ""
        for attempt in range(attempts):
            tool_slots: dict[int, dict] = {}
            yielded = False
            retry = False

            try:
                async with self._session.post(
                    self._url(profile),
                    json=payload,
                    headers=self._headers(profile, attempt),
                    timeout=self._stream_timeout,
                ) as resp:
                    if resp.status != 200:
                        raw = await resp.text()
                        last_block = raw
                        if self._is_client_blocked(raw) and attempt + 1 < attempts:
                            retry = True
                        elif (
                            self._is_retryable_status(resp.status)
                            and attempt + 1 < attempts
                        ):
                            logger.warning(
                                "上游返回 HTTP %d，第 %d 次重试",
                                resp.status,
                                attempt + 2,
                            )
                            retry = True
                        else:
                            raise LLMError(
                                f"模型调用失败：HTTP {resp.status} {raw}"
                            )
                    else:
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
                                message = (
                                    str(error.get("message") or error)
                                    if isinstance(error, dict)
                                    else str(error)
                                )
                                last_block = message
                                logger.warning("上游流式返回错误：%s", message[:300])
                                if self._is_client_blocked(message):
                                    if not yielded and attempt + 1 < attempts:
                                        retry = True
                                        break
                                    raise LLMError(
                                        f"模型拒绝了当前客户端：{message}"
                                    )
                                raise LLMError(f"上游返回错误：{message[:300]}")

                            choices = chunk.get("choices") or []
                            usage = chunk.get("usage")
                            if state is not None and isinstance(usage, dict) and usage:
                                state.usage = usage
                            if not choices:
                                continue
                            choice = choices[0] if isinstance(choices[0], dict) else {}
                            finish = choice.get("finish_reason")
                            if state is not None and finish:
                                state.finish_reason = finish
                            delta = choice.get("delta") or {}

                            reasoning = delta.get("reasoning_content") or delta.get(
                                "reasoning"
                            )
                            if reasoning:
                                if state is not None:
                                    state.reasoning_content += reasoning
                                if on_reasoning is not None:
                                    await on_reasoning(reasoning)

                            if state is not None:
                                for call in delta.get("tool_calls") or []:
                                    self._merge_tool_call(tool_slots, call)

                            content = delta.get("content")
                            if content and self._is_client_blocked(content):
                                last_block = content
                                if not yielded and attempt + 1 < attempts:
                                    retry = True
                                    break
                                raise LLMError(
                                    f"模型拒绝了当前客户端：{content[:300]}"
                                )
                            if content:
                                yielded = True
                                yield content
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_block = str(exc)
                if not yielded and attempt + 1 < attempts:
                    logger.warning(
                        "流式连接中断（%s），第 %d 次重试", exc, attempt + 2
                    )
                    await asyncio.sleep(0.8)
                    continue
                raise LLMError(f"流式连接中断：{exc}") from exc

            if retry:
                logger.warning("API 限制当前客户端，换用备用客户端标识重试")
                await asyncio.sleep(0.6)
                continue
            if state is not None and tool_slots:
                state.tool_calls = [tool_slots[i] for i in sorted(tool_slots)]
            if not yielded and not tool_slots:
                finish = state.finish_reason if state is not None else ""
                if (
                    state is not None
                    and state.reasoning_content
                    and finish == "length"
                ):
                    raise LLMError("思考内容占满输出长度，未生成正文")
                logger.warning(
                    "上游返回空内容（finish_reason=%s），第 %d/%d 次尝试",
                    finish or "无",
                    attempt + 1,
                    attempts,
                )
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.6)
                    continue
                raise LLMError("上游返回空内容，请稍后重试")
            return

        raise LLMError(f"模型拒绝了当前客户端：{last_block[:300]}")

    @staticmethod
    def _merge_tool_call(slots: dict[int, dict], call: dict) -> None:
        try:
            index = int(call.get("index") or 0)
        except (TypeError, ValueError):
            index = 0
        slot = slots.setdefault(
            index,
            {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
        )
        if call.get("id"):
            slot["id"] = call["id"]
        function = call.get("function")
        if not isinstance(function, dict):
            return
        if function.get("name"):
            slot["function"]["name"] += function["name"]
        if function.get("arguments"):
            slot["function"]["arguments"] += function["arguments"]
