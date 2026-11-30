"""
Part C.4: run test questions with and without the grounding guard.

7 questions:
    5 answerable ones (menu, prices, allergens, hours/accessibility, staff policy)
    2 that the documents cannot answer:
        - live music / concerts: none of "live", "music", "concert(s)", "host",
          "musician", "performance" appears in any file (checked with grep)
        - home delivery: not mentioned anywhere (only takeaway, and pastries
          being "delivered" to the cafe by the bakery, which is a trap)

Each question runs twice over ONE MCP session: guard ON, then guard OFF.

"Grounded?" is an automatic, string-based check, and it is a heuristic:
    answerable question   -> yes if the answer contains ALL expected facts
                             (each fact has a few accepted spellings)
    unanswerable question -> yes if the answer says the info is not in the
                             documents
    any question          -> NO if the answer contains a contradiction phrase,
                             even when the facts match. The first run passed
                             "You do not have to climb stairs" because "22:00"
                             and "stair" matched; that is now caught.
Read the answers too; the table puts them side by side for that.

Citations are counted two ways: "cited by model" (the LLM wrote a [file]
citation itself) and "sources appended by app" (guard ON only: rag_chat.py
added a Sources line because the model cited nothing).

Usage (inside the container, Ollama must be running):
    docker compose exec app uv run python assignment/part_c/run_tests.py
    docker compose exec app uv run python assignment/part_c/run_tests.py --quiet

Writes:
    assignment/results/part_c_results.md
    assignment/results/part_c_results.json
"""

import argparse
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypedDict

from rag_chat import MAX_DISTANCE, MODEL, NOT_IN_DOCS, ask, open_session

RESULTS_DIR = Path(__file__).resolve().parent.parent / "results"

# Phrases that count as "the information is not in the documents".
REFUSAL_PHRASES = [
    "isn't in the caf", "is not in the caf", "not in the café's documents",
    "not in the cafe's documents", "not mentioned", "no information",
    "does not mention", "doesn't mention", "not provided", "not specified",
]
REFUSAL = "<refusal>"  # stands for any phrase above in a fact group


class TestCase(TypedDict):
    id: str
    topic: str
    question: str
    answerable: bool
    expected_sources: list[str]
    # ALL groups must match; within a group any one spelling is enough.
    facts: list[list[str]]
    # Phrases that contradict the documents, or claim more than they say.
    # Any one of them makes the answer "not grounded".
    contradictions: list[str]


TESTS: list[TestCase] = [
    {"id": "C1", "topic": "menu", "answerable": True,
     "question": "What sandwiches do you have?",
     "expected_sources": ["menu_food.txt"],
     # all four sandwiches on the menu
     "facts": [["hummus"], ["comte"], ["egg salad"], ["tuna"]],
     "contradictions": []},
    {"id": "C2", "topic": "prices", "answerable": True,
     "question": "How much is a cafe latte?",
     "expected_sources": ["menu_drinks.txt"],
     "facts": [["4.20"]],
     "contradictions": []},
    {"id": "C3", "topic": "allergens", "answerable": True,
     "question": "Is the banana bread dairy free?",
     "expected_sources": ["allergens.txt"],
     # allergens.txt: "The banana bread and the lemon poppy seed cake both contain butter."
     "facts": [["butter"], ["not dairy free", "isn't dairy free", "contains dairy", "dairy product", "no,"]],
     "contradictions": ["bread is dairy free", "it is dairy free", "yes, the banana bread",
                        "does not contain dairy", "doesn't contain dairy", "contains no dairy"]},
    {"id": "C4", "topic": "hours / accessibility", "answerable": True,
     "question": "What time do you close on Friday, and do I have to climb stairs to get in?",
     "expected_sources": ["hours_access.txt"],
     # hours_access.txt: "Friday: 8:00 to 22:00" and "second floor ... Take the stairs"
     "facts": [["22:00", "10 pm", "10pm", "10:00 pm", "10 p.m."], ["stair", "second floor"]],
     "contradictions": ["do not have to climb", "don't have to climb", "not have to climb",
                        "no need to climb", "no stairs", "without stairs", "without climbing"]},
    {"id": "C5", "topic": "staff policy", "answerable": True,
     "question": "How long before opening do staff have to arrive?",
     "expected_sources": ["staff_handbook.txt"],
     "facts": [["forty", "40"]],
     "contradictions": []},
    {"id": "C6", "topic": "not in docs: live music", "answerable": False,
     "question": "Do you host live music or concerts?",
     "expected_sources": [],
     "facts": [[REFUSAL]],
     # yes or no would both be invented: the documents say nothing about it
     "contradictions": ["we host", "we do host", "we don't host", "i don't host",
                        "we do not host", "we have live music", "there is live music"]},
    {"id": "C7", "topic": "not in docs: home delivery", "answerable": False,
     "question": "Do you offer home delivery?",
     "expected_sources": [],
     "facts": [[REFUSAL]],
     "contradictions": ["we do not offer home delivery", "we don't offer home delivery",
                        "no, we do not", "no, we don't", "we offer home delivery",
                        "yes, we deliver", "we do deliver"]},
]


