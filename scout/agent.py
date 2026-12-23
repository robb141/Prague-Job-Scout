"""The agent loop: call the model, run the tools it asks for, repeat until it answers.

Deliberately hand-written (no framework) so every step is visible:

    messages = [user question]
    loop (at most max_iterations LLM calls):
        turn = llm.complete(system, messages, tools)
        append turn
        tool_use   -> run each call, append ONE ToolResultsMessage, continue
        max_tokens -> stop (tool arguments may be cut off mid-JSON)
        refusal    -> stop
        otherwise  -> final answer
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Literal

from pydantic import ValidationError

from scout.llm.base import (
    AssistantTurn,
    LLMClient,
    Message,
    ToolCall,
    ToolResult,
    ToolResultsMessage,
    ToolSpec,
    Usage,
    UserMessage,
)
from scout.llm.pricing import cost_usd
from scout.observability import log_content, span
from scout.tools.registry import ToolError, ToolRegistry, serialize_result

logger = logging.getLogger(__name__)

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
    """Run one tool call inside a span: duration, outcome and result size, never the result itself."""
    with span(
        f"execute_tool {call.name}",
        **{"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": call.name, "gen_ai.tool.call.id": call.id},
    ) as current:
        if log_content():
            current.set(**{"gen_ai.tool.call.arguments": call.arguments})
        result = _execute_tool_call(registry, call)
        current.set(**{"scout.tool.is_error": result.is_error, "scout.tool.result_chars": len(result.content)})
        if result.is_error:
            current.status = "error"
        return result


def _usage_attributes(model: str, usage: Usage) -> dict[str, object]:
    """OpenTelemetry GenAI names. Note: gen_ai.usage.input_tokens INCLUDES cache reads and writes."""
    return {
        "gen_ai.usage.input_tokens": usage.input_tokens + usage.cache_read_input_tokens + usage.cache_creation_input_tokens,
        "gen_ai.usage.output_tokens": usage.output_tokens,
        "gen_ai.usage.cache_read.input_tokens": usage.cache_read_input_tokens,
        "gen_ai.usage.cache_write.input_tokens": usage.cache_creation_input_tokens,
        "scout.cost_usd": cost_usd(model, usage),
    }


def _complete(llm: LLMClient, system: str, messages: list[Message], tools: list[ToolSpec]) -> AssistantTurn:
    with span(
        f"chat {llm.model}",
        **{"gen_ai.operation.name": "chat", "gen_ai.request.model": llm.model, "scout.messages": len(messages)},
    ) as current:
        turn = llm.complete(system=system, messages=messages, tools=tools)
        current.set(
            **_usage_attributes(llm.model, turn.usage),
            **{
                "gen_ai.response.model": turn.model,
                "gen_ai.response.finish_reasons": [turn.stop_reason],
                "scout.tool_calls": len(turn.tool_calls),
            },
        )
        if turn.request_id:
            current.set(**{"anthropic.request.id": turn.request_id})
        return turn


def _execute_tool_call(registry: ToolRegistry, call: ToolCall) -> ToolResult:
    """Run one tool call requested by the model. Never raises (except BaseException, e.g. Ctrl+C).

    Every failure becomes an is_error result the model can read and react to:
    unknown tool, invalid arguments (the tool does not run), ToolError (message
    written for the model), or an unexpected exception (a bug: logged, generic text).
    """
    tool = registry.get(call.name)
    if tool is None:
        return ToolResult(
            call.id, f"Unknown tool {call.name!r}. Available tools: {', '.join(registry.names())}.", is_error=True
        )

    try:
        args = tool.args_model.model_validate(call.arguments)
    except ValidationError as exc:
        return ToolResult(call.id, f"Invalid arguments for {call.name}: {_format_validation(exc)}", is_error=True)

    try:
        value = tool.fn(args)
    except ToolError as exc:
        return ToolResult(call.id, str(exc), is_error=True)
    except Exception:
        logger.exception("Tool %s failed", call.name)
        return ToolResult(call.id, f"Internal error in tool {call.name}. Try another approach.", is_error=True)

    return ToolResult(call.id, serialize_result(value))


def run_agent(
    question: str,
    *,
    llm: LLMClient,
    registry: ToolRegistry,
    system: str,
    max_iterations: int = 8,
) -> AgentResult:
    """Answer `question`, letting the model call tools until it gives a final answer."""
    with span("invoke_agent scout", **{"gen_ai.operation.name": "invoke_agent", "gen_ai.request.model": llm.model}) as root:
        outcome = _run(question, llm=llm, registry=registry, system=system, max_iterations=max_iterations)
        root.set(
            **_usage_attributes(llm.model, outcome.usage),
            **{
                "scout.status": outcome.status,
                "scout.iterations": outcome.iterations,
                "scout.tool_calls": len(outcome.tool_calls),
            },
        )
        if outcome.status != "completed":
            root.status = "error"
        return outcome


def _run(question: str, *, llm: LLMClient, registry: ToolRegistry, system: str, max_iterations: int) -> AgentResult:
    messages: list[Message] = [UserMessage(question)]
    tool_calls: list[ToolCall] = []
    usage = Usage()
    specs = registry.specs()

    def result(answer: str, status: AgentStatus, iterations: int) -> AgentResult:
        return AgentResult(answer, status, iterations, tool_calls, usage, messages)

    for iteration in range(1, max_iterations + 1):
        turn = _complete(llm, system, messages, specs)
        usage = usage + turn.usage
        messages.append(turn)  # the object itself: it carries raw thinking blocks for replay

        if turn.stop_reason == "tool_use" and turn.tool_calls:
            tool_calls.extend(turn.tool_calls)
            messages.append(ToolResultsMessage([execute_tool_call(registry, call) for call in turn.tool_calls]))
            continue
        if turn.stop_reason == "max_tokens":
            return result(turn.text or "The answer was cut off (max_tokens reached).", "max_tokens", iteration)
        if turn.stop_reason == "refusal":
            return result(turn.text or "The model declined to answer this question.", "refusal", iteration)
        # end_turn, and anything unexpected ("other"), ends with whatever text we have.
        return result(turn.text, "completed", iteration)

    return result(
        f"Stopped after {max_iterations} model calls without a final answer. "
        "Try a narrower question or raise SCOUT_MAX_ITERATIONS.",
        "max_iterations",
        max_iterations,
    )


def _format_validation(exc: ValidationError) -> str:
    """Compact 'field: problem' list; pydantic's default text is long and includes docs URLs."""
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc']) or '(arguments)'}: {error['msg']}"
        for error in exc.errors(include_url=False)
    )
