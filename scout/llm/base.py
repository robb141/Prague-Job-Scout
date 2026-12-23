"""Provider-neutral types for a tool-calling conversation.

The agent loop only ever sees these types. Each provider adapter (Anthropic
today, maybe Azure OpenAI later) translates them to and from its own wire
format. That translation is the only provider-specific code in the project.

A conversation is a list of Messages, always in this rhythm:

    UserMessage -> AssistantTurn -> ToolResultsMessage -> AssistantTurn -> ...

An AssistantTurn with tool_calls must be followed by a ToolResultsMessage
holding exactly one ToolResult per call (matched by call id).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, Union

# Why the model stopped generating:
#   end_turn   - finished its answer
#   tool_use   - wants us to run the tool_calls and send back results
#   max_tokens - hit the output cap; text/tool input may be truncated
#   refusal    - declined for safety reasons
#   pause_turn - long server-side operation paused; send the turn back to continue
StopReason = Literal["end_turn", "tool_use", "max_tokens", "refusal", "pause_turn", "other"]


@dataclass(frozen=True)
class ToolSpec:
    """What the model is told about a tool: name, when to use it, argument schema."""

    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class ToolCall:
    """The model asking us to run a tool. `arguments` are UNVALIDATED model output."""

    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    """Our answer to one ToolCall. is_error=True tells the model the call failed."""

    call_id: str
    content: str
    is_error: bool = False


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_input_tokens=self.cache_read_input_tokens + other.cache_read_input_tokens,
            cache_creation_input_tokens=self.cache_creation_input_tokens
            + other.cache_creation_input_tokens,
        )


@dataclass(frozen=True)
class UserMessage:
    text: str


@dataclass(frozen=True)
class AssistantTurn:
    text: str
    tool_calls: list[ToolCall]
    stop_reason: StopReason
    usage: Usage
    model: str
    # Provider-native content (e.g. Anthropic content blocks, including thinking
    # blocks). The adapter sends it back unchanged on the next request, because
    # some providers require their own blocks to be replayed verbatim.
    raw: Any = field(default=None, repr=False, compare=False)
    request_id: str | None = None  # the provider's id for this request, for support tickets


@dataclass(frozen=True)
class ToolResultsMessage:
    results: list[ToolResult]


Message = Union[UserMessage, AssistantTurn, ToolResultsMessage]


class LLMClient(Protocol):
    model: str

    def complete(
        self,
        *,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> AssistantTurn:
        """Send the whole conversation, return the model's next turn. Stateless."""
        ...
