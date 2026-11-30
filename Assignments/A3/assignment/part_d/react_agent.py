"""
Part D: a hand-written, iterative ReAct agent over MY MCP server.

No agent framework. Everything is in run_agent() below:

    PLAN        a single ask stays as it is (no LLM call); otherwise one LLM
                call splits it into at most one sub-question per ask
    while step < max_steps:
        REASON  the LLM writes "Thought:" + "Status:" lines (which sub-questions
                are answered, open or missing) ...
        DECIDE  ... and calls ONE tool, or no tool when it is done. A call
                written only as text ('I'll call search_cafe_docs with
                query="..."') is read, validated and run, labelled
                "parsed from text" in the trace
        ACT     OUR code runs that one tool over MCP (tools/call). If the LLM
                asked for several, only the first runs; it is told the rest
                were skipped, so each decision depends on the last observation
        CHECK   a short YES/NO LLM call: does this result help answer the
                sub-question it was for, even partly? Only a YES counts as
                evidence. A partial answer names its missing part, which is
                also listed under "Not found"
        OBSERVE the result goes back as a role "tool" message, followed by the
                check and an app note listing the sub-questions still open
    SYNTHESIS   per sub-question, in code: no evidence -> "not in the café
                documents" (no LLM, no citation); otherwise one small LLM call
                with only that sub-question's passages. Citations to other
                files are dropped. The "not found" section is built from the
                statuses, so a fact cannot end up in both sections.

The code, not the model, keeps track of the plan: which sub-question each
search was for, how often each was searched, and its status. The LLM may not
finish while a sub-question is open and has had fewer than 2 searches (unless
the step limit is near). The refusal is a user message that names the open
sub-question and suggests a query. After 2 refusals in a row, the app runs
that search itself ("APP RECOVERY" in the trace).

Unlike Part C (and the starter), every result goes back into the conversation
as a proper tool message, so the LLM sees all its earlier observations.

Robustness. Each problem becomes an observation the LLM can react to:
    - unknown tool name
    - malformed / missing / wrongly typed arguments (checked against the
      tool's inputSchema from tools/list); top_k below 3 is raised to 3
    - the tool raising, or the server answering "Error: ..."
    - an empty result
    - the same call repeated: not run again, the LLM is told to change course
    - MAX_STEPS reached: a safe stop, then the synthesis says what was found
      and what is still missing
    - the final answer is checked for the two sections and for a fact listed
      as both confirmed and not found (a final assertion; reported in the trace)

Thinking is on for the decision steps by default (--no-think turns it off).
The plan, relevance check and synthesis calls ("helper calls") always pass
think=False. qwen3:4b still wrote its reasoning into their replies, so each
reply is cleaned (<think> blocks, reasoning in front) before it is parsed. An
unparseable reply gets one stricter retry, then a fallback in code (plan: split
on question words; relevance: key-word overlap; answer: quote the closest
passage). The trace lists every helper reply that needed one.

Usage (inside the container, Ollama must be running):
    docker compose exec app uv run python assignment/part_d/react_agent.py "Can I bring my dog?"
    docker compose exec app uv run python assignment/part_d/react_agent.py --no-think --max-steps 8 "..."
    docker compose exec app uv run python assignment/part_d/react_agent.py --model qwen3:4b --demo

Each run writes assignment/results/part_d_trace_<name>.json and .md.
"""

import argparse
import asyncio
import json
import os
import re
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, TypedDict

import ollama

# Reuse Part C: the SDK connection to my server, the chunk parser, the top_k
# clamp and the colour helpers.
PART_C_DIR = Path(__file__).resolve().parent.parent / "part_c"
sys.path.insert(0, str(PART_C_DIR))
from rag_chat import (  # noqa: E402
    MIN_TOP_K, MODEL, OLLAMA_HOST, blue, bold, clamp_top_k, cyan, dim, green, magenta,
    open_session, parse_chunks, red, yellow,
)

# The starter's converter: MCP Tool objects -> Ollama "function" tools.
from client.main import mcp_tools_to_ollama_format  # noqa: E402

# =============================================================================
# Settings
# =============================================================================

MAX_STEPS = int(os.environ.get("REACT_MAX_STEPS", "6"))   # for a single question
MAX_STEPS_CAP = 12                # multi-part questions: 2 + 3 per sub-question, at most this
MAX_SUBQUESTIONS = 4
MIN_SEARCHES_BEFORE_MISSING = 2  # a sub-question is "missing" only after this many searches
MAX_OBSERVATION_CHARS = 3000     # cap per tool message, so the history stays manageable
MAX_EVIDENCE_PER_SUBQ = 4        # passages per sub-question handed to the synthesis
MAX_EVIDENCE_CHARS = 700         # per passage
BLOCKS_BEFORE_RECOVERY = 2       # refused finishes in a row before the app searches itself
RESULTS_DIR = Path(__file__).resolve().parent.parent / "results"

SEARCH_TOOL = "search_cafe_docs"
CONFIRMED_HEADING = "Confirmed (from café documents)"
MISSING_HEADING = "Not found in café documents"
NOT_IN_DOCS_LINE = "not in the café documents"
NOT_FOUND_REPLY = "NOT_FOUND"

# What my server returns when a search finds nothing.
EMPTY_MARKERS = ("No matching passages were found.",)

# -----------------------------------------------------------------------------
# Prompts
# -----------------------------------------------------------------------------

PLAN_SYSTEM_PROMPT = """Split a customer's question about a cafe into sub-questions, but ONLY when it really asks several separate things.
- One sub-question per separate thing asked. Never add a sub-question the customer did not ask.
- A single question stays exactly as it is, as one sub-question.
- Keep the customer's details (for example "with my cat") in the sub-question they belong to.
Reply with ONLY a JSON list of strings.

Examples:
"What time do you open on Sunday?" -> ["What time do you open on Sunday?"]
"How much is a flat white?" -> ["How much is a flat white?"]
"I'm coming with my dog. Can I sit inside, and do you have vegan cake?" -> ["Can I sit inside with my dog?", "Do you have vegan cake?"]"""

# Used for one retry when the first plan reply had no usable JSON list.
PLAN_STRICT_PROMPT = """Split the customer's question into its separate questions.
Reply with ONLY a JSON list of strings on one line, for example ["Can I sit outside?", "Do you have soup?"].
No explanation, no reasoning, nothing before or after the list."""

RELEVANCE_SYSTEM_PROMPT = """You check search results for a cafe assistant.
Does this text contain information that helps answer the question, even partly
(a related rule, a related place, a related item)? Partial evidence counts as YES.
Reply NO only if the text is about something else.
End your reply with one line: ANSWER: YES or ANSWER: NO

Example 1 (partial evidence: a related rule and place)
Question: Can I sit outside with my cat?
Text:
- [faq.txt] Dogs are welcome on the small terrace at the top of the stairs, but not inside the room itself.
ANSWER: YES

Example 2
Question: How much is a flat white?
Text:
- [menu_drinks.txt] Flat White - $4.00
ANSWER: YES

Example 3 (about something else)
Question: Can I sit outside?
Text:
- [hours_access.txt] We have no car park. The coin lot behind the post office charges $2.00 per hour.
ANSWER: NO"""

# Used for one retry when the first relevance reply had no clear YES or NO.
RELEVANCE_STRICT_PROMPT = """Does this text contain information that helps answer the question, even partly? Partial evidence counts as YES.
Reply with exactly one word, YES or NO. No explanation."""

NO_GAP_WORDS = ("none", "nothing", "n/a", "-", "")

ANSWER_SYSTEM_PROMPT = f"""You answer ONE question for a customer of the cafe The Wandering Kettle, using ONLY the text given.
Reply in exactly this form:
ANSWER: <1 or 2 plain sentences, citing the file in square brackets, e.g. [faq.txt]>
MISSING: <the part of the question the text does not cover, in a few words, or NONE>

- If the text answers only part of the question, answer that part and name the rest under MISSING.
- Never add facts that are not in the text. A rule about dogs is not a rule about cats.
- Do not copy section titles or headings.
- A related rule, place or item is a partial answer: give it, and name the rest under MISSING.
- Reply with only {NOT_FOUND_REPLY} when the text shares nothing with the question.

Example 1 (not about this cafe)
Question: Is the museum open on Monday, and is it free?
Text:
- [example.txt] Open Monday to Friday, 9:00 to 17:00.
ANSWER: Yes, it is open on Monday from 9:00 to 17:00 [example.txt]; the text does not say whether it is free.
MISSING: whether it is free

Example 2 (a related rule and place: a partial answer, NOT {NOT_FOUND_REPLY})
Question: Can I sit outside with my cat?
Text:
- [faq.txt] Dogs are welcome on the small terrace at the top of the stairs, but not inside the room itself.
ANSWER: There is a small outdoor terrace where dogs are welcome [faq.txt]; the documents don't mention cats.
MISSING: cats"""

# Used for one retry when the first answer reply was reasoning, not an answer.
ANSWER_STRICT_PROMPT = f"""Answer the question using ONLY the text given. No reasoning, no explanation. Reply in exactly this form:
ANSWER: <1 or 2 sentences, citing the file, e.g. [faq.txt]>
MISSING: <the part the text does not cover, or NONE>
A related rule, place or item is a partial answer, not {NOT_FOUND_REPLY}.
Reply with only {NOT_FOUND_REPLY} when the text shares nothing with the question."""

# qwen3 understands this "soft switch" in a user message; it is added to the retries.
NO_THINK_SWITCH = "/no_think"

