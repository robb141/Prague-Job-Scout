"""A scripted LLMClient for tests and offline runs.

It returns pre-built AssistantTurns in order and records every request, so a
test can assert exactly what the agent sent to the "model". No network, no
cost, fully deterministic.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .base import AssistantTurn, Message, ToolCall, ToolSpec, Usage


@dataclass(frozen=True)
class FakeRequest:
    system: str
    messages: list[Message]
    tools: list[ToolSpec]


class FakeLLMClient:
    def __init__(self, turns: Iterable[AssistantTurn], model: str = "fake-model") -> None:
        self.model = model
        self._turns = list(turns)
        self.requests: list[FakeRequest] = []

    def complete(
        self,
        *,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> AssistantTurn:
        # Copy: the agent keeps appending to its list after this call returns.
        self.requests.append(FakeRequest(system, list(messages), list(tools)))
        if not self._turns:
            raise AssertionError("FakeLLMClient ran out of scripted turns")
        return self._turns.pop(0)


def text_turn(text: str, stop_reason: str = "end_turn", usage: Usage | None = None) -> AssistantTurn:
    return AssistantTurn(
        text=text,
        tool_calls=[],
        stop_reason=stop_reason,  # type: ignore[arg-type]
        usage=usage or Usage(input_tokens=100, output_tokens=20),
        model="fake-model",
    )


def tool_turn(*calls: ToolCall, text: str = "", usage: Usage | None = None) -> AssistantTurn:
    return AssistantTurn(
        text=text,
        tool_calls=list(calls),
        stop_reason="tool_use",
        usage=usage or Usage(input_tokens=100, output_tokens=20),
        model="fake-model",
    )
