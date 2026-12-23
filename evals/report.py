"""Gates (metric >= threshold) and the Markdown/JSON reports."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

from scout.llm.base import Usage

from .checks import Check
from .judge import Verdict
from .retrieval import K, RetrievalMetrics

THRESHOLDS_PATH = Path(__file__).resolve().parent / "thresholds.yaml"


@dataclass
class CaseOutcome:
    case_id: str
    question: str
    answer: str = ""
    checks: list[Check] = field(default_factory=list)
    verdict: Verdict | None = None
    tools: list[str] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    judge_usage: Usage = field(default_factory=Usage)
    seconds: float = 0.0
    error: str = ""  # API failure: the case counts as failed

    @property
    def checks_passed(self) -> bool:
        return not self.error and all(check.passed for check in self.checks)

    @property
    def judge_passed(self) -> bool:
        return not self.error and self.verdict is not None and self.verdict.passed

    @property
    def passed(self) -> bool:
        return self.checks_passed and self.judge_passed

    def problems(self) -> str:
        if self.error:
            return self.error
        parts = [f"{check.name}: {check.detail}" for check in self.checks if not check.passed]
        if self.verdict and not self.verdict.passed:
            failed = [name for name in ("faithful", "answers_question", "meets_expectation") if not getattr(self.verdict, name)]
            parts.append(f"judge ({', '.join(failed)}): {self.verdict.reasoning}")
        return "; ".join(parts)


@dataclass(frozen=True)
class Gate:
    metric: str
    value: float
    threshold: float

    @property
    def passed(self) -> bool:
        return self.value >= self.threshold - 1e-9


def load_thresholds(path: Path = THRESHOLDS_PATH) -> dict[str, float]:
    return {name: float(value) for name, value in yaml.safe_load(path.read_text(encoding="utf-8")).items()}


def retrieval_values(metrics: RetrievalMetrics) -> dict[str, float]:
    return {
        "retrieval_hit_rate": metrics.hit_rate,
        "retrieval_recall": metrics.recall,
        "retrieval_mrr": metrics.mrr,
        "retrieval_off_topic_rejected": metrics.off_topic_rejected,
    }


def agent_values(outcomes: Sequence[CaseOutcome]) -> dict[str, float]:
    def rate(flags: Sequence[bool]) -> float:
        return sum(flags) / len(flags) if flags else 0.0

    return {
        "agent_pass_rate": rate([outcome.passed for outcome in outcomes]),
        "agent_checks_rate": rate([outcome.checks_passed for outcome in outcomes]),
        "agent_grounded_rate": rate(
            [not o.error and all(c.passed for c in o.checks if c.name == "grounded") for o in outcomes]
        ),
        "agent_judge_rate": rate([outcome.judge_passed for outcome in outcomes]),
    }


def apply_gates(values: Mapping[str, float], thresholds: Mapping[str, float]) -> list[Gate]:
    """Gate every measured metric that has a threshold; metrics of suites that didn't run are skipped."""
    return [Gate(name, values[name], threshold) for name, threshold in thresholds.items() if name in values]


def gates_markdown(gates: Sequence[Gate]) -> str:
    lines = ["| Metric | Value | Minimum | |", "|---|---|---|---|"]
    lines += [
        f"| {gate.metric} | {gate.value:.2f} | {gate.threshold:.2f} | {'✅' if gate.passed else '❌'} |" for gate in gates
    ]
    return "\n".join(lines)


def sweep_markdown(rows: Sequence[RetrievalMetrics]) -> str:
    lines = [
        f"| min_score | hit rate@{K} | recall@{K} | MRR | off-topic rejected | near-topic rejected |",
        "|---|---|---|---|---|---|",
    ]
    lines += [
        f"| {row.min_score:.2f} | {row.hit_rate:.2f} | {row.recall:.2f} | {row.mrr:.2f} "
        f"| {row.off_topic_rejected:.2f} | {row.near_topic_rejected:.2f} |"
        for row in rows
    ]
    return "\n".join(lines)


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def cases_markdown(outcomes: Sequence[CaseOutcome]) -> str:
    lines = ["| Case | Checks | Judge | Problems |", "|---|---|---|---|"]
    lines += [
        f"| {o.case_id} | {'✅' if o.checks_passed else '❌'} | {'✅' if o.judge_passed else '❌'} | {_cell(o.problems())} |"
        for o in outcomes
    ]
    return "\n".join(lines)


def outcome_json(outcome: CaseOutcome) -> dict[str, object]:
    data = asdict(outcome) | {"passed": outcome.passed}
    data["verdict"] = outcome.verdict.model_dump() if outcome.verdict else None
    return data