DECISION_SYSTEM_PROMPT = f"""You are a careful research assistant for the cafe The Wandering Kettle.
You know nothing about this cafe yourself. Every fact must come from a tool result.

The question has been split into numbered sub-questions. Work through them ONE tool call at a time.

Every turn, start with exactly these two lines:
Thought: <one or two lines: which sub-questions are answered, which are still open, what you do next>
Status: <every sub-question as number=answered, open or missing, e.g. 1=answered, 2=open, 3=open>

Then call ONE tool, usually {SEARCH_TOOL} with a short query for one open sub-question.
- Read each result. If it is about something else (for example parking when you asked about seating),
  the sub-question is still open: search again with different words, a different topic, or no topic.
- A sub-question is missing only after {MIN_SEARCHES_BEFORE_MISSING} different searches found nothing about it.
- Never invent facts. Something similar is not the same: a rule about dogs is not a rule about cats.

When every sub-question is answered or missing, write the Thought and Status lines and do NOT call a tool.
The final answer is then written from your search results."""


# =============================================================================
# The LLM interface
#
# The loop only needs "messages + tools + think -> reply". Keeping it this small
# lets the tests pass a fake LLM, so they run without Ollama.
# =============================================================================

class LLMReply(TypedDict):
    content: str
    thinking: str
    tool_calls: list[dict[str, Any]]   # [{"name": str, "arguments": dict | str | None}]


class ChatFn(Protocol):
    """messages + tools + think -> reply (Ollama, or the fake LLM in the tests)."""

    async def __call__(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None,
                       think: bool) -> LLMReply: ...


def make_ollama_chat(model: str = MODEL, host: str = OLLAMA_HOST) -> ChatFn:
    """Wrap ollama.AsyncClient.chat() into the small ChatFn interface."""
    client = ollama.AsyncClient(host=host)

    async def chat(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, think: bool) -> LLMReply:
        kwargs: dict[str, Any] = {
            "model": model, "messages": messages, "think": think,
            "options": {"temperature": 0},
        }
        if tools:
            kwargs["tools"] = tools
        response = await client.chat(**kwargs)
        message = response.message
        return {
            "content": message.content or "",
            "thinking": getattr(message, "thinking", None) or "",
            "tool_calls": [
                {"name": c.function.name, "arguments": c.function.arguments}
                for c in (message.tool_calls or [])
            ],
        }

    return chat


# =============================================================================
# Checking arguments against the tool's inputSchema (from tools/list)
# =============================================================================

PY_TYPES: dict[str, Any] = {
    "string": str, "integer": int, "number": (int, float),
    "boolean": bool, "object": dict, "array": list,
}


def schema_types(schema: dict[str, Any]) -> list[str]:
    """All JSON types a property allows, e.g. ["string", "null"] for `str | None`."""
    if "anyOf" in schema:
        return [t for sub in schema["anyOf"] for t in schema_types(sub)]
    t = schema.get("type")
    if t is None:
        return []
    return t if isinstance(t, list) else [t]


def type_ok(value: Any, schema: dict[str, Any]) -> bool:
    """True when value has one of the JSON types the schema allows."""
    types = schema_types(schema)
    if not types:
        return True
    for t in types:
        if t == "null" and value is None:
            return True
        if t in ("integer", "number") and isinstance(value, bool):
            continue  # True is an int in Python, but not in JSON Schema
        if t in PY_TYPES and isinstance(value, PY_TYPES[t]):
            return True
    return False


def coerce(value: Any, schema: dict[str, Any]) -> Any:
    """Small models often quote numbers: turn "3" into 3 when an integer is wanted."""
    types = schema_types(schema)
    if isinstance(value, str):
        text = value.strip()
        if "integer" in types and re.fullmatch(r"-?\d+", text):
            return int(text)
        if "number" in types and re.fullmatch(r"-?\d+(\.\d+)?", text):
            return float(text)
    return value


def validate_arguments(raw: Any, schema: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    """
    Parse and check tool arguments against a JSON Schema from tools/list.

    Returns:
        (clean arguments, []) when valid, or (None, [error, ...]) when not.
    """
    # 1. Parse: Ollama usually gives a dict, but a JSON string or None also happens.
    if raw is None:
        args: Any = {}
    elif isinstance(raw, str):
        try:
            args = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            return None, [f"the arguments are not valid JSON: {raw[:120]!r}"]
    elif isinstance(raw, Mapping):
        args = dict(raw)
    else:
        args = raw
    if not isinstance(args, dict):
        return None, [f"the arguments must be a JSON object, got {type(args).__name__}"]

    properties: dict[str, Any] = schema.get("properties", {})
    errors: list[str] = []

    # 2. Required arguments must be there.
    for name in schema.get("required", []):
        if name not in args:
            errors.append(f"missing required argument '{name}'")

    # 3. Every given argument must exist and have the right type.
    clean: dict[str, Any] = {}
    for name, value in args.items():
        if name not in properties:
            allowed = ", ".join(properties) or "none"
            errors.append(f"unknown argument '{name}' (allowed: {allowed})")
            continue
        value = coerce(value, properties[name])
        if not type_ok(value, properties[name]):
            wanted = " or ".join(schema_types(properties[name])) or "any"
            errors.append(f"argument '{name}' must be {wanted}, got {value!r}")
            continue
        clean[name] = value

    return (None, errors) if errors else (clean, [])


# =============================================================================
# ACT: running one tool call, turning every outcome into an observation
# =============================================================================

class CallOutcome(TypedDict):
    tool: str
    args: Any                # as the LLM sent them
    used_args: dict[str, Any] | None  # after validation and the top_k clamp
    status: str              # ok | empty | unknown_tool | bad_args | tool_error | repeated
    observation: str         # what goes back to the LLM in the role "tool" message
    sources: list[str]
    top_k_clamped_from: Any  # the LLM's top_k if it was raised to MIN_TOP_K, else None


def sources_in(text: str) -> list[str]:
    """File names mentioned as 'source: x.txt' in a search result."""
    return sorted(set(re.findall(r"source: ([\w.-]+\.txt)", text)))


def call_key(name: str, args: dict[str, Any]) -> str:
    """A stable key for 'the same call', used to spot repeats."""
    return f"{name} {json.dumps(args, sort_keys=True, ensure_ascii=False)}"


async def execute_tool_call(
    session: Any,
    tools_by_name: dict[str, Any],
    name: str,
    raw_args: Any,
    seen_calls: dict[str, int],
    step: int,
) -> CallOutcome:
    """Validate and run one tool call over MCP. Never raises."""
    outcome: CallOutcome = {"tool": name, "args": raw_args, "used_args": None, "status": "ok",
                            "observation": "", "sources": [], "top_k_clamped_from": None}

    # Unknown tool: the LLM made up a name.
    if name not in tools_by_name:
        outcome["status"] = "unknown_tool"
        outcome["observation"] = (
            f"ERROR (unknown tool): there is no tool named '{name}'. "
            f"Available tools: {', '.join(sorted(tools_by_name))}. Call one of these."
        )
        return outcome

    # Bad arguments: checked against the inputSchema the server published.
    schema: dict[str, Any] = tools_by_name[name].input_schema or {}
    args, errors = validate_arguments(raw_args, schema)
    if args is None:
        props = ", ".join(schema.get("properties", {})) or "none"
        outcome["status"] = "bad_args"
        outcome["observation"] = (
            f"ERROR (bad arguments for {name}): {'; '.join(errors)}. "
            f"Arguments this tool takes: {props}. Fix the arguments and call it again."
        )
        return outcome

    # App-level safeguard, same as Part C: never search with fewer than
    # MIN_TOP_K results (top_k=1 returned the staff CLOSING chunk, not OPENING).
    clamp_note = ""
    if name == SEARCH_TOOL:
        args, raised_from = clamp_top_k(args)
        if raised_from is not None:
            outcome["top_k_clamped_from"] = raised_from
            clamp_note = f"(note: top_k was raised from {raised_from} to {MIN_TOP_K}, the minimum)\n\n"
    outcome["used_args"] = args

    # Repeated identical call: do not run it again. Compared after the clamp,
    # so top_k=1 and top_k=3 count as the same call.
    key = call_key(name, args)
    if key in seen_calls:
        outcome["status"] = "repeated"
        outcome["observation"] = (
            f"REPEATED CALL: {name} was already called with exactly these arguments in "
            f"step {seen_calls[key]}, and its result is above. It was not run again. "
            "Search with a different query or topic, or finish if every sub-question is done."
        )
        return outcome
    seen_calls[key] = step

    # Run it over MCP: tools/call. Our code does this, not the LLM.
    try:
        result = await session.call_tool(name, args)
        text = result.content[0].text if result.content else ""
    except Exception as exc:  # the tool, the server or the connection failed
        outcome["status"] = "tool_error"
        outcome["observation"] = (
            f"ERROR (tool failed): {name} raised {type(exc).__name__}: {exc}. "
            "Try again with different arguments, or use another tool."
        )
        return outcome

    if getattr(result, "is_error", False) or text.startswith("Error:"):
        outcome["status"] = "tool_error"
        outcome["observation"] = f"ERROR (from the server): {text} Fix the call and try again."
        return outcome

    if not text.strip() or text.strip() in EMPTY_MARKERS:
        outcome["status"] = "empty"
        outcome["observation"] = (
            f"EMPTY RESULT: {name} returned nothing for {args}. Try different words or no "
            "topic filter, or treat this sub-question as missing after two tries."
        )
        return outcome

    if len(text) > MAX_OBSERVATION_CHARS:
        text = text[:MAX_OBSERVATION_CHARS] + f"\n... [cut, {len(text)} characters in total]"
    outcome["observation"] = clamp_note + text
    outcome["sources"] = sources_in(text) or ([args["name"]] if name == "get_document" else [])
    return outcome


# =============================================================================
# PLAN: sub-questions, tracked by the code
# =============================================================================

class SubQuestion(TypedDict):
    number: int
    text: str
    status: str          # open | answered | missing | unconfirmed (step limit)
    searches: int        # searches that ran (ok or empty) for this sub-question
    ok_results: int      # of those, how many returned passages
    relevant: int        # of those, how many passed the YES/NO relevance check
    evidence: list[dict[str, Any]]   # passages from the results that passed
    rejected: list[str]  # chunk ids from results that failed the check (for the trace)


STOP_WORDS = {
    "a", "an", "the", "i", "me", "my", "you", "your", "we", "our", "it", "is", "are", "be",
    "can", "do", "does", "where", "what", "which", "how", "when", "in", "on", "at", "to",
    "of", "for", "and", "or", "there", "that", "this", "with", "any", "should", "know",
    "about", "if", "have", "has", "will", "would", "from", "by", "as", "so", "not", "no",
}

# Words too general to tie two statements together in the consistency check.
GENERIC_WORDS = {
    "cafe", "café", "kettle", "wandering", "document", "documents", "found", "mention",
    "mentioned", "provided", "information", "specific", "exact", "whether", "available",
    "option", "options", "stated", "listed", "say", "says",
}


def content_words(text: str) -> set[str]:
    """Lower-case content words, plural 's' removed ("cats" -> "cat")."""
    words = set()
    for w in re.findall(r"[a-zà-ÿ0-9']+", text.lower()):
        if w in STOP_WORDS:
            continue
        words.add(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return words


QUESTION_WORDS = {
    "can", "could", "what", "what's", "whats", "which", "where", "when", "how", "is", "are",
    "am", "do", "does", "did", "will", "would", "should", "may", "who", "why",
}


def ask_clauses(question: str) -> list[str]:
    """
    The separate asks in a question, found in code: a new ask starts at each
    clause (split on punctuation and "and"/"or") whose first word is a question
    word. Other clauses stay with the ask before them ("oat or soy milk").
    Sentences before the first ask ("I'm visiting with my cat.") are kept as
    context on the first ask.

        "I'm coming with my cat. Can I sit outside, and what food is there?"
        -> ["Can I sit outside? (I'm coming with my cat)", "What food is there?"]
    """
    pieces = re.split(r"([.?!;,]|\band\b|\bor\b)", question, flags=re.IGNORECASE)
    asks: list[str] = []
    context: list[str] = []
    for i in range(0, len(pieces), 2):
        text = pieces[i].strip()
        sep = pieces[i - 1] if i > 0 else ""
        if not text:
            continue
        if text.split()[0].lower() in QUESTION_WORDS:
            asks.append(text)
        elif asks:
            asks[-1] += ("" if sep in ".?!;," else " ") + sep.strip() + " " + text
        else:
            context.append(text)
    asks = [a[0].upper() + a[1:].rstrip(" ,") + "?" for a in asks]
    if asks and context:
        asks[0] += f" ({'. '.join(context)})"
    return asks


def count_asks(question: str) -> int:
    """
    How many separate things does the question ask?

        "What time do you open on Sunday?"                       -> 1
        "What time do you close on Friday, and do I have to climb stairs?" -> 2
        "I'm coming with my cat. Can I sit outside, what food is there,
         and are there allergy notes?"                           -> 3
        "Do you have oat or soy milk?"                           -> 1
    """
    return max(1, len(ask_clauses(question)))


def strip_reasoning(text: str) -> str:
    """
    Remove thinking from a helper reply before it is parsed: <think>...</think>
    blocks, and everything before a stray </think> (qwen3:4b sometimes writes
    its reasoning into the content even with think=False).
    """
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL)
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1]
    return text.replace("<think>", "").strip()


