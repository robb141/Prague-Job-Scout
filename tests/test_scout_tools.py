import json
from datetime import datetime, timedelta, timezone

import pytest
from anthropic.types import Message as AnthropicMessage
from pydantic import ValidationError

from scout.data.repository import JobRepository
from scout.llm.anthropic_client import from_response, to_message_param
from scout.llm.base import AssistantTurn, ToolCall, ToolResult, ToolResultsMessage, Usage, UserMessage
from scout.llm.pricing import cost_usd
from scout.tools import ToolError, build_registry
from scout.tools.jobs import GetJobDetailArgs, ListNewJobsArgs, SearchJobsArgs
from scout.tools.cv import MatchWithCvArgs
from scout.tools.registry import shorten, serialize_result

RUN = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)


def record(source_id, title, company="Acme", summary="", district="Praha 8", first_seen=RUN, last_seen=RUN):
    return {
        "id": f"test:{source_id}",
        "source": "test",
        "source_id": source_id,
        "title": title,
        "company": company,
        "url": f"https://example.com/{source_id}",
        "location": "Praha",
        "district_match": district,
        "posted_date": "",
        "company_description": "",
        "summary": summary,
        "matched_query": "DevOps",
        "first_seen_at": first_seen.isoformat(),
        "last_seen_at": last_seen.isoformat(),
    }


@pytest.fixture
def repo(tmp_path):
    records = [
        record("1", "DevOps Engineer", summary="Azure DevOps, CI/CD, možnost práce z domova"),
        record("2", "Python vývojář", company="Seznam", district="Praha 5", first_seen=RUN - timedelta(days=20)),
        record("3", "Platform Engineer", summary="Kubernetes, hybrid", first_seen=RUN - timedelta(days=2)),
        # Not seen in the latest run -> treated as closed.
        record("old", "DevOps Lead", first_seen=RUN - timedelta(days=30), last_seen=RUN - timedelta(days=10)),
    ]
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps({"version": 1, "jobs": records}), encoding="utf-8")
    return JobRepository.load(path)


@pytest.fixture
def registry(repo, tmp_path):
    cv = tmp_path / "cv.md"
    cv.write_text("# Robert\nAzure DevOps, Python, PowerShell", encoding="utf-8")
    return build_registry(repo, cv)


def run(registry, name, **arguments):
    tool = registry.get(name)
    return tool.fn(tool.args_model.model_validate(arguments))


# --- repository ---------------------------------------------------------------

def test_search_ignores_case_and_diacritics_and_closed_jobs(repo):
    assert [job.id for job in repo.search(["devops"])] == ["test:1"]
    assert [job.id for job in repo.search(["VYVOJAR"])] == ["test:2"]
    assert [job.id for job in repo.search(["z domova"])] == ["test:1"]


def test_search_match_all_vs_any(repo):
    assert {job.id for job in repo.search(["ci/cd", "kubernetes"], "any")} == {"test:1", "test:3"}
    assert repo.search(["ci/cd", "kubernetes"], "all") == []


def test_search_filters_company_and_district(repo):
    assert [job.id for job in repo.search(company="seznam")] == ["test:2"]
    assert [job.id for job in repo.search(district="Praha 5")] == ["test:2"]


def test_new_since_newest_first(repo):
    jobs = repo.new_since(RUN - timedelta(days=7))
    assert [job.id for job in jobs] == ["test:1", "test:3"]


# --- tools --------------------------------------------------------------------

def test_registry_exposes_four_tools_with_strict_schemas(registry):
    specs = {spec.name: spec for spec in registry.specs()}
    assert set(specs) == {"search_jobs", "get_job_detail", "list_new_jobs", "match_with_cv"}
    for spec in specs.values():
        assert spec.input_schema["type"] == "object"
        assert spec.input_schema["additionalProperties"] is False
        assert spec.description


def test_search_jobs_tool_reports_truncation_and_empty_results(registry):
    result = run(registry, "search_jobs", keywords=[], limit=1)
    assert result.total_matches == 3 and result.returned == 1
    assert "Showing 1 of 3" in result.note

    empty = run(registry, "search_jobs", keywords=["cobol"])
    assert empty.total_matches == 0 and "No jobs matched" in empty.note


