# Prague Job Scout

Collects open positions matching configured role keywords across all Prague districts, and writes:

- `output/index.html` with new jobs highlighted

The app remembers previously seen job IDs in `data/state.json`, so the next run can mark fresh postings as `NEW`.
In GitHub Actions the file is persisted on the `state` branch (restored before each run, committed back after a successful deploy), so it survives any gap between runs.

It also exports every job with `first_seen_at` / `last_seen_at` to `data/jobs.json`, which the AI assistant below works on.

## Scout: AI assistant over the collected jobs

Ask questions about the collected jobs in plain language:

```bash
.venv/bin/python -m scout.ask "Which jobs ask for CI/CD and offer hybrid work?"
.venv/bin/python -m scout.ask "Show me DevOps jobs that are new in the last 7 days"
.venv/bin/python -m scout.ask "How well does the newest DevOps job match my CV, and what am I missing?"
```

What it demonstrates:

- **Tool calling with a hand-written agent loop** ([scout/agent.py](scout/agent.py)), no framework: an iteration cap, pydantic validation of every tool argument, and tool errors returned to the model so it can recover.
- **RAG with citations** ([scout/rag/](scout/rag/)): full postings fetched politely (robots.txt, backs off on 403/429), section-aware chunks with context headers, OpenAI embeddings in pgvector, incremental re-indexing by content hash, and a `semantic_search` tool that returns quotable evidence or says plainly that nothing is relevant.
- **Duplicate grouping:** the same posting on several boards is shown once, with all its URLs.
- **A swappable LLM provider** behind a one-method protocol ([scout/llm/base.py](scout/llm/base.py)). Claude via the Anthropic SDK today.
- **Cost visibility:** every answer reports its LLM calls, tokens and USD cost. Haiku is the default (about $0.002 per question); re-embedding everything costs about $0.002.
- **Offline tests:** a scripted fake LLM, a hashing embedder and an in-memory vector store test everything without API keys. CI also runs a real pgvector integration test.

```
 question ──▶ scout/agent.py ──── messages + tool schemas ───▶ LLMClient ──▶ Claude API
                 │    ▲                                           (anthropic_client.py)
      tool_use   ▼    │ tool_result (or is_error)
              ToolRegistry: validate args (pydantic), run, serialize
                 │
   semantic_search · search_jobs · get_job_detail · list_new_jobs · match_with_cv
        │                 │                                             │
   pgvector (Docker)   data/jobs.json  ◀── findwork collect           data/cv.md (gitignored)
        ▲                 │
        └── python -m scout.index: fetch pages → data/details/ → chunk → embed (OpenAI)
```

Coverage today: 57 of 390 jobs have a full description (StartupJobs, Cocuma, prace.cz). jobs.cz blocks automated access to detail pages and LinkedIn's robots.txt disallows them, so those jobs are searchable by title and snippet only, and answers say so.

Roadmap: evals in CI (Phase 3); Docker, observability and cost tracing (Phase 4). Design and progress: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/LEARNINGS.md](docs/LEARNINGS.md).

### Run the assistant

```bash
.venv/bin/pip install -e ".[ai,test]"
.venv/bin/python -m findwork collect        # creates data/jobs.json
ant auth login                              # or: export ANTHROPIC_API_KEY=...
.venv/bin/python -m scout.ask -v "..."      # -v prints each tool call
```

Semantic search (optional; without it the assistant uses keyword search):

```bash
cp .env.example .env                        # set a DB password and OPENAI_API_KEY
docker compose up -d                        # pgvector on localhost:5433
set -a; source .env; set +a
.venv/bin/python -m scout.index             # fetch pages, embed, sync the index (rerun after each collect)
```

Optional settings come from environment variables: `SCOUT_MODEL` (default `claude-haiku-5-5`), `SCOUT_EFFORT`, `SCOUT_MAX_ITERATIONS`, `SCOUT_MAX_TOKENS`, `SCOUT_JOBS_PATH`, `SCOUT_CV_PATH`, `SCOUT_DATABASE_URL`, `SCOUT_EMBEDDING_MODEL`, `SCOUT_MIN_SCORE` (default 0.30). For CV matching, put your CV in `data/cv.md` (gitignored; never committed or logged).

Eval results: none yet. Evals arrive in Phase 3.

Example run (Haiku 5.5 with semantic search, 2026-12-05): *"Which jobs ask for CI/CD and offer hybrid work?"*

```
  tool: semantic_search({'query': 'CI/CD pipelines with GitLab, Jenkins, GitHub Actions or Azure DevOps', 'limit': 10})
  tool: semantic_search({'query': 'hybrid work, home office some days a week, z domova', 'limit': 10})
  tool: get_job_detail(...)  x5, in parallel

[completed] 3 LLM calls, 7 tool calls, 23002 in / 2093 out tokens, $0.0033
```

> **Best match: Senior DevOps Engineer, Ciklum** ([startupjobs:109969](https://www.startupjobs.cz/nabidka/109969/senior-devops-engineer))
> - CI/CD: "Build GitHub Actions CI/CD pipelines from scratch, including OIDC-based role assumption, …"
> - Hybrid: "Hybrid and remote working options available across our Czech offices in Prague"
>
> **Possibly hybrid, but CI/CD not confirmed (snippet only):** Azure DevOps Engineer, ACTUM Digital ([jobs.cz:2001555791](https://www.jobs.cz/rpd/2001555791/)) …

The same question with keyword search only (Phase 1) found no job matching both conditions: it searched for the literal "CI/CD" and saw only 30-character snippets. With RAG it found GitHub Actions and Czech-language matches, quoted the evidence, and kept snippet-only jobs separate as unconfirmed.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Configure

Edit `config.yml` to change the target role keywords and whether broad Prague-only postings should be included when the job board does not expose a district.

## Run

```bash
.venv/bin/python -m findwork collect
```

Open the generated web report:

```bash
.venv/bin/python -m findwork serve
```

Then visit http://127.0.0.1:8000.

## Test

```bash
.venv/bin/pip install pytest
.venv/bin/python -m pytest
```

## Notes

Current sources:

- Jobs.cz
- Prace.cz
- LinkedIn (public guest search; rate-limited, so some queries may be skipped on busy runs)
- NoFluffJobs
- StartupJobs
- JenPráce.cz
- Cocuma
- Configurable direct company career pages

Some boards do not expose Prague district details. When a source only exposes `Praha`, the report labels it as `Praha, district not specified` so you can decide manually.

For companies that do not advertise on portals, add their career pages under
`sources.company_pages.pages` in `config.yml`.