async def helper_call(llm: ChatFn, system: str, user: str) -> str:
    """
    One helper LLM call (plan, relevance check, answer): no tools, and
    think=False, always passed explicitly. Returns the raw content.
    """
    try:
        reply = await llm([{"role": "system", "content": system},
                           {"role": "user", "content": user}], None, think=False)
        return (reply.get("content") or "").strip()
    except Exception as exc:  # handled like an unparseable reply
        return f"(call failed: {type(exc).__name__}: {exc})"


def parse_plan(content: str, question: str, limit: int = MAX_SUBQUESTIONS) -> list[str] | None:
    """
    The first JSON list of strings anywhere in the reply, so reasoning before
    it does not matter. A list is only taken if it shares a word with the
    question (a quoted prompt example like ["Do you have vegan cake?"] is
    skipped). At most `limit` items.

    Returns:
        The sub-questions, or None when there is no usable list.
    """
    text = strip_reasoning(content)
    decoder = json.JSONDecoder()
    asked = content_words(question)
    for m in re.finditer(r"\[", text):
        try:
            items, _ = decoder.raw_decode(text, m.start())
        except json.JSONDecodeError:
            continue
        if not isinstance(items, list):
            continue
        subqs = [s.strip() for s in items if isinstance(s, str) and s.strip()]
        if subqs and any(content_words(s) & asked for s in subqs):
            return subqs[:min(limit, MAX_SUBQUESTIONS)]
    return None


async def make_plan(llm: ChatFn, question: str) -> tuple[list[str], str, str]:
    """
    Split the question, but only when it asks several things.

    A single ask is kept as it is, without calling the LLM (in run 2 the
    planner split "What time do you open on Sunday?" in two, and invented
    "Does a flat white include coffee?"). Otherwise one LLM call, capped at one
    sub-question per ask. If its reply has no usable JSON list: one retry with a
    stricter prompt, then the split done in code by ask_clauses().

    Returns:
        (sub-questions, the raw reply(s), how it was parsed: "single ask",
        "ok", "retry", or "fallback: split in code")
    """
    asks = count_asks(question)
    if asks == 1:
        return [question], "(single ask: kept as one question, planner not called)", "single ask"

    raw = await helper_call(llm, PLAN_SYSTEM_PROMPT, question)
    plan = parse_plan(raw, question, limit=asks)
    if plan:
        return plan, raw, "ok"

    retry = await helper_call(llm, PLAN_STRICT_PROMPT, f"{question}\n{NO_THINK_SWITCH}")
    raw = f"{raw}\n--- retry ---\n{retry}"
    plan = parse_plan(retry, question, limit=asks)
    if plan:
        return plan, raw, "retry"
    return ask_clauses(question)[:min(asks, MAX_SUBQUESTIONS)] or [question], raw, "fallback: split in code"


def parse_thought(content: str) -> str:
    """The text after 'Thought:' (up to 'Status:'), or '' if there is none."""
    m = re.search(r"Thought:\s*(.+?)(?=\n\s*Status:|\Z)", content or "", re.DOTALL | re.IGNORECASE)
    return " ".join(m.group(1).split()) if m else ""


def parse_status(content: str) -> dict[int, str]:
    """'Status: 1=answered, 2=open' -> {1: "answered", 2: "open"}."""
    m = re.search(r"Status:\s*(.+)", content or "", re.IGNORECASE)
    if not m:
        return {}
    pairs = re.findall(r"(\d+)\s*[=:]\s*(answered|open|missing)", m.group(1), re.IGNORECASE)
    return {int(n): s.lower() for n, s in pairs}


def apply_status(subqs: list[SubQuestion], status: dict[int, str]) -> list[str]:
    """
    Take over the statuses the model reported, with two rules from the code:
    a sub-question cannot be answered without a result that passed the
    relevance check, and cannot be missing
    before MIN_SEARCHES_BEFORE_MISSING searches.

    Returns:
        Notes about statuses that were not accepted.
    """
    rejected = []
    for sq in subqs:
        new = status.get(sq["number"])
        if new is None or new == sq["status"]:
            continue
        if new == "answered" and sq["relevant"] == 0:
            rejected.append(f"{sq['number']}=answered rejected: no result for it has passed the relevance check yet")
            continue
        if new == "missing" and sq["searches"] < MIN_SEARCHES_BEFORE_MISSING:
            rejected.append(f"{sq['number']}=missing rejected: searched only {sq['searches']} time(s)")
            continue
        sq["status"] = new
    return rejected


def attribute_search(subqs: list[SubQuestion], query: str) -> SubQuestion:
    """
    Which sub-question was this search for? The one sharing the most content
    words with the query; ties go to an open one, then the lowest number.
    """
    q = content_words(query)
    best = max(subqs, key=lambda s: (len(q & content_words(s["text"])), s["status"] == "open", -s["number"]))
    if not q & content_words(best["text"]):
        open_ones = [s for s in subqs if s["status"] == "open"]
        return open_ones[0] if open_ones else best
    return best


def passages_of(outcome: CallOutcome) -> list[dict[str, Any]]:
    """The passages of a successful search_cafe_docs or get_document call."""
    if outcome["tool"] == SEARCH_TOOL:
        return [{k: c[k] for k in ("source", "section", "chunk_id", "distance", "text")}
                for c in parse_chunks(outcome["observation"], max_distance=1.0)]
    if outcome["tool"] == "get_document" and outcome["used_args"]:
        name = str(outcome["used_args"].get("name", "document"))
        return [{"source": name, "section": "(whole file)", "chunk_id": name,
                 "distance": 0.0, "text": outcome["observation"]}]
    return []


def add_evidence(sq: SubQuestion, passages: list[dict[str, Any]]) -> None:
    """Store passages under their sub-question (each chunk once)."""
    known = {e["chunk_id"] for e in sq["evidence"]}
    for p in passages:
        if p["chunk_id"] not in known:
            sq["evidence"].append(p)
            known.add(p["chunk_id"])


def passage_block(passages: list[dict[str, Any]]) -> str:
    """The closest passages as '- [file] text' lines, headers removed."""
    best = sorted(passages, key=lambda p: p["distance"])[:MAX_EVIDENCE_PER_SUBQ]
    return "\n".join(f"- [{p['source']}] {clean_passage(p['text'])}" for p in best)