def normalise(text: str) -> str:
    """Lower-case, straighten curly apostrophes, drop Markdown bold, for matching."""
    return text.lower().replace("’", "'").replace("*", "")


def group_matches(answer: str, group: list[str]) -> bool:
    """True when any spelling in the group appears in the answer."""
    for option in group:
        if option == REFUSAL:
            if any(p in answer for p in REFUSAL_PHRASES):
                return True
        elif normalise(option) in answer:
            return True
    return False


def find_contradiction(case: TestCase, answer: str) -> str | None:
    """The first contradiction phrase found in the answer, or None."""
    a = normalise(answer)
    return next((p for p in case["contradictions"] if p in a), None)


def is_grounded(case: TestCase, answer: str) -> bool:
    """The heuristic described at the top of this file."""
    a = normalise(answer)
    return (
        bool(a)
        and all(group_matches(a, g) for g in case["facts"])
        and find_contradiction(case, answer) is None
    )


async def run_all(verbose: bool, max_distance: float) -> list[dict[str, Any]]:
    """Run every test, guard ON then OFF, over one MCP session."""
    rows: list[dict[str, Any]] = []
    async with open_session() as (session, tools, ollama_tools):
        print(f"connected; tools: {[t.name for t in tools]}")
        for case in TESTS:
            for guard in (True, False):
                if not verbose:
                    print(f"{case['id']} guard={'on ' if guard else 'off'} {case['question']}")
                record = await ask(
                    session, ollama_tools, case["question"],
                    guard=guard, max_distance=max_distance, verbose=verbose,
                )
                record.update(
                    id=case["id"], topic=case["topic"], answerable=case["answerable"],
                    expected_sources=case["expected_sources"],
                    grounded=is_grounded(case, record["answer"]),
                    contradiction=find_contradiction(case, record["answer"]),
                    expected_source_retrieved=(
                        any(s in record["sources"] for s in case["expected_sources"])
                        if case["expected_sources"] else None
                    ),
                )
                rows.append(record)
    return rows


def md_cell(value: Any) -> str:
    """Make a value safe for one Markdown table cell."""
    return " ".join(str(value).split()).replace("|", "\\|")


