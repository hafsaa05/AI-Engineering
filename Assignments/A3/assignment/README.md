# AI Engineering Assignment 03: MCP + RAG on "The Wandering Kettle"

Built on the starter repo `t-ishii66/mcp-rag-from-scratch`. **No starter code is
modified.** Its README moved to `docs/STARTER_README.md` (and `pyproject.toml` points
there), and `.gitignore` has one extra line. All new work is in `assignment/`, and every result is written to
`assignment/results/`.

| Part | Folder | What it does |
|---|---|---|
| A | `part_a/` | Evaluates the starter's whole-file retrieval. Builds a better **chunked** index (sections and paragraphs, sentence overlap, metadata: source / topic / section / chunk_id, optional topic filter) in a separate Chroma collection (`documents_chunked`, at `/opt/chroma_db_part_a`). Compares the two with hit@1, hit@K, MRR, distance and characters returned. Also shows a case where keyword matching fails but semantic search works |
| B | `part_b/` | `NOTES.md` explains the raw MCP messages (`steps/02_mcp_raw.py`). `mcp_server.py` is an MCP SDK server over the chunked index, with the tools `search_cafe_docs`, `list_topics` and `get_document`. `mcp_client_trace.py` logs every JSON-RPC message, in both directions |
| C | `part_c/` | `rag_chat.py` is a one-shot RAG chat: SDK `ClientSession` → Ollama picks a tool → MCP `tools/call` → answer. It has a grounding guard (prompt + distance check, `--no-guard` turns it off). `run_tests.py` asks 7 questions with the guard on and off |
| D | `part_d/` | `react_agent.py` is a hand-written iterative ReAct agent. A question is split only when it asks several things, and the code tracks each part. Each step is a Thought plus **one** tool call, with the result going back as a `role: "tool"` message. A YES/NO relevance check decides whether a result counts as evidence; partial evidence counts, and a partial answer lists its missing part under "Not found". A tool call the model only writes as text is read, validated and run, labelled "parsed from text". Finishing is refused while a part is unsearched; after 2 refusals the app runs the search itself (APP RECOVERY). The answer is built in code, one small LLM call per sub-question with only its passages, and citations to files outside them are dropped. Helper calls (plan, check, answer) always pass `think=False`. Their replies are cleaned of reasoning before parsing, and an unreadable one gets a strict retry, then a fallback in code that the trace reports. It also handles errors, detects repeated calls and stops safely at the step limit. Thinking is on by default for decisions. `one_shot_vs_react.md` compares it with Part C |
| Tests | `tests/` | pytest tests for the ReAct loop, with a fake LLM and a fake MCP session (no Ollama needed) |

## Final model choices

| Part | Model | Why |
|---|---|---|
| A, B | none | retrieval and MCP only |
| C | `qwen3:1.7b`, think off | a small model hallucinates often enough to show the difference between guard off and guard on |
| D | `qwen3:4b`, think on (`--model qwen3:4b`; thinking is the default) | with 1.7b, 2 of the 3 challenge searches had to be run by APP RECOVERY; 4b chose all 3 itself |

`OLLAMA_MODEL` stays `qwen3:1.7b` (the Part C model), and Part D passes `--model qwen3:4b`.

## Setup: Ollama on the Windows host

Ollama runs **on the Windows host**, not in the `ollama` container, so only the `app`
container is started (`--no-deps app`). In PowerShell on Windows, once:

```powershell
setx OLLAMA_HOST 0.0.0.0        # Ollama listens on all interfaces, so the container can reach it
# Quit Ollama from the tray icon and start it again, so it picks up the variable
ollama pull qwen3:1.7b          # Part C
ollama pull qwen3:4b            # Part D
copy .env.example .env          # sets CONTAINER_OLLAMA_HOST=http://host.docker.internal:11434
```

The container does not use the Windows `OLLAMA_HOST`: `0.0.0.0` is a listen address, not
one you can connect to. Compose sets the container's `OLLAMA_HOST` from
`CONTAINER_OLLAMA_HOST` in `.env` instead.

## Running everything, in order

All commands run from the project root on the host.

