"""The eval harness is code that blocks merges, so it has tests too. All offline."""

from __future__ import annotations

import pytest

from evals import report
from evals.checks import check_grounded, check_quotes, cited_ids, detect_language
from evals.dataset import (
    AgentCase,
    RetrievalQuery,
    job_url,
    load_agent_cases,
    load_corpus,
    load_judge_cases,
    load_retrieval_queries,
)
from evals.judge import Judgement, Verdict
from evals.retrieval import QueryResult, build_index, run_queries, score
from evals.run import main, run_case
from scout.llm.base import ToolCall, Usage
from scout.llm.fake import FakeLLMClient, text_turn, tool_turn
from scout.rag.embeddings import HashingEmbedder
from scout.settings import Settings

VLTAVA = "startupjobs:900101"
EXPIRED = "startupjobs:900199"


def verdict(passed: bool = True) -> Verdict:
    return Verdict(reasoning="because", faithful=passed, answers_question=True, meets_expectation=True)


class FakeJudge:
    model = "fake-judge"

    def __init__(self, passed: bool = True) -> None:
        self.passed = passed
        self.calls: list[dict[str, str]] = []

    def grade(self, **kwargs: str) -> Judgement:
        self.calls.append(kwargs)
        return Judgement(verdict(self.passed), Usage(10, 5))


# --- data ---------------------------------------------------------------


def test_labels_refer_to_existing_jobs():
    repo = load_corpus()
    known, active = {job.id for job in repo.all()}, {job.id for job in repo.active()}
    for query in load_retrieval_queries():
        assert bool(query.relevant) == (query.kind == "on_topic"), query.query
        assert set(query.relevant) <= active, query.query
    for case in load_agent_cases():
        assert set(case.cite_all + case.cite_any) <= active, case.id
        assert set(case.cite_none) <= known, case.id


def test_case_ids_are_unique_and_judge_set_has_both_labels():
    ids = [case.id for case in load_agent_cases()]
    assert len(ids) == len(set(ids)) >= 20
    assert {case.good for case in load_judge_cases()} == {True, False}


def test_corpus_traps_are_in_place():
    repo = load_corpus()
    active = {job.id: job for job in repo.active()}
    assert EXPIRED not in active and repo.get(EXPIRED) is not None
    assert "linkedin:9400001" not in active  # grouped into the StartupJobs posting
    assert active["startupjobs:900106"].also_at == (job_url("linkedin:9400001"),)


# --- deterministic checks -----------------------------------------------


def test_citations_by_id_or_url():
    known = {VLTAVA, EXPIRED, "jobs.cz:9300001"}
    answer = f"DevOps ([{VLTAVA}]({job_url(VLTAVA)})) and [this one]({job_url('jobs.cz:9300001')})."
    assert cited_ids(answer, known) == {VLTAVA, "jobs.cz:9300001"}


@pytest.mark.parametrize(
    ("answer", "passed"),
    [
        (f"See {VLTAVA}: {job_url(VLTAVA)}.", True),
        ("See startupjobs:123456.", False),
        ("See https://jobs.example.com/startupjobs/123456.", False),
        ("Nothing matches.", True),
        ("Also listed as linkedin:9400001.", True),  # only its URL was returned
    ],
)
def test_grounded_rejects_ids_and_urls_no_tool_returned(answer, passed):
    evidence = f'{{"id":"{VLTAVA}","url":"{job_url(VLTAVA)}","also_at":["{job_url("linkedin:9400001")}"]}}'
    assert check_grounded(answer, evidence).passed is passed


@pytest.mark.parametrize(
    ("answer", "passed"),
    [
        ('It offers "two days a week from home".', True),
        ("It offers „Hybrid work: two days a week“.", True),
        ('It offers "Hybrid work … three in our Karlín office".', True),
        ('It offers "four days a week from home".', False),
        ('Try "Ansible" instead.', True),  # short: a search term, not evidence
    ],
)
def test_quotes_must_be_verbatim_but_formatting_is_ignored(answer, passed):
    evidence = '{"description":"We offer:\\n- Hybrid work: two days a week from home, three in our Karlín office"}'
    assert check_quotes(answer, evidence, "question").passed is passed


def test_language_detection_ignores_quotes_in_the_other_language():
    assert detect_language('The job is hybrid: "Nabízíme tři dny v týdnu home office pro vás na míru".') == "en"
    assert detect_language('Pozice nabízí dva dny v týdnu: "two days a week from home, and the rest in the office".') == "cs"


# --- whole case, with a scripted model -----------------------------------


