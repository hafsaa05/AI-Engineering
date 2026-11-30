"""
Part A.3: baseline (whole files) vs improved (chunks), on the same questions.

Three retrieval setups are compared:
    baseline          the original "documents" collection, 1 file = 1 item
    improved          the chunked collection, no filter
    improved+topic    the chunked collection, filtered to the question's topic
                      (an "oracle" filter: the topic is taken from the test set,
                      to show what the metadata filter can do)

Metrics, per setup:
    hit@1, hit@K   the expected file is the top result / among the top K
    MRR            mean of 1/rank of the first result from an expected file
    avg top-1 dist average distance of the best result (smaller is closer)
    avg dist @K    average distance over all top K results
    avg chars/result  characters of text returned per result
    avg chars @K      characters returned per question (all K results together)

The character counts show the main practical gain: chunking hands the LLM a
focused passage instead of whole files.

Usage (inside the container):
    docker compose exec app uv run python assignment/part_a/compare.py
    docker compose exec app uv run python assignment/part_a/compare.py --top-k 5 --rebuild

Writes:
    assignment/results/part_a_comparison.md
    assignment/results/part_a_comparison.json
"""

import argparse
import json
from statistics import mean
from typing import Any

from chromadb.api.models.Collection import Collection

from common import (
    DEFAULT_TOP_K,
    QUESTIONS,
    RESULTS_DIR,
    CONFIG,
    Hit,
    Question,
    first_relevant_rank,
    get_baseline_collection,
    md_table,
    run_query,
)
from improved_index import IMPROVED_COLLECTION, get_improved_collection, search_improved

SETUPS = ["baseline", "improved", "improved+topic"]


def retrieve(setup: str, q: Question, baseline: Collection, improved: Collection, top_k: int) -> list[Hit]:
    """Run one question through one setup."""
    if setup == "baseline":
        return run_query(baseline, q["question"], top_k=top_k)
    if setup == "improved":
        return search_improved(improved, q["question"], top_k=top_k)
    return search_improved(improved, q["question"], top_k=top_k, topic=q["topic"])


def score(hits: list[Hit], expected: list[str], top_k: int) -> dict[str, Any]:
    """Per-question metrics for one setup."""
    rank = first_relevant_rank(hits, expected)
    return {
        "hit_at_1": rank == 1,
        f"hit_at_{top_k}": rank is not None,
        "reciprocal_rank": 1 / rank if rank else 0.0,
        "top1_distance": hits[0]["distance"] if hits else None,
        "mean_distance": mean(h["distance"] for h in hits) if hits else None,
        "chars_per_result": mean(h["chars"] for h in hits) if hits else 0,
        "chars_total": sum(h["chars"] for h in hits),
    }


def summarise(per_question: list[dict[str, Any]], setup: str, top_k: int) -> dict[str, float]:
    """Average the per-question metrics of one setup."""
    rows = [r["setups"][setup]["metrics"] for r in per_question]
    return {
        "hit_at_1": sum(r["hit_at_1"] for r in rows) / len(rows),
        f"hit_at_{top_k}": sum(r[f"hit_at_{top_k}"] for r in rows) / len(rows),
        "mrr": mean(r["reciprocal_rank"] for r in rows),
        "avg_top1_distance": mean(r["top1_distance"] for r in rows),
        "avg_distance_at_k": mean(r["mean_distance"] for r in rows),
        "avg_chars_per_result": mean(r["chars_per_result"] for r in rows),
        "avg_chars_at_k": mean(r["chars_total"] for r in rows),
    }


def compare(top_k: int, rebuild: bool) -> dict[str, Any]:
    """Run every question through every setup and collect the metrics."""
    baseline = get_baseline_collection()
    improved = get_improved_collection(rebuild=rebuild)
    print(f"baseline: {baseline.count()} items | improved: {improved.count()} chunks | top K = {top_k}")

    per_question = []
    for q in QUESTIONS:
        entry: dict[str, Any] = {
            "id": q["id"], "category": q["category"], "question": q["question"],
            "expected": q["expected"], "topic": q["topic"], "setups": {},
        }
        print(f"\n{q['id']} {q['question']}  (expected: {', '.join(q['expected'])})")
        for setup in SETUPS:
            hits = retrieve(setup, q, baseline, improved, top_k)
            metrics = score(hits, q["expected"], top_k)
            entry["setups"][setup] = {
                "metrics": metrics,
                "results": [
                    {k: h[k] for k in ("rank", "id", "source", "section", "distance", "chars", "snippet")}
                    for h in hits
                ],
            }
            top = ", ".join(f"{h['id']}({h['distance']:.3f})" for h in hits)
            print(f"  {setup:<15} hit@{top_k}={str(metrics[f'hit_at_{top_k}']):<5} {top}")
        per_question.append(entry)

    summary = {setup: summarise(per_question, setup, top_k) for setup in SETUPS}
    return {
        "top_k": top_k,
        "embedding_model": CONFIG["embedding_model"],
        "baseline_items": baseline.count(),
        "improved_chunks": improved.count(),
        "summary": summary,
        "questions": per_question,
    }


