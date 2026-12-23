import json
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, TypedDict

import httpx

from app.core.config import get_settings

GROQ_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"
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


class GroqLLMClient:
    """Calls Groq's OpenAI-compatible chat completions API."""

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
        if not self.model:
            raise ValueError("LLM_MODEL is required when LLM_API_KEY is configured")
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
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": question},
        ]
        tools_used: list[str] = []
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(
            timeout=self.timeout_seconds,
            transport=self.transport,
        ) as client:
            for round_idx in range(MAX_TOOL_ROUNDS + 1):
                payload = {
                    "model": self.model,
                    "messages": messages,
                    "tools": tools,
                    "tool_choice": "auto",
                    "temperature": 0,
                    "max_tokens": 1024,
                }
                response = await client.post(
                    GROQ_CHAT_COMPLETIONS_URL,
                    headers=headers,
                    json=payload,
                )
                response.raise_for_status()
                data = response.json()
                message = data["choices"][0]["message"]
                tool_calls = message.get("tool_calls") or []

                if tool_calls:
                    if round_idx >= MAX_TOOL_ROUNDS:
                        raise RuntimeError("Tool round limit exceeded")
                    messages.append(
                        {
                            "role": "assistant",
                            "content": message.get("content"),
                            "tool_calls": tool_calls,
                        }
                    )
                    for tool_call in tool_calls:
                        function = tool_call["function"]
                        tool_name = str(function["name"])
                        arguments = json.loads(function["arguments"])
                        if not isinstance(arguments, dict):
                            raise RuntimeError("Tool arguments must be a JSON object")
                        tools_used.append(tool_name)
                        result = await execute_tool(tool_name)
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tool_call["id"],
                                "content": json.dumps(result, default=str),
                            }
                        )
                    continue

                return {
                    "text": str(message.get("content") or "").strip(),
                    "tools_used": tools_used,
                }

        raise RuntimeError("Tool round limit exceeded")
