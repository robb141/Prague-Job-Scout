# Learnings

A running log, one section per phase: what was built, the key concepts, the trade-offs, and interview questions with model answers.

---

## Phase 0: Exploration and architecture

### What was done
- Read the scraper end to end: 8 `JobSource` subclasses, the `JobPosting` dataclass, the collector, `state.json`, and the CI workflow that keeps state on a `state` branch.
- Measured the data instead of assuming it. The median description is 30 characters and 28% are empty, so the scraped text alone can't support RAG.
- Proposed the architecture in [ARCHITECTURE.md](ARCHITECTURE.md).

### Key concepts
- **Source of truth vs derived data.** `jobs.json` is authoritative. The vector index is a cache of computed embeddings that can always be rebuilt. This keeps re-indexing, migrations and disaster recovery simple.
- **Garbage in, garbage out for RAG.** Retrieval quality is capped by the quality of the documents. Fixing the input (enrichment from detail pages) matters more than choosing a vector DB or embedding model.
- **Thin provider abstraction.** The agent code talks to a small `LLMClient` protocol with neutral types (`ToolCall`, `Usage`). Each provider adapter translates its wire format. The abstraction is justified by a concrete need (a possible move to Azure OpenAI or Foundry), not by speculation.
- **Retrieve-then-rerank.** A cheap vector similarity score ranks many candidates, and the expensive LLM judgement runs only on the top few.

### Trade-offs made
| Decision | Chosen | Rejected and why |
|---|---|---|
| Agent framework | Hand-written loop | LangChain / LlamaIndex hide the loop you need to explain; they're worth it later for team velocity, not for learning |
| Where AI code lives | Separate `scout/` package, optional deps | Mixing into `findwork/` would make the scraper CI install LLM SDKs |
| Enrichment location | `scout/rag/enrich.py` | Modifying each scraper means 8 changes and a risk of breaking `collect` |
| Vector store | pgvector (proposed) | Chroma: easier start but a heavy dependency tree. NumPy brute force: fast enough at this scale but doesn't demonstrate the production pattern |

### Interview questions

**1. Why didn't you just use LangChain?**
I wanted to own and understand the control flow. The agent loop is about 60 lines: send messages and tool schemas, check whether the model asked for a tool, validate the arguments, execute, append the result, repeat with an iteration cap. Writing it myself means I know exactly where validation, error handling, cost tracking and guardrails hook in. In a team setting I'd evaluate a framework against that baseline, and for something this size the framework's abstraction cost is higher than its benefit.

**2. Your scraped descriptions were 30 characters on average. How did that change your plan?**
It meant RAG over the existing data would retrieve noise. Embeddings of "Odpověď do 2 týdnů" carry no information about the job. I added an enrichment step that fetches each posting's detail page once (preferring the schema.org JobPosting JSON-LD), caches it by ID, and falls back to the snippet when blocked. The lesson: measure the data before designing retrieval. Document quality caps retrieval quality.

**3. Why keep jobs.json if you have a database?**
Separation of source of truth and derived data. The scraper produces JSON. The embedding index is computed from it and can be wiped and rebuilt, for example when I change the chunking strategy or the embedding model, which changes every vector anyway. It also keeps Phase 1 tools runnable with no infrastructure at all.

**4. How do you keep LLM costs under control during development?**
A cheap model by default (Haiku-class at about $0.002 per question), with a stronger model only for comparison. Embeddings are cached by content hash, so only new or changed postings are re-embedded. Every call is logged with its token counts and computed cost, so I can see the real spend per request. Eval sets are small and run only on PRs that touch prompts, tools or retrieval. And there's a hard spend limit in the provider console.

**5. How would this architecture change for a real Azure deployment?**
The `LLMClient` adapter points to Azure OpenAI or Foundry. Secrets move from env vars to Key Vault, accessed with managed identity, and CI uses OIDC federation instead of stored keys. pgvector moves to Azure Database for PostgreSQL (or Azure AI Search for hybrid search). The JSON logs map to Application Insights through OpenTelemetry. The collector runs as a scheduled Container Apps job. The code shape stays the same because those concerns sit behind small interfaces.

---

## Phase 1: Tool calling with a hand-written agent loop

