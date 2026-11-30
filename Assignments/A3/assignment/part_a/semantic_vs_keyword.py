"""
Part A.4: where naive keyword matching fails and semantic search works.

Both methods search the same chunks (from improved_index.py):

    keyword   count how many of the question's content words appear in a chunk
              (lower-cased whole words, common stop words removed)
    semantic  embedding search in the chunked ChromaDB collection

Examples:
    "Can I bring my pet?"
        The answer is faq.txt > ANIMALS: "Dogs are welcome on the small terrace".
        The word "pet" appears nowhere. The only content word that matches is
        "bring", in faq.txt > TAKEAWAY ("Bring your own container"), so the
        keyword method ranks the wrong section first.

    "Where can I plug in my phone?"
        The answer is faq.txt > POWER OUTLETS ("six sockets along the window
        bench"). Neither "plug" nor "phone" appears anywhere, so the keyword
        method finds nothing at all.

The verdict lines are computed from the actual results, not assumed.

Usage (inside the container):
    docker compose exec app uv run python assignment/part_a/semantic_vs_keyword.py

Writes:
    assignment/results/part_a_semantic_vs_keyword.md
"""

import re
from typing import TypedDict

from common import RESULTS_DIR, make_snippet, md_table
from improved_index import Chunk, build_chunks, get_improved_collection, search_improved

TOP_N = 3

# A deliberately small stop-word list: enough that "can", "I", "my" do not
# count as matches, but content words like "bring" still do.
STOP_WORDS = {
    "a", "an", "the", "i", "me", "my", "you", "your", "we", "it", "is", "are",
    "can", "do", "does", "where", "what", "how", "in", "on", "at", "to", "of",
    "for", "and", "or", "there", "that", "this", "with", "be", "any",
}


class Example(TypedDict):
    question: str
    expected_source: str
    expected_section: str


EXAMPLES: list[Example] = [
    {"question": "Can I bring my pet?",
     "expected_source": "faq.txt", "expected_section": "ANIMALS"},
    {"question": "Where can I plug in my phone?",
     "expected_source": "faq.txt", "expected_section": "POWER OUTLETS"},
]


def words(text: str) -> set[str]:
    """Lower-cased whole words, without stop words."""
    return {w for w in re.findall(r"[a-z0-9']+", text.lower()) if w not in STOP_WORDS}


def keyword_search(chunks: list[Chunk], question: str, top_n: int = TOP_N) -> list[tuple[Chunk, set[str]]]:
    """
    Rank chunks by how many of the question's words they contain.

    Returns:
        [(chunk, matched_words), ...] for chunks with at least one match, best first.
    """
    query_words = words(question)
    scored = [(c, query_words & words(c["text"])) for c in chunks]
    scored = [(c, m) for c, m in scored if m]           # drop chunks with no match
    scored.sort(key=lambda cm: len(cm[1]), reverse=True)  # stable: ties keep file order
    return scored[:top_n]


def is_expected(source: str, section: str, ex: Example) -> bool:
    """True when the result is the section that actually answers the question."""
    return source == ex["expected_source"] and section == ex["expected_section"]


def main() -> None:
    chunks = build_chunks()
    collection = get_improved_collection()

    report = ["# Part A: naive keyword match vs semantic search\n"]
    report.append(
        "Both methods search the same chunks from `improved_index.py`. The keyword method "
        "counts shared content words (stop words removed); the semantic method is the "
        "embedding search in ChromaDB.\n"
    )

    for ex in EXAMPLES:
        question = ex["question"]
        target = f"{ex['expected_source']} > {ex['expected_section']}"
        print("=" * 72)
        print(f"Question: {question}")
        print(f"Correct section: {target}")
        print(f"Content words in the question: {sorted(words(question))}")

        # --- Keyword ---------------------------------------------------------
        kw = keyword_search(chunks, question)
        print("\n  Keyword match:")
        if not kw:
            print("    (no chunk shares any word with the question)")
        for i, (c, matched) in enumerate(kw, start=1):
            print(f"    {i}. {c['id']:<22} [{c['section']}] matched={sorted(matched)}")
        kw_ok = bool(kw) and is_expected(kw[0][0]["source"], kw[0][0]["section"], ex)

        # --- Semantic --------------------------------------------------------
        sem = search_improved(collection, question, top_k=TOP_N)
        print("\n  Semantic search:")
        for h in sem:
            print(f"    {h['rank']}. {h['id']:<22} [{h['section']}] distance={h['distance']:.4f}")
        sem_ok = bool(sem) and is_expected(sem[0]["source"], sem[0]["section"], ex)

        verdict = (
            f"keyword top-1 correct: {kw_ok} | semantic top-1 correct: {sem_ok}"
        )
        print(f"\n  -> {verdict}")

        # --- Markdown --------------------------------------------------------
        report.append(f"## \"{question}\"\n")
        report.append(f"- Correct section: `{target}`")
        report.append(f"- Content words in the question: {', '.join(sorted(words(question)))}")
        report.append(f"- **{verdict}**\n")
        rows: list[list[object]] = []
        for i in range(TOP_N):
            if i < len(kw):
                c, matched = kw[i]
                kw_cell = f"{c['id']} [{c['section']}] (matched: {', '.join(sorted(matched))})"
            else:
                kw_cell = "(no match)" if i == 0 else ""
            if i < len(sem):
                h = sem[i]
                sem_cell = f"{h['id']} [{h['section']}] ({h['distance']:.3f})"
            else:
                sem_cell = ""
            rows.append([i + 1, kw_cell, sem_cell])
        report.append(md_table(["Rank", "Keyword match", "Semantic search (distance)"], rows))
        if sem:
            report.append(f"\nSemantic top-1 text: _{make_snippet(sem[0]['text'], 220)}_\n")

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out = RESULTS_DIR / "part_a_semantic_vs_keyword.md"
    out.write_text("\n".join(report) + "\n", encoding="utf-8")
    print(f"\nSaved {out}")


if __name__ == "__main__":
    main()