def to_markdown(report: dict[str, Any]) -> str:
    """Build the comparison page."""
    k = report["top_k"]
    s = report["summary"]

    summary_table = md_table(
        ["Setup", "Hit@1", f"Hit@{k}", "MRR", "Avg top-1 distance",
         f"Avg distance @{k}", "Avg chars / result", f"Avg chars returned @{k}"],
        [
            [
                setup,
                f"{s[setup]['hit_at_1']:.0%}",
                f"{s[setup][f'hit_at_{k}']:.0%}",
                f"{s[setup]['mrr']:.2f}",
                f"{s[setup]['avg_top1_distance']:.3f}",
                f"{s[setup]['avg_distance_at_k']:.3f}",
                f"{s[setup]['avg_chars_per_result']:.0f}",
                f"{s[setup]['avg_chars_at_k']:.0f}",
            ]
            for setup in SETUPS
        ],
    )

    question_rows = []
    for q in report["questions"]:
        cells: list[object] = [q["id"], q["question"], ", ".join(q["expected"])]
        for setup in ["baseline", "improved"]:
            res = q["setups"][setup]
            rank = next((r["rank"] for r in res["results"] if r["source"] in q["expected"]), None)
            top1 = res["results"][0] if res["results"] else None
            label = top1["id"] if top1 else "-"
            cells.append(f"{label} ({top1['distance']:.3f})" if top1 else "-")
            cells.append(f"rank {rank}" if rank else "miss")
        imp_top = q["setups"]["improved"]["results"]
        cells.append(imp_top[0]["snippet"] if imp_top else "")
        question_rows.append(cells)

    per_question_table = md_table(
        ["#", "Question", "Expected", "Baseline top-1", "Baseline", "Improved top-1 chunk",
         "Improved", "Improved top-1 snippet"],
        question_rows,
    )

    base_chars = s["baseline"]["avg_chars_at_k"]
    imp_chars = s["improved"]["avg_chars_at_k"]
    reduction = 1 - imp_chars / base_chars if base_chars else 0.0

    return (
        "# Part A: baseline vs improved retrieval\n\n"
        f"- Embedding model (both): `{report['embedding_model']}`, E5 `query:` / `passage:` prefixes\n"
        f"- Baseline: original `documents` collection, {report['baseline_items']} items (1 per file)\n"
        f"- Improved: `{IMPROVED_COLLECTION}`, {report['improved_chunks']} section/paragraph chunks "
        "with a title header, sentence overlap and metadata (source, topic, section, chunk_id)\n"
        f"- `improved+topic` filters on the question's topic from the test set (oracle filter)\n"
        f"- Top K = {k}; a hit means an expected source file is among the top K results\n\n"
        "## Summary\n\n"
        f"{summary_table}\n\n"
        f"Text returned per question at K={k}: {base_chars:.0f} chars (baseline) vs "
        f"{imp_chars:.0f} chars (improved), a {reduction:.0%} reduction.\n\n"
        "Reading the distances: a short chunk about one topic usually sits closer to a\n"
        "question than a whole file that mixes several topics, so lower distances for the\n"
        "improved index are expected. Distances are only a rough signal across two\n"
        "different collections; hit@K and MRR are the retrieval-quality numbers.\n\n"
        "## Per question\n\n"
        f"{per_question_table}\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare baseline and chunked retrieval")
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K, help="results per question")
    parser.add_argument("--rebuild", action="store_true", help="rebuild the chunked collection first")
    args = parser.parse_args()

    report = compare(args.top_k, args.rebuild)

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    md_path = RESULTS_DIR / "part_a_comparison.md"
    json_path = RESULTS_DIR / "part_a_comparison.json"
    md_path.write_text(to_markdown(report), encoding="utf-8")
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\nSummary")
    for setup, m in report["summary"].items():
        print(
            f"  {setup:<15} hit@1={m['hit_at_1']:.0%}  hit@{args.top_k}={m[f'hit_at_{args.top_k}']:.0%}"
            f"  MRR={m['mrr']:.2f}  top1-dist={m['avg_top1_distance']:.3f}"
            f"  chars@K={m['avg_chars_at_k']:.0f}"
        )
    print(f"\nSaved {md_path}\nSaved {json_path}")


if __name__ == "__main__":
    main()
