# Prague Job Scout: AI Assistant Architecture

Status: **Phase 0 proposal, awaiting review.** The decisions marked *(open)* still need sign-off.

## 1. What exists today

| Area | Current state |
|---|---|
| Package | `findwork/`, Python ≥3.10, deps: `requests`, `beautifulsoup4`, `PyYAML` |
| Sources | 8 scrapers (`findwork/sources/*`), all subclasses of `JobSource.fetch(config) -> list[JobPosting]`, run in parallel threads |
| Data model | `findwork/models.py::JobPosting`, a frozen dataclass with `source, source_id, title, company, url, location, district_match, posted_date, company_description, summary, matched_query, fetched_at, is_new`. Its ID is `stable_id = "{source}:{source_id or url}"` |
| Outputs | `output/index.html` (report) and `data/state.json` (`stable_id -> last-seen timestamp`, 90-day retention). Both are gitignored |
| Runs | `python -m findwork collect` locally, or `.github/workflows/collect.yml` (manual dispatch). That workflow deploys to GitHub Pages and persists `state.json` on the `state` branch |
| Tests | pytest, 7 files, HTML fixtures, no network. CI runs `tests.yml` on push and PR. No linter |

### Findings that shape the design

1. **No job JSON is saved.** The full `JobPosting` list exists only in memory during `collect`. After the run it survives only as HTML rows. The assistant needs a machine-readable store, so the collector has to write one.
2. **Descriptions are too thin for RAG.** In the last local run (2026-08-27, 373 jobs), the median `summary` was **30 characters** and **28% were empty**. They are search-result card snippets ("Odpověď do 2 týdnů"). Embedding these would retrieve noise, so RAG needs a **detail-page enrichment** step that fetches each posting's full text once.
3. **"New since last week" isn't answerable yet.** `state.json` stores *last* seen, not *first* seen, and holds IDs only.
4. **Most content is Czech.** The embedding model must be multilingual, and evals should include Czech postings with English questions.
5. **Keyword matches are noisy.** Example: "Senior Product Owner" was matched by the query "DevOps". This is a real reason for semantic search and CV-fit scoring, and a good source of eval cases ("should *not* be returned").
6. **Local data is stale.** It dates from 2026-08-27. Fresh data comes from the CI run on the `state` branch.

## 2. Target architecture

```
                ┌─────────────────────── GitHub Actions: collect.yml (existing) ───────────────────────┐
                │  findwork collect ──► output/index.html            (unchanged)                       │
                │                  └─► data/jobs.json  NEW: all postings + first_seen/last_seen        │
                │  scout ingest     ──► fetch detail pages for new IDs only (cached by stable_id)      │
                │                  └─► chunk → embed (only new/changed hash) → vector store            │
                │  jobs.json + state.json committed to the `state` branch                              │
                └──────────────────────────────────────────────────────────────────────────────────────┘

   python -m scout.ask "…"          MCP server (Phase 5)            evals/run.py (Phase 3)
            │                              │                                │
            └──────────────┬───────────────┴────────────────────────────────┘
                           ▼
              ┌──────────────────────────┐   max_iterations guard, arg validation,
              │  Agent loop (agent.py)   │   tool errors → tool_result(is_error=True),
              └────────────┬─────────────┘   trace_id per request
                           │
        ┌──────────────────┼────────────────────────────┐
        ▼                  ▼                            ▼
  LLMClient protocol   Tool registry                Telemetry
  (llm/base.py)        (tools/*.py, pydantic        JSON log line per LLM/tool call:
   ├ AnthropicClient    arg models → JSON Schema)    latency, tokens, $ cost, trace_id
   └ (later) Azure      search_jobs                  (no prompt text / CV content logged)
     OpenAI / Foundry   get_job_detail
                        list_new_jobs
                        match_with_cv
                        semantic_search ──► Retriever ──► Embedder + vector store
                           │                              (pgvector or Chroma)
                           ▼
                     JobRepository (reads data/jobs.json; plain filtering)
```

**Core principle:** `data/jobs.json` is the source of truth. The vector index is *derived* data that can be dropped and rebuilt from the JSON at any time.

## 3. Folder layout