### What was built
- `findwork` now also exports `data/jobs.json` with `first_seen_at` / `last_seen_at` per job (persisted on the CI `state` branch next to `state.json`).
- `scout/`, the assistant package:
  - `llm/base.py`: provider-neutral message types and an `LLMClient` protocol; `llm/anthropic_client.py`: the only file that knows the Anthropic wire format.
  - `tools/`: four tools (`search_jobs`, `get_job_detail`, `list_new_jobs`, `match_with_cv`). Each has one pydantic model that is both the JSON Schema sent to the model and the validator for its arguments.
  - `agent.py`: the loop. At most `max_iterations` LLM calls, arguments validated before any tool runs, every tool failure returned to the model as an error result.
  - `ask.py`: the CLI, `python -m scout.ask "..."`, which prints the token count and cost of every question.
- 29 new tests, all offline: a scripted `FakeLLMClient` replays model turns, so the loop is tested without API calls.

### Key concepts
- **The model never runs anything.** It returns a `tool_use` block: a tool name plus JSON arguments. My code decides whether and how to run it, then sends the result back. That boundary is where validation, permissions and cost control live.
- **The model is stateless.** Every call re-sends the whole conversation, so each tool result is paid for again on every later iteration. Small tool outputs and a hard iteration cap keep the cost bounded.
- **Message rhythm.** `user question → assistant (tool_use…) → user (tool_result…) → assistant …`. Tool results go in a *user* message because the API has only two roles, and everything from outside the model is "user". Each result references its `tool_use_id`, and all results for one turn go back in one message.
- **Replay assistant turns unchanged.** The assistant turn includes signed thinking blocks. Sending them back as received keeps the model's reasoning across tool calls and keeps the prompt prefix byte-identical, so it can be cached.
- **`stop_reason` drives the loop.** `tool_use` means continue. `end_turn` means done. `max_tokens` means stop without running tools, because their JSON may be cut off. `refusal` gets reported.
- **Errors are information.** "limit: must be ≤ 25" as a tool result lets the model fix its own call. Raising an exception would kill the whole answer.

### Trade-offs made
| Decision | Chosen | Rejected and why |
|---|---|---|
| Argument validation | pydantic in my code, `strict` tool mode off | `strict: true` makes the API enforce the schema, but then the error path never runs and can't be demonstrated. Worth enabling later as a measured experiment |
| Tool output format | Compact JSON with explicit notes ("Showing 10 of 42", "No jobs matched") | Raw dumps cost tokens on every later iteration; silent truncation makes the model think it saw everything |
| CV matching | The tool returns job + CV and the model judges against a rubric in the prompt | Scoring in code (keyword overlap) is cheap but misses synonyms; embedding similarity comes in Phase 2 |
| Provider abstraction | One protocol method plus neutral dataclasses, `raw` kept for replay | A full multi-provider framework: speculative, and an adapter is about 100 lines when it's actually needed |
| Unexpected tool exceptions | Logged, generic message to the model | Passing the traceback to the model leaks internals and wastes tokens |

### Interview questions

**1. Walk me through your agent loop.**
Start with the user's question as the only message. Call the model with the system prompt, the conversation and the tool schemas. Add its turn to the conversation. If `stop_reason` is `tool_use`, run each requested call (look up the tool, validate the arguments with pydantic, execute, serialize) and send all results back in one user message, matched by `tool_use_id`, then loop. If it's `end_turn`, return the text. The loop is a `for` over a fixed budget, so it can't make more than N model calls however the model behaves. Usage is summed on every call for cost reporting.

**2. What happens when the model calls a tool with bad arguments?**
Validation runs before the tool, so the function never sees bad input. The pydantic error is formatted compactly ("limit: Input should be less than or equal to 25") and returned as a tool result with `is_error: true`. The model reads it and usually retries correctly on the next iteration. If it keeps failing, the iteration cap stops it. The same applies to unknown tool names (the error lists the valid ones) and to expected failures such as an unknown job ID.

**3. Why don't you run tool calls when `stop_reason` is `max_tokens`?**
The response was cut off at the output limit, so the last tool call's JSON may be incomplete. Running it could mean executing a call with half its arguments. The safe response is to stop and report, or to retry with a higher limit. The general rule: never act on a truncated model output.

