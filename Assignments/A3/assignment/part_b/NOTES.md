# Part B notes: MCP at the message level

## 1. What `steps/02_mcp_raw.py` does

The script talks MCP **without any SDK**. MCP over stdio is just this:

- start the server as a child process,
- write **one line of JSON** to its stdin,
- read **one line of JSON** from its stdout.

A newline ends a message. Each message is ordinary **JSON-RPC 2.0**:

- a **request** has an `id` and a `method`, and gets a **response** with the same `id`;
- a **notification** has a `method` but **no `id`**, and gets no reply.

### The helper functions

| Where | What it does |
|---|---|
| [`send()`, lines 38-46](../../steps/02_mcp_raw.py#L38-L46) | `json.dumps()` the dict, write it plus `"\n"` to the server's stdin, `flush()` (without the flush the server waits forever). |
| [`receive()`, lines 49-58](../../steps/02_mcp_raw.py#L49-L58) | `readline()` from the server's stdout and `json.loads()` it. An empty line means the server died. |
| [`subprocess.Popen(...)`, lines 93-100](../../steps/02_mcp_raw.py#L93-L100) | Starts `uv run python -m server.main` with stdin/stdout as pipes. stderr is thrown away, because the server logs there and stdout must stay clean JSON. |

### The four messages

| # | Message | Built and sent at | Kind | What comes back |
|---|---|---|---|---|
| 1 | `initialize` | [lines 114-124](../../steps/02_mcp_raw.py#L114-L124) | request, `id: 1` | A response with `id: 1`. Its `result` holds the agreed `protocolVersion`, the server's `capabilities` (it says it has tools), and `serverInfo` (name `rag-search-server`, version). The script prints the name and version (lines 126-129). |
| 2 | `notifications/initialized` | [lines 142-145](../../steps/02_mcp_raw.py#L142-L145) | notification, no `id` | **Nothing.** The client is saying "I am ready". The script does not call `receive()` here, because it would block forever. |
| 3 | `tools/list` | [lines 159-164](../../steps/02_mcp_raw.py#L159-L164) | request, `id: 2` | `result.tools`: a list. Each tool has a `name`, a `description` (from the Python docstring), and an `inputSchema` (a JSON Schema built from the type hints: `properties` and `required`). The script prints each one (lines 166-173). |
| 4 | `tools/call` | [lines 188-197](../../steps/02_mcp_raw.py#L188-L197) | request, `id: 3`, `params: {name: "search", arguments: {query, top_k}}` | `result.content`: a list of typed blocks, here one `{"type": "text", "text": "..."}` holding the search results (lines 199-206). A tool failure is reported inside the result (`isError`), not as a JSON-RPC error. |

At the end, [lines 218-219](../../steps/02_mcp_raw.py#L218-L219) close stdin. The server sees end-of-file and exits by itself.

The SDK version of the server may add more fields (for example an output schema, or a
structured copy of the result). `assignment/results/part_b_trace.md` shows exactly what
this SDK version sends.

### What `tools/list` and `tools/call` are for

- **`tools/list` = discovery.** The client asks "what can you do?" and gets each tool's name,
  description and input schema. Nothing is hard-coded in the client. In Step 4, this list
  is converted and handed to the LLM, so the LLM can pick a tool and fill in its arguments.
- **`tools/call` = execution.** The client says "run this tool with these arguments". The
  server runs its own code and sends the result back as content.

## 2. My server and trace

- `assignment/part_b/mcp_server.py` serves the Part A **chunked** index. It uses the same SDK and
  the same style as the starter (`MCPServer`, `@mcp.tool()`, `mcp.run()`). Its tools are:
  - `search_cafe_docs(query, top_k=3, topic=None)`: returns chunks with source file, section,
    chunk_id and distance
  - `list_topics()`: lists the topics and the files in each one
  - `get_document(name)`: returns one whole file. Only real file names are accepted.

  Bad input (an empty query, `top_k` outside 1-10, an unknown topic or file, a path
  like `../x`) gets a friendly `Error: ...` text back, and the server keeps running.
- `assignment/part_b/mcp_client_trace.py` sends the same four messages as step 02 to my
  server, as raw JSON lines. It saves every message, marked **client -> server** or **server -> client**, to
  `assignment/results/part_b_trace.json` and `.md`. Long strings are cut and secret-looking keys are hidden.

## 3. What MCP does and does not do

**MCP is a standard way for a client to find out which tools a server has, and to call
them. It does not do the search itself.** The search is done by ChromaDB, inside the
tool's own Python code.

With my server as the example:

1. **Discovery (MCP).** The client sends `tools/list`. The SDK reads my Python functions and
   answers with `search_cafe_docs`, `list_topics` and `get_document`. Each comes with its
   docstring as the description and its type hints as the `inputSchema`, for example
   `query: string` (required), `top_k: integer` (default 3) and `topic: string or null`.
2. **Calling (MCP).** The client sends `tools/call` with
   `{"name": "search_cafe_docs", "arguments": {"query": "Can I bring my pet?", "top_k": 2}}`.
   The SDK checks the arguments against the schema and calls my function.
3. **The actual work (not MCP).** Inside `search_cafe_docs`, my own code checks the input.
   It then calls `search_improved()` from Part A, which runs ChromaDB's
   `collection.query()` on the `documents_chunked` collection. That call adds the
   `query:` prefix, embeds the question with `multilingual-e5-small`, and finds the
   closest chunks.
4. **Returning (MCP).** My function returns a string. The SDK wraps it as
   `result.content[0].text` in the JSON-RPC response with the same `id`.

MCP only defines steps 1, 2 and 4: the message format, the transport, and how tools are
described. If I replaced ChromaDB with a keyword search or a SQL query inside
`search_cafe_docs`, the MCP messages would look exactly the same. The same works the
other way round. The starter server and my server use the **same protocol**, but different
search code: whole files vs chunks.

## 4. Part C: the SDK server, the SDK client, and the tools it discovers

| Role | File | What it uses |
|---|---|---|
| **SDK server** | `assignment/part_b/mcp_server.py` | `MCPServer("cafe-chunks-server")`, `@mcp.tool()`, `mcp.run()` (stdio) |
| **SDK client** | `assignment/part_c/rag_chat.py`, in `open_session()` | `stdio_client(SERVER)` starts the server as a child process. `ClientSession(read, write)` then runs `initialize()` (initialize + notifications/initialized), `list_tools()` (tools/list) and `call_tool(name, args)` (tools/call) |

The client hard-codes no tools. It finds them with `list_tools()`:

- `search_cafe_docs(query, top_k=3, topic=None)`: semantic search over the chunked index
- `list_topics()`: topics and their files
- `get_document(name)`: one whole file

`mcp_tools_to_ollama_format()` from the starter client turns these MCP `Tool` objects
into Ollama `function` tools. Ollama only picks a tool and its arguments. The SDK client
makes the real `tools/call`, and ChromaDB runs inside the server.
