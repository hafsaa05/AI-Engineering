"""
Part B.2: an MCP server for the Part A chunked index.

Same style as src/server/main.py (official MCP SDK v2, MCPServer, @mcp.tool(),
stdio transport), but the search runs on the chunked collection built by
assignment/part_a/improved_index.py instead of the whole-file one.

Tools:
    search_cafe_docs(query, top_k=3, topic=None)  -> matching chunks
    list_topics()                                  -> topics and their files
    get_document(name)                             -> one whole file

Every tool returns one block of text that an LLM can read directly. Bad input
gets a friendly "Error: ..." message instead of an exception.

stdout carries the JSON-RPC traffic, so everything this file prints goes to
stderr.

Usage (inside the container):
    docker compose exec app uv run python assignment/part_b/mcp_server.py
    npx @modelcontextprotocol/inspector uv run python assignment/part_b/mcp_server.py
"""

import contextlib
import os
import sys
from pathlib import Path
from typing import Annotated

from pydantic import Field

# From MCP SDK v2 (FastMCP from v1 is gone), as in the starter server.
from mcp.server.mcpserver import MCPServer

# Make assignment/part_a importable, so the Part A index code is reused as is.
PART_A_DIR = Path(__file__).resolve().parent.parent / "part_a"
sys.path.insert(0, str(PART_A_DIR))

# Anything printed while importing (or building the index later) must not reach
# stdout, or it would corrupt the JSON-RPC stream. Send it to stderr.
with contextlib.redirect_stdout(sys.stderr):
    from chromadb.api.models.Collection import Collection
    from common import CONFIG
    from common import Hit
    from improved_index import TOPICS, get_improved_collection, search_improved

DEBUG = os.environ.get("RAG_DEBUG", "").lower() in ("1", "true", "yes")

DOCUMENTS_PATH = Path(CONFIG["documents_path"])
MAX_TOP_K = 10
VALID_TOPICS = sorted(set(TOPICS.values()))

# What each topic's file(s) actually contain, checked against the section
# headings and text of data/documents. The LLM reads these (in the topic
# parameter's schema and in list_topics) to choose a topic, so they must be
# accurate: a vague list made the LLM send a wheelchair question to "faq".
# Note: no file mentions lifts, ramps, toilets or "wheelchair" by name; the
# only access information is "second floor ... take the stairs" in hours.
TOPIC_DESCRIPTIONS: dict[str, str] = {
    "menu": (
        "drinks and food with prices: espresso drinks and the house blend, pour-over, "
        "cold brew, refills, tea, drinking chocolate, yuzu soda, caffeine-free drinks; "
        "all-day plates, soup of the day, sandwiches, pastries (half price after 4 pm), "
        "when the kitchen stops taking orders"
    ),
    "allergens": (
        "allergies and diets: milk alternatives (oat, soy) and dairy, wheat and gluten, "
        "nuts and peanuts, eggs, plant-based (vegan) items, the shared kitchen and traces"
    ),
    "hours": (
        "opening hours for each day, closed on Wednesdays, holiday closures, last order; "
        "address and how to get in (second floor above a bicycle shop, green door, up the "
        "stairs; use this topic for wheelchair, step-free or accessibility questions); "
        "directions from the station, parking, bicycle rack"
    ),
    "faq": (
        "staying to work with a laptop, wifi, power sockets, reservations, payment methods, "
        "animals (dogs on the outdoor terrace, assistance animals), children and high chairs, "
        "takeaway and bringing your own cup, lost property"
    ),
    "staff": (
        "rules for staff: opening and closing routines, cash float, grinder setting, shifts "
        "and breaks, what to wear, what to do when equipment breaks"
    ),
    "story": (
        "history of the cafe: the owner, where the name comes from, the roasting, the "
        "neighbourhood (bicycle shop, bakery), no plans for a second location"
    ),
}
TOPIC_HELP = "; ".join(f"{t} = {TOPIC_DESCRIPTIONS[t]}" for t in VALID_TOPICS)

# Marks the extra results added when the topic filter looks like the wrong
# choice (see search_cafe_docs).
OUTSIDE_TOPIC_TAG = "outside topic filter"


def debug_log(message: str) -> None:
    """Log to stderr in debug mode. stdout is the JSON-RPC wire."""
    if DEBUG:
        print(f"[DEBUG] {message}", file=sys.stderr)


mcp = MCPServer("cafe-chunks-server")

# Opened on the first tool call, not at start-up (same idea as the starter's
# get_collection()). If the chunked index does not exist yet, it is built.
_collection: Collection | None = None


def get_collection() -> Collection:
    """Return the chunked collection, opening (or building) it on first use."""
    global _collection
    if _collection is None:
        with contextlib.redirect_stdout(sys.stderr):
            _collection = get_improved_collection()
        debug_log(f"chunked collection ready: {_collection.count()} chunks")
    return _collection


def available_files() -> list[str]:
    """The .txt file names that exist in the documents folder."""
    return sorted(p.name for p in DOCUMENTS_PATH.glob("*.txt"))


# =============================================================================
# Tools
#
# The docstring becomes the tool "description" and the type hints (with the
# Field descriptions) become the "inputSchema" in tools/list. Both are written
# for the LLM that will choose and call these tools.
# =============================================================================

