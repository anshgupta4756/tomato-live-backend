import json
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, TypedDict

import httpx

from app.core.config import get_settings

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
MAX_TOOL_ROUNDS = 4


class LLMResult(TypedDict):
    text: str
    tools_used: list[str]


class LLMClient(Protocol):
    async def run(
        self,
        system: str,
        question: str,
        tools: list[dict[str, Any]],
        execute_tool: Callable[[str], Awaitable[dict[str, Any]]],
    ) -> LLMResult: ...


class AnthropicLLMClient:
    """Calls the Anthropic Messages API with bounded tool-use rounds."""

    def __init__(
        self,
        api_key: str,
        model: str | None = None,
        timeout_seconds: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        settings = get_settings()
        self.api_key = api_key
        self.model = model or settings.LLM_MODEL
        self.timeout_seconds = (
            timeout_seconds if timeout_seconds is not None else settings.LLM_TIMEOUT_SECONDS
        )
        self.transport = transport

    async def run(
        self,
        system: str,
        question: str,
        tools: list[dict[str, Any]],
        execute_tool: Callable[[str], Awaitable[dict[str, Any]]],
    ) -> LLMResult:
        messages: list[dict[str, Any]] = [{"role": "user", "content": question}]
        tools_used: list[str] = []
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }

        async with httpx.AsyncClient(
            timeout=self.timeout_seconds,
            transport=self.transport,
        ) as client:
            for round_idx in range(MAX_TOOL_ROUNDS + 1):
                payload = {
                    "model": self.model,
                    "system": system,
                    "temperature": 0,
                    "max_tokens": 400,
                    "tools": tools,
                    "messages": messages,
                }
                response = await client.post(ANTHROPIC_MESSAGES_URL, headers=headers, json=payload)
                response.raise_for_status()
                data = response.json()
                content = data.get("content") or []

                tool_blocks = [
                    block
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "tool_use"
                ]
                if tool_blocks:
                    if round_idx >= MAX_TOOL_ROUNDS:
                        raise RuntimeError("Tool round limit exceeded")
                    messages.append({"role": "assistant", "content": content})
                    tool_results = []
                    for block in tool_blocks:
                        tool_name = str(block.get("name", ""))
                        tools_used.append(tool_name)
                        result = await execute_tool(tool_name)
                        tool_results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": block["id"],
                                "content": json.dumps(result, default=str),
                            }
                        )
                    messages.append({"role": "user", "content": tool_results})
                    continue

                text_parts = [
                    str(block.get("text", ""))
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                ]
                return {"text": "".join(text_parts).strip(), "tools_used": tools_used}

        raise RuntimeError("Tool round limit exceeded")
