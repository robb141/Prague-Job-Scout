"""Traces and logs: correct structure, and nothing private in them."""

from __future__ import annotations

import io
import json
import logging
from datetime import datetime, timezone

import pytest

from scout.agent import run_agent
from scout.data.repository import Job, JobRepository
from scout.llm.base import ToolCall, Usage
from scout.llm.fake import FakeLLMClient, text_turn, tool_turn
from scout.observability import configure_logging, redact_url, span, start_trace, waterfall
from scout.tools import build_registry

NOW = datetime(2026, 12, 23, tzinfo=timezone.utc)
CV_MARKER = "PRIVATE-CV-LINE-7d1f"
SECRET = "sk-ant-api03-not-a-real-key"


@pytest.fixture
def logs(monkeypatch):
    """Capture every log line, at DEBUG, as parsed JSON."""
    stream = io.StringIO()
    configure_logging({"SCOUT_LOG_FORMAT": "json", "SCOUT_LOG_LEVEL": "DEBUG"}, stream=stream)
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    yield lambda: [json.loads(line) for line in stream.getvalue().splitlines()]
    logging.getLogger().handlers.clear()


def cv_run(tmp_path):
    cv = tmp_path / "cv.md"
    cv.write_text(f"# CV\n{CV_MARKER}\n", encoding="utf-8")
    job = Job("test:1", "test", "DevOps Engineer", "Acme", "https://example.com/1", "Praha", "Praha 8", "",
              "Terraform", "", NOW, NOW)
    llm = FakeLLMClient(
        [
            tool_turn(ToolCall("c1", "match_with_cv", {"job_id": "test:1"}), usage=Usage(1000, 50, 200, 10)),
            text_turn("Fit 7/10."),
        ],
        model="claude-haiku-5-5",
    )
    with start_trace() as trace:
        result = run_agent("How do I fit?", llm=llm, registry=build_registry(JobRepository([job]), cv), system="s")
    return trace, result


def test_spans_form_a_tree_with_usage_and_cost(tmp_path, logs):
    trace, result = cv_run(tmp_path)
    by_name = {}
    for item in trace.spans:
        by_name.setdefault(item.name, []).append(item)
    root = by_name["invoke_agent scout"][0]
    chats = by_name["chat claude-haiku-5-5"]
    tool = by_name["execute_tool match_with_cv"][0]

    assert root.parent_id is None and len(chats) == 2
    assert {item.parent_id for item in [*chats, tool]} == {root.span_id}
    assert {item.trace_id for item in trace.spans} == {trace.trace_id}
    first = chats[0].attributes
    assert first["gen_ai.usage.input_tokens"] == 1000 + 200 + 10  # OpenTelemetry counts cache tokens as input
    assert first["gen_ai.usage.cache_read.input_tokens"] == 200
    assert first["gen_ai.response.finish_reasons"] == ["tool_use"]
    assert first["scout.cost_usd"] > 0
    assert root.attributes["scout.iterations"] == result.iterations == 2
    assert tool.attributes["scout.tool.result_chars"] > 0


def test_logs_are_json_and_never_contain_the_cv_secrets_or_arguments(tmp_path, logs):
    cv_run(tmp_path)
    lines = logs()
    spans = [line for line in lines if line.get("event") == "span"]
    assert len(spans) == 4 and all(line["trace_id"] == spans[0]["trace_id"] for line in spans)
    everything = json.dumps(lines)
    assert CV_MARKER not in everything
    assert SECRET not in everything
    assert "test:1" not in everything  # tool arguments are content: off by default


def test_tool_arguments_are_logged_only_when_asked(tmp_path, logs, monkeypatch):
    monkeypatch.setenv("SCOUT_LOG_CONTENT", "true")
    cv_run(tmp_path)
    everything = json.dumps(logs())
    assert "test:1" in everything
    assert CV_MARKER not in everything  # results never, even then


def test_failures_mark_the_span_as_error():
    with start_trace() as trace:
        with pytest.raises(ValueError), span("outer"), span("inner"):
            raise ValueError("boom")
    assert [(s.name, s.status, s.attributes.get("error.type")) for s in trace.spans] == [
        ("inner", "error", "ValueError"),
        ("outer", "error", "ValueError"),
    ]


def test_waterfall_shows_nesting_tokens_and_cost(tmp_path):
    trace, _ = cv_run(tmp_path)
    text = waterfall(trace)
    assert "invoke_agent scout" in text and "    chat claude-haiku-5-5" in text
    assert "1210 in / 50 out" in text and "$" in text


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("postgresql://scout:s3cret@db:5432/scout", "postgresql://scout:***@db:5432/scout"),
        ("postgresql://localhost/scout", "postgresql://localhost/scout"),
    ],
)
def test_redact_url(url, expected):
    assert redact_url(url) == expected
