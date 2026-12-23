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
- **RAG with citations** ([scout/rag/](scout/rag/)): full postings fetched politely (robots.txt, backs off on 403/429), one chunk per section with a context header, OpenAI embeddings in pgvector, incremental re-indexing by content hash, and a `semantic_search` tool that returns quotable evidence.
- **Evals that gate pull requests** ([evals/](evals/)): retrieval metrics, deterministic checks and an LLM judge that is itself tested against hand-labelled answers. They found and fixed a retrieval problem that manual testing had missed.
- **Duplicate grouping:** the same posting on several boards is shown once, with all its URLs.
- **A swappable LLM provider** behind a one-method protocol ([scout/llm/base.py](scout/llm/base.py)). Claude via the Anthropic SDK today.
- **Observability:** every answer reports its LLM calls, tokens, cost and time. `--trace` shows where the time went, and `SCOUT_LOG_FORMAT=json` emits structured spans with OpenTelemetry GenAI attribute names. Prompts, tool results and the CV are never logged.
- **Docker:** a non-root, read-only container next to pgvector in compose; secrets only from the environment ([docs/SECRETS.md](docs/SECRETS.md)).
- **Cost visibility:** every answer reports its USD cost. Haiku is the default (typically $0.002 to $0.005 per question); embedding everything costs about $0.014.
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

Roadmap: an MCP server (Phase 5). Design and progress: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/LEARNINGS.md](docs/LEARNINGS.md).

### Run the assistant

```bash
.venv/bin/pip install -e ".[ai,test]"
.venv/bin/python -m findwork collect        # creates data/jobs.json
ant auth login                              # or: export ANTHROPIC_API_KEY=...
.venv/bin/python -m scout.ask -v "..."      # -v prints each tool call
.venv/bin/python -m scout.ask --trace "..." # where the time and money went
```

With Docker instead (put `ANTHROPIC_API_KEY` in `.env`; the container can't use `ant auth login`):

```bash
docker compose up -d                                    # pgvector
docker compose run --rm --entrypoint python scout -m scout.index --skip-fetch
docker compose run --rm scout "Which jobs ask for Terraform?"
```

Semantic search (optional; without it the assistant uses keyword search):

```bash
cp .env.example .env                        # set a DB password and OPENAI_API_KEY
docker compose up -d                        # pgvector on localhost:5433
set -a; source .env; set +a
.venv/bin/python -m scout.index             # fetch pages, embed, sync the index (rerun after each collect)
```

Optional settings come from environment variables: `SCOUT_MODEL` (default `claude-haiku-5-5`), `SCOUT_EFFORT`, `SCOUT_MAX_ITERATIONS`, `SCOUT_MAX_TOKENS`, `SCOUT_JOBS_PATH`, `SCOUT_CV_PATH`, `SCOUT_DATABASE_URL`, `SCOUT_EMBEDDING_MODEL`, `SCOUT_MIN_SCORE` (default 0.25), `SCOUT_LOG_FORMAT` (`text` or `json`), `SCOUT_LOG_LEVEL` (`INFO` shows every span), `SCOUT_LOG_CONTENT` (`true` also logs tool arguments). For CV matching, put your CV in `data/cv.md` (gitignored; never committed or logged).

Example run (Haiku 5.5 with semantic search, 2026-12-06): *"Which jobs ask for CI/CD experience and offer hybrid work?"*

```
  tool: semantic_search({'query': 'CI/CD pipelines experience required (GitLab CI, Jenkins, Azure DevOps)', 'limit': 10})
  tool: semantic_search({'query': 'hybrid work, home office days per week, z domova', 'limit': 10})
  tool: get_job_detail(...)  x8, in parallel

[completed] 3 LLM calls, 10 tool calls, 33476 in / 3051 out tokens, $0.0049
```

> Five of the CI/CD postings I checked also mention hybrid or home-office work. I read the full text of the eight closest CI/CD matches, so this isn't a full survey of all open jobs.
>
> 1. **Senior DevOps Engineer, signageOS (Praha 6)** ([startupjobs:109363](https://www.startupjobs.cz/nabidka/109363/senior-devops-engineer-cloud-infrastructure-and-architecture))
>    - CI/CD: "Experience with CI/CD, infrastructure automation, monitoring and troubleshooting"
>    - Hybrid: "Flexible working hours & hybrid setup - minimum 3 days per week in the office, ideally more."
> 2. **QA & AI Engineer, Livesport** ([startupjobs:109245](https://www.startupjobs.cz/nabidka/109245/qa-ai-engineer))
>    - CI/CD: "integrovat sady do GitLab CI/CD"
>    - Hybrid: "v hybridním modelu (2 HO, 3 onsite)"
> 3. …

### Evals

```bash
set -a; source .env; set +a                 # OPENAI_API_KEY; Anthropic as above
.venv/bin/python -m evals.run               # everything, about $0.04
.venv/bin/python -m evals.run --suite retrieval            # seconds, under $0.001
.venv/bin/python -m evals.run --case visa --report evals/reports/visa.json   # one question, with its answer
```

They use an invented corpus and CV, never `data/`. Results of 2026-12-06 (prompt v4, Haiku 5.5 as assistant and judge, each question asked 3 times):

| Metric | Result | CI minimum |
|---|---|---|
| Retrieval hit rate@5 (22 labelled queries) | 0.95 | 0.90 |
| Retrieval recall@5 / MRR | 0.93 / 0.93 | 0.88 / 0.88 |
| Judge agrees with hand-labelled answers | 10 of 10 | 0.90 |
| Questions passing all checks and the judge | 55 of 63 (87%) | 0.75 |
| Answers without invented job ids or URLs | 63 of 63 | 0.95 |

When evals were introduced, retrieval hit rate was 0.68 and the previous prompt passed 69% of the questions. What changed and why: [docs/LEARNINGS.md](docs/LEARNINGS.md), Phase 3.

In CI, lint, offline tests and a Docker build run on every PR. [Evals](.github/workflows/evals.yml) run on PRs that touch `scout/`, `evals/` or the dependencies. They need the repository secrets `ANTHROPIC_API_KEY` and `OPENAI_API_KEY`.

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
.venv/bin/pip install -e ".[ai,test,lint]"
.venv/bin/python -m pytest                  # offline, no API keys needed
.venv/bin/ruff check .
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