**4. How do you test an LLM agent without calling the LLM?**
The loop depends on a one-method `LLMClient` protocol, not on the SDK. In tests a `FakeLLMClient` returns scripted turns ("call add(2,3)", then "the answer is 5") and records every request it received. That lets me assert the exact message sequence, that usage is summed, that tools never run before validation, and that the cap holds. It's deterministic, free and runs in milliseconds in CI. Answer *quality* is a separate problem, handled by evals in Phase 3.

**5. How does the cost of a question grow with the number of tool calls?**
Roughly quadratically in input tokens. Each iteration re-sends the system prompt, the tool schemas and every earlier tool result, so a big result from step 1 is billed again at steps 2, 3 and 4. That's why tool outputs are compact, have a result limit, and say "Showing 10 of 42" instead of returning everything. Prompt caching cuts the cost of the repeated prefix, and the iteration cap bounds the worst case.

---

## Phase 2: RAG over full job descriptions

### What was built
- **Scraper fixes first.** NoFluffJobs and JenPráce had silently returned 0 jobs for months. NoFluffJobs's search API changed behaviour, so the scraper now reads the postings the listing page embeds as JSON. JenPráce ignores `?search=`, so the scraper now browses the Prague IT category instead. Lesson: "0 jobs" should be an alert, not an INFO line.
- **Enrichment** (`scout/rag/enrich.py`). Fetches each job's detail page once. It prefers schema.org `JobPosting` JSON-LD and falls back to the page text. It respects robots.txt; a 403 or 429 stops requests to that site; results and failures are cached in `data/details/`.
- **Duplicate grouping.** The same posting on several boards becomes one job, with the other URLs in `also_at`.
- **Chunking → embeddings → pgvector.** About 400-token, section-aware chunks with a context header. OpenAI `text-embedding-3-small`, pgvector with an HNSW cosine index in Docker. Incremental re-indexing by content hash.
- **The `semantic_search` tool.** Returns the best chunk per job as quotable evidence, plus an explicit "nothing relevant" note below a similarity threshold. Prompt v3 tells the model when to use semantic search and when keyword search.
- `python -m scout.index` runs fetch, chunk, embed and sync, and prints what it did and what it cost.

**Measured coverage:** 57 of 390 jobs (15%) have a full description. StartupJobs gives full JSON-LD. jobs.cz (267 jobs) answers 403 to automated access, and LinkedIn's robots.txt disallows job pages; both were respected rather than worked around. The rest are indexed as title-plus-snippet chunks and labelled `description_source: "snippet"`, so the model knows the evidence is thin.

### Key concepts
- **Retrieval quality is capped by document quality.** Most of the work in this phase went into getting real text: fixing scrapers, enrichment, cleaner HTML-to-text. Only a small part was "the vector DB".
- **Chunking is a design decision, not a default.** Job ads have natural sections ("Požadujeme", "Nabízíme"). Splitting there keeps a requirement list in one piece. Fixed windows would cut it in half and blur both embeddings.
- **Context headers.** A chunk saying "home office 2 days a week" means nothing without knowing which job it belongs to. Prefixing "title · company · location" fixes this for both the embedding and the LLM reading the evidence.
- **Cosine similarity and a threshold.** Vector search *always* returns its nearest neighbours, even when nothing is relevant. A minimum score turns "the least bad match" into "nothing relevant", which the prompt tells the model to say out loud. The starting value 0.30 was a guess. *Phase 3 measured it: no threshold separates relevant from irrelevant here.*
- **Incremental indexing by content hash.** `sha256(model + chunk text)` is the cache key. A second run with no changes embeds nothing. Changing the embedding model changes every hash, so everything is re-embedded automatically, which it must be, because vectors from different models aren't comparable.
- **Derived data.** The vector index can be deleted and rebuilt from `jobs.json` and the page cache at any time, for about $0.002.

### Trade-offs made
| Decision | Chosen | Rejected and why |
|---|---|---|
| Blocked sites | Respect 403, 429 and robots.txt; fall back to the snippet | Browser-like headers or headless browsers to get past blocks: against the sites' wishes, brittle, and not something to show in a portfolio |
| Chunk size *(changed in Phase 3)* | About 400 tokens, section-aware, no overlap | Whole-document embeddings blur topics; 100-token chunks lose context; overlap duplicates evidence and adds cost without helping sectioned text |
| Duplicate detection | Exact title + company after normalisation | Fuzzy or embedding matching finds more, but a false merge hides a real job, while a missed merge only shows it twice |
| Vector store | pgvector (HNSW) in Docker | Chroma: easier, but another heavy dependency tree. Brute force in NumPy: fast enough at 600 chunks, but doesn't show the production pattern |
| Semantic search unavailable | Tool not registered; keyword tools still work | Failing hard: the assistant is useful without RAG, so a missing DB is a warning |
| Test doubles | Hashing bag-of-words embedder plus an in-memory store | Mocking OpenAI responses: brittle. A real embedding call in unit tests: slow, costs money, nondeterministic |

