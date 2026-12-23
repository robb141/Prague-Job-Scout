"""Split a job posting into retrieval chunks.

Strategy: one section per chunk, at most ~120 tokens, with a context header.

- Job ads are naturally sectioned ("Požadujeme", "Nabízíme", "What you'll do").
  Splitting at section boundaries keeps a requirement list together, so a
  query like "Terraform and AKS" matches one coherent chunk instead of two
  half-lists. Fixed-size windows would cut mid-list.
- Small chunks, chosen by measurement (docs/LEARNINGS.md, Phase 3). Phase 2 packed
  sections together up to ~400 tokens, so one vector averaged duties, requirements
  and benefits, and a single line such as "visa sponsorship" was lost. Sections are
  no longer merged; oversized ones are split at paragraphs, then lines.
- Every chunk starts with "title · company · location". A chunk that says
  only "Nabízíme home office 2 dny v týdnu" is useless alone; with the
  header, both the embedding and the LLM know which job it belongs to.
- No overlap between chunks: sections are already semantic units, and overlap
  would add embedding cost and duplicate evidence in results.
- A job with no description still gets one chunk (the header), so it can be
  found by its title. Listing badges ("Odpověď do 2 týdnů") are removed first:
  they say nothing about the job but attract every Czech query.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from scout.data.repository import Job

MAX_CHUNK_TOKENS = 120  # of body text; the header comes on top

# jobs.cz badges about the hiring process, not the job.
_BOILERPLATE = re.compile(r"odpověď do \d+ \w+|odpovězte teď a budete mezi prvními", re.IGNORECASE)

# Lines that open a section: short and ending with ":" ("Požadujeme:"), Markdown
# headings, or common Czech/English section titles on their own line.
_SECTION_TITLES = re.compile(
    r"^(#+\s|(co |what )?(nabizime|nabízíme|pozadujeme|požadujeme|ocekavame|očekáváme|benefity|"
    r"napln prace|náplň práce|o nas|o nás|requirements|responsibilities|what we offer|benefits|"
    r"about (us|the role|you)|your role|we offer|what you('ll| will) do|nice to have|tech stack)\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Chunk:
    chunk_id: str  # "<job_id>#<n>"
    job_id: str
    index: int
    text: str  # header + body: exactly what gets embedded

    def content_hash(self, model: str) -> str:
        """Changes when the text or the embedding model changes, so either triggers re-embedding."""
        return hashlib.sha256(f"{model}\n{self.text}".encode()).hexdigest()


def approx_tokens(text: str) -> int:
    # ~4 characters per token for English, fewer for Czech; a slight
    # overestimate is fine because the limit is a target, not an API limit.
    return len(text) // 3 + 1


def header(job: Job) -> str:
    # The district is normalised by the collector ("Praha 8", "Remote"); raw locations can be
    # noisy ("PostalAddress Praha Hlavní město Praha Česko, ..."), so they're only a last resort.
    place = job.district.replace(", district not specified", "") if job.district else job.location
    return " · ".join(part for part in (job.title, job.company, place) if part)


def _is_section_start(line: str) -> bool:
    line = line.strip()
    if not line or len(line) > 80:
        return False
    return line.endswith(":") or bool(_SECTION_TITLES.match(line))


def split_sections(text: str) -> list[str]:
    sections: list[list[str]] = [[]]
    for line in text.splitlines():
        if _is_section_start(line) and any(part.strip() for part in sections[-1]):
            sections.append([])
        sections[-1].append(line)
    return [joined for lines in sections if (joined := "\n".join(lines).strip())]


def _split_oversized(section: str, budget: int) -> list[str]:
    """Split a too-long section at paragraph breaks, then single lines, then hard cuts."""
    for separator in ("\n\n", "\n"):
        parts = [part.strip() for part in section.split(separator) if part.strip()]
        if len(parts) > 1:
            return _pack(parts, budget, separator)
    width = budget * 3
    return [section[i : i + width] for i in range(0, len(section), width)]


def _pack(pieces: list[str], budget: int, separator: str = "\n\n") -> list[str]:
    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if approx_tokens(piece) > budget:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_split_oversized(piece, budget))
            continue
        candidate = f"{current}{separator}{piece}" if current else piece
        if approx_tokens(candidate) > budget:
            chunks.append(current)
            current = piece
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def chunk_job(job: Job, max_tokens: int = MAX_CHUNK_TOKENS) -> list[Chunk]:
    head = header(job)
    sections = split_sections(_BOILERPLATE.sub("", job.description))
    bodies = [body for section in sections for body in _pack([section], max_tokens)] or [""]
    return [
        Chunk(f"{job.id}#{index}", job.id, index, f"{head}\n\n{body}".strip())
        for index, body in enumerate(bodies)
    ]
