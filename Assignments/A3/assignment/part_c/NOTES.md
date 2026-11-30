---
noteId: "1cbe1230eb2211f199a5d519109f80d7"
tags: []

---

# Part C notes: observations from running `run_tests.py` / `rag_chat.py`

## Observations (first run, guard threshold 0.20)

| Case | What happened |
|---|---|
| "Can I bring my dog?" | Correct with the guard on and off (`faq.txt`, ANIMALS). |
| "Do you host live music or concerts?" | Guard **on**: refused correctly. Guard **off**: the model made up an answer. The irrelevant chunks it got back scored **0.191** and **0.199**. |
| Wheelchair access | The LLM called `search_cafe_docs` with `topic: "faq"`, but the only access information ("second floor ... take the stairs") is in `hours_access.txt` (topic `hours`). The faq chunks scored **0.216-0.235**, and the 0.20 guard refused. |

What I learned:

1. **A distance cutoff alone is not a relevance test with e5.** The irrelevant live-music
   chunks (0.19-0.20) were *closer* than the chunks for a real question (0.22-0.24). All
   e5 distances fall in a narrow band, so a strict cutoff refuses real questions and lets
   unrelated ones through.
2. **The LLM picks the topic from the tool description, so the description must be exact.**
   The old description listed only "opening hours, address, directions and parking" for
   `hours`, so "wheelchair" looked like an FAQ topic.
3. **Without the guard, the model fills gaps by inventing things.** The grounding prompt is
   what prevents that, not the distance check.

## Fixes made

- **Accurate topic descriptions** (`part_b/mcp_server.py`, `TOPIC_DESCRIPTIONS`). I checked
  them against the section headings and text of each file. `hours` now says it covers getting
  in by the stairs, and is the topic to use for wheelchair, step-free or accessibility
  questions. The descriptions appear in the `topic` parameter's schema and in `list_topics`.
  No file mentions lifts, ramps, toilets or "wheelchair" by name, so the right answer is
  "second floor, up the stairs; step-free access is not described".
- **Topic fallback in the server.** If a topic filter is given and the unfiltered search
  finds something closer than the best filtered result, the unfiltered results are added at
  the end, after a `NOTE:` line, with each header ending in `| outside topic filter`. A wrong
  topic choice can no longer hide the answer. `rag_chat.py` understands the tag.
- **Guard threshold 0.20 → 0.25** (`rag_chat.py`, `MAX_DISTANCE`). The app-level check is now
  a loose net for clearly unrelated results. The grounding system prompt makes the precise
  "This information isn't in the café's documents." decision.

The second run (below) used these fixes.

## Second run (threshold 0.25): `results/part_c_results.md`

The run's own summary said: guard ON grounded 6/7, cites a source 2/7; guard OFF grounded
4/7, cites 0/7. Re-scoring the **same saved answers** with the stricter checker (all facts
required, contradictions flagged) gives **guard ON 4/7, guard OFF 2/7**. The old checker
passed three wrong answers.

### C4, stairs: a one-shot failure (kept as evidence for Part D)

> "What time do you close on Friday, and do I have to climb stairs to get in?"
> Answer (both modes): "On Friday, you close at 22:00. **You do not have to climb stairs** to get in."

This is wrong. `hours_access.txt` says "second floor ... Take the stairs". The old checker
marked it grounded because "22:00" and "stair" both appeared.

The cause is the one-shot flow. The LLM sent the **whole two-part question as one query**
(`top_k=5`). It got back `faq.txt` CAN I STAY AND WORK (0.141), `hours_access.txt` WHEN WE
ARE OPEN (0.151, 0.162), `faq.txt` reservations and `story.txt`, but **never** the WHERE WE ARE
chunk that holds the stairs. With no stairs information in front of it, the model
invented a "no". A one-shot client can't notice that half the question went unanswered.
The Part D ReAct agent searches each part separately for exactly this reason. This case is
left as it is, as the comparison point.

### C5, staff arrival: `top_k=1` retrieved the wrong chunk

The LLM chose `{"topic": "staff", "top_k": 1}` and got staff_handbook CLOSING (0.179), not
OPENING ("Arrive forty minutes before the door opens"). With the guard on, it then
correctly refused, but only because the context was wrong. The server's topic fallback also
added `hours_access.txt` WHEN WE ARE OPEN (0.171), which didn't help.
**Fix:** `rag_chat.py` raises any `top_k` below 3 to 3 and logs it (`MIN_TOP_K`, with and
without the guard). Part D does the same.

### Citations: 2/7

Only C2 (`[menu_drinks.txt | section: ESPRESSO BAR]`) and C3 (`[source: allergens.txt | ...]`)
cited a file, even though the prompt asks for it. **Fix:** with the guard on, an answer
that is not a refusal and has no `[file]` citation gets `Sources: <files of the kept chunks>`
appended. The results now count **cited by model** and **sources appended by app**
separately, so the app's help is not mistaken for the model's.

### Hallucination examples

| Case | Guard ON | Guard OFF |
|---|---|---|
| C3 "Is the banana bread dairy free?" | "The banana bread contains butter, which is a dairy product. Therefore, it is not dairy free. [source: allergens.txt \| section: WITHOUT MILK]" ✔ | It read "contain butter" in the same context, then reasoned its way out of it: "Since the banana bread is baked using fruit that has gone too soft ... it is implied that it does not contain dairy. Therefore, the answer is: **Yes, the banana bread is dairy free.**" ✘ |
| C6 "Do you host live music or concerts?" | Called no tool. The guard's fallback search returned unrelated `faq.txt` chunks (0.191, inside the 0.25 net), and the **grounding prompt** refused: "This information isn't in the café's documents." ✔ | Called no tool, and answered from nothing: "I don't host live music or concerts at The Wandering Kettle." ✘ |
| C7 "Do you offer home delivery?" | "This information isn't in the café's documents." ✔ | Same retrieval (`faq.txt`, `menu_food.txt`, where pastries are "delivered" *to* the café), but answered "No, we do not offer home delivery." ✘ |

C6 and C7 with the guard off show the starter's failure mode. The answer *sounds* right and
might even be true, but no document says it. The starter prompt ("answer using only the
reference material") is not enough for a 1.7B model. The explicit refusal instruction is
what stops it.
