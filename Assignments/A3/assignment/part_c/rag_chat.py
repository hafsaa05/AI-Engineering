"""
Part C.2: RAG chat over MY MCP server (assignment/part_b/mcp_server.py).

The flow for every question, printed stage by stage:

    [1] QUESTION
    [2] LLM TOOL DECISION    Ollama gets the question + the tool schemas from
                             tools/list, and answers with a tool call
    [3] MCP tools/call       this client runs that tool on the server
    [4] RETRIEVED CONTEXT    the chunks that came back (source, section, distance)
    [5] GUARD                app-level check: is there any relevant chunk?
    [6] FINAL ANSWER         Ollama writes the answer from the context

The LLM never runs a tool. It only asks; the client makes the MCP call.

Grounding safeguard (ON by default, --no-guard turns both parts off):
    - prompt: a system prompt that says answer ONLY from the tool results,
      cite the source file, otherwise reply with NOT_IN_DOCS
    - app check: if the search returned no chunk with distance <= max distance,
      the LLM is skipped and NOT_IN_DOCS is returned directly
    With --no-guard the client behaves like the starter (steps/04_rag.py,
    src/client/main.py): no system prompt, no distance check, and a direct
    answer is accepted when the LLM calls no tool.

Usage (inside the container):
    docker compose exec app uv run python assignment/part_c/rag_chat.py "Can I bring my dog?"
    docker compose exec app uv run python assignment/part_c/rag_chat.py --no-guard "Do you deliver?"
    docker compose exec app uv run python assignment/part_c/rag_chat.py          # interactive

Environment:
    OLLAMA_MODEL      default qwen3:1.7b
    OLLAMA_HOST       default http://localhost:11434 (compose sets http://ollama:11434)
    RAG_MAX_DISTANCE  default 0.25, the app-level guard threshold (see --max-distance)
    RAG_DEBUG=1       show the MCP server's stderr
"""

import argparse
import asyncio
import os
import re
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, TypedDict

import ollama
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

# Reuse the starter's converter: MCP Tool objects -> Ollama "function" tools.
from client.main import mcp_tools_to_ollama_format

# =============================================================================
# Settings
# =============================================================================

MODEL = os.environ.get("OLLAMA_MODEL", "qwen3:1.7b")
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434")

# Distance threshold for the app-level guard (smaller distance = closer).
#
# e5 distances are compressed into a narrow band, so a strict cutoff cannot
# tell relevant from irrelevant. In our Part C runs, the relevant wheelchair
# chunks scored 0.216-0.235, while the irrelevant chunks for "live music" scored
# 0.191 and 0.199. The old 0.20 refused the real answer and let the wrong one
# through. So 0.25 is a loose net that only catches clearly unrelated results.
# The grounding system prompt makes the precise "not in the documents" call.
MAX_DISTANCE = float(os.environ.get("RAG_MAX_DISTANCE", "0.25"))

# App-level safeguard: the smallest top_k the client lets through. With top_k=1
# the LLM got the staff CLOSING chunk instead of OPENING and wrongly refused.
# Applied with and without the guard: it fixes retrieval, not grounding.
MIN_TOP_K = 3

# Thinking is off (think=False) for both calls, as asked for this part.
# Note: the starter leaves thinking ON for the tool decision, because
# qwen3:1.7b picks tools more reliably that way. --think turns it back on.
THINK_FOR_DECISION = False

DEBUG = os.environ.get("RAG_DEBUG", "").lower() in ("1", "true", "yes")

NOT_IN_DOCS = "This information isn't in the café's documents."

SEARCH_TOOL = "search_cafe_docs"
SERVER_SCRIPT = Path(__file__).resolve().parent.parent / "part_b" / "mcp_server.py"

# How to start my server. The SDK spawns it and speaks JSON-RPC over its stdio.
SERVER = StdioServerParameters(
    command=sys.executable,   # the interpreter of this uv environment
    args=[str(SERVER_SCRIPT)],
    env=dict(os.environ),
)

