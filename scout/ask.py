"""CLI: python -m scout.ask "Which jobs ask for CI/CD and offer hybrid work?" """

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import replace

import anthropic

from scout.agent import AgentResult, run_agent
from scout.data.details import DetailCache
from scout.data.repository import JobRepository
from scout.llm.anthropic_client import AnthropicClient, is_auth_error
from scout.llm.pricing import cost_usd
from scout.prompts import SYSTEM_PROMPT
from scout.rag import open_retriever
from scout.settings import Settings
from scout.tools import build_registry


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ask the Prague Job Scout assistant a question.")
    parser.add_argument("question")
    parser.add_argument("--model", help="Override SCOUT_MODEL.")
    parser.add_argument("--max-iterations", type=int, help="Override SCOUT_MAX_ITERATIONS.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Print each tool call.")
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    if args.model:
        settings = replace(settings, model=args.model)
    if args.max_iterations:
        settings = replace(settings, max_iterations=args.max_iterations)

    try:
        repo = JobRepository.load(settings.jobs_path, DetailCache(settings.details_path).texts())
    except FileNotFoundError:
        print(
            f"No job data at {settings.jobs_path}.\n"
            "Run `python -m findwork collect`, or fetch it from CI:\n"
            "  git fetch origin state && git show origin/state:jobs.json > data/jobs.json",
            file=sys.stderr,
        )
        return 2

    retriever, reason = open_retriever(settings, repo)
    if retriever is None:
        print(f"Note: semantic search is off ({reason}); using keyword search only.", file=sys.stderr)

    llm = AnthropicClient(settings.model, max_tokens=settings.max_tokens, effort=settings.effort)
    try:
        result = run_agent(
            args.question,
            llm=llm,
            registry=build_registry(repo, settings.cv_path, retriever),
            system=SYSTEM_PROMPT,
            max_iterations=settings.max_iterations,
        )
    except NotImplementedError as exc:
        print(f"{exc} (see docs/PHASE1_EXERCISE.md).", file=sys.stderr)
        return 3
    except (anthropic.AuthenticationError, TypeError) as exc:
        if not is_auth_error(exc):
            raise
        print("Not authenticated: run `ant auth login` or set ANTHROPIC_API_KEY.", file=sys.stderr)
        return 4
    except anthropic.APIError as exc:
        print(f"LLM API error: {exc}", file=sys.stderr)
        return 5

    print(result.answer)
    embedding_cost = getattr(retriever.embedder, "cost_usd", lambda: None)() if retriever else None
    _print_summary(result, settings.model, verbose=args.verbose, extra_cost=embedding_cost or 0.0)
    return 0 if result.status == "completed" else 1


def _print_summary(result: AgentResult, model: str, verbose: bool, extra_cost: float = 0.0) -> None:
    if verbose:
        for call in result.tool_calls:
            print(f"  tool: {call.name}({call.arguments})", file=sys.stderr)
    cost = cost_usd(model, result.usage)
    if cost is not None:
        cost += extra_cost  # query embeddings: tiny, but counted
    cost_text = f"${cost:.4f}" if cost is not None else "unknown cost"
    print(
        f"\n[{result.status}] {result.iterations} LLM calls, {len(result.tool_calls)} tool calls, "
        f"{result.usage.input_tokens} in / {result.usage.output_tokens} out tokens, {cost_text}",
        file=sys.stderr,
    )


if __name__ == "__main__":
    raise SystemExit(main())