def parse_yes_no(text: str) -> bool | None:
    """
    Read a YES/NO verdict, ignoring any reasoning in front of it:
    the last "ANSWER: YES/NO" if there is one, else a YES or NO on the last
    non-empty line (if that line is short, so it is a verdict and not a
    sentence of reasoning).

    The old version took the first YES/NO word anywhere. qwen3:4b's reasoning
    almost always has a "no" in it before the verdict, so every check was NO.

    Returns:
        True for YES, False for NO, None when the reply is unparseable.
    """
    clean = strip_reasoning(text).upper()
    marked = re.findall(r"ANSWER\**\s*[:=]\s*\**\s*(YES|NO)\b", clean)
    if marked:
        return marked[-1] == "YES"
    lines = [line for line in clean.splitlines() if line.strip()]
    if not lines or len(lines[-1].split()) > 8:
        return None
    found = set(re.findall(r"\b(YES|NO)\b", lines[-1]))
    return (found == {"YES"}) if len(found) == 1 else None


# Words that do not say what a question is about ("How MUCH is a flat white?").
FILLER_WORDS = {"much", "many", "get", "need", "want", "like", "tell", "please", "i'm", "im",
                "planning", "visit", "visiting", "coming", "go", "going", "here"}


def key_words(text: str) -> set[str]:
    """'How much is a flat white?' -> {'flat', 'white'}"""
    return content_words(text) - GENERIC_WORDS - FILLER_WORDS


def lexical_relevance(subquestion: str, passages: list[dict[str, Any]]) -> bool:
    """
    The fallback when the LLM's verdict cannot be read: do at least half of
    the sub-question's key words appear in the passages?
    """
    keys = key_words(subquestion)
    found = keys & content_words(" ".join(p["text"] for p in passages))
    return bool(keys) and len(found) * 2 >= len(keys)


async def check_relevance(llm: ChatFn, subquestion: str, passages: list[dict[str, Any]]) -> dict[str, Any]:
    """
    One short LLM call (no tools, think=False): does this result answer the
    sub-question? Only a YES lets the passages count as evidence.

    If the reply has no readable YES/NO: one retry with a stricter prompt, then
    the lexical check in code. The trace shows which one decided.

    Returns:
        {"relevant": bool, "reply": raw reply, "parse": "ok" | "retry" |
        "fallback: lexical", "retry_reply": raw retry reply or None}
    """
    if not passages:
        return {"relevant": False, "reply": "(no passages)", "parse": "ok", "retry_reply": None}
    user = f"Question: {subquestion}\n\nText:\n{passage_block(passages)}"
    raw = await helper_call(llm, RELEVANCE_SYSTEM_PROMPT, user)
    result: dict[str, Any] = {"reply": raw, "parse": "ok", "retry_reply": None}
    verdict = parse_yes_no(raw)
    if verdict is None:
        result["retry_reply"] = await helper_call(llm, RELEVANCE_STRICT_PROMPT, f"{user}\n{NO_THINK_SWITCH}")
        verdict = parse_yes_no(result["retry_reply"])
        result["parse"] = "retry"
    if verdict is None:
        verdict = lexical_relevance(subquestion, passages)
        result["parse"] = "fallback: lexical"
    result["relevant"] = verdict
    return result


def query_words(text: str) -> str:
    """'What food options are available at the café?' -> 'food' (word order kept)."""
    words = [w for w in re.findall(r"[a-zà-ÿ0-9']+", text.lower())
             if w not in STOP_WORDS and w not in GENERIC_WORDS and w not in FILLER_WORDS]
    return " ".join(words)


def suggest_query(sq: SubQuestion, question: str, seen_calls: dict[str, int]) -> dict[str, Any]:
    """
    A concrete search for an open sub-question that has not been run yet: the
    sub-question's own text, then its key words, then the customer's whole
    question. (Key words first gave fragments like "much flat white"; the
    embedding model does better with the full sentence.)
    """
    candidates = [sq["text"], query_words(sq["text"]), question]
    for q in candidates:
        args = {"query": q}
        if q and call_key(SEARCH_TOOL, args) not in seen_calls:
            return args
    return {"query": sq["text"]}   # all tried; it will show up as a repeat


def open_note(subqs: list[SubQuestion]) -> str:
    """The app note added after each observation."""
    open_ones = [s for s in subqs if s["status"] == "open"]
    done = [f"{s['number']}={s['status']}" for s in subqs if s["status"] != "open"]
    if not open_ones:
        return (f"[App note] No open sub-questions ({', '.join(done)}). "
                "If that is right, finish now (Thought + Status, no tool call).")
    listed = "; ".join(f"{s['number']}. {s['text']} (searched {s['searches']}x)" for s in open_ones)
    return (
        f"[App note] Open sub-questions: {listed}. "
        "If this result did not answer them, search again with different words or a different topic."
        + (f" Done: {', '.join(done)}." if done else "")
    )


def finish_blockers(subqs: list[SubQuestion], explicit_open: set[int]) -> list[SubQuestion]:
    """
    The model wants to finish. Decide what each open sub-question becomes.

    - not reported as open, and a result passed the relevance check -> answered
    - searched MIN_SEARCHES_BEFORE_MISSING times without such a result -> missing
    - otherwise it blocks finishing

    Returns:
        The sub-questions that block finishing.
    """
    blockers = []
    for sq in subqs:
        if sq["status"] != "open":
            continue
        if sq["number"] not in explicit_open and sq["relevant"] > 0:
            sq["status"] = "answered"
        elif sq["searches"] >= MIN_SEARCHES_BEFORE_MISSING:
            sq["status"] = "missing"
        else:
            blockers.append(sq)
    return blockers


def close_open(subqs: list[SubQuestion]) -> None:
    """At the end: whatever is still open is missing or unconfirmed."""
    for sq in subqs:
        if sq["status"] == "open":
            if sq["relevant"] > 0:
                sq["status"] = "answered"
            elif sq["searches"] >= MIN_SEARCHES_BEFORE_MISSING:
                sq["status"] = "missing"
            else:
                sq["status"] = "unconfirmed"


# =============================================================================
# SYNTHESIS: the final answer from the relevant evidence only
# =============================================================================

def clean_passage(text: str) -> str:
    """Drop the chunk's 'title > SECTION' header line and squash whitespace."""
    lines = text.strip().splitlines()
    if lines and " > " in lines[0]:
        lines = lines[1:]
    one = " ".join(" ".join(lines).split())
    return one if len(one) <= MAX_EVIDENCE_CHARS else one[:MAX_EVIDENCE_CHARS] + " ..."


def norm(text: str) -> str:
    return text.lower().replace("é", "e").replace("’", "'")


def has_answer_format(answer: str) -> bool:
    """True when both required sections are present (accents and case ignored)."""
    a = norm(answer)
    return "confirmed (from cafe documents)" in a and "not found in cafe documents" in a


def split_answer(answer: str) -> tuple[list[str], list[str]]:
    """The bullet lines under each heading: (confirmed, not found)."""
    confirmed: list[str] = []
    missing: list[str] = []
    current: list[str] | None = None
    for line in answer.splitlines():
        n = norm(line)
        if "confirmed (from cafe documents)" in n:
            current = confirmed
        elif "not found in cafe documents" in n:
            current = missing
        elif current is not None and line.strip().startswith(("-", "*", "•")):
            current.append(line.strip().lstrip("-*• ").strip())
    return confirmed, missing


NUMBER = re.compile(r"\$?\d+(?:[.:]\d+)?")

# A confirmed line with one of these already admits a gap, so a matching
# "not found" item is not a contradiction.
PARTIAL_MARKERS = ("not mention", "not say", "does not", "doesn't", "do not", "don't", "only", "not stated",
                   "not in the cafe", "no information", "not listed")


def admits_gap(line: str) -> bool:
    """Does this confirmed line already say that something is not covered?"""
    return any(p in norm(line) for p in PARTIAL_MARKERS)


def find_conflicts(answer: str, answered_subquestions: list[str] | None = None) -> list[str]:
    """
    App-level consistency check: a fact listed as confirmed AND as not found.

    Flags a "not found" item that
    1. shares a number (price, time) with a confirmed line, or
    2. shares 2+ content words with a confirmed line that states a full answer, or
    3. shares 2+ content words with a sub-question the code tracked as answered,
       when that sub-question's confirmed line does not admit a gap.
       (Catches "open Sunday 9:00 to 17:00" + "closing time on Sunday not
       provided", which share only the word "Sunday" with each other.)
    """
    confirmed, missing = split_answer(answer)
    not_in_docs = NOT_IN_DOCS_LINE.replace("é", "e")
    answered = [c for c in confirmed if not_in_docs not in norm(c)]

    conflicts = []
    for m in missing:
        if "nothing missing" in norm(m):
            continue
        hit = None

        # 1 + 2: against each confirmed line
        for c in answered:
            shared_numbers = set(NUMBER.findall(m)) & set(NUMBER.findall(c))
            shared_words = (content_words(m) & content_words(c)) - GENERIC_WORDS
            if shared_numbers or (len(shared_words) >= 2 and not admits_gap(c)):
                hit = f"'{m}' (also confirmed: '{c}')"
                break

        # 3: against the sub-questions the code tracked as answered
        for s in [] if hit else (answered_subquestions or []):
            if len((content_words(m) & content_words(s)) - GENERIC_WORDS) < 2:
                continue
            line = max(answered, key=lambda c: len(content_words(c) & content_words(s)), default="")
            if line and not admits_gap(line):
                hit = f"'{m}' (but '{s}' is answered: '{line}')"
                break

        if hit:
            conflicts.append(hit)
    return conflicts


CITATION_BRACKET = re.compile(r"\s*\[([^\]]*)\]")
TXT_FILE = re.compile(r"[\w.-]+\.txt")


def filter_citations(text: str, allowed: set[str]) -> tuple[str, list[str], list[str]]:
    """
    Keep only [file] citations whose files are in `allowed`.

    Returns:
        (text, files cited and kept, citations dropped)
    """
    kept: list[str] = []
    dropped: list[str] = []

    def repl(m: re.Match[str]) -> str:
        files = TXT_FILE.findall(m.group(1))
        if not files:
            return m.group(0)                 # not a file citation, e.g. "[1]"
        if all(f in allowed for f in files):
            kept.extend(files)
            return m.group(0)
        dropped.append(m.group(0).strip())
        return ""

    return CITATION_BRACKET.sub(repl, text).strip(), sorted(set(kept)), dropped


