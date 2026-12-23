# Phase 1 exercise: write the agent loop

You implement two functions in `scout/agent.py`:

- `execute_tool_call`: runs one tool call safely.
- `run_agent`: the loop.

The specification is `tests/test_scout_agent.py`, 14 tests. All of them run against a scripted fake LLM: no API key, no cost.

```bash
.venv/bin/python -m pytest tests/test_scout_agent.py -v
```

Start with `execute_tool_call`. It's smaller, and `run_agent` uses it.

## What you have to work with

| You need | Where |
|---|---|
| Look up a tool | `registry.get(name)` returns `Tool \| None`; `registry.names()` |
| Validate arguments | `tool.args_model.model_validate(call.arguments)` raises `pydantic.ValidationError` |
| Run it | `tool.fn(validated_args)` |
| Turn the return value into text | `serialize_result(value)` in `scout/tools/registry.py` |
| Expected tool failures | `ToolError` in `scout/tools/registry.py` |
| Call the model | `llm.complete(system=..., messages=..., tools=registry.specs())` returns an `AssistantTurn` |
| Message types | `UserMessage`, `AssistantTurn`, `ToolResultsMessage`, `ToolResult` in `scout/llm/base.py` |

Read `scout/llm/base.py` first. Its docstring explains the conversation rhythm.

## Hints

Open them one at a time, only when you're stuck.

<details><summary>Hint 1: the shape of run_agent</summary>

A `for` loop over a fixed budget is easier to get right than `while True`:

```python
for iteration in range(1, max_iterations + 1):
    ...  # call the model, decide what to do
# falling out of the loop means the budget ran out
```

Each branch inside either `return`s an `AgentResult` or `continue`s to the next iteration.
</details>

<details><summary>Hint 2: what goes into `messages`, and when</summary>

The model is stateless: every call sends the *whole* conversation.

1. Start with `[UserMessage(question)]`.
2. After each call, append the `AssistantTurn` object itself, not just its text. It carries `raw` provider blocks (thinking blocks) that must be sent back unchanged.
3. If it asked for tools, append exactly **one** `ToolResultsMessage` with one `ToolResult` per call, in the same order.

The test `test_one_tool_round_trip` shows the exact expected list.
</details>

<details><summary>Hint 3: execute_tool_call, step by step</summary>

Four steps, each with its own way to fail:

1. Look up the tool. If it's missing, return an error result that lists `registry.names()`.
2. Validate: `try: args = tool.args_model.model_validate(call.arguments)` / `except ValidationError as exc:`. Pydantic's message names the bad field, and that's exactly what the model needs in order to fix its call.
3. Run: catch `ToolError` first (its message is written for the model), then `Exception` (a bug: return a short generic message). Don't catch `BaseException`, because Ctrl+C should still work.
4. On success, return `ToolResult(call.id, serialize_result(value))`.
</details>

<details><summary>Hint 4: the stop_reason decision table</summary>

| `turn.stop_reason` | Do |
|---|---|
| `tool_use` | run the calls, append results, `continue` |
| `end_turn` | return `completed`, answer = `turn.text` |
| `max_tokens` | return `max_tokens`. Do **not** run the tool calls, because their arguments may be cut off mid-JSON |
| `refusal` | return `refusal` with a short explanation as the answer |
| anything else | treat it like `end_turn` (`pause_turn` only happens with server-side tools, which we don't use) |

Add `turn.usage` to the running total on *every* iteration, whatever the stop reason.
</details>

<details><summary>Hint 5: why errors go back to the model instead of raising</summary>

A tool error is information. If the model sends `{"limit": 500}`, the best recovery is to tell it "limit must be ≤ 25" and let it retry. Raising would kill the whole answer over something the model can fix by itself. The `max_iterations` guard is what stops a model that keeps failing from looping, and burning money, forever.
</details>

## When the tests pass

Commit your implementation, then try it for real.

1. **Get data:** `.venv/bin/python -m findwork collect` (scrapes for a few minutes and writes `data/jobs.json`).
2. **Sign in to the API:** `brew install anthropics/tap/ant`, then `ant auth login`. Or create a key at https://platform.claude.com/settings/keys and `export ANTHROPIC_API_KEY=...`. Set a monthly spend limit in the Console.
3. **Ask:**
   ```bash
   .venv/bin/python -m scout.ask -v "Which jobs ask for CI/CD and offer hybrid work?"
   .venv/bin/python -m scout.ask -v "Show me DevOps jobs that are new in the last 7 days"
   .venv/bin/python -m scout.ask -v "How well does the first one match my CV?"   # needs data/cv.md
   ```

## Experiments (each teaches one thing; note what you see)

1. `SCOUT_MAX_ITERATIONS=1`: watch the guard trigger. What did the model want to do next?
2. `SCOUT_EFFORT=low` vs `medium` on the same question: compare tokens, cost and answer quality.
3. `--model claude-sonnet-5-5` on the same question: is the better answer worth roughly 20× the price?
4. Ask about something that isn't in the data ("Which jobs offer a company car?"). Does it admit it doesn't know, or does it guess?
5. Read a full transcript: `result.messages` in a Python shell. Count how many tokens the tool results add on each iteration.

## Review checklist (I'll go through this with you)

- [ ] `run_agent` can never call the LLM more than `max_iterations` times
- [ ] no tool runs before its arguments are validated
- [ ] no tool runs from a `max_tokens` turn
- [ ] every `ToolCall` gets exactly one `ToolResult` with the matching id
- [ ] a broken tool can't crash the conversation, and Ctrl+C still works
- [ ] usage is summed over every call, including the last one
- [ ] type hints everywhere, and no unused imports