### Interview questions

**1. How did you choose your chunking strategy?** *(the Phase 2 answer; Phase 3 question 1 has what measurement changed)*
I looked at the documents first. Job ads are short (median about 3,800 characters) and clearly sectioned: about us, responsibilities, requirements, offer. So I split at section headings, packed small sections together up to about 400 tokens, and split only oversized sections at paragraphs. Every chunk gets a "title · company · location" header, so it stands on its own. There's no overlap, because sections are already semantic units. Most jobs end up as 3 to 6 chunks. I'd validate the choice with retrieval evals (hit rate at k) rather than intuition, and that's Phase 3.

**2. Vector search always returns something. How do you handle "nothing relevant"?** *(the Phase 2 answer; see Phase 3 question 2)*
Two layers. In code, a minimum cosine similarity: if no chunk clears it, the tool returns no results and a note saying "nothing relevant: the best score was 0.24", and it tells the model not to stretch weak matches. In the prompt, the model must say so plainly and must only mention jobs the tools returned. The threshold depends on the model and the data, so it's a setting I calibrate on labelled queries, not a constant I trust.

**3. How does re-indexing work when the data changes daily?**
`jobs.json` stays the source of truth. Each index run chunks all active jobs and computes `sha256(model + text)` per chunk, then compares with what's stored. New or changed chunks are embedded and upserted; chunks of jobs that disappeared are deleted. An unchanged run embeds nothing. The page fetch is incremental as well: each page is fetched once, and failures are cached with a retry delay (a day for 429, a week for 403).

**4. Most of your jobs only have a 30-character snippet. Isn't your RAG pointless?**
It's partial, and I measured how partial: 15% of jobs have full text. I didn't hide it. Snippet-only jobs are still indexed, so they're findable by title, but they're labelled `description_source: "snippet"` and the prompt tells the model to say when details are missing. The big source, jobs.cz, blocks automated access, and I chose not to get around that. Better coverage would come from an official feed or partner API, not from scraping harder. The architecture doesn't change when better documents arrive; the index rebuilds for a fraction of a cent.

**5. Why did you put a context header in every chunk?**
Because chunks are retrieved and read out of context. "Nabízíme 5 týdnů dovolené a home office" matches a hybrid-work query, but without the header neither the embedding nor the LLM knows which job it belongs to, or whether it's even a DevOps role. The header costs about 15 tokens per chunk and makes every chunk self-describing. It also improves ranking, because the job title becomes part of every chunk's meaning.

---

## Phase 3: Evals and CI