def clean_answer_text(text: str, subquestion: str) -> str:
    """One line: no thinking, no 'Sub-question 1:' or repeated question in front."""
    text = " ".join(strip_reasoning(text).split())
    text = re.sub(r"^(sub-question\s*\d+\s*:|answer\s*:)\s*", "", text, flags=re.IGNORECASE)
    if norm(text).startswith(norm(subquestion)):
        text = text[len(subquestion):].lstrip(" :-")
    return text


REASONING_START = re.compile(r"(okay|ok|alright|hmm|wait|first|so|let me|let's|the user|i need)\b",
                             re.IGNORECASE)


def split_answer_reply(raw: str) -> tuple[str, str | None]:
    """
    'ANSWER: <text>\nMISSING: <gap>' -> (text, gap or None). Reasoning before
    the last ANSWER: is ignored. A reply without the labels is all answer.
    """
    text = strip_reasoning(raw)
    starts = [m.end() for m in re.finditer(r"ANSWER\s*:", text, re.IGNORECASE)]
    if starts:
        text = text[starts[-1]:]
    parts = re.split(r"\bMISSING\s*:", text, maxsplit=1, flags=re.IGNORECASE)
    rest = parts[1].strip() if len(parts) > 1 else ""
    missing = rest.splitlines()[0].strip(" .*") if rest else ""
    # Without the MISSING: label, the model sometimes ends with a bare "None"
    # line (run "final": "... [menu_food.txt].\n\nNone"). That is the empty
    # MISSING value, not part of the answer.
    answer_lines = parts[0].strip().splitlines()
    if len(answer_lines) > 1 and answer_lines[-1].strip(" .*").lower() in NO_GAP_WORDS:
        answer_lines = answer_lines[:-1]
    return "\n".join(answer_lines).strip(), (None if missing.lower() in NO_GAP_WORDS else missing)


def looks_like_reasoning(text: str) -> bool:
    """An answer reply that is really the model thinking aloud ("Okay, let's see...")."""
    return bool(REASONING_START.match(text)) or len(text) > 500


async def answer_subquestion(llm: ChatFn, sq: SubQuestion) -> dict[str, Any]:
    """
    The answer line for one sub-question.

    - no evidence -> "not in the café documents", WITHOUT an LLM call and
      without any citation (in run 2 the model wrote "Yes [faq.txt]" for a
      sub-question that was never searched)
    - otherwise one small LLM call with only this sub-question's passages:
      1-2 sentences, or NOT_FOUND
    - citations of files that are not among those passages are dropped; if no
      citation is left, the passages' files are appended (and recorded)
    """
    record: dict[str, Any] = {"number": sq["number"], "llm_called": False, "raw": "",
                              "parse": "-", "found": False, "line": "", "dropped_citations": [],
                              "citation_appended": False, "evidence_files": [], "missing": None}
    if not sq["evidence"]:
        return record

    shown = sorted(sq["evidence"], key=lambda e: e["distance"])[:MAX_EVIDENCE_PER_SUBQ]
    allowed = {e["source"] for e in shown}
    record["evidence_files"] = sorted(allowed)
    record["llm_called"] = True
    user = f"Question: {sq['text']}\n\nText:\n{passage_block(shown)}"
    raw = await helper_call(llm, ANSWER_SYSTEM_PROMPT, user)
    text, missing = split_answer_reply(raw)
    text = clean_answer_text(text, sq["text"])
    record["parse"] = "ok"
    if looks_like_reasoning(text):
        retry = await helper_call(llm, ANSWER_STRICT_PROMPT, f"{user}\n{NO_THINK_SWITCH}")
        raw = f"{raw}\n--- retry ---\n{retry}"
        text, missing = split_answer_reply(retry)
        text = clean_answer_text(text, sq["text"])
        record["parse"] = "retry"
    if looks_like_reasoning(text):
        # Still no answer: quote the closest passage instead (it passed the
        # relevance check, so the quote is grounded).
        top = shown[0]
        text = f'The café documents say: "{preview(clean_passage(top["text"]), 200)}" [{top["source"]}]'
        missing = None
        record["parse"] = "fallback: quoted the closest passage"
    record["raw"] = raw

    # NOT_FOUND as the token, or as the whole reply ("not found." etc.). A
    # partial answer that merely contains "not found" in a sentence is kept.
    if not text or NOT_FOUND_REPLY in text or re.fullmatch(r"\W*not[_ ]found\W*", text, re.IGNORECASE):
        return record                          # the passages do not answer it

    text, kept, dropped = filter_citations(text, allowed)
    record["dropped_citations"] = dropped
    if not kept:
        text = f"{text} [{', '.join(sorted(allowed))}]"
        record["citation_appended"] = True
    # A partial answer: the missing part goes under "Not found" too, and the
    # confirmed sentence must admit the gap (so the two lines do not conflict).
    if missing and not admits_gap(text):
        text = f"{text} The documents do not mention {missing}."
    record["missing"] = missing
    record["found"] = True
    record["line"] = text
    return record


def build_answer(subqs: list[SubQuestion], lines: dict[int, dict[str, Any]]) -> str:
    """
    The final answer, put together in code. Each sub-question gets exactly one
    line, in exactly one section, so a fact cannot be both confirmed and missing.
    """
    confirmed, missing = [], []
    for sq in subqs:
        line = lines[sq["number"]]
        if line["found"]:
            confirmed.append(f"- {sq['text']}: {line['line']}")
            if line["missing"]:
                missing.append(f"- {sq['text']} (partly answered): {line['missing']}: {NOT_IN_DOCS_LINE}")
        elif sq["status"] == "unconfirmed" and sq["searches"] == 0:
            missing.append(f"- {sq['text']}: {NOT_IN_DOCS_LINE} (not searched before the step limit)")
        elif sq["status"] == "unconfirmed":
            missing.append(f"- {sq['text']}: {NOT_IN_DOCS_LINE} (searched {sq['searches']}x before "
                           "the step limit, nothing relevant)")
        else:
            missing.append(f"- {sq['text']}: {NOT_IN_DOCS_LINE}")
    return (f"{CONFIRMED_HEADING}\n" + ("\n".join(confirmed) or "- Nothing could be confirmed")
            + f"\n\n{MISSING_HEADING}\n" + ("\n".join(missing) or "- Nothing missing"))


async def synthesize(llm: ChatFn, subqs: list[SubQuestion]) -> dict[str, Any]:
    """
    Per sub-question answers, then the answer built in code, then the
    consistency check as a final assertion (it should never fire now; if it
    does, it is reported in the trace, not hidden).
    """
    lines = {sq["number"]: await answer_subquestion(llm, sq) for sq in subqs}

    # A NOT_FOUND reply means the evidence did not answer it after all.
    for sq in subqs:
        if sq["status"] == "answered" and not lines[sq["number"]]["found"]:
            sq["status"] = "missing"

    answer = build_answer(subqs, lines)
    answered = [sq["text"] for sq in subqs if lines[sq["number"]]["found"]]
    return {
        "answer": answer,
        "lines": list(lines.values()),
        "llm_calls": sum(1 for line in lines.values() if line["llm_called"]),
        "format_ok": has_answer_format(answer),
        "conflicts": find_conflicts(answer, answered),
    }


# =============================================================================
# Small helpers for the trace
# =============================================================================

def preview(text: str, n: int = 220) -> str:
    one = " ".join(str(text).split())
    return one if len(one) <= n else one[:n] + "..."


def say(text: str = "", indent: int = 4) -> None:
    for line in str(text).splitlines() or [""]:
        print(" " * indent + line)


STATUS_COLOR = {"ok": green, "empty": yellow, "repeated": yellow,
                "unknown_tool": red, "bad_args": red, "tool_error": red}
SUBQ_COLOR = {"answered": green, "open": yellow, "missing": red, "unconfirmed": red}


def subq_summary(subqs: list[SubQuestion], color: bool = True) -> str:
    parts = []
    for s in subqs:
        label = f"{s['number']}={s['status']}({s['searches']}x)"
        parts.append(SUBQ_COLOR.get(s["status"], dim)(label) if color else label)
    return "  ".join(parts)


# =============================================================================
# A tool call written as text
#
# qwen3:4b (run 4) often wrote 'I'll call search_cafe_docs with topic="menu"
# and query="food options"' in its Thought, but sent no tool call. The app
# reads that intent and runs it. It is still the LLM's choice: the app only
# reads what it wrote, checks it like any other call, and labels it in the trace.
# =============================================================================

# The topic names my Part B server accepts (VALID_TOPICS in part_b/mcp_server.py).
TOPIC_WORDS = {"menu", "allergens", "hours", "faq", "staff", "story"}

# "I'll ...", "Let me ...", "Now I ..." followed by a search or call: what comes
# after the LAST of these is what the model plans to do next.
INTENT = re.compile(r"\b(i'll|i will|i'm going to|let me|let's|now i|next,? i|need to|i should)\b"
                    r"(?=.{0,120}?\b(search|call)\w*)", re.IGNORECASE | re.DOTALL)


def own_text(content: str) -> str:
    """
    The model's own words: before "Status:", and before any copy of an app
    message (qwen3:4b sometimes repeats "[APP RECOVERY] ..." in its reply).
    """
    text = strip_reasoning(content)
    text = re.split(r"\[APP|\[App", text)[0]
    return re.split(r"\n?\s*Status:", text)[0]


def json_call_in(text: str, tools_by_name: dict[str, Any]) -> dict[str, Any] | None:
    """A JSON object in the text: {"name": ..., "arguments": {...}}, or search arguments {"query": ...}."""
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text, m.start())
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("name") in tools_by_name and isinstance(obj.get("arguments", {}), dict):
            return {"name": obj["name"], "arguments": obj.get("arguments", {})}
        if "query" in obj:
            return {"name": SEARCH_TOOL, "arguments": obj}
    return None


