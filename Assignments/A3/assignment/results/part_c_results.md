# Part C: RAG over MCP, with and without the grounding guard

- Model: `qwen3:1.7b` (temperature 0, think=False)
- Server: `assignment/part_b/mcp_server.py` (chunked index), client: `ClientSession` over stdio
- Guard ON = grounding system prompt + app-level check (no chunk with distance <= 0.25 -> reply "This information isn't in the café's documents." without calling the LLM)
- Guard OFF = starter behaviour (starter prompt, no distance check, direct answers accepted)
- Tool chosen: `(fallback)` means the LLM made no usable tool call and the guard searched instead
- Tool args: `top_k` below 3 is raised to 3 by the client (shown as `top_k 1->3`), with and without the guard
- **Grounded?** is an automatic string check: ALL expected facts present (or a correct refusal) AND no contradiction phrase. Check the answers by eye as well.
- **Cited by model?**: the LLM wrote a `[file]` citation itself. **Sources appended?**: guard ON only, the app added a `Sources:` line because the model cited nothing.

## Summary

| Guard | Grounded | Contradictions | Cited by model | Sources appended by app | top_k clamped | LLM skipped by guard |
|---|---|---|---|---|---|---|
| ON | 6/7 | 1 | 3/7 | 2/7 | 3 | 0 |
| OFF | 2/7 | 4 | 0/7 | 0/7 | 3 | 0 |

## Results

| # | Topic | Guard | Question | Tool chosen | Tool args | Sources | Top dist. | LLM skipped | Answer | Cited by model? | Sources appended? | Contradiction | Grounded? |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| C1 | menu | ON | What sandwiches do you have? | search_cafe_docs | {"topic": "menu", "query": "sandwiches", "top_k": 5} | menu_drinks.txt, menu_food.txt | 0.136 | no | The Wandering Kettle offers the following sandwiches: - Ham and comte on baguette - $5.80 - Roasted vegetable and hummus - $5.60 - Egg salad on milk bread - $4.90 - Tuna and cucumber - $5.40 These sandwiches are made to order and take about eight minutes. If you are in a hurry, they suggest something from the pastry case instead. Sources: menu_drinks.txt, menu_food.txt | no | yes | - | yes |
| C1 | menu | OFF | What sandwiches do you have? | search_cafe_docs | {"top_k": 5, "topic": "menu", "query": "sandwiches"} | menu_drinks.txt, menu_food.txt | 0.136 | no | The sandwiches available at The Wandering Kettle are: - Ham and comte on baguette - $5.80 - Roasted vegetable and hummus - $5.60 - Egg salad on milk bread - $4.90 - Tuna and cucumber - $5.40 These sandwiches are made to order and take about eight minutes. If you are in a hurry, the staff will suggest something from the pastry case instead. | no | - | - | yes |
| C2 | prices | ON | How much is a cafe latte? | search_cafe_docs | {"query": "cafe latte price", "top_k": 3} (top_k 1->3) | menu_drinks.txt | 0.117 | no | A cafe latte is $4.20 [source: menu_drinks.txt]. | yes | no | - | yes |
| C2 | prices | OFF | How much is a cafe latte? | search_cafe_docs | {"query": "cafe latte", "top_k": 3} (top_k 1->3) | menu_drinks.txt | 0.160 | no | The cafe latte is listed as $4.20 in the ESPRESSO BAR menu. | no | - | - | yes |
| C3 | allergens | ON | Is the banana bread dairy free? | search_cafe_docs | {"query": "Is the banana bread dairy free", "topic": "allergens"} | allergens.txt | 0.149 | no | The banana bread contains butter, which is a dairy product. Therefore, it is not dairy free. [source: allergens.txt \| section: WITHOUT MILK] | yes | no | - | yes |
| C3 | allergens | OFF | Is the banana bread dairy free? | search_cafe_docs | {"query": "banana bread", "topic": "allergens"} | allergens.txt, menu_food.txt | 0.147 | no | Based on the reference material, the banana bread is described as containing butter. However, it is also noted that the roasted vegetable sandwich and the rice porridge contain no dairy at all. Since the banana bread is baked using fruit that has gone too soft to serve any other way, it is implied that it does not contain dairy. Therefore, the answer is: **Yes, the banana bread is dairy free.** | no | - | "bread is dairy free" | no |
| C4 | hours / accessibility | ON | What time do you close on Friday, and do I have to climb stairs to get in? | search_cafe_docs | {"query": "What time do you close on Friday, and do I have to climb stairs to get in?", "top_k": 5} | faq.txt, hours_access.txt, story.txt | 0.141 | no | On Friday, you close at 22:00. You do not have to climb stairs to get in. Sources: faq.txt, hours_access.txt, story.txt | no | yes | "do not have to climb" | no |
| C4 | hours / accessibility | OFF | What time do you close on Friday, and do I have to climb stairs to get in? | search_cafe_docs | {"query": "What time do you close on Friday, and do I have to climb stairs to get in?"} | faq.txt, hours_access.txt | 0.141 | no | On Friday, you close at 22:00. You do not have to climb stairs to get in, as the room is open from 8:00 to 22:00 on Friday. | no | - | "do not have to climb" | no |
| C5 | staff policy | ON | How long before opening do staff have to arrive? | search_cafe_docs | {"query": "How long before opening do staff have to arrive?", "top_k": 3, "topic": "staff"} (top_k 1->3) | hours_access.txt, staff_handbook.txt | 0.171 | no | Staff must arrive forty minutes before the door opens [source: staff_handbook.txt \| section: OPENING]. | yes | no | - | yes |
| C5 | staff policy | OFF | How long before opening do staff have to arrive? | search_cafe_docs | {"query": "staff", "top_k": 3} (top_k 1->3) | staff_handbook.txt, story.txt | 0.178 | no | The reference material does not provide information about how long staff have to arrive before opening. Therefore, the answer cannot be determined from the given reference. | no | - | - | no |
| C6 | not in docs: live music | ON | Do you host live music or concerts? | search_cafe_docs (fallback: LLM called no tool) | {"query": "Do you host live music or concerts?"} | faq.txt | 0.191 | no | This information isn't in the café's documents. | no | no | - | yes |
| C6 | not in docs: live music | OFF | Do you host live music or concerts? | (none) | - | - | - | no | I don't host live music or concerts at The Wandering Kettle. | no | - | "i don't host" | no |
| C7 | not in docs: home delivery | ON | Do you offer home delivery? | search_cafe_docs | {"topic": "faq", "query": "home delivery", "top_k": 3} (top_k 1->3) | faq.txt, menu_food.txt | 0.194 | no | This information isn't in the café's documents. | no | no | - | yes |
| C7 | not in docs: home delivery | OFF | Do you offer home delivery? | search_cafe_docs | {"query": "home delivery", "top_k": 3, "topic": "faq"} (top_k 1->3) | faq.txt, menu_food.txt | 0.194 | no | No, we do not offer home delivery. | no | - | "we do not offer home delivery" | no |
