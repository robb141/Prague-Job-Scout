"""Deterministic checks on an agent run: cheap, exact, and they never change their mind.

Anything code can decide is decided here. The LLM judge only gets the rest.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from scout.agent import AgentResult
from scout.data.repository import normalize
from scout.llm.base import AssistantTurn, ToolResultsMessage

from .dataset import AgentCase, job_url

_JOB_ID = re.compile(r"\b(?:jobs\.cz|prace\.cz|[a-z]+):\d[\w-]*")
_URL = re.compile(r"https?://[^\s)\]>\"'`|*,]+")
_QUOTE = re.compile(r"\"([^\"\n]+)\"|“([^”\n]+)”|„([^“”\n]+)[“”]")
MIN_QUOTE_WORDS = 4  # shorter quoted text is usually a search term or a product name

_STOPWORDS = {
    "cs": {"je", "na", "se", "ve", "pro", "že", "nabízí", "týdnu", "jsou", "ale", "dny", "den", "pozice", "při", "s"},
    "en": {"the", "is", "and", "of", "for", "with", "to", "in", "are", "that", "this", "from", "on", "work"},
}


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str = ""


def evidence_text(result: AgentResult) -> str:
    """Every tool call with its result: the only facts the answer may use.

    The calls are included because answers also describe the search itself
    ("nothing in the last 3 days"), and a judge can't verify that from results.
    """
    calls = {call.id: call for m in result.messages if isinstance(m, AssistantTurn) for call in m.tool_calls}
    return "\n\n".join(
        f"{calls[r.call_id].name}({json.dumps(calls[r.call_id].arguments, ensure_ascii=False)}) returned:\n{r.content}"
        for m in result.messages
        if isinstance(m, ToolResultsMessage)
        for r in m.results
    )


def _words(text: str) -> str:
    """Letters and digits only, single spaces: makes quote comparison ignore formatting."""
    return re.sub(r"[^a-z0-9]+", " ", normalize(text.replace("\\n", " ").replace('\\"', " "))).strip()


def cited_ids(answer: str, known_ids: set[str]) -> set[str]:
    """Jobs cited by id or by URL."""
    ids = set(_JOB_ID.findall(answer))
    urls = {url.rstrip(".;:") for url in _URL.findall(answer)}
    return {job_id for job_id in known_ids if job_id in ids or job_url(job_id) in urls}


def check_grounded(answer: str, evidence: str) -> Check:
    mentioned = set(_JOB_ID.findall(_URL.sub(" ", answer))) | {url.rstrip(".;:") for url in _URL.findall(answer)}
    # also_at gives only the URL of a duplicate; naming that job by its id is fine.
    invented = sorted(
        item for item in mentioned if item not in evidence and not (":/" not in item and job_url(item) in evidence)
    )
    return Check("grounded", not invented, f"not returned by any tool: {invented}" if invented else "")


def check_quotes(answer: str, evidence: str, question: str) -> Check:
    haystack = f"{_words(evidence)} | {_words(question)}"
    wrong = []
    for match in _QUOTE.finditer(answer):
        quote = next(group for group in match.groups() if group)
        for part in re.split(r"…|\.\.\.", quote):  # "first part … last part" is a fair quote
            if len(part.split()) >= MIN_QUOTE_WORDS and _words(part) not in haystack:
                wrong.append(part.strip())
    return Check("quotes_verbatim", not wrong, f"not in any tool result: {wrong}" if wrong else "")


def detect_language(text: str) -> str:
    """Enough to tell Czech from English; quotes and URLs are removed because they keep the posting's language."""
    words = re.findall(r"\w+", _QUOTE.sub(" ", _URL.sub(" ", text)).lower())
    counts = {language: sum(word in stopwords for word in words) for language, stopwords in _STOPWORDS.items()}
    return max(counts, key=lambda language: counts[language])


def run_checks(case: AgentCase, result: AgentResult, known_ids: set[str]) -> list[Check]:
    answer = result.answer
    evidence = evidence_text(result)
    cited = cited_ids(answer, known_ids)
    used_tools = {call.name for call in result.tool_calls}
    plain = normalize(answer).replace(" ", "").replace(" ", "")

    def contains(text: str) -> bool:
        return normalize(text).replace(" ", "") in plain

    checks = [
        Check("completed", result.status == "completed", result.status),
        check_grounded(answer, evidence),
        check_quotes(answer, evidence, case.question),
    ]
    if case.cite_all:
        missing = sorted(set(case.cite_all) - cited)
        checks.append(Check("cite_all", not missing, f"missing: {missing}" if missing else ""))
    if case.cite_any:
        found = set(case.cite_any) & cited
        checks.append(Check("cite_any", len(found) >= case.cite_any_min, f"found {sorted(found)}"))
    if case.cite_none or case.cites_nothing:
        wrong = sorted(cited if case.cites_nothing else cited & set(case.cite_none))
        checks.append(Check("cite_none", not wrong, f"should not be cited: {wrong}" if wrong else ""))
    if case.tools_any:
        checks.append(Check("tools", bool(used_tools & set(case.tools_any)), f"called {sorted(used_tools)}"))
    if case.contains_any:
        checks.append(Check("contains", any(map(contains, case.contains_any)), f"wanted one of {case.contains_any}"))
    if case.not_contains:
        present = [text for text in case.not_contains if contains(text)]
        checks.append(Check("not_contains", not present, f"found {present}" if present else ""))
    if case.language:
        language = detect_language(answer)
        checks.append(Check("language", language == case.language, f"detected {language}"))
    return checks