def phrase_call_in(text: str, tools_by_name: dict[str, Any]) -> dict[str, Any] | None:
    """
    'I'll call search_cafe_docs with topic="menu" and query="food options"'
    'I'll search for "food options" in the menu topic'
    -> {"name": "search_cafe_docs", "arguments": {"query": "food options", "topic": "menu"}}
    """
    # Quoted phrases in the whole text. An intent phrase inside a quote (the
    # sub-question '"... I should know about?"') is not the model's plan.
    quotes = [(m.start(), m.group(1)) for m in re.finditer(r"[\"“]([^\"”]{1,120})[\"”]", text)]
    spans = [(m.start(), m.end()) for m in re.finditer(r"[\"“][^\"”]{1,120}[\"”]", text)]
    intents = [m for m in INTENT.finditer(text) if not any(a < m.start() < b for a, b in spans)]
    if not intents:
        return None
    start = intents[-1].start()
    tail = text[start:]

    named = [n for n in tools_by_name if n in tail]
    name = max(named, key=tail.rfind) if named else (SEARCH_TOOL if re.search(r"\bsearch", tail, re.I) else None)
    if name is None:
        return None

    # name="value" / name: 'value' for each argument of that tool
    props = (tools_by_name[name].input_schema or {}).get("properties", {})
    args: dict[str, Any] = {}
    for prop in props:
        m = re.search(rf"\b{prop}\s*[=:]\s*[\"'“]([^\"'”]+)[\"'”]", tail) or \
            re.search(rf"\b{prop}\s*=\s*(\w+)", tail)
        if m:
            args[prop] = m.group(1)

    if name == SEARCH_TOOL:
        # No query="...": the first quoted phrase that is not a topic name
        quoted = [q for at, q in quotes if at >= start and len(q) >= 2 and q.lower() not in TOPIC_WORDS]
        if "query" not in args and quoted:
            args["query"] = quoted[0]
        topic = re.search(r"\b(\w+)\s+topic\b", tail, re.IGNORECASE)
        if "topic" not in args and topic and topic.group(1).lower() in TOPIC_WORDS:
            args["topic"] = topic.group(1).lower()
        if "topic" in args and str(args["topic"]).lower() not in TOPIC_WORDS:
            del args["topic"]
    return {"name": name, "arguments": args}


def parse_text_intent(content: str, tools_by_name: dict[str, Any]) -> dict[str, Any] | None:
    """
    A tool call the model wrote as text instead of calling it, or None.

    Only a call that passes the same validate_arguments() check as a real
    call is returned. So 'I'll search the menu topic' (no query) gives None,
    and the finish gate (and APP RECOVERY) handles that step as before.
    """
    text = own_text(content)
    for call in (json_call_in(text, tools_by_name), phrase_call_in(text, tools_by_name)):
        if call is None:
            continue
        schema = tools_by_name[call["name"]].input_schema or {}
        clean, _errors = validate_arguments(call["arguments"], schema)
        if clean is not None:
            return {"name": call["name"], "arguments": call["arguments"]}
    return None


# =============================================================================
# The ReAct loop
# =============================================================================

def default_max_steps(n_subquestions: int) -> int:
    """MAX_STEPS for one question; 2 + 3 per sub-question (at most 12) for several."""
    if n_subquestions <= 1:
        return MAX_STEPS
    return min(MAX_STEPS_CAP, 2 + 3 * n_subquestions)


async def act_and_check(
    llm: ChatFn,
    session: Any,
    tools_by_name: dict[str, Any],
    subqs: list[SubQuestion],
    name: str,
    raw_args: Any,
    seen_calls: dict[str, int],
    step: int,
    for_subq: SubQuestion | None = None,
) -> tuple[CallOutcome, SubQuestion | None, dict[str, Any] | None, str]:
    """
    ACT + CHECK for one tool call (the LLM's, or the app's recovery search).

    Runs the call, books it against a sub-question, and asks the YES/NO
    relevance check. Only a YES turns the passages into evidence.

    Returns:
        (outcome, the sub-question it was booked against, the check, the
        observation text for the LLM with the check's note)
    """
    outcome = await execute_tool_call(session, tools_by_name, name, raw_args, seen_calls, step)

    sq: SubQuestion | None = None
    check: dict[str, Any] | None = None
    note = ""
    if (outcome["status"] in ("ok", "empty") and outcome["used_args"] is not None
            and outcome["tool"] in (SEARCH_TOOL, "get_document")):
        target = str(outcome["used_args"].get("query") or outcome["used_args"].get("name") or "")
        sq = for_subq or attribute_search(subqs, target)
        sq["searches"] += 1
        if outcome["status"] == "ok":
            sq["ok_results"] += 1
            passages = passages_of(outcome)
            result = await check_relevance(llm, sq["text"], passages)
            relevant = result["relevant"]
            check = {"subquestion": sq["number"], "relevant": relevant, "parse": result["parse"],
                     "reply": preview(result["reply"], 300),
                     "retry_reply": None if result["retry_reply"] is None else preview(result["retry_reply"], 300)}
            if relevant:
                sq["relevant"] += 1
                add_evidence(sq, passages)
                if sq["status"] == "open":
                    sq["status"] = "answered"
                note = (f"[App check] Relevance check: YES, this helps answer sub-question {sq['number']}. "
                        "Its passages were kept as evidence.")
            else:
                sq["rejected"] += [p["chunk_id"] for p in passages if p["chunk_id"] not in sq["rejected"]]
                note = (f"[App check] Relevance check: NO, this does NOT answer sub-question {sq['number']} "
                        f"({sq['text']}). It is still open: search again with different words, "
                        "another topic, or no topic.")

    observation = outcome["observation"] + (f"\n\n{note}" if note else "")
    return outcome, sq, check, observation


def call_record(outcome: CallOutcome, check: dict[str, Any] | None, by: str,
                parsed_from_text: bool = False) -> dict[str, Any]:
    """What the trace keeps about one tool call."""
    return {
        "by": by,   # "llm", or "app" for APP RECOVERY
        "parsed_from_text": parsed_from_text,   # the LLM wrote the call as text, the app read it
        "tool": outcome["tool"], "args": outcome["args"], "status": outcome["status"],
        "relevant": None if check is None else check["relevant"],
        "relevance_reply": None if check is None else check["reply"],
        "relevance_parse": None if check is None else check["parse"],
        "relevance_retry_reply": None if check is None else check["retry_reply"],
        "top_k_clamped_from": outcome["top_k_clamped_from"], "sources": outcome["sources"],
        "observation_preview": preview(outcome["observation"], 400),
    }


def print_call(outcome: CallOutcome, sq: SubQuestion | None, check: dict[str, Any] | None, label: str) -> None:
    """The coloured lines for one tool call."""
    color = STATUS_COLOR.get(outcome["status"], dim)
    say(f"{label}  {bold(outcome['tool'])}({json.dumps(outcome['args'], ensure_ascii=False)})"
        + (f"  for sub-question {sq['number']}" if sq else ""))
    if outcome["top_k_clamped_from"] is not None:
        say(yellow(f"safeguard: top_k raised from {outcome['top_k_clamped_from']} to {MIN_TOP_K}"))
    say(f"result:   {color(outcome['status'].upper())}"
        + (f"  sources: {', '.join(outcome['sources'])}" if outcome["sources"] else ""))
    say(dim(preview(outcome["observation"])), 14)
    if check is not None:
        verdict = green("YES (kept as evidence)") if check["relevant"] else red("NO (still open)")
        say(f"check:    relevant to sub-question {check['subquestion']}? {verdict}")
        if check["parse"] != "ok":
            say(yellow(f"helper:   relevance reply unparseable ({preview(check['reply'], 80)}), "
                       f"decided by: {check['parse']}"))


