"""
Shared pieces for Part A.

- the test questions and the file(s) each one should retrieve
- the ORIGINAL whole-file collection, opened exactly as src/server does it
- one query function that works on both the original and the chunked collection
- small helpers for snippets and Markdown tables

The original code is imported, never modified.
"""

import os

# Silence the sentence-transformers progress bars (same as the original code).
os.environ["TQDM_DISABLE"] = "1"

import re
from pathlib import Path
from typing import Any, TypedDict

import chromadb
from chromadb.api.models.Collection import Collection

# Reuse the original settings, embedding function and passage prefix, so the
# baseline is the real thing and the improved index uses the same model.
from server.config import CONFIG
from server.indexer import E5_DOCUMENT_PREFIX, EMBEDDING_FUNCTION, index_documents

# Same value as E5_QUERY_PREFIX in src/server/main.py. Not imported from there,
# because importing server.main would build the MCP server and load a second
# copy of the embedding model.
E5_QUERY_PREFIX = "query: "

# The collection name hard-coded in src/server/main.py (get_collection()).
BASELINE_COLLECTION = "documents"

# assignment/ and assignment/results/
ASSIGNMENT_DIR = Path(__file__).resolve().parent.parent
RESULTS_DIR = ASSIGNMENT_DIR / "results"

# How many results to retrieve unless a script is told otherwise.
DEFAULT_TOP_K = 3


# =============================================================================
# Test questions
# =============================================================================

class Question(TypedDict):
    id: str
    category: str
    question: str
    expected: list[str]  # a hit means at least one of these files is in the top K
    topic: str           # topic used by the optional metadata filter (see improved_index.TOPICS)


QUESTIONS: list[Question] = [
    {
        "id": "Q1", "category": "menu",
        "question": "What pastries do you sell?",
        "expected": ["menu_food.txt"], "topic": "menu",
    },
    {
        "id": "Q2", "category": "prices",
        "question": "How much does a flat white cost?",
        "expected": ["menu_drinks.txt"], "topic": "menu",
    },
    {
        "id": "Q3", "category": "allergens",
        "question": "I have a severe nut allergy. Is the almond croissant safe for me?",
        "expected": ["allergens.txt"], "topic": "allergens",
    },
    {
        "id": "Q4", "category": "hours",
        "question": "Are you open on Wednesdays?",
        "expected": ["hours_access.txt"], "topic": "hours",
    },
    {
        "id": "Q5", "category": "accessibility",
        "question": "Is the cafe accessible for someone in a wheelchair?",
        # The only relevant text: "second floor ... Take the stairs".
        "expected": ["hours_access.txt"], "topic": "hours",
    },
    {
        "id": "Q6", "category": "pets",
        "question": "Can I bring my pet?",
        # The text says "Dogs are welcome on the small terrace" (no word "pet").
        "expected": ["faq.txt"], "topic": "faq",
    },
    {
        "id": "Q7", "category": "staff policy",
        "question": "How long is a staff member's break during a long shift?",
        "expected": ["staff_handbook.txt"], "topic": "staff",
    },
    {
        "id": "Q8", "category": "paraphrase (no keyword overlap)",
        # None of "plug" / "phone" appears in any document. The answer is the
        # POWER OUTLETS section of faq.txt ("six sockets along the window bench").
        "question": "Where can I plug in my phone?",
        "expected": ["faq.txt"], "topic": "faq",
    },
]


# =============================================================================
# Collections and querying
# =============================================================================

def get_baseline_collection() -> Collection:
    """
    Open the ORIGINAL whole-file collection ("documents", one file = one item).

    If it does not exist yet, build it with the original indexer
    (server.indexer.index_documents), exactly like `uv run python -m server.indexer`.
    """
    client = chromadb.PersistentClient(path=str(CONFIG["chroma_path"]))
    existing = [c.name for c in client.list_collections()]
    if BASELINE_COLLECTION not in existing:
        print("Baseline collection not found, building it with server.indexer ...")
        index_documents(
            documents_path=CONFIG["documents_path"],
            chroma_path=CONFIG["chroma_path"],
            collection_name=BASELINE_COLLECTION,
        )
    return client.get_collection(BASELINE_COLLECTION, embedding_function=EMBEDDING_FUNCTION)


class Hit(TypedDict):
    rank: int
    id: str          # file name (baseline) or chunk id (improved)
    source: str      # file the text came from
    section: str     # section heading, or "(whole file)" for the baseline
    distance: float  # smaller is closer
    chars: int       # length of the returned text, without the E5 prefix
    snippet: str     # short preview of the returned text
    text: str        # the full returned text, without the E5 prefix


def make_snippet(text: str, max_chars: int = 140) -> str:
    """Collapse whitespace and cut the text to a short one-line preview."""
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= max_chars else one_line[:max_chars].rstrip() + "..."


def run_query(
    collection: Collection,
    question: str,
    top_k: int = DEFAULT_TOP_K,
    where: dict[str, Any] | None = None,
) -> list[Hit]:
    """
    Search one collection the same way src/server/main.py search() does:
    add the E5 "query: " prefix and call collection.query().

    Args:
        collection: the ChromaDB collection to search
        question: the user's question, without any prefix
        top_k: how many results to return
        where: optional metadata filter, e.g. {"topic": "menu"}

    Returns:
        The hits, closest first.
    """
    query_args: dict[str, Any] = {
        "query_texts": [E5_QUERY_PREFIX + question],
        "n_results": min(top_k, collection.count()),
    }
    if where:
        query_args["where"] = where

    results = collection.query(**query_args)

    # ChromaDB nests one list per query; we sent one query, hence [0].
    hits: list[Hit] = []
    for rank, (item_id, doc, meta, dist) in enumerate(zip(
        results["ids"][0],
        results["documents"][0],
        results["metadatas"][0],
        results["distances"][0],
    ), start=1):
        text = doc.removeprefix(E5_DOCUMENT_PREFIX)
        hits.append({
            "rank": rank,
            "id": item_id,
            "source": str(meta.get("source", "unknown")),
            "section": str(meta.get("section", "(whole file)")),
            "distance": round(float(dist), 4),
            "chars": len(text),
            "snippet": make_snippet(text),
            "text": text,
        })
    return hits


def is_hit(hits: list[Hit], expected: list[str]) -> bool:
    """True when any expected file appears among the hits."""
    return any(h["source"] in expected for h in hits)


def first_relevant_rank(hits: list[Hit], expected: list[str]) -> int | None:
    """Rank (1-based) of the first hit from an expected file, or None."""
    for h in hits:
        if h["source"] in expected:
            return h["rank"]
    return None


# =============================================================================
# Markdown helpers
# =============================================================================

def md_cell(value: object) -> str:
    """Make a value safe for a Markdown table cell."""
    return re.sub(r"\s+", " ", str(value)).replace("|", "\\|").strip()


def md_table(headers: list[str], rows: list[list[object]]) -> str:
    """Render a simple GitHub-flavoured Markdown table."""
    lines = [
        "| " + " | ".join(md_cell(h) for h in headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
    ]
    for row in rows:
        lines.append("| " + " | ".join(md_cell(c) for c in row) + " |")
    return "\n".join(lines)
