"""
Tests for the Part D ReAct agent, with a fake LLM and a fake MCP session.

No Ollama, no MCP server and no embedding model are needed.

    docker compose exec app uv run pytest assignment/tests -v

The fake LLM answers the four kinds of call the agent makes, told apart by
their system prompt: the plan, the relevance check (YES/NO), the answer for
one sub-question (each also with its stricter retry prompt), and the
decisions (scripted, in order).
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

# Make assignment/part_d importable (react_agent itself adds part_c).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "part_d"))

from react_agent import (  # noqa: E402
    ANSWER_STRICT_PROMPT, ANSWER_SYSTEM_PROMPT, CONFIRMED_HEADING, MAX_STEPS, MISSING_HEADING,
    PLAN_STRICT_PROMPT, PLAN_SYSTEM_PROMPT, RELEVANCE_STRICT_PROMPT, RELEVANCE_SYSTEM_PROMPT,
    ask_clauses, count_asks, default_max_steps, filter_citations, find_conflicts, parse_plan,
    parse_status, parse_text_intent, parse_yes_no, run_agent, split_answer_reply,
    strip_reasoning, trace_markdown, validate_arguments,
)

# =============================================================================
# Fakes
# =============================================================================

# The same shapes my server publishes in tools/list.
TOOLS = [
    SimpleNamespace(
        name="search_cafe_docs",
        description="Search the cafe documents.",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "top_k": {"type": "integer", "default": 3},
                "topic": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
            },
            "required": ["query"],
        },
    ),
    SimpleNamespace(
        name="list_topics",
        description="List the topics.",
        input_schema={"type": "object", "properties": {}},
    ),
]

DOG = "Can I bring my dog?"
TWO = "Can I bring my dog, and what food do you have?"     # two asks
TWO_PLAN = ["Can I bring my dog?", "What food do you have?"]

# Same layout as my server's output, including the chunk's own header line.
DOG_RESULT = (
    "[1] source: faq.txt | section: ANIMALS | chunk_id: faq.txt#05 | distance: 0.120\n"
    "The Wandering Kettle - Questions We Get Asked > ANIMALS\n"
    "Dogs are welcome on the small terrace at the top of the stairs."
)
EMPTY = "No matching passages were found."
DOG_ANSWER = "Dogs are welcome on the small terrace [faq.txt]."
DOG_FINAL = f"{CONFIRMED_HEADING}\n- {DOG}: {DOG_ANSWER}\n\n{MISSING_HEADING}\n- Nothing missing"


def reply(content: str = "", calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"content": content, "thinking": "", "tool_calls": calls or []}


def search(query: str, status: str = "1=open", **extra: Any) -> dict[str, Any]:
    """A decision: Thought + Status, then one search_cafe_docs call."""
    return reply(f"Thought: search for {query}\nStatus: {status}",
                 [{"name": "search_cafe_docs", "arguments": {"query": query, **extra}}])


def tool_call(name: str, arguments: Any) -> dict[str, Any]:
    """A decision with a raw tool call and no Thought."""
    return reply("", [{"name": name, "arguments": arguments}])


def finish(status: str = "1=answered") -> dict[str, Any]:
    """A decision with no tool call: the model wants to finish."""
    return reply(f"Thought: everything is covered\nStatus: {status}")


def take(replies: list[str]) -> str:
    """Pop the next scripted reply; the last one repeats."""
    return replies.pop(0) if len(replies) > 1 else replies[0]


class FakeLLM:
    """Plan, relevance and answer replies are scripted per kind; decisions are popped in order."""

    def __init__(self, decisions: list[dict[str, Any]], plan: list[str] | str = (DOG,),
                 relevance: list[str] | None = None, answers: list[str] | None = None) -> None:
        """plan: the sub-questions, or one raw reply (str) used for every plan call."""
        self.decisions = list(decisions)
        self.plan = [plan if isinstance(plan, str) else json.dumps(list(plan))]
        self.relevance = list(relevance or ["YES"])
        self.answers = list(answers or [DOG_ANSWER])
        self.calls: dict[str, list[dict[str, Any]]] = {"plan": [], "relevance": [], "answer": [], "decision": []}

    async def __call__(self, messages: list[dict[str, Any]], tools: Any, think: bool) -> dict[str, Any]:
        system = messages[0]["content"]
        strict = system in (PLAN_STRICT_PROMPT, RELEVANCE_STRICT_PROMPT, ANSWER_STRICT_PROMPT)
        snapshot = {"messages": [dict(m) for m in messages], "tools": tools, "think": think, "strict": strict}
        if system in (PLAN_SYSTEM_PROMPT, PLAN_STRICT_PROMPT):
            self.calls["plan"].append(snapshot)
            return reply(take(self.plan))
        if system in (RELEVANCE_SYSTEM_PROMPT, RELEVANCE_STRICT_PROMPT):
            self.calls["relevance"].append(snapshot)
            return reply(take(self.relevance))
        if system in (ANSWER_SYSTEM_PROMPT, ANSWER_STRICT_PROMPT):
            self.calls["answer"].append(snapshot)
            return reply(take(self.answers))
        self.calls["decision"].append(snapshot)
        return self.decisions.pop(0)


class FakeSession:
    """Stands in for ClientSession: returns the texts in order (the last one repeats), or raises."""

    def __init__(self, texts: list[str] | str = DOG_RESULT, fail_times: int = 0,
                 error: Exception | None = None) -> None:
        self.texts = [texts] if isinstance(texts, str) else list(texts)
        self.fail_times = fail_times
        self.error = error or RuntimeError("database is down")
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise self.error
        text = take(self.texts)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], is_error=False)


def statuses(run: dict[str, Any]) -> list[str]:
    return [c["status"] for s in run["steps"] for c in s["calls"]]


def decisions(run: dict[str, Any]) -> list[str]:
    return [s["decision"] for s in run["steps"]]


def tool_messages(run: dict[str, Any]) -> list[str]:
    """The role "tool" messages in the saved history."""
    return [m["content"] for m in run["history"] if m["role"] == "tool"]


def user_messages(run: dict[str, Any]) -> list[str]:
    return [m["content"] for m in run["history"] if m["role"] == "user"]


# =============================================================================
# The loop
# =============================================================================

async def test_stops_once_the_answer_is_found() -> None:
    # 1. One sub-question, one search, then finish
    llm = FakeLLM([search("dogs"), finish()])
    session = FakeSession()

    # 2. Run
    run = await run_agent(DOG, llm, session, TOOLS, verbose=False)

    # 3. Two steps, one tool call, answer built from the sub-question's evidence
    assert run["stop_reason"] == "final_answer"
    assert decisions(run) == ["tool_call", "finish"]
    assert len(session.calls) == 1
    assert run["subquestions"][0]["status"] == "answered"
    assert run["answer"] == DOG_FINAL
    assert run["steps"][0]["thought"] == "search for dogs"


async def test_finishing_before_searching_is_blocked() -> None:
    llm = FakeLLM([finish(""), search("dogs"), finish()])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)

    assert decisions(run) == ["finish_blocked", "tool_call", "finish"]
    assert "You cannot finish yet" in run["steps"][0]["app_note"]


async def test_blocked_finish_is_a_user_message_naming_the_sub_question_and_a_query() -> None:
    llm = FakeLLM([finish(""), search("dogs"), finish()])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)

    block = user_messages(run)[1]          # [0] is the question itself
    assert f'Sub-question 1 "{DOG}" is still open' in block
    assert f'{{"query": "{DOG}"}}' in block          # the sub-question itself, not "bring dog"


async def test_two_blocks_in_a_row_trigger_app_recovery() -> None:
    # The model tries to finish twice without searching: the app runs the
    # suggested search itself, then the model may finish.
    llm = FakeLLM([finish(""), finish(""), finish()])
    session = FakeSession()

    run = await run_agent(DOG, llm, session, TOOLS, verbose=False)

    assert decisions(run) == ["finish_blocked", "app_recovery", "finish"]
    assert session.calls == [("search_cafe_docs", {"query": DOG})]
    assert run["steps"][1]["calls"][0]["by"] == "app"
    assert run["app_recovery_calls"] == 1
    assert any(m.startswith("[APP RECOVERY]") for m in user_messages(run))
    assert run["subquestions"][0]["status"] == "answered"


async def test_finishing_is_allowed_when_the_step_limit_is_near() -> None:
    llm = FakeLLM([finish("")])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, max_steps=2, verbose=False)

    assert decisions(run) == ["finish"]
    assert run["subquestions"][0]["status"] == "unconfirmed"


async def test_only_one_tool_call_runs_per_step() -> None:
    two_calls = reply("Thought: both\nStatus: 1=open, 2=open", [
        {"name": "search_cafe_docs", "arguments": {"query": "dogs"}},
        {"name": "search_cafe_docs", "arguments": {"query": "food"}},
    ])
    llm = FakeLLM([two_calls, search("food", "1=answered, 2=open"), finish("1=answered, 2=answered")],
                  plan=TWO_PLAN)
    session = FakeSession()

    run = await run_agent(TWO, llm, session, TOOLS, verbose=False)

    # Step 1 ran only "dogs"; "food" ran in step 2, after the model saw the dog result
    assert [c[1]["query"] for c in session.calls] == ["dogs", "food"]
    assert len(run["steps"][0]["skipped_calls"]) == 1
    assert "Skipped" in tool_messages(run)[0]
    # The history keeps only the call that ran
    step1_assistant = [m for m in run["history"] if m["role"] == "assistant"][0]
    assert len(step1_assistant["tool_calls"]) == 1


async def test_sequential_calls_are_booked_against_their_sub_questions() -> None:
    llm = FakeLLM([search("dogs"), search("food", "1=answered, 2=open"), finish("1=answered, 2=answered")],
                  plan=TWO_PLAN)

    run = await run_agent(TWO, llm, FakeSession(), TOOLS, verbose=False)

    assert [s["subquestion"] for s in run["steps"][:2]] == [1, 2]
    assert [sq["searches"] for sq in run["subquestions"]] == [1, 1]
    assert all(c["tools"] for c in llm.calls["decision"])             # tools offered on every decision
    assert all(c["tools"] is None for c in llm.calls["answer"])        # but not to the synthesis


async def test_thinking_is_on_for_decisions_only() -> None:
    llm = FakeLLM([search("dogs"), search("food", "1=answered, 2=open"), finish("1=answered, 2=answered")],
                  plan=TWO_PLAN)
    await run_agent(TWO, llm, FakeSession(), TOOLS, verbose=False)       # default think=True

    assert all(c["think"] for c in llm.calls["decision"])
    for kind in ("plan", "relevance", "answer"):
        assert llm.calls[kind] and not any(c["think"] for c in llm.calls[kind])


# =============================================================================
# Plan
# =============================================================================

def test_count_asks() -> None:
    assert count_asks("What time do you open on Sunday?") == 1
    assert count_asks("How much is a flat white?") == 1
    assert count_asks("Do you have oat or soy milk?") == 1
    assert count_asks("What time do you close on Friday, and do I have to climb stairs to get in?") == 2
    assert count_asks("I'm planning to visit the café with my cat. Can I sit outside, what food options "
                      "are available, and are there any allergy considerations I should know about?") == 3


async def test_a_single_ask_is_not_split() -> None:
    # Run 2: the planner split this into "Do you open on Sunday?" + the question
    q = "What time do you open on Sunday?"
    llm = FakeLLM([search("sunday opening"), finish()], plan=["Do you open on Sunday?", q])
    run = await run_agent(q, llm, FakeSession(), TOOLS, verbose=False)

    assert run["plan"] == [q]
    assert llm.calls["plan"] == []          # the planner was not even asked


async def test_the_plan_is_capped_at_the_number_of_asks() -> None:
    llm = FakeLLM([search("dogs"), search("food", "1=answered, 2=open"), finish("1=answered, 2=answered")],
                  plan=TWO_PLAN + ["Does a dog need a lead?", "Is there parking?"])
    run = await run_agent(TWO, llm, FakeSession(), TOOLS, verbose=False)
    assert run["plan"] == TWO_PLAN


def test_parse_plan() -> None:
    q = "Dog and food?"
    assert parse_plan('Sure: ["Dogs?", "Food?"]', q) == ["Dogs?", "Food?"]
    assert parse_plan('["Dogs?", "Food?", "Cats?"]', q, limit=2) == ["Dogs?", "Food?"]
    assert parse_plan("no json here", q) is None
    assert parse_plan("[]", q) is None
    dogs = ["Dogs q0", "Dogs q1", "Dogs q2", "Dogs q3", "Dogs q4", "Dogs q5"]
    assert parse_plan(json.dumps(dogs), q) == dogs[:4]


def test_parse_plan_ignores_reasoning_before_the_json() -> None:
    # qwen3:4b, run 3: the reply started with "Okay, let's tackle this problem..."
    q = TWO
    raw = ("Okay, let's tackle this problem. The user asks two things [maybe more]. "
           'First about the dog, then food.\n["Can I bring my dog?", "What food do you have?"]')
    assert parse_plan(raw, q) == TWO_PLAN
    # A <think> block (with a quoted prompt example in it) is removed first
    raw = '<think>Like the example ["Do you have vegan cake?"] ...</think>\n["Can I bring my dog?"]'
    assert parse_plan(raw, q) == ["Can I bring my dog?"]
    # A list that has nothing to do with the question (a copied example) is skipped
    assert parse_plan('Example: ["Do you have vegan cake?"] Answer: ' + json.dumps(TWO_PLAN), q) == TWO_PLAN


def test_ask_clauses() -> None:
    assert ask_clauses(TWO) == TWO_PLAN
    assert ask_clauses("Do you have oat or soy milk?") == ["Do you have oat or soy milk?"]
    assert ask_clauses("I'm coming with my cat. Can I sit outside, and what food is there?") == \
        ["Can I sit outside? (I'm coming with my cat)", "What food is there?"]


async def test_unparseable_plan_is_retried_then_split_in_code() -> None:
    llm = FakeLLM([search("dogs"), search("food", "1=answered, 2=open"), finish("1=answered, 2=answered")],
                  plan="Okay, let's tackle this problem. The user wants to know about dogs and food.")
    run = await run_agent(TWO, llm, FakeSession(), TOOLS, verbose=False)

    assert [c["strict"] for c in llm.calls["plan"]] == [False, True]      # one retry
    assert run["plan"] == TWO_PLAN                                         # split in code
    assert run["plan_parse"] == "fallback: split in code"
    assert run["helper_issues"][0]["helper"] == "planner"
    page = trace_markdown({"name": "t", **run})
    assert "Planner reply parsed: **fallback: split in code**" in page
    assert "## Helper replies that could not be parsed" in page


async def test_plan_retry_can_succeed() -> None:
    llm = FakeLLM([search("dogs"), search("food", "1=answered, 2=open"), finish("1=answered, 2=answered")])
    llm.plan = ["Okay, let me think about this question.", json.dumps(TWO_PLAN)]
    run = await run_agent(TWO, llm, FakeSession(), TOOLS, verbose=False)
    assert (run["plan"], run["plan_parse"]) == (TWO_PLAN, "retry")


async def test_app_note_lists_open_sub_questions() -> None:
    llm = FakeLLM([search("dogs"), search("food", "1=answered, 2=open"), finish("1=answered, 2=answered")],
                  plan=TWO_PLAN)
    run = await run_agent(TWO, llm, FakeSession(), TOOLS, verbose=False)

    note = tool_messages(run)[0]
    assert "Open sub-questions:" in note
    assert "2. What food do you have? (searched 0x)" in note


def test_parse_status() -> None:
    assert parse_status("Thought: x\nStatus: 1=answered, 2 = open, 3:missing") == \
        {1: "answered", 2: "open", 3: "missing"}
    assert parse_status("no status") == {}


async def test_missing_needs_two_searches_and_empty_results() -> None:
    llm = FakeLLM([search("concerts"), finish("1=missing"), search("live music"), finish("1=missing")])
    run = await run_agent("Do you host concerts?", llm, FakeSession(EMPTY), TOOLS, verbose=False)

    assert statuses(run) == ["empty", "empty"]
    assert decisions(run) == ["tool_call", "finish_blocked", "tool_call", "finish"]
    assert run["steps"][1]["status_rejected"]           # "missing" after 1 search was refused
    assert run["subquestions"][0]["status"] == "missing"
    assert "EMPTY RESULT" in tool_messages(run)[0]


async def test_answered_needs_a_result() -> None:
    # The model claims "answered" before any search returned passages
    llm = FakeLLM([finish("1=answered"), search("dogs"), finish()])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)
    assert run["steps"][0]["status_rejected"]
    assert decisions(run)[0] == "finish_blocked"


# =============================================================================
# The relevance check
# =============================================================================

async def test_an_irrelevant_result_keeps_the_sub_question_open() -> None:
    # Run 2: "can I sit outside" was "answered" with an unrelated chunk.
    # Now the check says NO, "answered" is refused, and the model must search again.
    llm = FakeLLM([search("parking"), finish("1=answered"), search("terrace"), finish()],
                  relevance=["NO", "YES"])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)

    assert decisions(run) == ["tool_call", "finish_blocked", "tool_call", "finish"]
    assert run["steps"][0]["calls"][0]["relevant"] is False
    assert "Relevance check: NO" in tool_messages(run)[0]
    assert "relevance check" in run["steps"][1]["status_rejected"][0]
    sq = run["subquestions"][0]
    assert (sq["status"], sq["searches"], sq["relevant"]) == ("answered", 2, 1)
    assert sq["rejected"] == ["faq.txt#05"]


async def test_two_irrelevant_results_mean_missing_without_an_answer_call() -> None:
    llm = FakeLLM([search("a"), search("b"), finish("1=missing")], relevance=["NO"])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)

    assert run["subquestions"][0]["status"] == "missing"
    assert llm.calls["answer"] == []                         # no evidence -> no LLM
    assert run["answer"] == (f"{CONFIRMED_HEADING}\n- Nothing could be confirmed\n\n"
                             f"{MISSING_HEADING}\n- {DOG}: not in the café documents")


def test_strip_reasoning() -> None:
    assert strip_reasoning("<think>\nhmm, no idea\n</think>\n\nYES") == "YES"
    assert strip_reasoning("reasoning without an opening tag...\n</think>\nNO") == "NO"
    assert strip_reasoning("plain answer") == "plain answer"


def test_parse_yes_no() -> None:
    # Plain verdicts
    assert parse_yes_no("YES") is True
    assert parse_yes_no("no.") is False
    assert parse_yes_no("ANSWER: YES") is True
    # qwen3:4b, run 3: reasoning first, with "no" in it, and the verdict last.
    # The old parser took the first YES/NO word, so this was a NO.
    thinking = ('First, the user asks: "How much is a flat white?" I need to check if the text '
                "directly answers this. There is no other price, but the line says $4.00.\n\nYES")
    assert parse_yes_no(thinking) is True
    assert parse_yes_no("The text is about parking. No, it does not mention seating.\nANSWER: NO") is False
    # <think> tags around reasoning
    assert parse_yes_no("<think>No... wait, the menu lists it. No doubt.</think>\nYES") is True
    # Unparseable: reasoning that stops without a verdict, or a long last line
    assert parse_yes_no("First, the user asks about Sunday. I need to check the text.") is None
    assert parse_yes_no("") is None
    assert parse_yes_no("YES or NO, it is hard to say") is None


async def test_unparseable_relevance_reply_is_retried() -> None:
    llm = FakeLLM([search("dogs"), finish()],
                  relevance=['First, the user asks: "Can I bring my dog?" I need to check the text.', "YES"])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)

    assert [c["strict"] for c in llm.calls["relevance"]] == [False, True]
    assert "/no_think" in llm.calls["relevance"][1]["messages"][1]["content"]
    call = run["steps"][0]["calls"][0]
    assert (call["relevant"], call["relevance_parse"]) == (True, "retry")
    assert run["subquestions"][0]["status"] == "answered"


async def test_unparseable_relevance_twice_falls_back_to_key_words() -> None:
    # Both replies are reasoning without a verdict. Key words of "Can I bring my
    # dog?" are {bring, dog}; the passage has "Dogs", so half of them match: YES.
    rambling = "Okay, let's tackle this problem. The user is asking about"
    llm = FakeLLM([search("dogs"), finish()], relevance=[rambling])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)

    call = run["steps"][0]["calls"][0]
    assert (call["relevant"], call["relevance_parse"]) == (True, "fallback: lexical")
    assert run["helper_issues"] == [{"helper": "relevance check", "where": "step 1",
                                     "used": "fallback: lexical", "reply": rambling}]
    assert "YES (fallback: lexical)" in trace_markdown({"name": "t", **run})


async def test_lexical_fallback_says_no_for_an_unrelated_passage() -> None:
    parking = ("[1] source: hours_access.txt | section: PARKING AND BICYCLES | chunk_id: hours_access.txt#04 "
               "| distance: 0.200\nWe have no car park. The coin lot behind the post office charges $2.00.")
    llm = FakeLLM([search("outside"), search("terrace"), finish("1=missing")], relevance=["Hmm, let me see"])
    run = await run_agent("Can I sit outside?", llm, FakeSession(parking), TOOLS, verbose=False)

    assert [c["relevant"] for s in run["steps"] for c in s["calls"]] == [False, False]
    assert run["subquestions"][0]["status"] == "missing"


async def test_helper_calls_pass_think_false_even_on_retries() -> None:
    llm = FakeLLM([search("dogs"), search("food", "1=answered, 2=open"), finish("1=answered, 2=answered")],
                  plan="no json", relevance=["unclear", "YES"])
    await run_agent(TWO, llm, FakeSession(), TOOLS, verbose=False)
    for kind in ("plan", "relevance", "answer"):
        assert llm.calls[kind] and all(c["think"] is False for c in llm.calls[kind])
    assert any(c["strict"] for c in llm.calls["relevance"])


# =============================================================================
# Errors become observations
# =============================================================================

async def test_unknown_tool_is_reported_and_not_called() -> None:
    llm = FakeLLM([tool_call("search_menu", {"query": "dogs"}), search("dogs"), finish()])
    session = FakeSession()

    run = await run_agent(DOG, llm, session, TOOLS, verbose=False)

    assert statuses(run) == ["unknown_tool", "ok"]
    assert len(session.calls) == 1
    assert "unknown tool" in tool_messages(run)[0]
    assert "search_cafe_docs" in tool_messages(run)[0]   # lists the real tools


async def test_bad_arguments_are_reported_and_not_called() -> None:
    # Missing "query", and top_k is not an integer
    llm = FakeLLM([tool_call("search_cafe_docs", {"top_k": "lots"}), search("dogs"), finish()])
    session = FakeSession()

    run = await run_agent(DOG, llm, session, TOOLS, verbose=False)

    assert statuses(run) == ["bad_args", "ok"]
    assert len(session.calls) == 1
    assert "missing required argument 'query'" in tool_messages(run)[0]


async def test_argument_for_a_tool_without_arguments() -> None:
    # The natural error from run 2: list_topics({"topic": "hours"})
    llm = FakeLLM([tool_call("list_topics", {"topic": "hours"}), search("sunday opening"), finish()])
    run = await run_agent("What time do you open on Sunday?", llm, FakeSession(), TOOLS, verbose=False)

    assert statuses(run) == ["bad_args", "ok"]
    assert "unknown argument 'topic' (allowed: none)" in tool_messages(run)[0]


async def test_malformed_json_arguments() -> None:
    llm = FakeLLM([tool_call("search_cafe_docs", "{query: dogs"), search("dogs"), finish()])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)
    assert statuses(run)[0] == "bad_args"
    assert "not valid JSON" in tool_messages(run)[0]


async def test_tool_exception_becomes_an_observation() -> None:
    llm = FakeLLM([search("dogs"), search("dog terrace"), finish()])
    run = await run_agent(DOG, llm, FakeSession(fail_times=1), TOOLS, verbose=False)

    assert statuses(run) == ["tool_error", "ok"]
    assert "database is down" in tool_messages(run)[0]
    assert run["stop_reason"] == "final_answer"


async def test_server_error_text_is_a_tool_error() -> None:
    llm = FakeLLM([search("dogs", topic="pets"), search("dogs"), finish()])
    session = FakeSession(["Error: unknown topic 'pets'.", DOG_RESULT])
    run = await run_agent(DOG, llm, session, TOOLS, verbose=False)
    assert statuses(run) == ["tool_error", "ok"]


async def test_repeated_call_is_not_executed_again() -> None:
    llm = FakeLLM([search("dogs"), search("dogs"), finish()])
    session = FakeSession()

    run = await run_agent(DOG, llm, session, TOOLS, verbose=False)

    assert statuses(run) == ["ok", "repeated"]
    assert len(session.calls) == 1               # run only once
    assert "REPEATED CALL" in tool_messages(run)[1]


async def test_small_top_k_is_raised_to_minimum() -> None:
    # top_k=1 is raised to 3; then top_k=3 with the same query counts as a repeat
    llm = FakeLLM([search("staff arrive", top_k=1), search("staff arrive", top_k=3), finish()])
    session = FakeSession()

    run = await run_agent("When do staff arrive?", llm, session, TOOLS, verbose=False)

    assert session.calls == [("search_cafe_docs", {"query": "staff arrive", "top_k": 3})]
    assert run["steps"][0]["calls"][0]["top_k_clamped_from"] == 1
    assert "top_k was raised from 1 to 3" in tool_messages(run)[0]
    assert statuses(run) == ["ok", "repeated"]


async def test_max_steps_safe_stop() -> None:
    llm = FakeLLM([search(f"q{i}") for i in range(3)])
    session = FakeSession()

    run = await run_agent("Can I bring my cat?", llm, session, TOOLS, max_steps=3, verbose=False)

    assert run["stop_reason"] == "max_steps"
    assert run["steps_used"] == 3
    assert len(session.calls) == 3
    assert llm.calls["answer"][-1]["tools"] is None   # the synthesis offers no tools
    assert run["synthesis"]["format_ok"]


# =============================================================================
# Final synthesis, per sub-question
# =============================================================================

async def test_synthesis_gets_only_clean_evidence_of_its_sub_question() -> None:
    llm = FakeLLM([search("dogs"), finish()])
    await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)

    prompt = llm.calls["answer"][0]["messages"][1]["content"]
    assert prompt.startswith(f"Question: {DOG}")
    assert "[faq.txt] Dogs are welcome on the small terrace" in prompt
    assert "chunk_id" not in prompt        # no raw result header
    assert " > ANIMALS" not in prompt      # no chunk title header


async def test_no_evidence_means_no_llm_call_and_no_citation() -> None:
    # Run 2: "Yes [faq.txt]" for a sub-question that was never searched
    llm = FakeLLM([finish("")], answers=["Yes [faq.txt]"])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, max_steps=2, verbose=False)

    assert llm.calls["answer"] == []
    assert "[faq.txt]" not in run["answer"]
    assert f"- {DOG}: not in the café documents (not searched before the step limit)" in run["answer"]


async def test_not_found_reply_moves_the_sub_question_to_not_found() -> None:
    llm = FakeLLM([search("dogs"), finish()], answers=["NOT_FOUND"])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)

    assert run["subquestions"][0]["status"] == "missing"
    assert run["answer"].endswith(f"{MISSING_HEADING}\n- {DOG}: not in the café documents")


async def test_citation_to_a_file_outside_the_evidence_is_dropped() -> None:
    llm = FakeLLM([search("dogs"), finish()],
                  answers=["Dogs are welcome on the terrace [faq.txt] and we deliver [menu_food.txt]."])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)

    assert "menu_food.txt" not in run["answer"]
    assert "[faq.txt]" in run["answer"]
    assert run["synthesis"]["lines"][0]["dropped_citations"] == ["[menu_food.txt]"]


async def test_missing_citation_is_added_from_the_evidence() -> None:
    llm = FakeLLM([search("dogs"), finish()], answers=["Dogs are welcome on the terrace."])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)

    assert f"- {DOG}: Dogs are welcome on the terrace. [faq.txt]" in run["answer"]
    assert run["synthesis"]["lines"][0]["citation_appended"]


async def test_answer_in_think_tags_is_cleaned() -> None:
    llm = FakeLLM([search("dogs"), finish()], answers=[f"<think>The user wants NOT_FOUND?</think>\n{DOG_ANSWER}"])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)
    assert run["answer"] == DOG_FINAL                  # NOT_FOUND inside the thinking is ignored
    assert run["synthesis"]["lines"][0]["parse"] == "ok"


async def test_answer_that_is_reasoning_is_retried() -> None:
    llm = FakeLLM([search("dogs"), finish()],
                  answers=["Okay, let's see. The user asks about dogs and the text says", DOG_ANSWER])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)

    assert [c["strict"] for c in llm.calls["answer"]] == [False, True]
    assert run["answer"] == DOG_FINAL
    assert run["synthesis"]["lines"][0]["parse"] == "retry"


async def test_answer_that_stays_reasoning_quotes_the_passage() -> None:
    llm = FakeLLM([search("dogs"), finish()], answers=["Okay, let me think about this."])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)

    line = run["synthesis"]["lines"][0]
    assert line["parse"] == "fallback: quoted the closest passage"
    assert 'The café documents say: "Dogs are welcome on the small terrace' in run["answer"]
    assert "[faq.txt]" in run["answer"]
    assert run["helper_issues"][0]["helper"] == "answer"


async def test_answer_built_in_code_passes_the_consistency_check() -> None:
    # 1 answered, 2 searched twice with nothing relevant -> missing
    llm = FakeLLM([search("dogs"), search("food", "1=answered, 2=open"), search("menu", "1=answered, 2=open"),
                   finish("1=answered, 2=missing")], plan=TWO_PLAN, relevance=["YES", "NO", "NO"])
    run = await run_agent(TWO, llm, FakeSession(), TOOLS, verbose=False)

    assert [sq["status"] for sq in run["subquestions"]] == ["answered", "missing"]
    assert run["synthesis"]["format_ok"] and run["synthesis"]["conflicts"] == []
    assert run["answer"] == (f"{CONFIRMED_HEADING}\n- Can I bring my dog?: {DOG_ANSWER}\n\n"
                             f"{MISSING_HEADING}\n- What food do you have?: not in the café documents")


def test_filter_citations() -> None:
    text, kept, dropped = filter_citations("A [faq.txt]. B [menu_food.txt | section: X]. C [1].", {"faq.txt"})
    assert text == "A [faq.txt]. B. C [1]."
    assert kept == ["faq.txt"] and dropped == ["[menu_food.txt | section: X]"]


def test_find_conflicts() -> None:
    def answer(confirmed: str, missing: str) -> str:
        return f"{CONFIRMED_HEADING}\n- {confirmed}\n\n{MISSING_HEADING}\n- {missing}"

    # Same price in both sections
    assert find_conflicts(answer("Flat white: $4.00 [menu_drinks.txt]", "The price of a flat white is $4.00"))
    # Answered, then "not provided" about the same thing (the old simple demo)
    assert find_conflicts(answer("What time do you open on Sunday?: 9:00 to 17:00 [hours_access.txt]",
                                 "The closing time on Sunday is not provided"))
    # A partial answer that admits the gap is fine
    assert not find_conflicts(answer("Can I sit outside with my cat?: dogs are welcome on the terrace; "
                                     "cats are not mentioned [faq.txt]",
                                     "Whether cats are allowed on the terrace"))
    assert not find_conflicts(answer("Dogs: welcome on the terrace [faq.txt]", "Nothing missing"))

    # The real answer from the first simple demo, in free form: the two lines
    # share only "Sunday", but the sub-question the code tracked as answered
    # ties them together
    old_simple = answer("The Wandering Kettle opens on Sunday from 9:00 to 17:00. (source: hours_access.txt)",
                        "The exact time when the cafe is closed on Sunday is not provided in the documents.")
    assert not find_conflicts(old_simple)
    assert find_conflicts(old_simple, ["What time do you open on Sunday?"])


# =============================================================================
# Argument validation on its own
# =============================================================================

def test_validate_arguments() -> None:
    schema = TOOLS[0].input_schema

    # Quoted number is accepted, null topic is allowed
    args, errors = validate_arguments({"query": "dogs", "top_k": "3", "topic": None}, schema)
    assert errors == [] and args == {"query": "dogs", "top_k": 3, "topic": None}

    # A JSON string is parsed
    args, errors = validate_arguments('{"query": "dogs"}', schema)
    assert args == {"query": "dogs"}

    # Unknown argument and wrong type
    args, errors = validate_arguments({"query": 5, "colour": "red"}, schema)
    assert args is None and len(errors) == 2


# =============================================================================
# Partial evidence (run 4: the ANIMALS passage was rejected for a cat question)
# =============================================================================

CAT = "Can I sit outside with my cat?"


def test_relevance_prompt_counts_partial_evidence() -> None:
    assert "Partial evidence counts as YES" in RELEVANCE_SYSTEM_PROMPT
    # YES example: a cat question + the dogs-on-the-terrace rule; NO example: parking
    yes_example = RELEVANCE_SYSTEM_PROMPT.split("Example 1")[1].split("Example 2")[0]
    no_example = RELEVANCE_SYSTEM_PROMPT.split("Example 3")[1]
    assert "cat" in yes_example and "Dogs are welcome" in yes_example
    assert yes_example.strip().endswith("ANSWER: YES")
    assert "car park" in no_example and no_example.strip().endswith("ANSWER: NO")


def test_split_answer_reply() -> None:
    assert split_answer_reply("ANSWER: Dogs are welcome [faq.txt].\nMISSING: whether cats are allowed") == \
        ("Dogs are welcome [faq.txt].", "whether cats are allowed")
    assert split_answer_reply("ANSWER: Open 9:00 [hours_access.txt]\nMISSING: NONE") == \
        ("Open 9:00 [hours_access.txt]", None)
    assert split_answer_reply("Okay, the answer... ANSWER: x\nANSWER: Yes [faq.txt]") == ("Yes [faq.txt]", None)
    assert split_answer_reply(DOG_ANSWER) == (DOG_ANSWER, None)       # no labels: all answer


# The food reply of the "final" challenge run: no labels, and a bare "None" last line.
FOOD_REPLY = ("Let me look.\n</think>\n\nThe food options include mushroom toast with thyme "
              "[menu_food.txt].  \n\nNone")


def test_a_bare_none_line_is_not_part_of_the_answer() -> None:
    assert split_answer_reply(FOOD_REPLY) == ("The food options include mushroom toast with thyme "
                                              "[menu_food.txt].", None)
    assert split_answer_reply("ANSWER: Open 9:00 [hours_access.txt]\nNone") == \
        ("Open 9:00 [hours_access.txt]", None)
    assert split_answer_reply("None") == ("None", None)       # a one-line reply is left alone


async def test_final_answer_has_no_stray_none() -> None:
    llm = FakeLLM([search("food options", topic="menu"), finish()], relevance=["ANSWER: YES"],
                  answers=[FOOD_REPLY])
    run = await run_agent("What food options are available?", llm, FakeSession(), TOOLS,
                          verbose=False)
    assert "mushroom toast" in run["answer"]
    assert "None" not in run["answer"]


def test_answer_prompt_has_the_cat_example_as_a_partial_answer() -> None:
    assert "Can I sit outside with my cat?" in ANSWER_SYSTEM_PROMPT
    assert "dogs are welcome [faq.txt]; the documents don't mention cats." in ANSWER_SYSTEM_PROMPT
    assert "shares nothing with the question" in ANSWER_SYSTEM_PROMPT
    assert "shares nothing with the question" in ANSWER_STRICT_PROMPT


async def test_partial_answer_lists_the_missing_part_under_not_found() -> None:
    partial = ("ANSWER: There is an outdoor terrace where dogs are welcome [faq.txt]; "
               "the documents don't mention cats.\nMISSING: whether cats are allowed")
    llm = FakeLLM([search("cat terrace"), finish()], relevance=["ANSWER: YES"], answers=[partial])
    run = await run_agent(CAT, llm, FakeSession(), TOOLS, verbose=False)

    assert run["subquestions"][0]["status"] == "answered"        # partial evidence counted
    assert run["answer"] == (
        f"{CONFIRMED_HEADING}\n- {CAT}: There is an outdoor terrace where dogs are welcome [faq.txt]; "
        f"the documents don't mention cats.\n\n"
        f"{MISSING_HEADING}\n- {CAT} (partly answered): whether cats are allowed: not in the café documents")
    assert run["synthesis"]["conflicts"] == []
    assert run["synthesis"]["lines"][0]["missing"] == "whether cats are allowed"


async def test_partial_answer_that_hides_the_gap_gets_it_added() -> None:
    llm = FakeLLM([search("cat terrace"), finish()],
                  answers=["ANSWER: Dogs are welcome on the terrace [faq.txt].\nMISSING: cats"])
    run = await run_agent(CAT, llm, FakeSession(), TOOLS, verbose=False)

    assert "Dogs are welcome on the terrace [faq.txt]. The documents do not mention cats." in run["answer"]
    assert f"- {CAT} (partly answered): cats: not in the café documents" in run["answer"]
    assert run["synthesis"]["conflicts"] == []


# =============================================================================
# A tool call written as text (run 4: qwen3:4b described calls but sent none)
# =============================================================================

TOOLS_BY_NAME = {t.name: t for t in TOOLS}


def intent(thought: str) -> Any:
    """parse_text_intent() on a decision reply with this Thought."""
    return parse_text_intent(f"Thought: {thought}\nStatus: 1=open, 2=open, 3=open", TOOLS_BY_NAME)


def test_parse_text_intent_from_the_run_4_thoughts() -> None:
    food = {"name": "search_cafe_docs", "arguments": {"query": "food options", "topic": "menu"}}
    # steps 5 and 6: tool name + query="..." and topic="..."
    assert intent('I\'ll call search_cafe_docs with topic="menu" and query="food options".') == food
    assert intent('Sub-question 3 needs the allergens. I\'ll call search_cafe_docs with '
                  'topic="allergens" and query="allergy considerations".') == \
        {"name": "search_cafe_docs", "arguments": {"query": "allergy considerations", "topic": "allergens"}}
    # step 2: no tool name, a quoted query and "the menu topic"
    assert intent('I\'ll focus on sub-question 2 first: food options. The menu topic covers food and '
                  'prices, so I\'ll search for "food options" in the menu topic.') == food
    # step 3: "by searching the menu topic for ..."
    assert intent('I\'ll now focus on sub-question 2 (food options) by searching the menu topic for '
                  '"food options" to get available dishes and prices.') == food


def test_parse_text_intent_returns_none_when_nothing_valid_is_written() -> None:
    # step 4 of run 4: a topic but no query -> nothing to run (APP RECOVERY may step in)
    assert intent("Now I'll search for sub-question 2 (food options) using the menu topic.") is None
    # a past search, not a plan
    assert intent('The search for "cat" showed dogs only.') is None
    # a copy of the app's own message is not the model's intent
    assert parse_text_intent('Thought: done.\nStatus: 1=answered [APP RECOVERY] the app ran '
                             'search_cafe_docs({"query": "allergy"})', TOOLS_BY_NAME) is None
    # invalid arguments fail the same check as a real call
    assert intent('I\'ll call search_cafe_docs with top_k="many".') is None


def test_parse_text_intent_reads_json_in_the_content() -> None:
    wifi = {"name": "search_cafe_docs", "arguments": {"query": "wifi"}}
    assert parse_text_intent('Thought: next.\n{"name": "search_cafe_docs", "arguments": {"query": "wifi"}}',
                             TOOLS_BY_NAME) == wifi
    assert intent('I will run search_cafe_docs({"query": "wifi"})') == wifi


async def test_a_call_written_as_text_is_run_and_labelled() -> None:
    text_only = reply('Thought: I\'ll call search_cafe_docs with query="dogs" and topic="faq".\nStatus: 1=open')
    llm = FakeLLM([text_only, finish()])
    session = FakeSession()

    run = await run_agent(DOG, llm, session, TOOLS, verbose=False)

    assert decisions(run) == ["tool_call (parsed from text)", "finish"]
    assert len(session.calls) == 1
    assert session.calls[0][1]["query"] == "dogs" and session.calls[0][1]["topic"] == "faq"
    call = run["steps"][0]["calls"][0]
    assert (call["by"], call["parsed_from_text"]) == ("llm", True)        # still the LLM's choice
    assert run["app_recovery_calls"] == 0
    assert "your text described this one" in tool_messages(run)[0]
    step1_assistant = [m for m in run["history"] if m["role"] == "assistant"][0]
    assert step1_assistant["tool_calls"][0]["function"]["name"] == "search_cafe_docs"
    assert "tool_call (parsed from text)" in trace_markdown({"name": "t", **run})


async def test_app_recovery_only_when_nothing_can_be_parsed() -> None:
    vague = reply("Thought: I'll search the menu topic next.\nStatus: 1=open")    # no query
    llm = FakeLLM([vague, vague, finish()])
    run = await run_agent(DOG, llm, FakeSession(), TOOLS, verbose=False)
    assert decisions(run) == ["finish_blocked", "app_recovery", "finish"]


# =============================================================================
# Step limit
# =============================================================================

def test_default_max_steps() -> None:
    assert default_max_steps(1) == MAX_STEPS
    assert [default_max_steps(n) for n in (2, 3, 4)] == [8, 11, 12]       # 2 + 3n, at most 12


async def test_default_max_steps_follows_the_plan() -> None:
    one = await run_agent(DOG, FakeLLM([search("dogs"), finish()]), FakeSession(), TOOLS, verbose=False)
    two = await run_agent(TWO, FakeLLM([search("dogs"), search("food", "1=answered, 2=open"),
                                        finish("1=answered, 2=answered")], plan=TWO_PLAN),
                          FakeSession(), TOOLS, verbose=False)
    assert (one["max_steps"], two["max_steps"]) == (MAX_STEPS, 8)