async def run_agent(
    question: str,
    llm: ChatFn,
    session: Any,
    tools: list[Any],
    max_steps: int | None = None,
    think: bool = True,
    verbose: bool = True,
    injected_replies: list[LLMReply] | None = None,
    model: str = MODEL,
) -> dict[str, Any]:
    """
    Answer one question with plan -> ReAct loop -> synthesis.

    Args:
        question: the user's question
        llm: the chat function (Ollama, or a fake in the tests)
        session: an MCP ClientSession (or a fake with an async call_tool())
        tools: the MCP Tool objects from session.list_tools()
        max_steps: maximum number of decisions before the safe stop. None:
            default_max_steps() for the number of sub-questions
        think: let qwen3 think before each decision (never for the plan,
            the relevance check or the synthesis)
        verbose: print the coloured trace
        injected_replies: scripted decision replies used for the first steps
            instead of asking the LLM (the --demo error case uses this)
        model: the model name, for the trace

    Returns:
        The run record: answer, stop_reason, plan, sub-questions, steps (the
        trace), synthesis details and history.
    """
    ollama_tools = mcp_tools_to_ollama_format(tools)    # schemas from tools/list
    tools_by_name = {t.name: t for t in tools}
    injected = list(injected_replies or [])

    if verbose:
        print(bold(blue(f"\nQUESTION: {question}")))
        say(dim(f"tools from tools/list: {', '.join(tools_by_name)}   model: {model}   think: {think}"), 0)

    # --- PLAN -----------------------------------------------------------------
    plan, plan_raw, plan_parse = await make_plan(llm, question)
    subqs: list[SubQuestion] = [
        {"number": i, "text": text, "status": "open", "searches": 0, "ok_results": 0,
         "relevant": 0, "evidence": [], "rejected": []}
        for i, text in enumerate(plan, start=1)
    ]
    if verbose:
        print(magenta(bold("\n── PLAN " + "─" * 56)))
        for sq in subqs:
            say(f"{sq['number']}. {sq['text']}")
        say(dim(f"({count_asks(question)} ask(s) found; {preview(plan_raw, 100)})"))
        if plan_parse not in ("ok", "single ask"):
            say(yellow(f"helper:   planner reply unparseable, used: {plan_parse}"))
    max_steps_source = "given"
    if max_steps is None:
        max_steps, max_steps_source = default_max_steps(len(subqs)), "default for the plan"
    if verbose:
        say(dim(f"max steps: {max_steps} ({max_steps_source})"))

    # The full history, kept across every step.
    numbered = "\n".join(f"{sq['number']}. {sq['text']}" for sq in subqs)
    history: list[dict[str, Any]] = [
        {"role": "system", "content": DECISION_SYSTEM_PROMPT},
        {"role": "user", "content": f"Question: {question}\n\nSub-questions:\n{numbered}"},
    ]
    steps: list[dict[str, Any]] = []
    seen_calls: dict[str, int] = {}
    stop_reason = "max_steps"
    blocked_in_a_row = 0

    step = 0
    while step < max_steps:
        step += 1

        # --- REASON / DECIDE --------------------------------------------------
        # The LLM sees the whole history (every earlier observation and app
        # note) and the tool schemas. It writes Thought + Status, then calls
        # one tool, or none when it is done.
        is_injected = bool(injected)
        reply = injected.pop(0) if injected else await llm(history, ollama_tools, think)
        content = reply.get("content", "") or ""
        thought = parse_thought(content)
        reported = parse_status(content)
        rejected = apply_status(subqs, reported)

        record: dict[str, Any] = {
            "step": step, "injected": is_injected,
            "thought": thought or ("(no Thought line)" if not is_injected else "(injected)"),
            "status_reported": reported, "status_rejected": rejected,
            "thinking": preview(reply.get("thinking", ""), 600),
            "content": content, "calls": [], "skipped_calls": [], "subquestion": None,
        }

        if verbose:
            tag = yellow(" (injected for the demo)") if is_injected else ""
            print(cyan(bold(f"\n── step {step}/{max_steps} " + "─" * 44)) + tag)
            say(f"{bold('THOUGHT')}  {record['thought']}")
            if think and record["thinking"]:
                say(dim(f"thinking: {preview(record['thinking'], 300)}"))
            for note in rejected:
                say(yellow(f"status not accepted: {note}"))

        # No tool call, but one written in the text ('I'll call search_cafe_docs
        # with query="..."'): read it, and run it like a real call below.
        parsed_from_text = False
        if not reply["tool_calls"]:
            parsed = parse_text_intent(content, tools_by_name)
            if parsed:
                reply = {**reply, "tool_calls": [parsed]}
                parsed_from_text = True

        # No tool call: the model wants to finish.
        if not reply["tool_calls"]:
            explicit_open = {n for n, s in reported.items() if s == "open"}
            blockers = finish_blockers(subqs, explicit_open)
            steps_left = max_steps - step

            if blockers and steps_left >= 2:
                # Not yet: an open sub-question has had fewer than 2 searches.
                # The refusal is a USER message naming that sub-question and a
                # concrete query to run.
                blocked_in_a_row += 1
                target = blockers[0]
                suggestion = suggest_query(target, question, seen_calls)
                others = "; ".join(f"{s['number']}. {s['text']}" for s in blockers[1:])
                note = (f"[App note] You cannot finish yet. Sub-question {target['number']} "
                        f"\"{target['text']}\" is still open (searched {target['searches']}x). "
                        f"Call {SEARCH_TOOL} now, for example with "
                        f"{json.dumps(suggestion, ensure_ascii=False)}. "
                        f"A sub-question counts as missing after {MIN_SEARCHES_BEFORE_MISSING} searches."
                        + (f" Also still open: {others}" if others else ""))
                history.append({"role": "assistant", "content": content})
                history.append({"role": "user", "content": note})
                record.update(decision="finish_blocked", app_note=note, subquestion=target["number"])

                if verbose:
                    say(f"decision: {yellow('FINISH (blocked)')}  ({blocked_in_a_row} in a row)")
                    say(dim(note), 14)

                if blocked_in_a_row >= BLOCKS_BEFORE_RECOVERY:
                    # APP RECOVERY: the model keeps trying to finish without
                    # searching, so OUR code runs the suggested search itself.
                    # The LLM did not choose this call, and the trace says so.
                    blocked_in_a_row = 0
                    outcome, sq, check, observation = await act_and_check(
                        llm, session, tools_by_name, subqs, SEARCH_TOOL, suggestion,
                        seen_calls, step, for_subq=target)
                    note = open_note(subqs)
                    history.append({"role": "user", "content": (
                        f"[APP RECOVERY] You tried to finish {BLOCKS_BEFORE_RECOVERY} times while "
                        f"sub-question {target['number']} was open, so the app ran "
                        f"{SEARCH_TOOL}({json.dumps(suggestion, ensure_ascii=False)}) for it. Result:\n\n"
                        f"{observation}\n\n{note}")})
                    record.update(decision="app_recovery", app_note=note)
                    record["calls"].append(call_record(outcome, check, by="app"))
                    if verbose:
                        print(yellow(bold("    APP RECOVERY")) + dim("  (our code runs the search, not the LLM)"))
                        print_call(outcome, sq, check, f"app call: {magenta('TOOL CALL')}")
                        say(f"plan:     {subq_summary(subqs)}")

                record["next"] = f"finish refused, back to the LLM -> step {step + 1}"
                steps.append(record)
                if verbose:
                    say(f"next:     {record['next']}")
                continue

            stop_reason = "final_answer"
            history.append({"role": "assistant", "content": content})
            record.update(decision="finish", next="final synthesis")
            steps.append(record)
            if verbose:
                say(f"decision: {green('FINISH')}  ->  final synthesis")
            break

        # --- ACT --------------------------------------------------------------
        # ONE tool call per step: only the first runs, so the next decision is
        # made after seeing its result. The history records just that call.
        blocked_in_a_row = 0
        record["decision"] = "tool_call (parsed from text)" if parsed_from_text else "tool_call"
        call, skipped = reply["tool_calls"][0], reply["tool_calls"][1:]
        history.append({
            "role": "assistant",
            "content": content,
            "tool_calls": [{"function": {
                "name": call["name"],
                # Ollama needs an object here; a malformed string is kept out
                # of the history (the observation quotes it instead).
                "arguments": call["arguments"] if isinstance(call["arguments"], Mapping) else {},
            }}],
        })

        # Run it, book it against its sub-question, and check its relevance.
        outcome, sq, check, observation = await act_and_check(
            llm, session, tools_by_name, subqs, call["name"], call["arguments"], seen_calls, step)

        # --- OBSERVE ----------------------------------------------------------
        # The result (or error) goes back as a role "tool" message, followed by
        # the relevance check, a note on skipped calls and on what is still open.
        if parsed_from_text:
            observation += ("\n\n[App note] Your reply had no tool call, but your text described this one, "
                            "so the app ran it as you wrote it. Next time, call the tool directly.")
        if skipped:
            listed = ", ".join(f"{c['name']}({json.dumps(c['arguments'], ensure_ascii=False)})" for c in skipped)
            observation += (f"\n\n[App note] Only one tool call runs per step. Skipped: {listed}. "
                            "Call them in the next steps if they are still needed.")
        note = open_note(subqs)
        observation += "\n\n" + note
        history.append({"role": "tool", "tool_name": outcome["tool"], "content": observation})

        record["subquestion"] = sq["number"] if sq else None
        record["app_note"] = note
        record["skipped_calls"] = [{"tool": c["name"], "args": c["arguments"]} for c in skipped]
        record["calls"].append(call_record(outcome, check, by="llm", parsed_from_text=parsed_from_text))
        record["next"] = (f"observation sent back to the LLM -> step {step + 1}"
                          if step < max_steps else "step limit reached -> safe stop")
        steps.append(record)

        if verbose:
            label = "TOOL CALL (parsed from text)" if parsed_from_text else "TOOL CALL"
            print_call(outcome, sq, check, f"decision: {magenta(label)}")
            if skipped:
                say(yellow(f"skipped {len(skipped)} more call(s): only one tool call per step"))
            say(f"plan:     {subq_summary(subqs)}")
            say(f"next:     {record['next']}")

    # --- SAFE STOP ------------------------------------------------------------
    if stop_reason == "max_steps" and verbose:
        print(yellow(bold(f"\n── safe stop after {max_steps} steps ") + "─" * 30))
    close_open(subqs)

    # --- FINAL SYNTHESIS --------------------------------------------------------
    # Per sub-question, in code: no evidence -> no LLM call; otherwise one small
    # call with only that sub-question's passages. This also covers the safe
    # stop: unfinished sub-questions arrive as unconfirmed.
    synthesis = await synthesize(llm, subqs)
    answer = synthesis["answer"]
    history.append({"role": "assistant", "content": answer})

    sources = sorted({s for st in steps for c in st["calls"] for s in c["sources"]})
    tool_calls = sum(len(s["calls"]) for s in steps)
    app_calls = sum(1 for s in steps for c in s["calls"] if c["by"] == "app")
    if verbose:
        print(green(bold("\n── FINAL SYNTHESIS " + "─" * 45)))
        say(f"plan:     {subq_summary(subqs)}")
        for line in synthesis["lines"]:
            if line["dropped_citations"]:
                say(yellow(f"sub-question {line['number']}: dropped citations "
                           f"{', '.join(line['dropped_citations'])} (not in its evidence)"))
            if line["citation_appended"]:
                say(yellow(f"sub-question {line['number']}: no citation from the model, the app added "
                           f"[{', '.join(line['evidence_files'])}]"))
        for line in synthesis["lines"]:
            if line["parse"] not in ("ok", "-"):
                say(yellow(f"helper:   answer for sub-question {line['number']} was reasoning, "
                           f"used: {line['parse']}"))
        if synthesis["conflicts"] or not synthesis["format_ok"]:
            say(red(f"consistency check FAILED: {'; '.join(synthesis['conflicts']) or 'bad format'}"))
        else:
            say(dim("consistency check: ok"))
        print()
        say(answer)
        say(dim(f"\nstop reason: {stop_reason}   steps: {len(steps)}   tool calls: {tool_calls} "
                f"({app_calls} by APP RECOVERY)   synthesis LLM calls: {synthesis['llm_calls']}   "
                f"sources: {', '.join(sources) or '-'}"))

    return {
        "question": question,
        "model": model,
        "think": think,
        "max_steps": max_steps,
        "asks": count_asks(question),
        "plan": plan,
        "plan_raw": preview(plan_raw, 500),
        "plan_parse": plan_parse,
        "helper_issues": helper_issues(plan_parse, plan_raw, steps, synthesis["lines"]),
        "subquestions": [
            {**{k: v for k, v in sq.items() if k != "evidence"},
             "evidence": [f"{e['chunk_id']} ({e['distance']:.3f})" for e in sq["evidence"]]}
            for sq in subqs
        ],
        "steps_used": len(steps),
        "stop_reason": stop_reason,
        "tool_calls_total": tool_calls,
        "app_recovery_calls": app_calls,
        "sources": sources,
        "synthesis": {k: v for k, v in synthesis.items() if k != "answer"},
        "answer": answer,
        "steps": steps,
        "history": [
            {k: (preview(v, 1500) if k == "content" else v) for k, v in m.items()} for m in history
        ],
    }


