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
