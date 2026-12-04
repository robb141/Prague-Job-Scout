"""The agent loop: Phase 1 exercise. You implement the two functions below.

The tests in tests/test_scout_agent.py are the specification. Run them with:

    .venv/bin/python -m pytest tests/test_scout_agent.py -v

Hints are in docs/PHASE1_EXERCISE.md. Read them one at a time, only when stuck.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from scout.llm.base import LLMClient, Message, ToolCall, ToolResult, Usage
from scout.tools.registry import ToolRegistry

AgentStatus = Literal["completed", "max_iterations", "max_tokens", "refusal"]


@dataclass
class AgentResult:
    answer: str  # final text for the user (or an explanation of why we stopped)
    status: AgentStatus
    iterations: int  # number of LLM calls made
    tool_calls: list[ToolCall] = field(default_factory=list)  # every call, in order
    usage: Usage = field(default_factory=Usage)  # summed over all LLM calls
    messages: list[Message] = field(default_factory=list)  # full transcript


def execute_tool_call(registry: ToolRegistry, call: ToolCall) -> ToolResult:
    """Run one tool call requested by the model. Never raises.

    Contract:
    - unknown tool name        -> is_error=True, say which tools exist
    - arguments fail validation -> is_error=True, include the validation
      message; the tool function must NOT run
    - tool raises ToolError     -> is_error=True with that message
    - tool raises anything else -> is_error=True, short "internal error" text
      (don't let one broken tool crash the whole conversation)
    - success                   -> is_error=False, content=serialize_result(value)
    The result's call_id is always call.id.
    """
    raise NotImplementedError("Phase 1 exercise: implement execute_tool_call")


def run_agent(
    question: str,
    *,
    llm: LLMClient,
    registry: ToolRegistry,
    system: str,
    max_iterations: int = 8,
) -> AgentResult:
    """Answer `question`, letting the model call tools until it gives a final answer.

    Contract:
    - start the conversation with UserMessage(question)
    - every LLM call gets the system prompt, the full conversation so far and
      registry.specs()
    - stop_reason "tool_use": append the AssistantTurn, run every tool call,
      append ONE ToolResultsMessage with all results (same order as the
      calls), call the LLM again
    - stop_reason "end_turn" -> status "completed", answer = turn.text
    - stop_reason "max_tokens" -> status "max_tokens" (don't run tool calls
      from a truncated turn: their arguments may be cut off)
    - stop_reason "refusal" -> status "refusal"
    - never call the LLM more than max_iterations times; if the budget runs
      out, return status "max_iterations" with a non-empty explanation
    - sum usage over every call; record every tool call; return the transcript
    """
    raise NotImplementedError("Phase 1 exercise: implement run_agent")