def helper_issues(plan_parse: str, plan_raw: str, steps: list[dict[str, Any]],
                  lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every helper reply (plan, relevance, answer) that needed a retry or a fallback."""
    issues = []
    if plan_parse not in ("ok", "single ask"):
        issues.append({"helper": "planner", "where": "plan", "used": plan_parse,
                       "reply": preview(plan_raw, 200)})
    for s in steps:
        for c in s["calls"]:
            if c["relevance_parse"] not in (None, "ok"):
                issues.append({"helper": "relevance check", "where": f"step {s['step']}",
                               "used": c["relevance_parse"], "reply": preview(c["relevance_reply"], 200)})
    for line in lines:
        if line["parse"] not in ("ok", "-"):
            issues.append({"helper": "answer", "where": f"sub-question {line['number']}",
                           "used": line["parse"], "reply": preview(line["raw"], 200)})
    return issues


# =============================================================================
# Saving traces
# =============================================================================

def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:40] or "run"


def trace_markdown(run: dict[str, Any]) -> str:
    """A readable page for one run."""
    def cell(v: Any) -> str:
        return " ".join(str(v).split()).replace("|", "\\|")

    lines = [
        f"# Part D: ReAct trace: {run['name']}", "",
        f"- Question: **{run['question']}**",
        f"- Model: `{run['model']}`, think={run['think']}, max steps={run['max_steps']}",
        f"- Stop reason: `{run['stop_reason']}` after {run['steps_used']} step(s), "
        f"{run['tool_calls_total']} tool call(s), {run['app_recovery_calls']} of them by APP RECOVERY",
        f"- Sources: {', '.join(run['sources']) or '-'}",
        f"- Helper replies (plan, relevance, answer): "
        + (f"{len(run['helper_issues'])} needed a retry or fallback (see below)"
           if run["helper_issues"] else "all parsed"),
        f"- Consistency check: "
        + ("ok" if run["synthesis"]["format_ok"] and not run["synthesis"]["conflicts"]
           else f"FAILED: {'; '.join(run['synthesis']['conflicts']) or 'bad format'}"),
        "", "## Plan", "",
        f"{run['asks']} ask(s) found in the question. Planner reply parsed: **{run['plan_parse']}**. "
        f"Reply: {cell(run['plan_raw'])}", "",
        "| # | Sub-question | Final status | Searches | Relevant results | Evidence | Rejected by the check |",
        "|---|---|---|---|---|---|---|",
    ]
    for sq in run["subquestions"]:
        lines.append("| " + " | ".join(cell(x) for x in [
            sq["number"], sq["text"], sq["status"], sq["searches"], sq["relevant"],
            ", ".join(sq["evidence"]) or "-", ", ".join(sq["rejected"]) or "-",
        ]) + " |")

    lines += ["", "## Steps", "",
              "| Step | Thought | Decision | Tool | Arguments | For sub-q | Result | Relevant? | Observation (preview) | Next |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for s in run["steps"]:
        decision = s["decision"] + (" (injected)" if s["injected"] else "")
        if s["skipped_calls"]:
            decision += f" (+{len(s['skipped_calls'])} skipped)"
        c = s["calls"][0] if s["calls"] else None
        tool = ("APP RECOVERY: " if c and c["by"] == "app" else "") + (c["tool"] if c else "-")
        relevant = "-" if not c or c["relevant"] is None else ("YES" if c["relevant"] else "NO")
        if c and c["relevance_parse"] not in (None, "ok"):
            relevant += f" ({c['relevance_parse']})"
        lines.append("| " + " | ".join(cell(x) for x in [
            s["step"], s["thought"], decision, tool,
            json.dumps(c["args"], ensure_ascii=False) if c else "-",
            s["subquestion"] or "-",
            c["status"] if c else "-",
            relevant,
            c["observation_preview"] if c else preview(s.get("app_note", ""), 200) or "-",
            s["next"],
        ]) + " |")

    lines += ["", "## Synthesis (per sub-question)", "",
              "| # | LLM called | Evidence files | Model reply | Parsed | Missing part | Dropped citations | Citation added by app |",
              "|---|---|---|---|---|---|---|---|"]
    for line in run["synthesis"]["lines"]:
        lines.append("| " + " | ".join(cell(x) for x in [
            line["number"], "yes" if line["llm_called"] else "no (no evidence)",
            ", ".join(line["evidence_files"]) or "-", preview(line["raw"], 200) or "-", line["parse"],
            line["missing"] or "-",
            ", ".join(line["dropped_citations"]) or "-", "yes" if line["citation_appended"] else "no",
        ]) + " |")

    if run["helper_issues"]:
        lines += ["", "## Helper replies that could not be parsed", "",
                  "| Helper | Where | Used instead | Reply (preview) |", "|---|---|---|---|"]
        for h in run["helper_issues"]:
            lines.append("| " + " | ".join(cell(x) for x in [h["helper"], h["where"], h["used"], h["reply"]]) + " |")

    lines += ["", "## Final answer", "", run["answer"], ""]
    return "\n".join(lines)


def save_trace(run: dict[str, Any], name: str) -> None:
    """Write part_d_trace_<name>.json and .md."""
    run = {"name": name, "created_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), **run}
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    base = RESULTS_DIR / f"part_d_trace_{name}"
    base.with_suffix(".json").write_text(json.dumps(run, indent=2, ensure_ascii=False), encoding="utf-8")
    base.with_suffix(".md").write_text(trace_markdown(run), encoding="utf-8")
    print(dim(f"\nSaved {base}.json and {base}.md"))


# =============================================================================
# Command line
# =============================================================================

CHALLENGE = ("I'm planning to visit the café with my cat. Can I sit outside, what food options "
             "are available, and are there any allergy considerations I should know about?")
SIMPLE = "What time do you open on Sunday?"
ERROR_CASE = "How much is a flat white?"

# Two bad calls injected before the real LLM takes over: an unknown tool, then
# a known tool with a missing argument and a wrongly typed one.
ERROR_INJECTIONS: list[LLMReply] = [
    {"content": "", "thinking": "",
     "tool_calls": [{"name": "search_menu", "arguments": {"query": "flat white price"}}]},
    {"content": "", "thinking": "",
     "tool_calls": [{"name": SEARCH_TOOL, "arguments": {"top_k": "lots"}}]},
]


def run_suffix(args: argparse.Namespace) -> str:
    """Trace-name suffix, so runs with another model or without thinking do not overwrite each other."""
    suffix = "" if args.model == MODEL else f"_{slug(args.model)}"
    return suffix + ("" if args.think else "_nothink")


async def main_async(args: argparse.Namespace) -> None:
    llm = make_ollama_chat(model=args.model)
    async with open_session() as (session, tools, _ollama_tools):
        if args.demo:
            # max steps None = default_max_steps(): 11 for the 3-part challenge
            demos: list[tuple[str, str, int | None, list[LLMReply] | None]] = [
                ("challenge", CHALLENGE, args.max_steps, None),
                ("simple", SIMPLE, args.max_steps, None),
                ("error_recovery", ERROR_CASE, args.max_steps, ERROR_INJECTIONS),
            ]
            for name, question, max_steps, injections in demos:
                print(bold(cyan("\n" + "═" * 72 + f"\n  DEMO: {name}\n" + "═" * 72)))
                run = await run_agent(question, llm, session, tools, max_steps, args.think,
                                      injected_replies=injections, model=args.model)
                save_trace(run, name + run_suffix(args))
            return

        run = await run_agent(args.question, llm, session, tools, args.max_steps, args.think,
                              model=args.model)
        save_trace(run, args.name or slug(args.question) + run_suffix(args))


def main() -> None:
    parser = argparse.ArgumentParser(description="Hand-written ReAct agent over the Part B MCP server")
    parser.add_argument("question", nargs="?", help="the question to answer")
    parser.add_argument("--demo", action="store_true", help="run the three demo cases")
    parser.add_argument("--max-steps", type=int, default=None,
                        help=f"step limit (default: {MAX_STEPS} for one question; for several, "
                             f"2 + 3 per sub-question, at most {MAX_STEPS_CAP})")
    parser.add_argument("--think", action=argparse.BooleanOptionalAction, default=True,
                        help="qwen3 thinking for the decision steps (default: on; --no-think turns it off)")
    parser.add_argument("--model", default=MODEL, help="Ollama model (default: OLLAMA_MODEL, %(default)s)")
    parser.add_argument("--name", help="trace name (default: made from the question)")
    args = parser.parse_args()

    if not args.demo and not args.question:
        parser.error("give a question, or use --demo")
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