```bash
# Start only the app container (not the ollama container) and install the dependencies
docker compose up -d --no-deps app
docker compose exec app uv sync
docker compose exec app printenv OLLAMA_HOST      # expect http://host.docker.internal:11434
docker compose exec app uv run python -c "import ollama; print([m.model for m in ollama.list().models])"   # expect qwen3:1.7b and qwen3:4b

# Part A: retrieval (no LLM)
docker compose exec app uv run python -m server.indexer                         # starter whole-file index
docker compose exec app uv run python assignment/part_a/baseline_eval.py
docker compose exec app uv run python assignment/part_a/improved_index.py --rebuild
docker compose exec app uv run python assignment/part_a/improved_index.py --query "Can I bring my pet?" --top-k 3
docker compose exec app uv run python assignment/part_a/improved_index.py --query "something sweet" --topic menu
docker compose exec app uv run python assignment/part_a/compare.py
docker compose exec app uv run python assignment/part_a/semantic_vs_keyword.py

# Part B: MCP server + raw JSON-RPC trace (no LLM). Each run overwrites part_b_trace.*,
# so the default query ("Can I bring my pet?") runs last
docker compose exec app uv run python assignment/part_b/mcp_client_trace.py --query "Is there wifi?" --topic faq
docker compose exec app uv run python assignment/part_b/mcp_client_trace.py

# Part C: one-shot RAG with the grounding guard (qwen3:1.7b from OLLAMA_MODEL)
docker compose exec app uv run python assignment/part_c/rag_chat.py "Can I bring my dog?"
docker compose exec app uv run python assignment/part_c/rag_chat.py --no-guard "Do you offer home delivery?"
docker compose exec app uv run python assignment/part_c/rag_chat.py                 # interactive
docker compose exec app uv run python assignment/part_c/run_tests.py

# Part D: ReAct agent (qwen3:4b, thinking on)
docker compose exec app uv run python assignment/part_d/react_agent.py --model qwen3:4b --demo
docker compose exec app uv run python assignment/part_d/react_agent.py --model qwen3:4b --name challenge_final "I'm planning to visit the café with my cat. Can I sit outside, what food options are available, and are there any allergy considerations I should know about?"

# Tests
docker compose exec app uv run pytest assignment/tests -v     # Part D loop, no Ollama needed
docker compose exec app uv run pytest                         # the starter's own tests
```

`--demo` writes `simple`, `error_recovery` and `challenge`, each with the suffix
`_qwen3_4b`. The write-up in `part_d/one_shot_vs_react.md` uses the separate challenge run
saved by the second command as `challenge_final`. The LLM runs are not deterministic, so a
new run can differ from the saved traces.

The Part A `--rebuild` step is optional: every script that needs the chunked index
builds it when it's missing. `/opt/chroma_db_part_a` is not a Docker volume, so the
index is rebuilt after `docker compose down`.

## Optional alternative: Ollama in the `ollama` container

This is the starter's original route. Take `CONTAINER_OLLAMA_HOST` out of `.env`, or
leave it unset, so the app falls back to `http://ollama:11434`. Then start both
containers and pull the model inside the `ollama` one:

```bash
docker compose up -d                                   # app + ollama
docker compose exec app uv sync
docker compose exec ollama ollama pull qwen3:1.7b
docker compose exec ollama ollama pull qwen3:4b
docker compose exec app printenv OLLAMA_HOST           # expect http://ollama:11434
```

Every other command above stays the same.

## Outputs (`assignment/results/`)

| File | From |
|---|---|
| `part_a_baseline.json` / `.md` | `part_a/baseline_eval.py` |
| `part_a_comparison.md` / `.json` | `part_a/compare.py` |
| `part_a_semantic_vs_keyword.md` | `part_a/semantic_vs_keyword.py` |
| `part_b_trace.json` / `.md` | `part_b/mcp_client_trace.py` |
| `part_c_results.md` / `.json` | `part_c/run_tests.py` |
| `part_d_trace_simple_qwen3_4b.*`, `part_d_trace_error_recovery_qwen3_4b.*` | `part_d/react_agent.py --model qwen3:4b --demo` (final) |
| `part_d_trace_challenge_final.*` | `part_d/react_agent.py --model qwen3:4b --name challenge_final "..."` (final, walked through in `part_d/one_shot_vs_react.md`) |
| `part_d_qwen3_1.7b/` | the same three demos with qwen3:1.7b (an earlier version of the agent), kept for the model comparison |

## Settings

| Variable | Default | Used by |
|---|---|---|
| `OLLAMA_MODEL` | `qwen3:1.7b` | Parts C and D (Part D: or `--model`) |
| `OLLAMA_HOST` | set by compose from `CONTAINER_OLLAMA_HOST` (default `http://ollama:11434`) | Parts C and D |
| `RAG_MAX_DISTANCE` | `0.25` | Part C guard threshold: a loose net, see `part_c/NOTES.md` |
| `REACT_MAX_STEPS` | `6` | Part D step limit for a single question. For several sub-questions it is 2 + 3 per sub-question, at most 12. `--max-steps` overrides both |
| `PART_A_CHROMA_PATH` | `/opt/chroma_db_part_a` | where the chunked index is stored |
| `RAG_DEBUG` | off | `1` shows the MCP server's stderr in Part C |
