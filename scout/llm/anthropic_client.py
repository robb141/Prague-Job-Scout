"""LLMClient implementation for the Anthropic Messages API.

Wire format, for reference (what this module translates to/from):

    request:  system="...", tools=[{name, description, input_schema}], messages=[
                {"role": "user", "content": "question"},
                {"role": "assistant", "content": [thinking..., text..., tool_use{id, name, input}]},
                {"role": "user", "content": [tool_result{tool_use_id, content, is_error}]},
              ]
    response: content=[blocks], stop_reason="tool_use" | "end_turn" | ..., usage={...}

Tool results go back in a *user* message: from the API's point of view the
client (us) is the one answering the model's tool request.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, get_args

import anthropic
from anthropic.types import Message as AnthropicMessage
from anthropic.types import MessageParam, ToolParam

from .base import (
    AssistantTurn,
    Message,
    StopReason,
    ToolCall,
    ToolResultsMessage,
    ToolSpec,
    Usage,
    UserMessage,
)


def is_auth_error(exc: Exception) -> bool:
    """Rejected credentials, or none at all (for which the SDK raises a plain TypeError)."""
    return isinstance(exc, anthropic.AuthenticationError) or (
        isinstance(exc, TypeError) and "authentication method" in str(exc)
    )


_KNOWN_STOP_REASONS = set(get_args(StopReason))


class AnthropicClient:
    def __init__(
        self,
        model: str,
        *,
        max_tokens: int = 16000,
        effort: str = "medium",
        client: anthropic.Anthropic | None = None,
    ) -> None:
        self.model = model
        self.max_tokens = max_tokens
        self.effort = effort
        # The SDK reads credentials from the environment and retries 429/5xx and timeouts itself.
        # Its default timeout is 10 minutes, far too long for an interactive answer.
        self._client = client or anthropic.Anthropic(timeout=120.0)

    def complete(
        self,
        *,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> AssistantTurn:
        response = self._client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system,
            tools=[to_tool_param(tool) for tool in tools],
            messages=[to_message_param(message) for message in messages],
            output_config={"effort": self.effort},  # type: ignore[typeddict-item]
        )
        return from_response(response)


def to_tool_param(tool: ToolSpec) -> ToolParam:
    return {
        "name": tool.name,
        "description": tool.description,
        "input_schema": tool.input_schema,  # type: ignore[typeddict-item]
    }


def to_message_param(message: Message) -> MessageParam:
    if isinstance(message, UserMessage):
        return {"role": "user", "content": message.text}

    if isinstance(message, AssistantTurn):
        # Replay the provider's own blocks verbatim when we have them (required
        # for thinking blocks); otherwise rebuild from the neutral fields.
        if message.raw is not None:
            return {"role": "assistant", "content": message.raw}
        content: list[Any] = []
        if message.text:
            content.append({"type": "text", "text": message.text})
        for call in message.tool_calls:
            content.append(
                {"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}
            )
        return {"role": "assistant", "content": content}

    if isinstance(message, ToolResultsMessage):
        results: list[Any] = []
        for result in message.results:
            block: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": result.call_id,
                "content": result.content,
            }
            if result.is_error:
                block["is_error"] = True
            results.append(block)
        return {"role": "user", "content": results}

    raise TypeError(f"Unsupported message type: {type(message).__name__}")


def from_response(response: AnthropicMessage) -> AssistantTurn:
    texts: list[str] = []
    calls: list[ToolCall] = []
    for block in response.content:
        if block.type == "text":
            texts.append(block.text)
        elif block.type == "tool_use":
            arguments = block.input if isinstance(block.input, dict) else {}
            calls.append(ToolCall(id=block.id, name=block.name, arguments=dict(arguments)))
        # thinking blocks are kept only in `raw`, for replay

    stop_reason = response.stop_reason if response.stop_reason in _KNOWN_STOP_REASONS else "other"
    usage = response.usage
    return AssistantTurn(
        text="\n".join(texts).strip(),
        tool_calls=calls,
        stop_reason=stop_reason,  # type: ignore[arg-type]
        usage=Usage(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_input_tokens=usage.cache_read_input_tokens or 0,
            cache_creation_input_tokens=usage.cache_creation_input_tokens or 0,
        ),
        model=response.model,
        raw=response.content,
        request_id=getattr(response, "_request_id", None),
    )