```
findwork/                    existing scraper. Only change: also write data/jobs.json (see §6)
scout/
  ask.py                     CLI: python -m scout.ask "question"
  settings.py                env-var config (model names, keys, paths), frozen dataclass
  agent.py                   the hand-written tool-calling loop (Phase 1, you write it)
  prompts.py                 system prompt, versioned; changes trigger evals in CI
  llm/
    base.py                  LLMClient Protocol + neutral types: Message, ToolCall, ToolResult, Usage
    anthropic_client.py      adapter: neutral types <-> Anthropic Messages API
    pricing.py               model -> $/token, used for cost tracking
  tools/
    registry.py              Tool = name + description + pydantic args model + function
    jobs.py                  search_jobs, get_job_detail, list_new_jobs
    cv.py                    match_with_cv
    rag.py                   semantic_search (Phase 2)
  data/
    repository.py            load/filter jobs.json into typed Job objects
  rag/                       Phase 2
    enrich.py                detail-page fetch + text extraction (JSON-LD JobPosting first)
    chunking.py
    embedder.py              Embedder Protocol + implementation
    index.py                 upsert by content hash, delete expired
  observability.py           JSON logging, trace/span context, cost accumulation
  mcp_server.py              Phase 5
evals/
  corpus.yaml, cv.md         synthetic postings and CV: fixed, so scores are comparable across commits
  cases.yaml                 21 questions: expected job IDs / facts / must-not-include
  retrieval_queries.yaml     labelled queries for the retriever alone
  judge_cases.yaml           hand-labelled answers that test the judge
  thresholds.yaml            minimum values; below them, CI fails
  run.py                     retrieval hit rate + deterministic checks + LLM-as-judge
tests/scout/                 unit tests, LLM replaced by a scripted FakeLLMClient
docs/ARCHITECTURE.md, docs/LEARNINGS.md
Dockerfile, docker-compose.yml   Phase 4
```

**Why a separate `scout/` package?** It keeps the scraper untouched and independently deployable. The AI dependencies go in an optional extra (`pip install -e .[ai]`), so the existing collect workflow doesn't install them. It also gives you `python -m scout.ask` as you asked.

## 4. Libraries

| Library | Phase | Why |
|---|---|---|
| `anthropic` | 1 | Official SDK. Raw Messages API with `tools`, so the loop stays visible and no framework hides it |
| `pydantic` v2 | 1 | One model per tool gives both the JSON Schema sent to the LLM and runtime validation of the LLM's arguments. It's already a dependency of `anthropic`, so it adds nothing |
| `openai` | 2 | Embeddings (`text-embedding-3-small`, multilingual, $0.02 / 1M tokens). Anthropic has no embeddings endpoint, and the same model deploys on Azure OpenAI *(open, see §7)* |
| `psycopg[binary]` + `pgvector` | 2 | Vector store client, if pgvector is chosen *(open)* |
| `ruff` (dev) | 3 | Lint and format in one fast tool |
| `mypy` (dev) | 3 | Type-checks `scout/`, which backs up the "type hints" claim |
| `mcp` | 5 | Official MCP Python SDK |
| stdlib `logging` + `json` | 4 | Structured logs without adding structlog or OpenTelemetry up front. The OTel / App Insights mapping is documented instead |
| `argparse`, `PyYAML`, `pytest` | all | Already used in the repo |

Deliberately **not** used: LangChain, LlamaIndex, eval frameworks (promptfoo, deepeval), dotenv. Each would hide something you need to be able to explain.

## 5. Phase plan (short)

| Phase | Deliverable | Notes |
|---|---|---|
| 1 | Agent loop + 4 tools over `jobs.json`, `scout.ask` CLI, unit tests with a fake LLM | You write `agent.py` from hints; I review it |
| 2 | Enrichment → chunking → embeddings → index; `semantic_search` tool; citations; "no relevant results" behaviour; incremental re-index | Chunking: section-aware, ~400 tokens (one section of up to ~120 tokens since Phase 3), each chunk prefixed with "title · company · location" |
| 3 | `evals/` + CI: ruff, pytest (mocked), evals on PRs touching `scout/**` or `evals/**` | Evals job skipped for Dependabot and fork PRs, which have no secrets |
| 4 | Dockerfile, compose (app + DB), JSON traces with tokens and cost, env-only secrets, Key Vault / OIDC doc | |
| 5 | MCP server reusing the same tool registry | |