def test_get_job_detail_unknown_id_raises_tool_error(registry):
    with pytest.raises(ToolError, match="search_jobs"):
        run(registry, "get_job_detail", job_id="nope")
    assert run(registry, "get_job_detail", job_id="test:1").title == "DevOps Engineer"


def test_list_new_jobs_uses_clock(repo):
    from scout.tools.jobs import make_job_tools

    tool = {t.name: t for t in make_job_tools(repo, now=lambda: RUN)}["list_new_jobs"]
    result = tool.fn(ListNewJobsArgs(days=7, keywords=["kubernetes"]))
    assert [job.id for job in result.jobs] == ["test:3"]


def test_match_with_cv_returns_job_and_cv(registry):
    result = run(registry, "match_with_cv", job_id="test:1")
    assert result.job.id == "test:1"
    assert "PowerShell" in result.cv_markdown


def test_match_with_cv_without_cv_file(repo, tmp_path):
    registry = build_registry(repo, tmp_path / "missing.md")
    with pytest.raises(ToolError, match="cv.md"):
        run(registry, "match_with_cv", job_id="test:1")


def test_args_models_reject_bad_input():
    with pytest.raises(ValidationError):
        SearchJobsArgs.model_validate({"keywords": "devops"})  # not a list
    with pytest.raises(ValidationError):
        SearchJobsArgs.model_validate({"limit": 500})
    with pytest.raises(ValidationError):
        GetJobDetailArgs.model_validate({"job_id": "x", "extra": 1})
    with pytest.raises(ValidationError):
        MatchWithCvArgs.model_validate({})


def test_serialize_result_is_compact_json(registry):
    text = serialize_result(run(registry, "get_job_detail", job_id="test:1"))
    assert json.loads(text)["id"] == "test:1"
    assert "z domova" in text  # ensure_ascii=False keeps Czech readable (and cheaper)


# --- Anthropic adapter (no network) -------------------------------------------

def test_from_response_maps_blocks_and_keeps_raw():
    response = AnthropicMessage.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-haiku-5-5",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "sig"},
                {"type": "text", "text": "Searching."},
                {"type": "tool_use", "id": "toolu_1", "name": "search_jobs", "input": {"keywords": ["devops"]}},
            ],
            "stop_reason": "tool_use",
            "stop_sequence": None,
            "usage": {"input_tokens": 50, "output_tokens": 10},
        }
    )

    turn = from_response(response)

    assert turn.stop_reason == "tool_use"
    assert turn.text == "Searching."
    assert turn.tool_calls == [ToolCall("toolu_1", "search_jobs", {"keywords": ["devops"]})]
    assert turn.usage == Usage(input_tokens=50, output_tokens=10)
    # Thinking block must survive for replay.
    assert to_message_param(turn) == {"role": "assistant", "content": response.content}


def test_to_message_param_shapes():
    assert to_message_param(UserMessage("hi")) == {"role": "user", "content": "hi"}

    results = ToolResultsMessage([ToolResult("toolu_1", "ok"), ToolResult("toolu_2", "boom", is_error=True)])
    assert to_message_param(results) == {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"},
            {"type": "tool_result", "tool_use_id": "toolu_2", "content": "boom", "is_error": True},
        ],
    }

    rebuilt = AssistantTurn("", [ToolCall("toolu_1", "x", {"a": 1})], "tool_use", Usage(), "m")
    assert to_message_param(rebuilt)["content"] == [
        {"type": "tool_use", "id": "toolu_1", "name": "x", "input": {"a": 1}}
    ]


def test_cost_usd():
    assert cost_usd("claude-haiku-5-5", Usage(input_tokens=1_000_000, output_tokens=1_000_000)) == pytest.approx(0.60)
    assert cost_usd("unknown-model", Usage(input_tokens=1)) is None


def test_shorten_never_cuts_a_word():
    assert shorten("used by 14 product teams", 14) == "used by 14 …"
    assert shorten("short", 14) == "short"
