"""
Part A.2: an improved, chunked index in a separate ChromaDB collection.

The original indexer stores each .txt file as ONE item. Here each file is split
along its own structure instead:

    file  ->  sections (the ALL-CAPS headings such as "ANIMALS")
          ->  paragraph windows, if a section is longer than MAX_CHUNK_CHARS

Each chunk:
    - starts with a small header "<file title> > <SECTION>", so a chunk that is
      cut out of its file still says what it is about
    - carries a small overlap: when a long section is split, the next window
      starts with the last sentence of the previous one
    - has metadata: source file, topic, section, chunk_id, chunk_index

Embedding is the same as the original: same model (CONFIG["embedding_model"]),
"passage: " on stored text and "query: " on questions.

The chunks live in their own collection AND their own ChromaDB folder, so the
original "documents" collection and tools/query_chromadb.py (which opens the
first collection it finds) are not affected.

Usage (inside the container):
    # build (or rebuild) the chunked index and show the chunks
    docker compose exec app uv run python assignment/part_a/improved_index.py --rebuild

    # search it, optionally with a topic filter and a different top K
    docker compose exec app uv run python assignment/part_a/improved_index.py \\
        --query "Can I bring my pet?" --top-k 3
    docker compose exec app uv run python assignment/part_a/improved_index.py \\
        --query "something sweet" --topic menu --top-k 5
"""

import os
import re
import argparse
from pathlib import Path
from typing import TypedDict

import chromadb
from chromadb.api.models.Collection import Collection

from common import (
    CONFIG,
    DEFAULT_TOP_K,
    E5_DOCUMENT_PREFIX,
    EMBEDDING_FUNCTION,
    Hit,
    run_query,
)

# =============================================================================
# Settings
# =============================================================================

IMPROVED_COLLECTION = "documents_chunked"

# A separate folder next to the original one (/opt/chroma_db -> /opt/chroma_db_part_a
# in the container). Override with PART_A_CHROMA_PATH.
CHROMA_PATH = Path(os.environ.get(
    "PART_A_CHROMA_PATH",
    Path(CONFIG["chroma_path"]).parent / (Path(CONFIG["chroma_path"]).name + "_part_a"),
))

# A section longer than this is split into paragraph windows.
MAX_CHUNK_CHARS = 400

# Overlap between windows of the same section: the last sentence of the
# previous window, if it is at most this long.
MAX_OVERLAP_CHARS = 160

# File name -> topic, used for the optional metadata filter.
TOPICS: dict[str, str] = {
    "menu_drinks.txt": "menu",
    "menu_food.txt": "menu",
    "allergens.txt": "allergens",
    "hours_access.txt": "hours",
    "faq.txt": "faq",
    "staff_handbook.txt": "staff",
    "story.txt": "story",
}


class Chunk(TypedDict):
    id: str           # e.g. "faq.txt#05"
    text: str         # header + body, without the E5 prefix
    source: str       # file name
    topic: str
    section: str      # heading, e.g. "ANIMALS"
    chunk_index: int  # position within the file, from 0


# =============================================================================
# Chunking
# =============================================================================

def is_heading(block: str) -> bool:
    """A heading is a single short line in capitals, e.g. "POWER OUTLETS"."""
    line = block.strip()
    return (
        "\n" not in line
        and 0 < len(line) < 40
        and line == line.upper()
        and any(ch.isalpha() for ch in line)
    )


def split_sections(text: str) -> tuple[str, list[tuple[str, list[str]]]]:
    """
    Split one document into its title and its sections.

    The documents look like:
        The Wandering Kettle - Drink Menu      <- title (first block)

        ESPRESSO BAR                           <- heading
        Espresso - $2.80 ...                   <- paragraph(s)

    Returns:
        (title, [(heading, [paragraph, ...]), ...])
    """
    # Paragraphs are separated by blank lines.
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text.strip()) if b.strip()]
    title = blocks[0]

    sections: list[tuple[str, list[str]]] = []
    for block in blocks[1:]:
        if is_heading(block):
            sections.append((block, []))
        elif sections:
            sections[-1][1].append(block)
        else:
            # Text before the first heading gets a neutral heading.
            sections.append(("INTRODUCTION", [block]))

    return title, sections