## 6. Changes to the existing scraper (need your OK)

1. **`collector.py` also writes `data/jobs.json`.** This is additive, about 20 lines plus a small `findwork/store.py`. The file holds every posting with `first_seen_at` and `last_seen_at`, merged with the previous file and using the same 90-day retention as `state.json`. HTML output and `state.json` stay unchanged.
2. **`collect.yml` also commits `jobs.json` to the `state` branch.** Locally, `scout sync` (or a documented `git show`) pulls it.
3. **Detail-page enrichment lives in `scout/rag/enrich.py`, not in the scrapers.** It reuses `JobSource`'s session/retry helpers, fetches only IDs it hasn't seen, honours `request_delay_seconds`, and prefers the schema.org `JobPosting` JSON-LD most boards embed. When a page can't be fetched it falls back to the card summary, so a LinkedIn block degrades gracefully instead of failing the run.

## 7. Open decisions

1. **LLM provider.** Recommended: **Claude via the Anthropic SDK**. Use Haiku 5.5 for development and evals, and Sonnet 5.5 as a quality comparison and for demos. The same Claude models are on Microsoft Foundry (`AnthropicFoundry` client), so "move to Foundry" means swapping the client constructor. Azure OpenAI GPT models would be a second ~80-line adapter. Their tool-calling wire format differs, which makes the `LLMClient` abstraction worth having and is a good interview topic.
2. **Embeddings.** Recommended: **OpenAI `text-embedding-3-small`** (changed to `3-large` in Phase 3, after measuring). It's multilingual, the corpus costs cents to embed, and the model is also on Azure OpenAI. The alternative is local `fastembed` with a multilingual model: no API key and free, but a larger image and a model download in CI.
3. **Vector store.** Recommended: **pgvector in Docker**.
   - *For:* small Python dependencies; one SQL query combines vector similarity with filters (`first_seen_at > now() - '7 days' AND district …`); compose "app + DB" falls out naturally; it maps to Azure Database for PostgreSQL, which supports pgvector; and it lets you talk about HNSW indexes.
   - *Against:* you need `docker compose up db` before using RAG, and the CI evals job needs a Postgres service container.
   - *Chroma:* zero infrastructure (`pip install`, persists to a folder), but a heavy dependency tree, and the filtering story is weaker.
   - *Honest note:* at roughly 2k chunks, brute-force cosine over a NumPy array would be fast enough. A vector DB is here for the production pattern and the portfolio.

## 8. Cost estimate (development)

Prices: Haiku 5.5 $0.10 / $0.50 per 1M input/output tokens; Sonnet 5.5 $2 / $10; `text-embedding-3-small` $0.02.

| Item | Assumption | Haiku 5.5 | Sonnet 5.5 |
|---|---|---|---|
| One agent question | 2–4 LLM calls; context grows to ~15k input tokens in total, ~1k output | ~$0.002 | ~$0.04 |
| 1,000 dev questions | whole project | ~$2 | ~$40 |
| One eval run | 20 cases × (agent + judge) | ~$0.06 | ~$1 |
| 100 eval runs | CI + local | ~$6 | ~$100 |
| Embeddings | full corpus ~1M tokens once, then daily deltas | ~$0.02 | — |

**Expect under $20 in total if Haiku is the default.** Set a $20 monthly spend limit in the provider console as a guardrail. Cost tracking (Phase 4) measures the real numbers, and the README will publish them.

## 9. Risks and pushback

- **"Sorted by fit" over many jobs.** Running an LLM `match_with_cv` call on every job is slow and costly. Plan: cosine similarity between the CV and job embeddings ranks everything cheaply, and the LLM explains the fit only for the top N. This is a standard retrieve-then-rerank pattern.
- **Nondeterminism in evals.** Current Claude models reject `temperature` in API requests, so you can't "set temperature 0". Evals therefore lean on deterministic checks (expected IDs cited, required facts present), with thresholds that allow some margin.
- **Your CV is personal data.** It goes to the LLM provider in `match_with_cv`. It's gitignored and never logged: logs record only lengths, hashes and token counts, never prompt text.
- **Scraping detail pages.** Expect about 1 request per new job per day with the existing delay. Some boards (LinkedIn) may block guest detail pages. That's handled by falling back to the summary and recording the fallback in `description_source`.
