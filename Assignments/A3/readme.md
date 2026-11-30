---
noteId: "d38e3e80ec8b11f199a5d519109f80d7"
tags: []

---

# AI Engineering Assignment 03: Knowledge Assistant Bot (RAG, MCP, ReAct)

- **Student:** Hafsa Rashid, 23K-0064
- **Course:** AI Engineering
- **Instructor:** Mr. Farhan Feroze

Built on the starter repo [t-ishii66/mcp-rag-from-scratch](https://github.com/t-ishii66/mcp-rag-from-scratch). Its original README is kept in [docs/STARTER_README.md](docs/STARTER_README.md) ([Japanese](docs/STARTER_README-jp.md)).

The bot answers questions about "The Wandering Kettle", a fictional café, using only the café's documents. All assignment work is in [assignment/](assignment/), The starter's code is unchanged. Only its README moved (with the matching path in `pyproject.toml`), and `.gitignore` got one line for the Part A index.

## Overview

| Part | What it does | Result |
|---|---|---|
| A | Evaluates the starter's whole-file retrieval, then builds a chunked index with metadata and an optional topic filter | Hit@1 75% (whole files) to 88% (chunks) and 100% (chunks + topic filter) |
| B | An MCP server over the chunked index with 3 tools, plus a client that logs every raw JSON-RPC message | The full handshake and a tool call recorded: `initialize`, `tools/list`, `tools/call` (7 messages) |
| C | One-shot RAG chat over MCP with a grounding guard (prompt + distance check), on `qwen3:1.7b` | Grounded answers 6/7 with the guard vs 2/7 without |
| D | A hand-written iterative ReAct agent: one tool call per step, results checked for relevance, answer built per sub-question, on `qwen3:4b` with thinking on | The 3-part challenge question answered in 6 iterations with 3 LLM-chosen tool calls and no app recovery |

## Folder map

| Path | Contents |
|---|---|
| [assignment/part_a/](assignment/part_a/) | baseline evaluation, chunked index, comparison, keyword vs semantic demo |
| [assignment/part_b/](assignment/part_b/) | MCP server, JSON-RPC trace client, protocol notes |
| [assignment/part_c/](assignment/part_c/) | one-shot RAG chat with the guard, test runner, notes |
| [assignment/part_d/](assignment/part_d/) | ReAct agent, and [one_shot_vs_react.md](assignment/part_d/one_shot_vs_react.md) (a step-by-step trace and the comparison with Part C) |
| [assignment/results/](assignment/results/) | the final output of every part |
| [assignment/tests/](assignment/tests/) | pytest tests for the ReAct loop (fake LLM and fake MCP session, no Ollama needed) |

## Setup and run

Everything runs in the `app` Docker container. Ollama runs on the Windows host.

```powershell
# Windows, once
setx OLLAMA_HOST 0.0.0.0        # then restart Ollama
ollama pull qwen3:1.7b
ollama pull qwen3:4b
copy .env.example .env
```

```bash
docker compose up -d --no-deps app
docker compose exec app uv sync

docker compose exec app uv run python assignment/part_a/compare.py
docker compose exec app uv run python assignment/part_b/mcp_client_trace.py
docker compose exec app uv run python assignment/part_c/run_tests.py
docker compose exec app uv run python assignment/part_d/react_agent.py --model qwen3:4b --demo
docker compose exec app uv run pytest assignment/tests -v
```

[assignment/README.md](assignment/README.md) has every command in order, the model choices, the settings and the list of outputs.
