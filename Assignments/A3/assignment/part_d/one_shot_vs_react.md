# One-shot tool call (Part C) vs iterative ReAct (Part D)

## One-shot: `part_c/rag_chat.py`

The LLM gets **one** chance to pick a tool. The client runs it, then a **second, separate**
LLM call writes the answer from the result. The flow is fixed: decide → act → answer.

| Stage | Where |
|---|---|
| Decide (the only decision) | [rag_chat.py:321](../part_c/rag_chat.py#L321) `decision = await llm.chat(..., tools=ollama_tools)`, read at [:325](../part_c/rag_chat.py#L325) |
| Act | [rag_chat.py:369](../part_c/rag_chat.py#L369) `session.call_tool(name, args)` |
| "Observe" | The result is pasted into a new prompt. It is **not** a `role: "tool"` message, and the LLM never decides again |
| Answer | [rag_chat.py:445](../part_c/rag_chat.py#L445), a fresh chat with no tools |

This works for one-fact questions. For a question with three parts, one search with the
whole question returns chunks about whatever is closest. The LLM can't notice that a part
is missing and search again. A real case is C4 in `../part_c/NOTES.md`: one query for
"close on Friday + stairs" never retrieved the stairs chunk, and the model answered "You do
not have to climb stairs", which is wrong.


## Iterative ReAct: `part_d/react_agent.py`

The LLM decides **again after every observation**, with the full history. The **code** keeps
the plan, checks every result, and writes the final answer's structure, so the model can't
skip a part of the question or cite something it never found.

### What went wrong in earlier runs

**Run 1** (the first `--demo`): step 1 made 3 parallel calls, and step 2 answered, so no
decision was ever made after seeing a result. "Can I sit outside" went to `topic: "hours"`,
returned PARKING AND BICYCLES, and was never searched again. The answers listed facts as both
confirmed and not found, and copied raw chunk headers.

**Run 2** added one call per step, the plan, the finish gate and a single synthesis call. The
mechanics passed the tests, but qwen3:1.7b behaved badly. These traces were not kept; the
table quotes them.

| Demo | What happened |
|---|---|
| challenge, no thinking | 1 search, then the model tried to finish 5 times in a row. The gate refused every time, but it never called a tool again. Sub-question 1 was "answered" with faq CAN I STAY AND WORK ("one order every ninety minutes"), which has nothing to do with sitting outside |
| simple | The planner split "What time do you open on Sunday?" into 2 sub-questions. No search ever ran, and the synthesis still wrote "Yes [faq.txt]", a citation to a file that was never retrieved |
| error_recovery | The planner invented "Does a flat white include coffee?". The not-found list had nonsense such as "The price of a flat white is not mentioned in the staff handbook" |
| challenge, `--think` | Much better: 3 real searches, and it searched again after a refused finish. But the synthesis turned "Fully plant based at the moment: the roasted vegetable and hummus sandwich, ..." (a list of 4 items in `allergens.txt`) into "The café is fully plant-based" |

**Run 3** added the relevance check, APP RECOVERY and per-sub-question synthesis, and compared
the two models (the 1.7b traces are kept in `results/part_d_qwen3_1.7b/`). qwen3:4b decided much better, but **every
helper call broke, because of a bug in my parsing**. It is a real limitation that we found in a
trace and then fixed:

| Model | What happened | Cause |
|---|---|---|
| qwen3:4b | The planner reply began "Okay, let's tackle this problem...". The 3-part challenge became 1 sub-question, and "food options" was booked to it | Even with `think=False`, 4b wrote its reasoning into the content. The greedy `\[.*\]` found no valid list in it |
| qwen3:4b | The relevance check said NO to all 6 results, even "Flat White - $4.00" for "How much is a flat white?". The model's own Thought: "The app check incorrectly marked it as not answering" | `parse_yes_no` took the **first** YES/NO word in the reply, and the reasoning in front of the verdict almost always contains a "no" |
| qwen3:1.7b | The check said YES to PARKING AND BICYCLES for "Can I sit outside", and the answer became "Yes, you can sit outside ... allows for outdoor seating [faq.txt]" | The opposite failure: the prompt had no example of an off-topic result about the café |

The fix, done in code:

- Every helper call goes through `helper_call()`, with `think=False` passed explicitly.
- `strip_reasoning()` removes `<think>` blocks and anything before a stray `</think>`.
- The planner takes the first JSON list anywhere in the reply that shares a word with the question.
- The relevance check reads `ANSWER: YES/NO`, or a short last line.
- The relevance prompt got examples: a price line gets YES, a parking text gets NO (run 4 added a third).
- An unparseable reply gets one retry with a stricter prompt plus qwen3's `/no_think`. If that fails too, a fallback runs in code:
  - the plan is split on question words;
  - relevance becomes "do half the key words appear?";
  - the answer quotes the closest passage.
- The trace lists every reply that needed a retry or fallback, and which one was used.
- APP RECOVERY now searches with the sub-question's own text. The key words alone gave fragments like "much flat white".

**Run 4** (qwen3:4b). With this fix, simple and error_recovery came out
right. The challenge still failed, for two new reasons:

| Finding | What happened | Fix |
|---|---|---|
| The relevance check was too strict | It said NO to faq ANIMALS ("Dogs are welcome on the small terrace...") for "Can I sit outside with my cat?", because the passage is about dogs, not cats. So a related rule and place, the best the documents have, was thrown away | The check now asks whether the text *helps* answer the question, even partly (a related rule, place or item). Its examples: cat + the dogs-on-the-terrace rule is YES, sit outside + parking is NO. The answer call replies `ANSWER: ...` and `MISSING: ...`. A partial answer goes under Confirmed, and its missing part (cats) goes under Not found, e.g. "There is an outdoor terrace where dogs are welcome [faq.txt]; the documents don't mention cats." If the sentence hides the gap, the code adds "The documents do not mention ...", so the two lines never conflict |
| The model wrote tool calls as text | In steps 2, 3, 5 and 6 the Thought said e.g. `I'll call search_cafe_docs with topic="menu" and query="food options"`, but the reply had no tool call. The gate refused these as finishes, and APP RECOVERY ran a different search than the one the model chose | `parse_text_intent()` reads such a call: JSON in the content, or a tool name with `query=`/`topic=`, a quoted query and "the menu topic". The call goes through the same `validate_arguments()` and is run as the LLM's call, labelled `tool_call (parsed from text)`. Only text after "I'll / let me / need to ..." counts, and copies of app messages are ignored. If nothing valid can be read (step 4 named a topic but no query), the gate and APP RECOVERY work as before |

Run 4 also ran out of steps (sub-question 3 was never searched within 8). The default step limit
is now 2 + 3 per sub-question (at most 12) for a multi-part question, and 6 for a single question.

Replaying `parse_text_intent()` over the run-3/run-4 traces gave exactly the 4b calls from
steps 2, 3, 5 and 6. It turned no finish in the simple or error_recovery traces into a call.

Two synthesis bugs remained: the answer call replied NOT_FOUND for the cat question although
its evidence had passed the check, and a bare "None" line (the empty `MISSING:` value without
its label) ended up in the food answer. The answer prompt now has the cat case as an example
of a partial answer, and `split_answer_reply()` drops such a last line.

### The final challenge run, step by step

Trace: `results/part_d_trace_challenge_final.md` (qwen3:4b, thinking on). 6 steps, 3 tool
calls, all chosen by the model, 0 by APP RECOVERY. One step is one pass of the loop:

- **Reason**: the decision call ([react_agent.py:1455](react_agent.py#L1455)) returns a Thought and a Status line.
- **Act**: `act_and_check()` ([react_agent.py:1568](react_agent.py#L1568)) runs the call over MCP (`tools/call`) and runs the relevance check.
- **Observe**: the result, the check's verdict and the open sub-questions go back as a
  `role: "tool"` message ([react_agent.py:1583](react_agent.py#L1583)). The next Reason sees it.
  A refused finish goes back as a user message instead.

| Step | Reason (Thought, shortened) | Act: tool and arguments | Observe: result | Next decision |
|---|---|---|---|---|
| 1 | "Sub-question 1 ... The FAQ topic covers animals ... I'll search the faq topic for 'cat outdoor terrace'" | `search_cafe_docs` `{"query": "cat outdoor terrace", "top_k": 1, "topic": "faq"}` (top_k raised to 3) | faq ANIMALS (0.179): "Dogs are welcome on the small terrace at the top of the stairs ... Assistance animals are welcome anywhere." Check: YES, partial evidence | finish, with 2 and 3 never searched: refused |
| 2 | "Sub-question 1 is answered: The café allows dogs on the terrace but not cats ... Next, I'll search the menu topic for food options." | none. The text names no query, so nothing can be read from it | refusal: "Sub-question 2 ... is still open (searched 0x). Call search_cafe_docs now ..." | search for sub-question 2 |
| 3 | "I'll call search_cafe_docs with "food options" and topic "menu"" | no tool call, read from the text: `search_cafe_docs` `{"query": "food options"}`. The topic was not read, because it was written without `=` | menu_food ALL DAY PLATES (0.165) and SANDWICHES (0.166), allergens WITHOUT MILK (0.173). Check: YES | finish: refused |
| 4 | "Sub-question 3 (allergy considerations) is answered by the allergens.txt result: ... dairy-free options ... All sub-questions are now answered." | none | refusal: sub-question 3 was never searched itself (a passage that came with the food search does not count) | search for sub-question 3 |
| 5 | (no Thought: the reply was only JSON) | read from the text: `{"name": "search_cafe_docs", "arguments": {"query": "allergy considerations", "top_k": 1, "topic": "allergens"}}` | allergens NUTS (0.167) and 2 more allergens passages. Check: YES. "No open sub-questions" | finish |
| 6 | "All sub-questions are now answered ... Sub-question 1: Cats are not allowed on the terrace ..." | none | finish allowed | synthesis |

The final answer (unedited):

```
Confirmed (from café documents)
- Can I sit outside with my cat?: There is a small terrace where dogs are welcome [faq.txt]; the text does not mention cats.
- What food options are available?: The cafe offers soft scrambled eggs on sourdough, mushroom toast with thyme, soup of the day with bread, rice porridge with pickled plum, ham and comte on baguette, roasted vegetable and hummus, egg salad on milk bread, and tuna and cucumber [menu_food.txt]
- Are there any allergy considerations I should know about?: There are allergy considerations: almond croissants contain almond paste and are handled on shared surfaces with other pastries, and egg-based items like egg salad and scrambled eggs are brushed with egg wash [allergens.txt]

Not found in café documents
- Can I sit outside with my cat? (partly answered): cats: not in the café documents
```

Two observations:

1. **The Thought guessed, but the answer stayed grounded.** From step 2 on, the model's
   Thought said cats are not allowed ("as cats aren't assistance animals"). The documents
   don't say that: it is an inference from a rule about dogs. It did not reach the answer,
   because the answer is not written from the Thoughts. `answer_subquestion()` sends only
   the sub-question and its passages to a fresh call, and that call wrote "the text does not
   mention cats", with `MISSING: cats`. Thoughts choose the next tool call, never the facts
   in the answer.
2. **The egg wash detail is misattributed (a remaining limitation).** allergens.txt says:
   "Egg salad and the scrambled eggs are the obvious ones. The croissant and the cinnamon
   roll are brushed with egg wash before baking." The answer says egg salad and scrambled
   eggs "are brushed with egg wash". Every word is in the passage and the citation is
   right, so neither the citation filter nor the `MISSING:` line can catch it. See the
   limitation below.

The same question with qwen3:1.7b (`results/part_d_qwen3_1.7b/`, run-3 code) took 7 steps,
and 2 of its 3 searches were made by APP RECOVERY, not by the model.

### A natural error, and why recovery needed more than an error message

In the run-2 simple demo, the error was not injected. The model made it on its own:

```
step 1  THOUGHT  The sub-question is open. The topic filter should be "hours" ...
        TOOL CALL  list_topics({"topic": "hours"})
        BAD_ARGS   ERROR (bad arguments for list_topics): unknown argument 'topic'
                   (allowed: none). Arguments this tool takes: none. Fix the
                   arguments and call it again.
step 2  THOUGHT  The topic filter "hours" is not supported by the function.
                 Search again with a different topic to answer the sub-question.
        (no tool call: finish refused)
```

The check against the `inputSchema` from `tools/list` worked. The tool was not called, the
model got a precise error, and its next Thought shows it understood. But it then tried to
finish 3 more times without searching. So an error observation is necessary but not
enough for a 1.7B model. The fixes below add a concrete suggested query, and an app-run
search if the model still won't act. The test
`test_argument_for_a_tool_without_arguments` replays this case.

### How the current version works

```
PLAN       1 ask -> kept as it is, no LLM call. 2+ asks -> 1 LLM call, at most 1 sub-question per ask
loop:
  REASON   "Thought: ..." + "Status: 1=answered, 2=open, ..."   (thinking on by default)
  DECIDE   ONE tool call (extra calls are skipped and the model is told), or none = finish
           a call written only as text is read, validated and run: "tool_call (parsed from text)"
  ACT      our code runs it over MCP; the search is booked against a sub-question
  CHECK    1 short LLM call: "Does this text help answer <sub-question>, even partly? ANSWER: YES or NO"
           YES -> the passages become that sub-question's evidence;  NO -> it stays open
           unreadable -> 1 strict retry -> key-word overlap in code
  OBSERVE  role "tool" message + the check's verdict + "Open sub-questions: ..."
  GATE     finishing is refused while a sub-question is open with < 2 searches:
           a user message names it and suggests a query; after 2 refusals in a row
           the app runs that search itself (APP RECOVERY)
SYNTHESIS  per sub-question, in code:
             no evidence -> "<sub-question>: not in the café documents"   (no LLM, no citation)
             evidence    -> 1 small LLM call with ONLY its passages: "ANSWER: ... MISSING: ..." or NOT_FOUND
                            a partial answer also lists its MISSING part under "Not found"
             [file] citations outside its evidence are dropped
           "Not found in café documents" is built from the statuses
ASSERT     both sections present, no fact in both (reported in the trace)
```

| Stage | Where |
|---|---|
| Plan | [react_agent.py:1416](react_agent.py#L1416) calls `make_plan()` ([:612](react_agent.py#L612)). `count_asks()` ([:548](react_agent.py#L548)) counts the asks from `ask_clauses()` ([:517](react_agent.py#L517)). With 1 ask the planner is not called. Otherwise its list is cut to that many sub-questions. `parse_plan()` ([:586](react_agent.py#L586)) takes the first JSON list in the reply. If there is none: a strict retry, then `ask_clauses()` |
| Step limit | `default_max_steps()`, [react_agent.py:1278](react_agent.py#L1278): 6 for one question, 2 + 3 per sub-question (at most 12) for several, unless `--max-steps` is given |
| Helper calls (plan, check, answer) | `helper_call()` ([react_agent.py:573](react_agent.py#L573)) always sends `think=False`. `strip_reasoning()` ([:561](react_agent.py#L561)) cleans each reply before parsing |
| Tool schemas from `tools/list` | [react_agent.py:1407](react_agent.py#L1407) `mcp_tools_to_ollama_format(tools)` |
| The loop | [react_agent.py:1447](react_agent.py#L1447) `while step < max_steps:` |
| **Reason / decide** | [react_agent.py:1455-1459](react_agent.py#L1455-L1459): the LLM gets the whole `history` plus the tools, with `think=True` by default. `apply_status()` ([:658](react_agent.py#L658)) refuses "answered" until a result has passed the relevance check, and "missing" before 2 searches |
| Call written as text | [react_agent.py:1478-1485](react_agent.py#L1478-L1485): no tool call, so `parse_text_intent()` ([:1255](react_agent.py#L1255)) reads one from the text. It must pass `validate_arguments()`, and it then runs as the LLM's call, labelled `tool_call (parsed from text)` |
| Finish gate | [react_agent.py:1488-1493](react_agent.py#L1488-L1493) `finish_blockers()` ([:833](react_agent.py#L833)). The refusal is a user message with a query from `suggest_query()` ([:803](react_agent.py#L803)): the sub-question's own text first |
| APP RECOVERY | [react_agent.py:1515-1522](react_agent.py#L1515-L1522): after 2 refusals in a row, our code runs the suggested search for that sub-question. It is marked `by: "app"` in the trace, so it is never mistaken for an LLM decision |
| **Act** | [react_agent.py:1568](react_agent.py#L1568) `act_and_check()` ([:1285](react_agent.py#L1285)) runs `execute_tool_call()`, which calls `session.call_tool()` at [:441](react_agent.py#L441). Only the first tool call runs. `attribute_search()` ([:683](react_agent.py#L683)) books it against a sub-question |
| **Relevance check** | [react_agent.py:1319](react_agent.py#L1319) `check_relevance()` ([:767](react_agent.py#L767)): only a YES ("helps answer, even partly") adds the passages to that sub-question's evidence. `parse_yes_no()` ([:723](react_agent.py#L723)) reads the verdict at the end. If it is unreadable: a strict retry, then `lexical_relevance()` ([:757](react_agent.py#L757)) |
| Argument check (inputSchema) | `validate_arguments()`, [react_agent.py:312](react_agent.py#L312), for real calls and for calls read from text |
| Repeat detection | [react_agent.py:426](react_agent.py#L426) |
| **Observe** | [react_agent.py:1583](react_agent.py#L1583): result + check + skipped-call or parsed-from-text note + `open_note()` as `{"role": "tool", ...}` |
| Synthesis | [react_agent.py:1610](react_agent.py#L1610) `synthesize()` ([:1116](react_agent.py#L1116)). `answer_subquestion()` ([:1031](react_agent.py#L1031)) makes one call per sub-question that has evidence, and `split_answer_reply()` ([:1005](react_agent.py#L1005)) reads its `ANSWER:` and `MISSING:`. If the reply is reasoning (`looks_like_reasoning()`, [:1026](react_agent.py#L1026)), it retries, then quotes the closest passage. `filter_citations()` ([:969](react_agent.py#L969)) drops foreign files. `build_answer()` ([:1093](react_agent.py#L1093)) puts each sub-question in exactly one section, and a partial answer's missing part under "Not found" too |
| Unparseable helper replies in the trace | `helper_issues()`, [react_agent.py:1670](react_agent.py#L1670) |
| Consistency assertion | `find_conflicts()`, [react_agent.py:921](react_agent.py#L921): it can no longer trigger by construction, so it stays as a check on the built answer, and the trace reports it |

How each run-2 failure is handled now:

| Run-2 failure | Now |
|---|---|
| 5 refused finishes, 1 tool call | The 2nd refusal in a row triggers APP RECOVERY, so every sub-question gets searched |
| "Answered" with CAN I STAY AND WORK | The relevance check has to say YES first. A NO keeps it open, and the model is told so |
| "Yes [faq.txt]" with no sources | No evidence means no LLM call, so no citation can appear. Citations outside the evidence are dropped |
| Invented sub-question | A single ask is never split |
| Nonsense in the not-found list | That list is built in code from the statuses |
| "The café is fully plant-based" | Reduced, not removed: the allergy call now sees only the allergy passages, and must answer in 1-2 sentences or NOT_FOUND |

| | One-shot (Part C) | ReAct (Part D) |
|---|---|---|
| LLM decisions per question | 1 | up to 6 (one question) or 2 + 3 per sub-question (max 12), one tool call each |
| Who tracks the parts of the question | nobody | the code (plan + status + gate) |
| Who decides that a result is relevant | nobody (a distance net) | a separate YES/NO LLM call per result |
| Tool result goes back as | text in a new prompt | a `role: "tool"` message in the same history |
| Can fix a bad call | only by the guard's fixed fallback | yes, the error is an observation; if the model stalls, the app searches |
| Final answer from | everything retrieved | per sub-question, only its relevant passages |
| Cost | 2 LLM calls | 0-1 plan + 1 per step + 1 per result + 1 per answered sub-question (+1 retry for each unreadable helper reply) |

The final traces are `results/part_d_trace_challenge_final.md`,
`results/part_d_trace_simple_qwen3_4b.md` and `results/part_d_trace_error_recovery_qwen3_4b.md`.
`assignment/README.md` gives the commands that write them.

## An honest limitation, and how I'd fix it

**Every safeguard that needs judgement still asks the same 1.7B model.** The relevance
check is the model grading its own retrieval. It can say YES to a nearby but wrong passage
(CAN I STAY AND WORK in run 2, PARKING AND BICYCLES in run 3), or NO to a partial answer
(ANIMALS for the cat question in run 4). Runs 3 and 4 pulled in opposite directions. Since
run 4, "partial evidence counts as YES", which lets more nearby-but-wrong passages through,
especially with 1.7b. The `MISSING:` line limits the damage, because the answer has to name
what the passage does not cover. The prompt examples cannot rule either error out. The lexical fallback is
cruder still. It only decides when the model's verdict cannot be read, and the trace then
says so. The per-sub-question answer call can still over-generalise *within* its passages
("4 dishes are plant-based" → "the café is plant-based"), or join two sentences wrongly
(the final run's egg wash, moved from the croissant to the egg salad), because nothing
checks the sentence against the text. The step budget also grows: each result costs a check call, and
an unreadable one costs a retry.

Run 3 also showed that a bigger model is not automatically safer: qwen3:4b's decisions were
better, but its helper replies broke a parser that 1.7b's short replies never tested.
Every reply from a model needs a parser that tolerates reasoning in front, and a visible
fallback.

Reading tool calls from text (run 4) uses the same kind of heuristic. "I'll ... search ... "x""
can also describe a search that already ran. Validation and repeat detection limit the
damage, and the trace labels every such call, but the reader can still misread a sentence.
Structured output (fix 3) would make it unnecessary.

How I'd fix it:

1. **A different judge for relevance.** Use a cross-encoder reranker score, or a bigger
   model (`--model qwen3:4b`) only for the YES/NO check, so the model is not grading itself.
2. **Check each answer sentence against its passages.** Every content word or number in
   the answer should appear in the cited passage. If not, use NOT_FOUND, or quote the
   passage instead. A word check would not catch the egg wash error, where every word
   appears; that needs an entailment check per sentence, or answers that quote whole
   sentences.
3. **Structured output for helper calls.** Ollama's `format` parameter (a JSON schema) would
   force `{"relevant": true}` or a list of strings. The parsers would then stay only as the
   fallback.
