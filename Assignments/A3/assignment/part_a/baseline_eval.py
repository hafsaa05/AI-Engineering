"""
Part A.1: baseline evaluation of the ORIGINAL whole-file retrieval.

Runs the test questions from common.QUESTIONS against the original "documents"
collection (one .txt file = one item, built by src/server/indexer.py) and
records, for each question, the top K files, their distances and a snippet.

Usage (inside the container):
    docker compose exec app uv run python assignment/part_a/baseline_eval.py
    docker compose exec app uv run python assignment/part_a/baseline_eval.py --top-k 5

Writes:
    assignment/results/part_a_baseline.json
    assignment/results/part_a_baseline.md
"""

import argparse
import json
from typing import Any

from common import (
    BASELINE_COLLECTION,
    CONFIG,
    DEFAULT_TOP_K,
    QUESTIONS,
    RESULTS_DIR,
    get_baseline_collection,
    is_hit,
    md_table,
    run_query,
)


def evaluate_baseline(top_k: int) -> dict[str, Any]:
    """Run every test question against the original collection."""
    collection = get_baseline_collection()
    print(f"Baseline collection '{BASELINE_COLLECTION}': {collection.count()} items (whole files)")

    records = []
    for q in QUESTIONS:
        hits = run_query(collection, q["question"], top_k=top_k)
        hit = is_hit(hits, q["expected"])

        print(f"\n{q['id']} [{q['category']}] {q['question']}")
        for h in hits:
            mark = "*" if h["source"] in q["expected"] else " "
            print(f"  {mark} {h['rank']}. {h['source']:<20} distance={h['distance']:.4f}")
        print(f"  -> hit@{top_k}: {hit}")

        # The full text is dropped from the saved results: it is the whole file.
        records.append({
            "id": q["id"],
            "category": q["category"],
            "question": q["question"],
            "expected": q["expected"],
            f"hit_at_{top_k}": hit,
            "results": [
                {k: h[k] for k in ("rank", "source", "distance", "chars", "snippet")}
                for h in hits
            ],
        })

    return {
        "retrieval": "baseline: original whole-file index (1 file = 1 item)",
        "collection": BASELINE_COLLECTION,
        "embedding_model": CONFIG["embedding_model"],
        "top_k": top_k,
        "questions": records,
    }


def to_markdown(report: dict[str, Any]) -> str:
    """Turn the baseline report into a readable Markdown page."""
    top_k = report["top_k"]
    rows = []
    for r in report["questions"]:
        top_files = "<br>".join(
            f"{x['rank']}. {x['source']} ({x['distance']:.3f})" for x in r["results"]
        )
        top1 = r["results"][0]["snippet"] if r["results"] else ""
        rows.append([
            r["id"], r["category"], r["question"], ", ".join(r["expected"]),
            top_files, "yes" if r[f"hit_at_{top_k}"] else "no", top1,
        ])

    hits = sum(r[f"hit_at_{top_k}"] for r in report["questions"])
    table = md_table(
        ["#", "Category", "Question", "Expected", f"Top {top_k} files (distance)",
         f"Hit@{top_k}", "Top-1 snippet"],
        rows,
    )
    return (
        "# Part A: baseline (original whole-file retrieval)\n\n"
        f"- Collection: `{report['collection']}` (one item per .txt file)\n"
        f"- Embedding model: `{report['embedding_model']}` with E5 `query:` / `passage:` prefixes\n"
        f"- Top K: {top_k}\n"
        f"- Hit@{top_k}: **{hits}/{len(report['questions'])}**\n"
        "- Distance: smaller is closer. Compare within one search, not across searches.\n\n"
        f"{table}\n\n"
        "Note: each result is an entire file, so the top-1 snippet is usually just the\n"
        "file's title line. The answer is somewhere inside ~1,200-1,700 characters of text.\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Baseline evaluation of whole-file retrieval")
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K, help="results per question")
    args = parser.parse_args()

    report = evaluate_baseline(args.top_k)

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    json_path = RESULTS_DIR / "part_a_baseline.json"
    md_path = RESULTS_DIR / "part_a_baseline.md"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    md_path.write_text(to_markdown(report), encoding="utf-8")
    print(f"\nSaved {json_path}\nSaved {md_path}")


if __name__ == "__main__":
    main()