def last_sentence(text: str) -> str:
    """The last sentence of a paragraph (used as the overlap)."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    return sentences[-1]


def window_paragraphs(paragraphs: list[str]) -> list[str]:
    """
    Pack a section's paragraphs into windows of at most MAX_CHUNK_CHARS.

    A paragraph is never cut in half. When a new window starts, it begins with
    the last sentence of the previous window (the overlap), if that sentence
    is short enough.
    """
    windows: list[list[str]] = []
    current: list[str] = []

    for para in paragraphs:
        size = sum(len(p) for p in current) + len(para)
        if current and size > MAX_CHUNK_CHARS:
            windows.append(current)
            overlap = last_sentence(current[-1])
            current = [overlap] if len(overlap) <= MAX_OVERLAP_CHARS else []
        current.append(para)

    if current:
        windows.append(current)

    return ["\n\n".join(w) for w in windows]


def chunk_file(path: Path) -> list[Chunk]:
    """Turn one .txt file into its chunks."""
    title, sections = split_sections(path.read_text(encoding="utf-8"))
    topic = TOPICS.get(path.name, "other")

    chunks: list[Chunk] = []
    for heading, paragraphs in sections:
        if not paragraphs:
            continue
        for body in window_paragraphs(paragraphs):
            index = len(chunks)
            chunks.append({
                "id": f"{path.name}#{index:02d}",
                "text": f"{title} > {heading}\n{body}",
                "source": path.name,
                "topic": topic,
                "section": heading,
                "chunk_index": index,
            })
    return chunks


def build_chunks(documents_path: Path = CONFIG["documents_path"]) -> list[Chunk]:
    """Chunk every .txt file in the documents folder."""
    chunks: list[Chunk] = []
    for path in sorted(documents_path.glob("*.txt")):
        chunks.extend(chunk_file(path))
    return chunks


# =============================================================================
# Index and search
# =============================================================================

def build_index(chunks: list[Chunk]) -> Collection:
    """(Re)create the chunked collection and store every chunk."""
    client = chromadb.PersistentClient(path=str(CHROMA_PATH))

    # Start from scratch, like the original indexer does.
    if IMPROVED_COLLECTION in [c.name for c in client.list_collections()]:
        client.delete_collection(IMPROVED_COLLECTION)

    # No distance setting is passed, so the same default as the original applies
    # and the distances of the two collections are comparable.
    collection = client.create_collection(
        name=IMPROVED_COLLECTION,
        embedding_function=EMBEDDING_FUNCTION,
    )
    collection.add(
        ids=[c["id"] for c in chunks],
        documents=[E5_DOCUMENT_PREFIX + c["text"] for c in chunks],
        metadatas=[
            {
                "source": c["source"],
                "topic": c["topic"],
                "section": c["section"],
                "chunk_id": c["id"],
                "chunk_index": c["chunk_index"],
            }
            for c in chunks
        ],
    )
    return collection


def get_improved_collection(rebuild: bool = False) -> Collection:
    """Open the chunked collection, building it first if needed."""
    client = chromadb.PersistentClient(path=str(CHROMA_PATH))
    names = [c.name for c in client.list_collections()]

    if rebuild or IMPROVED_COLLECTION not in names:
        chunks = build_chunks()
        print(f"Building '{IMPROVED_COLLECTION}' at {CHROMA_PATH}: {len(chunks)} chunks")
        return build_index(chunks)

    return client.get_collection(IMPROVED_COLLECTION, embedding_function=EMBEDDING_FUNCTION)


def search_improved(
    collection: Collection,
    question: str,
    top_k: int = DEFAULT_TOP_K,
    topic: str | None = None,
) -> list[Hit]:
    """
    Search the chunked collection.

    Args:
        collection: from get_improved_collection()
        question: the question, without the "query: " prefix
        top_k: how many chunks to return
        topic: optional filter, one of the values in TOPICS (e.g. "menu")
    """
    where = {"topic": topic} if topic else None
    return run_query(collection, question, top_k=top_k, where=where)


# =============================================================================
# Command line
# =============================================================================

def print_chunk_summary(chunks: list[Chunk]) -> None:
    """Show every chunk with its size, so the split can be checked by eye."""
    print(f"\n{len(chunks)} chunks:")
    for c in chunks:
        print(f"  {c['id']:<22} topic={c['topic']:<9} {len(c['text']):>4} chars  {c['section']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Chunked index for Part A")
    parser.add_argument("--rebuild", action="store_true", help="rebuild the chunked collection")
    parser.add_argument("--query", help="a question to search for")
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K, help="results to return")
    parser.add_argument("--topic", choices=sorted(set(TOPICS.values())), help="metadata filter")
    args = parser.parse_args()

    collection = get_improved_collection(rebuild=args.rebuild)
    print(f"Collection '{IMPROVED_COLLECTION}': {collection.count()} chunks")

    if args.rebuild or not args.query:
        print_chunk_summary(build_chunks())

    if args.query:
        hits = search_improved(collection, args.query, top_k=args.top_k, topic=args.topic)
        label = f" (topic={args.topic})" if args.topic else ""
        print(f"\nQuery: {args.query}{label}")
        for h in hits:
            print(f"\n  {h['rank']}. {h['id']}  distance={h['distance']:.4f}  [{h['section']}]")
            for line in h["text"].splitlines():
                print(f"     {line}")


if __name__ == "__main__":
    main()
