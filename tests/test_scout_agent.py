"""Specification for scout/agent.py (the Phase 1 exercise).

These tests use a scripted fake LLM, so they need no API key and cost nothing.
They fail with NotImplementedError until you implement the loop.
"""

import pytest
from pydantic import BaseModel, ConfigDict

from scout.agent import execute_tool_call, run_agent
from scout.llm.base import AssistantTurn, ToolCall, ToolResultsMessage, Usage, UserMessage
from scout.llm.fake import FakeLLMClient, text_turn, tool_turn
from scout.tools.registry import Tool, ToolError, ToolRegistry

SYSTEM = "test system prompt"


class AddArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    a: int
    b: int


class NoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


@pytest.fixture
def calls():
    """Records which tool functions actually ran."""
    return []


@pytest.fixture
def registry(calls):
    def add(args: AddArgs) -> dict:
        calls.append("add")
        return {"sum": args.a + args.b}

    def not_found(args: NoArgs) -> dict:
        calls.append("not_found")
        raise ToolError("Nothing here, try search instead.")

    def broken(args: NoArgs) -> dict:
        calls.append("broken")
        raise ZeroDivisionError("division by zero")

    return ToolRegistry(
        [
            Tool("add", "Add two integers.", AddArgs, add),
            Tool("not_found", "Always fails politely.", NoArgs, not_found),
            Tool("broken", "Has a bug.", NoArgs, broken),
        ]
    )


# --- execute_tool_call ----------------------------------------------------------

def test_successful_call_returns_serialized_result(registry):
    result = execute_tool_call(registry, ToolCall("c1", "add", {"a": 2, "b": 3}))
    assert result.call_id == "c1"
    assert result.is_error is False
    assert result.content == '{"sum":5}'


def test_unknown_tool_is_an_error_listing_available_tools(registry):
    result = execute_tool_call(registry, ToolCall("c1", "multiply", {}))
    assert result.is_error is True
    assert result.call_id == "c1"
    assert "multiply" in result.content
    assert "add" in result.content  # tell the model what it *can* call


@pytest.mark.parametrize(
    "arguments",
    [
        {"a": "two", "b": 3},  # wrong type
        {"a": 2},  # missing field
        {"a": 2, "b": 3, "c": 4},  # unexpected field
    ],
)
def test_invalid_arguments_are_rejected_before_the_tool_runs(registry, calls, arguments):
    result = execute_tool_call(registry, ToolCall("c1", "add", arguments))
    assert result.is_error is True
    assert calls == []  # validation happens BEFORE execution
    assert "add" in result.content


def test_tool_error_message_is_passed_to_the_model(registry):
    result = execute_tool_call(registry, ToolCall("c1", "not_found", {}))
    assert result.is_error is True
    assert "try search instead" in result.content


def test_unexpected_exception_does_not_crash(registry):
    result = execute_tool_call(registry, ToolCall("c1", "broken", {}))
    assert result.is_error is True
    assert "broken" in result.content


# --- run_agent -------------------------------------------------------------------

def test_direct_answer_without_tools(registry):
    llm = FakeLLMClient([text_turn("Hello!")])

    result = run_agent("Hi", llm=llm, registry=registry, system=SYSTEM)

    assert result.answer == "Hello!"
    assert result.status == "completed"
    assert result.iterations == 1
    assert result.tool_calls == []
    request = llm.requests[0]
    assert request.system == SYSTEM
    assert request.messages == [UserMessage("Hi")]
    assert [tool.name for tool in request.tools] == ["add", "not_found", "broken"]


def test_one_tool_round_trip(registry, calls):
    call = ToolCall("c1", "add", {"a": 2, "b": 3})
    first = tool_turn(call, usage=Usage(input_tokens=100, output_tokens=10))
    llm = FakeLLMClient([first, text_turn("2 + 3 = 5", usage=Usage(input_tokens=150, output_tokens=5))])

    result = run_agent("What is 2+3?", llm=llm, registry=registry, system=SYSTEM)

    assert result.status == "completed"
    assert result.answer == "2 + 3 = 5"
    assert result.iterations == 2
    assert result.tool_calls == [call]
    assert calls == ["add"]
    assert result.usage == Usage(input_tokens=250, output_tokens=15)

    # The second request carries the whole conversation in the right rhythm.
    user, assistant, tool_results = llm.requests[1].messages
    assert user == UserMessage("What is 2+3?")
    assert assistant is first
    assert isinstance(tool_results, ToolResultsMessage)
    assert [(r.call_id, r.is_error) for r in tool_results.results] == [("c1", False)]


def test_parallel_tool_calls_go_back_in_one_message_in_order(registry):
    llm = FakeLLMClient(
        [
            tool_turn(ToolCall("c1", "add", {"a": 1, "b": 1}), ToolCall("c2", "add", {"a": 2, "b": 2})),
            text_turn("2 and 4"),
        ]
    )

    run_agent("q", llm=llm, registry=registry, system=SYSTEM)

    messages = llm.requests[1].messages
    assert len(messages) == 3
    assert [r.call_id for r in messages[2].results] == ["c1", "c2"]


def test_model_recovers_from_a_tool_error(registry):
    llm = FakeLLMClient(
        [
            tool_turn(ToolCall("c1", "add", {"a": "x", "b": 1})),
            text_turn("Sorry, I could not compute that."),
        ]
    )

    result = run_agent("q", llm=llm, registry=registry, system=SYSTEM)

    assert result.status == "completed"
    assert llm.requests[1].messages[2].results[0].is_error is True


def test_max_iterations_guard(registry):
    looping = [tool_turn(ToolCall(f"c{i}", "add", {"a": 1, "b": 1})) for i in range(10)]
    llm = FakeLLMClient(looping)

    result = run_agent("q", llm=llm, registry=registry, system=SYSTEM, max_iterations=3)

    assert result.status == "max_iterations"
    assert result.iterations == 3
    assert len(llm.requests) == 3
    assert result.answer  # explain why we stopped instead of returning nothing


def test_truncated_turn_stops_without_running_tools(registry, calls):
    truncated = AssistantTurn(
        text="Partial answer",
        tool_calls=[ToolCall("c1", "add", {"a": 1})],
        stop_reason="max_tokens",
        usage=Usage(),
        model="fake-model",
    )
    llm = FakeLLMClient([truncated])

    result = run_agent("q", llm=llm, registry=registry, system=SYSTEM)

    assert result.status == "max_tokens"
    assert calls == []


def test_refusal_is_reported(registry):
    llm = FakeLLMClient([text_turn("", stop_reason="refusal")])

    result = run_agent("q", llm=llm, registry=registry, system=SYSTEM)

    assert result.status == "refusal"
    assert result.answer