@mcp.tool()
def search_cafe_docs(
    query: Annotated[str, Field(description="What to look for, in plain words, e.g. 'can I bring my dog'")],
    top_k: Annotated[int, Field(description=f"How many passages to return, 1 to {MAX_TOP_K}")] = 3,
    topic: Annotated[
        str | None,
        Field(description=(
            "Optional filter. Leave empty to search everything (safest when unsure). "
            f"Topics: {TOPIC_HELP}."
        )),
    ] = None,
) -> str:
    """
    Search the documents of the cafe The Wandering Kettle and return the most
    relevant short passages.

    Use this for any question about the cafe: drinks, food and prices (menu);
    allergies and diets (allergens); opening hours, address, getting in by the
    stairs / accessibility, directions and parking (hours); laptops, wifi,
    power sockets, reservations, payment, dogs and the outdoor terrace,
    children, takeaway (faq); rules for staff (staff); the history of the shop
    (story). Call list_topics to see which files each topic covers.

    If a topic filter is given but a better match exists in another topic,
    that match is added at the end, marked "outside topic filter".

    Returns:
        Up to top_k passages, closest first, each with its source file,
        section, chunk_id and distance (smaller is closer).
    """
    debug_log(f"search_cafe_docs(query={query!r}, top_k={top_k}, topic={topic!r})")

    # --- Validate the input --------------------------------------------------
    query = (query or "").strip()
    if not query:
        return "Error: the query is empty. Pass a question such as 'opening hours on Sunday'."

    if not 1 <= top_k <= MAX_TOP_K:
        return f"Error: top_k must be between 1 and {MAX_TOP_K}, got {top_k}."

    topic = (topic or "").strip().lower() or None
    if topic is not None and topic not in VALID_TOPICS:
        return f"Error: unknown topic '{topic}'. Use one of: {', '.join(VALID_TOPICS)}, or leave it empty."

    # --- Search the chunked ChromaDB collection -------------------------------
    collection = get_collection()
    hits = search_improved(collection, query, top_k=top_k, topic=topic)

    # --- Topic fallback ----------------------------------------------------------
    # A wrong topic choice must not hide the answer. If the unfiltered search
    # finds something closer than the best filtered result, add the unfiltered
    # results that are not already shown, clearly marked.
    extra: list[Hit] = []
    if topic is not None:
        unfiltered = search_improved(collection, query, top_k=top_k)
        best_filtered = hits[0]["distance"] if hits else float("inf")
        if unfiltered and unfiltered[0]["distance"] < best_filtered:
            shown = {h["id"] for h in hits}
            extra = [h for h in unfiltered if h["id"] not in shown]
            debug_log(f"topic '{topic}' looks wrong: best {best_filtered:.3f} vs "
                      f"unfiltered {unfiltered[0]['distance']:.3f}, adding {len(extra)} result(s)")

    if not hits and not extra:
        return "No matching passages were found."

    def block(rank: int, h: Hit, tag: str = "") -> str:
        """One result: a header line, then the chunk text."""
        return (
            f"[{rank}] source: {h['source']} | section: {h['section']} | "
            f"chunk_id: {h['id']} | distance: {h['distance']:.3f}{tag}\n{h['text']}"
        )

    blocks = [block(rank, h) for rank, h in enumerate(hits, start=1)]
    if extra:
        blocks.append(
            f"NOTE: closer matches were found outside the topic '{topic}'. "
            f"They follow, marked '{OUTSIDE_TOPIC_TAG}'."
        )
        blocks += [
            block(rank, h, f" | {OUTSIDE_TOPIC_TAG}")
            for rank, h in enumerate(extra, start=len(hits) + 1)
        ]
    return "\n\n".join(blocks)


@mcp.tool()
def list_topics() -> str:
    """
    List the topics that search_cafe_docs can filter on, and which document
    files belong to each topic.

    Use this to choose a topic filter, or to answer what information is
    available. It does not search the contents.

    Returns:
        One line per topic: the topic name, its file names and what it covers.
    """
    debug_log("list_topics() called")

    files_by_topic: dict[str, list[str]] = {t: [] for t in VALID_TOPICS}
    for name in available_files():
        files_by_topic.setdefault(TOPICS.get(name, "other"), []).append(name)

    lines = [
        f"{topic} ({', '.join(files) or 'no files'}): {TOPIC_DESCRIPTIONS.get(topic, '')}"
        for topic, files in files_by_topic.items()
    ]
    return "\n".join(lines)


@mcp.tool()
def get_document(
    name: Annotated[str, Field(description="Exact file name, e.g. 'faq.txt'. The '.txt' may be left off.")],
) -> str:
    """
    Return one cafe document in full, by its file name.

    Use this only when a whole file is needed and its name is known, for
    example from list_topics or a search result. To find something by
    meaning, use search_cafe_docs instead.

    Returns:
        The whole text of that file.
    """
    debug_log(f"get_document(name={name!r}) called")

    files = available_files()
    clean = (name or "").strip()

    # Only plain file names from the documents folder are allowed. This also
    # rules out paths such as "../../etc/passwd".
    if not clean or "/" in clean or "\\" in clean or ".." in clean:
        return f"Error: '{name}' is not a valid file name. Available files: {', '.join(files)}."

    if not clean.endswith(".txt"):
        clean += ".txt"

    if clean not in files:
        return f"Error: there is no document named '{clean}'. Available files: {', '.join(files)}."

    return (DOCUMENTS_PATH / clean).read_text(encoding="utf-8")


if __name__ == "__main__":
    debug_log("Part B MCP server starting")
    # Start speaking JSON-RPC over stdio.
    mcp.run()