### What was built
- **A fixed eval corpus** (`evals/corpus.yaml`): 35 invented Czech and English postings and an invented CV. It contains traps: a job that says "home office nenabízíme" (we don't offer home office), data pipelines that aren't CI/CD, a duplicate, an expired job, and a posting with a prompt injection.
- **Retrieval eval:** 31 queries (22 with labelled answers, 9 with none). Measures hit rate@5, recall@5 and MRR, and shows all of them for a range of `min_score` values.
- **Agent eval:** 21 questions. Deterministic checks (right jobs cited, no invented ids or URLs, quotes copied exactly, right tool, right language), then an LLM judge for faithfulness and completeness.
- **A test for the judge:** 10 hand-labelled answers, 4 good and 6 with one realistic mistake each.
- **CI:** lint and offline tests on every PR. Evals run only when a PR touches `scout/`, `evals/` or the dependencies, and fail below `evals/thresholds.yaml`. One run costs about $0.04.

### What the evals found
The first run said retrieval found a right job for only **68%** of the queries. It had looked fine in every manual test.

| Retrieval configuration | Synthetic hit@5 / MRR | Real postings hit@5 / MRR |
|---|---|---|
| Phase 2: `3-small`, sections packed to ~400 tokens | 0.82 / 0.74 | 0.61 / 0.44 |
| `3-small`, one section per chunk, up to 120 tokens | 0.95 / 0.86 | 0.70 / 0.54 |
| **`3-large` at 1536 dimensions, one section per chunk** | **0.95 / 0.93** | **0.79 / 0.64** |

These rows have no score cut-off and leave out jobs.cz badges such as "Odpověď do 2 týdnů" (reply within 2 weeks). The 68% was measured with the 0.30 cut-off and with the badges. The "real" column is a known-item test: Haiku wrote a search phrase for a random passage of each of the 57 full postings, half in Czech and half in English, and the retriever had to find that posting among all 390. With 57 queries, one query is 1.8 points, so only the large differences mean something.

| Agent, share of runs passed | Result |
|---|---|
| First run, with mistakes in the evals themselves | 15 of 42 |
| Same prompt (v3), evals corrected | 29 of 42 (69%) |
| Prompt v4, final evals | 55 of 63 (87%) |

Part of the last step comes from the judge: it was also given three product facts it needed (Prague, IT, the definition of hybrid), so the prompt alone isn't responsible for all 18 points.

Defects found and fixed: the prompt claimed postings are "collected daily" (they aren't), translations were presented as quotes, internal rules leaked into answers, snippets were cut mid-word so the model guessed the rest, pgvector's HNSW index returned at most 40 rows by default, and a hung API request could block a question for 10 minutes.

**Known weaknesses, left visible:** Haiku still sometimes puts a translation in quotation marks (the `stack-unknown` case failed in all three final runs) and sometimes generalises about postings it didn't read (`visa`).

### Key concepts
- **Evals are tests for behaviour you can't assert exactly.** Unit tests check that the loop validates arguments. Evals check that answers are right often enough, so they produce rates and thresholds, not a single pass or fail.
- **Evaluate retrieval and generation separately.** If the right posting was never retrieved, no prompt can fix the answer. The retrieval eval takes seconds, costs under $0.001 and points at the layer that's broken.
- **Deterministic checks first, the judge last.** "Is this id in a tool result?" is free, exact and never changes its mind. The judge handles only what code can't: is this claim supported, was the whole question answered?
- **Validate the judge.** An LLM judge is a classifier, so it needs labelled data too. It also needs the evidence, the tool calls and the product facts. Without them it called true statements invented.
- **Read the failures before changing the prompt.** About half of the first failures were mistakes in the evals. Tuning the prompt against them would have made the assistant worse.
- **Absolute similarity scores aren't comparable across queries.** Czech queries scored 0.35 to 0.55 against any Czech text, while correct English matches scored 0.20 to 0.35. Scores rank results within one query. They don't say whether a result is relevant.

### Trade-offs made
| Decision | Chosen | Rejected and why |
|---|---|---|
| Eval data | Synthetic corpus in the repo | Real `jobs.json`: changes on every run, republishes scraped text, and a CV must not reach CI. The cost is realism, so the retrieval choice was also checked on real postings locally |
| Off-topic queries | The LLM decides from the evidence; `min_score` 0.25 only drops noise | A strict threshold: rejecting all off-topic queries needs 0.50, which loses 73% of the good ones |
| Judge output | Three yes/no criteria with a reason | A 1 to 10 score: hard to calibrate, and nobody can say what separates a 6 from a 7 |
| Judge model | Haiku, the same model as the assistant | Sonnet costs about 20 times more per token, and Haiku agreed with every hand label. The risk is shared blind spots, which is why the deterministic checks carry most of the weight |
| Vector store in evals | In memory, exact search | Postgres: the same results at about 100 chunks, with more setup. pgvector has its own integration test |
| Gate | Below the lowest observed run (75%, observed 86 to 90%) | 100%: it would fail at random, and people would learn to ignore it |
| Embedding model | `3-large`, about $0.014 to index everything | `3-small` is 6.5 times cheaper, but the difference is about one cent per full index |

### Interview questions

**1. Did the evals change any decision you had already made?**
Yes, the chunking. I had packed sections into roughly 400-token chunks, which sounded sensible. The eval showed that one vector then averaged duties, requirements and benefits, and a single line like "visa sponsorship" disappeared. I compared twelve combinations of chunker and embedding model on labelled synthetic queries and on a known-item test over real postings. Both pointed the same way: one section per chunk, and the larger embedding model because many searches cross between Czech and English. On real postings, hit rate at 5 went from 0.61 to 0.79.

**2. How did you calibrate the similarity threshold?**
I tried to, and the data said a threshold was the wrong tool. Off-topic Czech queries scored higher than correct English matches, because the embedding partly encodes language. Rejecting all off-topic queries would have dropped 73% of the good ones. So the threshold is now a low noise filter, and the LLM decides relevance from the evidence passage. The agent eval has cases for that: a truck driver, a COBOL developer and an expired posting. If I needed a hard cut-off, I'd add a reranker, which scores the query and the passage together.

**3. Why should anyone trust an LLM judging another LLM?**
They shouldn't by default. I limited the judge to what code can't check, gave it yes/no criteria and the same evidence the assistant saw, and tested it on hand-labelled answers, including subtle ones such as one invented bonus in an otherwise correct answer. Its agreement with those labels is a CI gate of its own. Ten labels are few, so the next step would be to label real failures over time and watch agreement separately for good and bad answers.

**4. Evals are nondeterministic. How do you use them as a CI gate without flaky builds?**
I measured the variation first: three runs passed 18, 19 and 18 of 21 cases. The threshold sits below that, at 16, but above the old prompt's average, so it catches a real regression. Invented ids have a much stricter limit, because they should essentially never happen. A missing key or an API outage has its own exit code, so it doesn't look like a quality drop. And evals run only when a PR touches something that can change answers.

**5. How do you protect secrets when CI runs code from pull requests?**
Unit tests need no keys at all, because the model and the embeddings are faked. The evals job uses the `pull_request` event, where GitHub gives fork PRs no secrets, and it skips forks explicitly. I avoid `pull_request_target`, which would run a stranger's code with my keys. The workflow's GitHub token is read-only, the API keys should come from a separate project with a spend limit, and the eval data is synthetic, so logs and artifacts contain nothing private.

---

## Phase 4: Docker, observability and secrets

### What was built
- **Traces and structured logs** (`scout/observability.py`, standard library only). One trace per question. Each model call, tool call, embedding request and vector search is a span with its duration; model calls also record tokens, cost, finish reason and the provider's request id. `SCOUT_LOG_FORMAT=json` writes one JSON object per line, and `python -m scout.ask --trace` prints a waterfall.
- **Docker:** a two-stage image that runs as a non-root user (uid 10001), plus a `scout` service in compose next to pgvector. Data is a volume, secrets come from the environment at run time, and the container has a read-only root filesystem with all Linux capabilities dropped.
- **CI** builds the image on every PR and checks that the installed package can import everything it needs.
- **Secrets:** an audit of every place that reads the environment, a password-masked database URL in output, a test that logs never contain the CV or keys, and [docs/SECRETS.md](SECRETS.md) for keyless CI and Azure.

### What it showed
- **A packaging bug.** The first run of the index in a clean container crashed: `numpy` was missing from the dependencies. pgvector's Python package needs it but doesn't declare it, and my virtualenv happened to have it. Only a clean install shows this, which is why CI now builds the image.
- **Where the time goes.** A typical question took 6.4 s. The two model calls took 5.8 s of it (90%), the embedding API call 0.6 s, and the vector search 18 ms. Speeding up the database would gain nothing; fewer or shorter model calls would.

```
      0 ms    6435 ms  invoke_agent scout  (9915 in / 1313 out, $0.0016)
      1 ms    1506 ms    chat claude-haiku-5-5  (2809 in / 258 out, $0.0004)
   1507 ms     605 ms    execute_tool semantic_search
   1507 ms     586 ms      embeddings text-embedding-3-large  (10 tokens, $0.0000)
   2094 ms      18 ms      vector_search
   2113 ms       1 ms    execute_tool search_jobs
   2114 ms    4321 ms    chat claude-haiku-5-5  (7106 in / 1055 out, $0.0012)
```

### Key concepts
- **Traces, spans, attributes.** A trace is one unit of work (a question), and spans are its timed steps, nested by parent id. Logs say what happened; a trace also says what caused what and how long each part took.
- **Semantic conventions.** Using OpenTelemetry's `gen_ai.*` names (`gen_ai.usage.input_tokens`, `gen_ai.operation.name`) means any backend that understands them can chart tokens and latency without mapping. A detail worth knowing: in OpenTelemetry, `gen_ai.usage.input_tokens` *includes* cached tokens, while the Anthropic API's `usage.input_tokens` excludes them.
- **Metadata, not content.** By default, spans record sizes and counts, never prompts, tool results or the CV. Content logging is a separate switch, and even then tool results stay out.
- **Configuration in the environment** (twelve-factor). The same image runs locally, in CI and in the cloud; only the environment differs. That also lets secrets move from `.env` to Key Vault without a code change.
- **The build context is an attack surface.** Whatever `docker build` receives can end up in a layer. `.dockerignore` is what keeps `.env` and the CV out, not care.

### Trade-offs made
| Decision | Chosen | Rejected and why |
|---|---|---|
| Tracing | Own spans with OpenTelemetry names, about 200 lines, no dependencies | The OpenTelemetry SDK: right for a service with a backend, but several packages and an exporter for a CLI that has neither. The Anthropic SDK can emit its own spans; with a backend I'd turn those on and nest them under mine |
| Hosted LLM tracing (LangSmith, Langfuse) | Not used | Useful dashboards, but they send prompts and the CV to a third party by default |
| Log destination | stderr, JSON on request | A file inside the container: lost with the container. stdout: reserved for the answer, so `scout.ask "…" > answer.md` still works |
| Base image | `python:3.12-slim`, two stages | Alpine: smaller, but musl differs from the glibc that most wheels and tools are tested on. Distroless: smaller still, but no shell for debugging |
| Image size | 377 MB, mostly numpy and psycopg | Dropping numpy would need a hand-written vector encoder for pgvector; not worth it |
| Claude credentials in the container | API key from `.env` | Mounting the host's `ant auth login` profile: a sign-in should stay on the machine it was made on |

### Interview questions

**1. How do you observe an LLM agent in production?**
One trace per request, with a span for each model call and each tool call. On model spans I record the model, input, output and cache tokens, the cost, the finish reason and the provider's request id. On tool spans I record the tool name, duration, result size and whether it failed. That answers the usual questions: why was this slow, why was it expensive, which tool failed, and which request to quote to the provider's support. I use OpenTelemetry's GenAI attribute names, so moving to a real collector later is an exporter change. I don't log prompts or results by default, because they contain user data.

**2. A question takes six seconds. How do you make it faster?**
Measure first: the trace showed 90% of the time in two model calls and 18 ms in the database, so database tuning was off the table. Options, in order of effort:
- **Stream the answer:** the user sees text after the first tokens instead of after the whole answer.
- **Fewer round trips:** a prompt that lets the model call several tools in one turn, since each extra turn costs a full model call.
- **Lower effort for simple questions.**
- **Prompt caching** for the repeated prefix: system prompt, tool schemas and earlier tool results.

The evals then tell me whether a speed-up cost quality.

**3. How do you keep secrets and personal data out of logs?**
By design, not by scrubbing. Spans hold metadata only, so prompts, tool results and the CV never reach the logger. Logging content is an explicit switch, and even then tool results stay out. The database URL is printed with its password masked. Third-party HTTP loggers are turned down, because some log full URLs. And a test runs the CV tool with logging at DEBUG level and fails if the CV text or an API key appears anywhere in the output, so a future change can't quietly break this.

**4. Walk me through the security choices in your Dockerfile.**
A two-stage build, so compilers and pip caches stay out of the final image. A fixed unprivileged user, so a compromised process can't change the installed code. No secrets at build time: keys arrive as environment variables when the container starts, and `.dockerignore` keeps `.env` and the data folder out of the build context. Compose adds a read-only root filesystem, drops all Linux capabilities and sets `no-new-privileges`. CI builds the image and checks the user id, so these properties are tested, not just written down.

**5. How would you run this in Azure without any secret in code or CI?**
The API keys go into Key Vault. The container app gets a managed identity with read access to just those secrets, and Container Apps exposes them as the same environment variables, so the code doesn't change. GitHub deploys through OIDC: Azure trusts tokens from this repository's main branch, so GitHub stores no Azure password. For the database I'd use Entra authentication with the managed identity, which removes the last password. On the Anthropic side, Workload Identity Federation lets CI swap GitHub's OIDC token for short-lived API access, so even the CI key disappears. Details in docs/SECRETS.md.
