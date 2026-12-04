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