# Fixed sampling, so the guard / no-guard comparison is repeatable.
LLM_OPTIONS = {"temperature": 0}


# =============================================================================
# Prompts
# =============================================================================

# Guard ON: used for the tool decision.
DECISION_SYSTEM_PROMPT = (
    "You are the assistant of the cafe The Wandering Kettle. You do not know "
    "anything about this cafe yourself. For every question, call a tool to look "
    f"the facts up, usually {SEARCH_TOOL}."
)

# Guard ON: used for the final answer.
GUARD_SYSTEM_PROMPT = f"""You answer questions about the cafe The Wandering Kettle.
Rules:
1. Use ONLY the facts in the tool results below. Do not use outside knowledge and do not guess.
2. Cite the source file of each fact in square brackets, for example [faq.txt].
3. If the tool results do not contain the answer, reply exactly: {NOT_IN_DOCS}
4. Keep the answer short."""

# Guard OFF: the starter's answer prompt (src/client/main.py generate_answer()).
STARTER_ANSWER_PROMPT = """Answer the question using only the reference material below.

[Reference]
{context}

[Question]
{question}

[Answer]"""


# =============================================================================
# Colours (ANSI). Turned off when the output is not a terminal or NO_COLOR is set.
# =============================================================================

USE_COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ


def paint(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text


def bold(t: str) -> str: return paint(t, "1")
def dim(t: str) -> str: return paint(t, "2")
def red(t: str) -> str: return paint(t, "31")
def green(t: str) -> str: return paint(t, "32")
def yellow(t: str) -> str: return paint(t, "33")
def blue(t: str) -> str: return paint(t, "34")
def magenta(t: str) -> str: return paint(t, "35")
def cyan(t: str) -> str: return paint(t, "36")


def stage(number: int | str, title: str, color: Any = cyan) -> None:
    """Print a stage header, e.g. '[2] LLM TOOL DECISION'."""
    print()
    print(color(bold(f"[{number}] {title}")))
    print(color("─" * 64))


def say(text: str = "", indent: int = 4) -> None:
    for line in (text or "").splitlines() or [""]:
        print(" " * indent + line)


# =============================================================================
# Parsing the tool result
# =============================================================================

class Chunk(TypedDict):
    source: str
    section: str
    chunk_id: str
    distance: float
    text: str
    relevant: bool  # distance <= max distance


# The header line my server writes before each chunk (see search_cafe_docs).
# Results added by the server's topic fallback end with "| outside topic filter".
HEADER = re.compile(
    r"^\[(\d+)\] source: (?P<source>.+?) \| section: (?P<section>.+?) \| "
    r"chunk_id: (?P<chunk_id>.+?) \| distance: (?P<distance>[\d.]+)"
    r"(?: \| (?P<tag>outside topic filter))?\s*$",
    re.MULTILINE,
)

# The line the server puts in front of the fallback results. It is not chunk text.
FALLBACK_NOTE = re.compile(r"^NOTE: closer matches were found outside the topic.*$", re.MULTILINE)


def parse_chunks(text: str, max_distance: float) -> list[Chunk]:
    """Split the search_cafe_docs text back into chunks (header + body)."""
    matches = list(HEADER.finditer(text))
    chunks: list[Chunk] = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        distance = float(m["distance"])
        chunks.append({
            "source": m["source"],
            "section": m["section"],
            "chunk_id": m["chunk_id"],
            "distance": distance,
            "text": FALLBACK_NOTE.sub("", text[m.end():end]).strip(),
            "relevant": distance <= max_distance,
        })
    return chunks


def clamp_top_k(args: dict[str, Any]) -> tuple[dict[str, Any], Any]:
    """
    Raise a too-small top_k to MIN_TOP_K.

    Returns:
        (arguments to use, the original top_k if it was raised, else None)
    """
    value = args.get("top_k")
    try:
        number = int(value)
    except (TypeError, ValueError):
        return args, None   # missing (server default 3) or invalid (server rejects it)
    if number >= MIN_TOP_K:
        return args, None
    return {**args, "top_k": MIN_TOP_K}, value


# A citation is a bracket that names a .txt file, e.g. [faq.txt] or
# [source: faq.txt | section: ANIMALS].
CITATION = re.compile(r"\[[^\]]*\.txt[^\]]*\]")


def is_refusal(answer: str) -> bool:
    """True when the answer is the 'not in the documents' reply."""
    a = answer.lower().replace("’", "'")
    return "isn't in the caf" in a or "is not in the caf" in a


def chunks_to_context(chunks: list[Chunk]) -> str:
    """Rebuild the context text from the chunks that are kept."""
    return "\n\n".join(
        f"[source: {c['source']} | section: {c['section']}]\n{c['text']}" for c in chunks
    )


# =============================================================================
# MCP connection
# =============================================================================

@asynccontextmanager
async def open_session() -> AsyncIterator[tuple[ClientSession, list[Any], list[dict]]]:
    """
    Start my MCP server and connect to it with the official SDK client.

    Yields:
        (session, the MCP tools from tools/list, the same tools in Ollama format)
    """
    errlog = sys.stderr if DEBUG else subprocess.DEVNULL
    async with stdio_client(SERVER, errlog=errlog) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()                  # initialize + notifications/initialized
            tools = (await session.list_tools()).tools  # tools/list
            yield session, tools, mcp_tools_to_ollama_format(tools)


def show_tools(tools: list[Any]) -> None:
    """Print the tools the server reported, with their input schemas."""
    stage(0, "MCP tools/list  (what the LLM will be told it can use)", magenta)
    for t in tools:
        props = t.input_schema.get("properties", {})
        required = t.input_schema.get("required", [])
        args = ", ".join(
            f"{name}{'*' if name in required else ''}" for name in props
        ) or "no arguments"
        first_line = (t.description or "").strip().splitlines()[0] if t.description else ""
        say(f"{bold(t.name)}({args})")
        say(dim(first_line), indent=8)
    say(dim("* = required"))


# =============================================================================
# One question, end to end
# =============================================================================

async def ask(
    session: ClientSession,
    ollama_tools: list[dict],
    question: str,
    guard: bool = True,
    max_distance: float = MAX_DISTANCE,
    think: bool = THINK_FOR_DECISION,
    verbose: bool = True,
) -> dict[str, Any]:
    """
    Run one question through the whole flow and return a record of what happened.

    The record has: question, guard, tool, args, tool_chosen_by_llm, fallback,
    top_k_clamped_from, chunks, sources, top_distance, llm_skipped, answer,
    cited_by_model, sources_appended.
    """
    show = verbose
    llm = ollama.AsyncClient(host=OLLAMA_HOST)
    record: dict[str, Any] = {
        "question": question, "guard": guard, "model": MODEL,
        "max_distance": max_distance if guard else None,
        "tool": None, "args": None, "tool_chosen_by_llm": False, "fallback": None,
        "top_k_clamped_from": None, "tool_error": None, "chunks": [], "sources": [],
        "top_distance": None, "llm_skipped": False, "answer": "",
        "cited_by_model": False, "sources_appended": False,
    }

    # ---------------------------------------------------------------- [1]
    if show:
        stage(1, "QUESTION", blue)
        say(bold(question))
        say(dim(f"guard: {'ON' if guard else 'OFF'}   model: {MODEL}"))

    # ---------------------------------------------------------------- [2]
    # First Ollama call: question + tool schemas. The reply is a tool call
    # request (or, if the model does not want a tool, a direct answer).
    messages: list[dict[str, str]] = [{"role": "user", "content": question}]
    if guard:
        messages.insert(0, {"role": "system", "content": DECISION_SYSTEM_PROMPT})

    decision = await llm.chat(
        model=MODEL, messages=messages, tools=ollama_tools,
        think=think, options=LLM_OPTIONS,
    )
    calls = decision.message.tool_calls or []

    if show:
        stage(2, "LLM TOOL DECISION", yellow)

    if calls:
        name = calls[0].function.name
        args = dict(calls[0].function.arguments or {})
        record.update(tool=name, args=args, tool_chosen_by_llm=True)
        if show:
            say(f"the LLM asks for: {bold(name)}({args})")
    else:
        direct = (decision.message.content or "").strip()
        if show:
            say(red("the LLM called no tool."))
            say(dim(f"its direct answer: {direct[:200]}"))
        if not guard:
            # Starter behaviour: accept the direct answer (not grounded in anything).
            record["answer"] = direct
            record["cited_by_model"] = bool(CITATION.search(direct))
            if show:
                stage(6, "FINAL ANSWER  (no tool used, not grounded)", red)
                say(direct)
            return record
        # Guard: never answer without looking it up. Search with the question.
        name, args = SEARCH_TOOL, {"query": question}
        record.update(tool=name, args=args, fallback="LLM called no tool")
        if show:
            say(yellow(f"guard fallback: calling {name}({args}) instead"))

    # App-level safeguard: never search with fewer than MIN_TOP_K results.
    if name == SEARCH_TOOL:
        args, raised_from = clamp_top_k(args)
        if raised_from is not None:
            record.update(args=args, top_k_clamped_from=raised_from)
            if show:
                say(yellow(f"safeguard: top_k raised from {raised_from} to {MIN_TOP_K} (minimum)"))

    # ---------------------------------------------------------------- [3]
    # The client (not the LLM) runs the tool on the server: MCP tools/call.
    if show:
        stage(3, "MCP tools/call", magenta)
        say(f"client -> server: tools/call {bold(name)} {args}")

    result = await session.call_tool(name, args)
    text = result.content[0].text if result.content else ""

    # A bad tool call (e.g. an unknown topic) gets an "Error: ..." text back.
    # With the guard on, retry once with a plain search for the question.
    # Without it, the error text goes to the LLM as is (starter behaviour).
    if guard and (result.is_error or text.startswith("Error:")):
        record["tool_error"] = text
        if show:
            say(red(f"server -> client: {text[:200]}"))
            say(yellow(f"guard fallback: retrying {SEARCH_TOOL} with just the question"))
        name, args = SEARCH_TOOL, {"query": question}
        record.update(tool=name, args=args, fallback="tool returned an error")
        result = await session.call_tool(name, args)
        text = result.content[0].text if result.content else ""

    if show:
        say(f"server -> client: {len(text)} characters of text")

    # ---------------------------------------------------------------- [4]
    if name == SEARCH_TOOL:
        chunks = parse_chunks(text, max_distance)
    elif text and not text.startswith("Error:"):
        # get_document / list_topics: no distances, the whole text is the context.
        source = args.get("name", name) if isinstance(args, dict) else name
        chunks = [{"source": str(source), "section": "(whole result)", "chunk_id": "-",
                   "distance": 0.0, "text": text, "relevant": True}]
    else:
        chunks = []

    record["chunks"] = [{k: c[k] for k in ("source", "section", "chunk_id", "distance", "relevant")}
                        for c in chunks]
    record["top_distance"] = min((c["distance"] for c in chunks), default=None)

    if show:
        stage(4, "RETRIEVED CONTEXT", green)
        if not chunks:
            say(red(text or "(empty result)"))
        for c in chunks:
            mark = green("kept   ") if (c["relevant"] or not guard) else red("dropped")
            say(f"{mark} {bold(c['source'])} › {c['section']}  "
                f"{dim(c['chunk_id'])}  distance={c['distance']:.3f}")
            preview = " ".join(c["text"].split())
            say(dim(preview[:160] + ("..." if len(preview) > 160 else "")), indent=12)

    # ---------------------------------------------------------------- [5]
    used = [c for c in chunks if c["relevant"]] if guard else chunks
    record["sources"] = sorted({c["source"] for c in used})

    if guard:
        if show:
            stage(5, "GUARD (app-level check)", yellow)
            say(f"{len(used)} of {len(chunks)} chunk(s) within distance <= {max_distance:.2f}")
        if not used:
            record.update(llm_skipped=True, answer=NOT_IN_DOCS)
            if show:
                say(red("nothing relevant -> skipping the LLM"))
                stage(6, "FINAL ANSWER", green)
                say(bold(NOT_IN_DOCS))
            return record
        if show:
            say(green("relevant context found -> asking the LLM"))

    # ---------------------------------------------------------------- [6]
    # Second Ollama call: question + retrieved context -> the answer.
    if guard:
        answer_messages = [
            {"role": "system", "content": GUARD_SYSTEM_PROMPT},
            {"role": "user", "content": f"[Tool results]\n{chunks_to_context(used)}\n\n[Question]\n{question}"},
        ]
    else:
        # Starter behaviour: the raw tool text, unfiltered.
        answer_messages = [
            {"role": "user", "content": STARTER_ANSWER_PROMPT.format(context=text, question=question)},
        ]

    response = await llm.chat(model=MODEL, messages=answer_messages, think=False, options=LLM_OPTIONS)
    answer = (response.message.content or "").strip()

    # Citations: with the guard on, an answer that states facts but cites no
    # [file] gets the kept chunks' files appended by the app (counted apart
    # from citations the model wrote itself).
    record["cited_by_model"] = bool(CITATION.search(answer))
    if guard and not record["cited_by_model"] and not is_refusal(answer) and record["sources"]:
        answer = f"{answer}\n\nSources: {', '.join(record['sources'])}"
        record["sources_appended"] = True
    record["answer"] = answer

    if show:
        stage(6, "FINAL ANSWER", green)
        say(bold(answer))
        if record["sources_appended"]:
            say(dim("(the model cited no file; the Sources line was appended by the app)"))
        elif record["sources"]:
            say(dim(f"sources retrieved: {', '.join(record['sources'])}"))

    return record


# =============================================================================
# Command line
# =============================================================================

async def run(question: str | None, guard: bool, max_distance: float, think: bool) -> None:
    print(bold(cyan("═" * 64)))
    print(bold(cyan("  The Wandering Kettle · RAG over MCP")))
    print(dim(f"  server: {SERVER_SCRIPT.name}   model: {MODEL}   ollama: {OLLAMA_HOST}"))
    print(dim(f"  guard: {'ON (max distance ' + format(max_distance, '.2f') + ')' if guard else 'OFF'}"))
    print(bold(cyan("═" * 64)))

    async with open_session() as (session, tools, ollama_tools):
        show_tools(tools)

        if question:
            await ask(session, ollama_tools, question, guard, max_distance, think)
            return

        print(dim("\nInteractive mode. Type 'quit' to leave."))
        while True:
            try:
                q = input(bold(blue("\nQuestion: "))).strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not q:
                continue
            if q.lower() in ("quit", "exit"):
                break
            await ask(session, ollama_tools, q, guard, max_distance, think)


def main() -> None:
    parser = argparse.ArgumentParser(description="RAG chat over the Part B MCP server")
    parser.add_argument("question", nargs="?", help="ask one question and exit (omit for interactive mode)")
    parser.add_argument("--no-guard", action="store_true", help="turn off the grounding prompt and the distance check")
    parser.add_argument("--max-distance", type=float, default=MAX_DISTANCE, help="guard threshold (default %(default)s)")
    parser.add_argument("--think", action="store_true", help="let the model think before choosing a tool")
    args = parser.parse_args()

    asyncio.run(run(args.question, not args.no_guard, args.max_distance, args.think))


if __name__ == "__main__":
    main()