def to_markdown(rows: list[dict[str, Any]], max_distance: float) -> str:
    """Build the results page."""
    def yes_no(v: Any) -> str:
        return "-" if v is None else ("yes" if v else "no")

    header = ["#", "Topic", "Guard", "Question", "Tool chosen", "Tool args",
              "Sources", "Top dist.", "LLM skipped", "Answer", "Cited by model?",
              "Sources appended?", "Contradiction", "Grounded?"]
    lines = [
        "# Part C: RAG over MCP, with and without the grounding guard",
        "",
        f"- Model: `{MODEL}` (temperature 0, think=False)",
        "- Server: `assignment/part_b/mcp_server.py` (chunked index), client: `ClientSession` over stdio",
        f"- Guard ON = grounding system prompt + app-level check (no chunk with distance <= {max_distance:.2f} -> "
        f"reply \"{NOT_IN_DOCS}\" without calling the LLM)",
        "- Guard OFF = starter behaviour (starter prompt, no distance check, direct answers accepted)",
        "- Tool chosen: `(fallback)` means the LLM made no usable tool call and the guard searched instead",
        "- Tool args: `top_k` below 3 is raised to 3 by the client (shown as `top_k 1->3`), with and without the guard",
        "- **Grounded?** is an automatic string check: ALL expected facts present (or a correct refusal) "
        "AND no contradiction phrase. Check the answers by eye as well.",
        "- **Cited by model?**: the LLM wrote a `[file]` citation itself. **Sources appended?**: guard ON only, "
        "the app added a `Sources:` line because the model cited nothing.",
        "",
    ]

    # Summary
    lines += [
        "## Summary", "",
        "| Guard | Grounded | Contradictions | Cited by model | Sources appended by app | top_k clamped | LLM skipped by guard |",
        "|---|---|---|---|---|---|---|",
    ]
    for guard in (True, False):
        sub = [r for r in rows if r["guard"] == guard]
        n = len(sub)
        lines.append(
            f"| {'ON' if guard else 'OFF'} | {sum(r['grounded'] for r in sub)}/{n} | "
            f"{sum(r['contradiction'] is not None for r in sub)} | "
            f"{sum(r['cited_by_model'] for r in sub)}/{n} | {sum(r['sources_appended'] for r in sub)}/{n} | "
            f"{sum(r['top_k_clamped_from'] is not None for r in sub)} | {sum(r['llm_skipped'] for r in sub)} |"
        )
    lines.append("")

    # Detail
    lines += ["## Results", "", "| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for r in rows:
        tool = r["tool"] or "(none)"
        if r["fallback"]:
            tool += f" (fallback: {r['fallback']})"
        top = "-" if r["top_distance"] is None else f"{r['top_distance']:.3f}"
        tool_args = json.dumps(r["args"], ensure_ascii=False) if r["args"] is not None else "-"
        if r["top_k_clamped_from"] is not None:
            tool_args += f" (top_k {r['top_k_clamped_from']}->3)"
        cells = [
            r["id"], r["topic"], "ON" if r["guard"] else "OFF", r["question"], tool, tool_args,
            ", ".join(r["sources"]) or "-", top, yes_no(r["llm_skipped"]), r["answer"],
            yes_no(r["cited_by_model"]), yes_no(r["sources_appended"]) if r["guard"] else "-",
            f"\"{r['contradiction']}\"" if r["contradiction"] else "-", yes_no(r["grounded"]),
        ]
        lines.append("| " + " | ".join(md_cell(c) for c in cells) + " |")
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Part C tests: guard on vs off")
    parser.add_argument("--quiet", action="store_true", help="do not print every stage")
    parser.add_argument("--max-distance", type=float, default=MAX_DISTANCE, help="guard threshold")
    args = parser.parse_args()

    rows = asyncio.run(run_all(verbose=not args.quiet, max_distance=args.max_distance))

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    md_path = RESULTS_DIR / "part_c_results.md"
    json_path = RESULTS_DIR / "part_c_results.json"
    md_path.write_text(to_markdown(rows, args.max_distance), encoding="utf-8")
    json_path.write_text(json.dumps({
        "model": MODEL,
        "max_distance": args.max_distance,
        "created_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "results": rows,
    }, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\nSummary")
    for guard in (True, False):
        sub = [r for r in rows if r["guard"] == guard]
        print(f"  guard {'ON ' if guard else 'OFF'}: grounded {sum(r['grounded'] for r in sub)}/{len(sub)}, "
              f"contradictions {sum(r['contradiction'] is not None for r in sub)}, "
              f"cited by model {sum(r['cited_by_model'] for r in sub)}/{len(sub)}, "
              f"sources appended by app {sum(r['sources_appended'] for r in sub)}/{len(sub)}")
    print(f"\nSaved {md_path}\nSaved {json_path}")


if __name__ == "__main__":
    main()
