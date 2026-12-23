"""CLI: python -m evals.run [--suite retrieval|judge|agent] [--case ID] [--repeat N]

Exit codes: 0 all gates passed, 1 a metric is below its threshold, 2 bad
arguments or missing credentials (so a setup problem never looks like a
quality regression).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

import anthropic
import openai

from scout.agent import run_agent
from scout.data.repository import JobRepository
from scout.llm.anthropic_client import AnthropicClient, is_auth_error
from scout.llm.base import LLMClient, Usage
from scout.llm.pricing import cost_usd
from scout.prompts import PROMPT_VERSION, SYSTEM_PROMPT
from scout.rag.embeddings import Embedder, OpenAIEmbedder
from scout.rag.retriever import Retriever
from scout.rag.store import VectorStore
from scout.settings import Settings
from scout.tools import build_registry

from . import report
from .checks import evidence_text, run_checks
from .dataset import (
    CV_PATH,
    AgentCase,
    JudgeCase,
    load_agent_cases,
    load_corpus,
    load_judge_cases,
    load_retrieval_queries,
)
from .judge import AnthropicJudge, Judge
from .report import CaseOutcome
from .retrieval import build_index, run_queries, score, sweep

SUITES = ("retrieval", "judge", "agent")
DEFAULT_JUDGE_MODEL = "claude-haiku-5-5"


def run_case(
    case: AgentCase,
    *,
    llm: LLMClient,
    judge: Judge,
    repo: JobRepository,
    store: VectorStore,
    embedder: Embedder,
    settings: Settings,
) -> CaseOutcome:
    outcome = CaseOutcome(case.id, case.question)
    started = time.perf_counter()
    try:
        retriever = Retriever(embedder, store, repo, settings.min_score)
        result = run_agent(
            case.question,
            llm=llm,
            registry=build_registry(repo, CV_PATH, retriever),
            system=SYSTEM_PROMPT,
            max_iterations=settings.max_iterations,
        )
        outcome.seconds = round(time.perf_counter() - started, 1)
        outcome.answer, outcome.usage = result.answer, result.usage
        outcome.tools = [call.name for call in result.tool_calls]
        outcome.checks = run_checks(case, result, {job.id for job in repo.all()})
        judgement = judge.grade(
            question=case.question, evidence=evidence_text(result), expect=case.expect, answer=result.answer
        )
        outcome.verdict, outcome.judge_usage = judgement.verdict, judgement.usage
    except anthropic.AuthenticationError:
        raise
    except (anthropic.APIError, RuntimeError) as exc:
        # One flaky call must not lose the other results; the case counts as failed.
        outcome.error = f"{type(exc).__name__}: {exc}"
    return outcome


def run_judge_cases(cases: Sequence[JudgeCase], judge: Judge) -> tuple[list[tuple[JudgeCase, bool, str]], Usage]:
    """(case, judge agreed with the label, reasoning) for each hand-labelled answer."""

    def grade(case: JudgeCase):
        return judge.grade(question=case.question, evidence=case.evidence, expect=case.expect, answer=case.answer)

    with ThreadPoolExecutor(max_workers=4) as pool:
        judgements = list(pool.map(grade, cases))
    usage = sum((judgement.usage for judgement in judgements), Usage())
    return [
        (case, judgement.verdict.passed == case.good, judgement.verdict.reasoning)
        for case, judgement in zip(cases, judgements, strict=True)
    ], usage


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__.splitlines()[0])
    parser.add_argument("--suite", action="append", choices=SUITES, help="Run only this suite (repeatable). Default: all.")
    parser.add_argument("--case", action="append", help="Run only this agent case (repeatable); gates are not applied.")
    parser.add_argument("--repeat", type=int, default=1, help="Run every agent case N times, to see run-to-run variation.")
    parser.add_argument("--judge-model", default=os.environ.get("SCOUT_JUDGE_MODEL", DEFAULT_JUDGE_MODEL))
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--report", type=Path, help="Write full results, including answers, as JSON.")
    parser.add_argument("--summary", type=Path, help="Append the Markdown report to this file (for $GITHUB_STEP_SUMMARY).")
    args = parser.parse_args(argv)

    suites = args.suite or (["agent"] if args.case else list(SUITES))
    cases = load_agent_cases()
    if args.case:
        unknown = set(args.case) - {case.id for case in cases}
        if unknown:
            parser.error(f"unknown case: {', '.join(sorted(unknown))}")
        cases = [case for case in cases if case.id in args.case]
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    if {"retrieval", "agent"} & set(suites) and not os.environ.get("OPENAI_API_KEY"):
        print("OPENAI_API_KEY is not set (needed for embeddings).", file=sys.stderr)
        return 2

    settings = Settings.from_env()
    try:
        markdown, values, data = _run(suites, cases * args.repeat, settings, args.judge_model, args.workers)
    except (anthropic.AuthenticationError, TypeError) as exc:
        if not is_auth_error(exc):
            raise
        print("Not authenticated: run `ant auth login` or set ANTHROPIC_API_KEY.", file=sys.stderr)
        return 2
    except (anthropic.APIError, openai.APIError) as exc:
        print(f"API error, no results: {exc}", file=sys.stderr)
        return 2

    gates = [] if args.case else report.apply_gates(values, report.load_thresholds())
    if gates:
        markdown.insert(1, report.gates_markdown(gates))
    text = "\n\n".join(markdown) + "\n"
    print(text)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as summary_file:
            summary_file.write(text)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        data["gates"] = [asdict(gate) | {"passed": gate.passed} for gate in gates]
        args.report.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    failed = [gate.metric for gate in gates if not gate.passed]
    if failed:
        print(f"FAILED: below threshold: {', '.join(failed)}", file=sys.stderr)
    return 1 if failed else 0


def _run(
    suites: Sequence[str], cases: Sequence[AgentCase], settings: Settings, judge_model: str, workers: int
) -> tuple[list[str], dict[str, float], dict[str, object]]:
    markdown = [f"## Scout evals\n\nModel `{settings.model}`, judge `{judge_model}`, prompt v{PROMPT_VERSION}"]
    values: dict[str, float] = {}
    data: dict[str, object] = {"model": settings.model, "judge_model": judge_model, "prompt_version": PROMPT_VERSION}
    total_cost = 0.0

    repo = load_corpus()

    def new_embedder() -> OpenAIEmbedder:
        # One per case, so its token counter stays correct without locks.
        return OpenAIEmbedder(settings.embedding_model, settings.embedding_dimensions)

    if "retrieval" in suites or "agent" in suites:
        embedder = new_embedder()
        store = build_index(repo, embedder)

    if "retrieval" in suites:
        results = run_queries(load_retrieval_queries(), repo, embedder, store)
        values |= report.retrieval_values(score(results, settings.min_score))
        markdown.append(f"### Retrieval\n\nCurrent `min_score`: {settings.min_score:.2f}\n\n{report.sweep_markdown(sweep(results))}")
        data["retrieval"] = [{**result.query.model_dump(), "ranked": result.ranked} for result in results]

    if "judge" in suites:
        judged, usage = run_judge_cases(load_judge_cases(), AnthropicJudge(judge_model))
        total_cost += cost_usd(judge_model, usage) or 0.0
        values["judge_agreement"] = sum(agreed for _, agreed, _ in judged) / len(judged)
        wrong = [f"- {case.id}: label is {'good' if case.good else 'bad'}, judge said: {why}" for case, agreed, why in judged if not agreed]
        markdown.append(
            f"### Judge check\n\nAgrees with {sum(a for _, a, _ in judged)} of {len(judged)} hand-labelled answers."
            + ("\n\n" + "\n".join(wrong) if wrong else "")
        )
        data["judge_check"] = [{"id": case.id, "agreed": agreed, "reasoning": why} for case, agreed, why in judged]

    if "agent" in suites:
        llm = AnthropicClient(settings.model, max_tokens=settings.max_tokens, effort=settings.effort)
        judge = AnthropicJudge(judge_model)

        def run_one(case: AgentCase) -> tuple[CaseOutcome, float]:
            case_embedder = new_embedder()
            outcome = run_case(
                case, llm=llm, judge=judge, repo=repo, store=store, embedder=case_embedder, settings=settings
            )
            return outcome, case_embedder.cost_usd() or 0.0

        with ThreadPoolExecutor(max_workers=workers) as pool:
            pairs = list(pool.map(run_one, cases))
        outcomes = [outcome for outcome, _ in pairs]
        values |= report.agent_values(outcomes)
        agent_cost = (cost_usd(settings.model, sum((o.usage for o in outcomes), Usage())) or 0.0) + sum(c for _, c in pairs)
        judge_cost = cost_usd(judge_model, sum((o.judge_usage for o in outcomes), Usage())) or 0.0
        total_cost += agent_cost + judge_cost
        passed = sum(outcome.passed for outcome in outcomes)
        markdown.append(
            f"### Agent\n\n{passed} of {len(outcomes)} runs passed both the checks and the judge. "
            f"Average {sum(o.seconds for o in outcomes) / len(outcomes):.1f} s and "
            f"${agent_cost / len(outcomes):.4f} per question.\n\n{report.cases_markdown(outcomes)}"
        )
        data["agent"] = [report.outcome_json(outcome) for outcome in outcomes]

    if "retrieval" in suites or "agent" in suites:
        total_cost += embedder.cost_usd() or 0.0
    markdown.append(f"Total cost of this run: ${total_cost:.4f}")
    data |= {"metrics": values, "cost_usd": round(total_cost, 5)}
    return markdown, values, data


if __name__ == "__main__":
    raise SystemExit(main())
