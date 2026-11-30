# Part A: baseline vs improved retrieval

- Embedding model (both): `intfloat/multilingual-e5-small`, E5 `query:` / `passage:` prefixes
- Baseline: original `documents` collection, 7 items (1 per file)
- Improved: `documents_chunked`, 42 section/paragraph chunks with a title header, sentence overlap and metadata (source, topic, section, chunk_id)
- `improved+topic` filters on the question's topic from the test set (oracle filter)
- Top K = 3; a hit means an expected source file is among the top K results

## Summary

| Setup | Hit@1 | Hit@3 | MRR | Avg top-1 distance | Avg distance @3 | Avg chars / result | Avg chars returned @3 |
|---|---|---|---|---|---|---|---|
| baseline | 75% | 88% | 0.81 | 0.197 | 0.210 | 1482 | 4445 |
| improved | 88% | 88% | 0.88 | 0.158 | 0.178 | 293 | 880 |
| improved+topic | 100% | 100% | 1.00 | 0.161 | 0.189 | 295 | 884 |

Text returned per question at K=3: 4445 chars (baseline) vs 880 chars (improved), a 80% reduction.

Reading the distances: a short chunk about one topic usually sits closer to a
question than a whole file that mixes several topics, so lower distances for the
improved index are expected. Distances are only a rough signal across two
different collections; hit@K and MRR are the retrieval-quality numbers.

## Per question

| # | Question | Expected | Baseline top-1 | Baseline | Improved top-1 chunk | Improved | Improved top-1 snippet |
|---|---|---|---|---|---|---|---|
| Q1 | What pastries do you sell? | menu_food.txt | menu_food.txt (0.174) | rank 1 | menu_food.txt#02 (0.146) | rank 1 | The Wandering Kettle - Food Menu > PASTRY CASE Croissant - $2.50 Almond croissant - $3.20 Cinnamon roll - $3.10 Lemon poppy seed cake - $2.9... |
| Q2 | How much does a flat white cost? | menu_drinks.txt | menu_drinks.txt (0.213) | rank 1 | menu_drinks.txt#00 (0.171) | rank 1 | The Wandering Kettle - Drink Menu > ESPRESSO BAR Espresso - $2.80 Americano - $3.20 Flat White - $4.00 Cafe Latte - $4.20 Mocha - $4.60 |
| Q3 | I have a severe nut allergy. Is the almond croissant safe for me? | allergens.txt | allergens.txt (0.151) | rank 1 | allergens.txt#03 (0.088) | rank 1 | The Wandering Kettle - Ingredients and Dietary Notes > NUTS Almond croissants are made with almond paste and are handled on the same surface... |
| Q4 | Are you open on Wednesdays? | hours_access.txt | menu_drinks.txt (0.182) | rank 2 | hours_access.txt#00 (0.136) | rank 1 | The Wandering Kettle - Hours and Directions > WHEN WE ARE OPEN Monday: 8:00 to 18:00 Tuesday: 8:00 to 18:00 Wednesday: closed Thursday: 8:00... |
| Q5 | Is the cafe accessible for someone in a wheelchair? | hours_access.txt | menu_drinks.txt (0.220) | miss | menu_drinks.txt#04 (0.206) | miss | The Wandering Kettle - Drink Menu > TEA AND OTHER THINGS It is closer to melted chocolate than to cocoa, and we serve it in a small cup beca... |
| Q6 | Can I bring my pet? | faq.txt | faq.txt (0.205) | rank 1 | faq.txt#05 (0.173) | rank 1 | The Wandering Kettle - Questions We Get Asked > ANIMALS Dogs are welcome on the small terrace at the top of the stairs, but not inside the r... |
| Q7 | How long is a staff member's break during a long shift? | staff_handbook.txt | staff_handbook.txt (0.200) | rank 1 | staff_handbook.txt#03 (0.141) | rank 1 | The Wandering Kettle - Notes for Staff > SHIFTS Two people on the floor at all times, three on Friday and Saturday evenings. Swap shifts fre... |
| Q8 | Where can I plug in my phone? | faq.txt | faq.txt (0.227) | rank 1 | faq.txt#01 (0.200) | rank 1 | The Wandering Kettle - Questions We Get Asked > IS THERE WIRELESS INTERNET? Yes. The network is called kettle-guest and the password is prin... |