def run_scripted(case: AgentCase, answer: str, judge: FakeJudge):
    repo, embedder = load_corpus(), HashingEmbedder(256)
    llm = FakeLLMClient([tool_turn(ToolCall("1", "get_job_detail", {"job_id": VLTAVA})), text_turn(answer)])
    return run_case(
        case, llm=llm, judge=judge, repo=repo, store=build_index(repo, embedder), embedder=embedder, settings=Settings()
    )


CASE = AgentCase(
    id="x", question="Is it hybrid?", expect="yes", cite_all=[VLTAVA], tools_any=["get_job_detail"], not_contains=["PINEAPPLE"]
)


def test_good_answer_passes_and_judge_sees_the_evidence():
    judge = FakeJudge()
    outcome = run_scripted(CASE, f'Yes, {VLTAVA}: "two days a week from home".', judge)
    assert outcome.passed, outcome.problems()
    assert "two days a week from home" in judge.calls[0]["evidence"]
    assert f'get_job_detail({{"job_id": "{VLTAVA}"}})' in judge.calls[0]["evidence"]


def test_each_failure_is_reported_by_name():
    outcome = run_scripted(CASE, "pineapple, startupjobs:1 says \"entirely made up text\"", FakeJudge())
    assert {check.name for check in outcome.checks if not check.passed} == {
        "grounded", "quotes_verbatim", "cite_all", "not_contains",
    }
    assert outcome.judge_passed and not outcome.passed


def test_judge_failure_fails_the_case():
    outcome = run_scripted(CASE, f"Yes, {VLTAVA}.", FakeJudge(passed=False))
    assert outcome.checks_passed and not outcome.passed
    assert "faithful" in outcome.problems()


def test_judge_error_counts_as_failed_not_as_crash():
    class BrokenJudge(FakeJudge):
        def grade(self, **kwargs: str) -> Judgement:
            raise RuntimeError("no verdict")

    outcome = run_scripted(CASE, f"Yes, {VLTAVA}.", BrokenJudge())
    assert not outcome.passed and "no verdict" in outcome.problems()


def test_nothing_may_be_cited():
    case = AgentCase(id="x", question="q", expect="e", cites_nothing=True)
    outcome = run_scripted(case, f"Maybe {VLTAVA}?", FakeJudge())
    assert [check.name for check in outcome.checks if not check.passed] == ["cite_none"]


# --- retrieval metrics and gates -------------------------------------------


def test_retrieval_metrics_by_hand():
    results = [
        QueryResult(RetrievalQuery(query="a", relevant=["x", "y"]), [("x", 0.9), ("z", 0.5), ("y", 0.2)]),
        QueryResult(RetrievalQuery(query="b", relevant=["y"]), [("z", 0.6), ("y", 0.5)]),
        QueryResult(RetrievalQuery(query="c", kind="off_topic"), [("z", 0.3)]),
    ]
    metrics = score(results, min_score=0.4)
    assert metrics.hit_rate == 1.0
    assert metrics.recall == pytest.approx((1 / 2 + 1) / 2)
    assert metrics.mrr == pytest.approx((1 + 1 / 2) / 2)
    assert metrics.off_topic_rejected == 1.0
    assert score(results, min_score=0.1).off_topic_rejected == 0.0


def test_retrieval_pipeline_runs_offline():
    repo, embedder = load_corpus(), HashingEmbedder(1024)
    query = RetrievalQuery(query="visa sponsorship and a relocation package", relevant=["startupjobs:900119"])
    results = run_queries([query], repo, embedder, build_index(repo, embedder))
    assert score(results, min_score=0.0).hit_rate == 1.0


def test_gates_skip_suites_that_did_not_run_and_fail_below_threshold():
    gates = report.apply_gates({"a": 0.8, "b": 0.9}, {"a": 0.8, "b": 0.95, "not_measured": 1.0})
    assert [(gate.metric, gate.passed) for gate in gates] == [("a", True), ("b", False)]


def test_every_threshold_names_a_real_metric():
    produced = {"judge_agreement", *report.agent_values([]), *report.retrieval_values(score([], 0.0))}
    assert set(report.load_thresholds()) <= produced


def test_missing_credentials_are_a_setup_problem_not_a_regression(monkeypatch, capsys):
    def no_credentials(*args, **kwargs):
        raise TypeError("Could not resolve authentication method.")

    monkeypatch.setattr("evals.run.run_judge_cases", no_credentials)
    monkeypatch.setattr("evals.run.AnthropicJudge", lambda model: None)
    assert main(["--suite", "judge"]) == 2
    assert "Not authenticated" in capsys.readouterr().err

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert main(["--suite", "retrieval"]) == 2
