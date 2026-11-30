# Part A: baseline (original whole-file retrieval)

- Collection: `documents` (one item per .txt file)
- Embedding model: `intfloat/multilingual-e5-small` with E5 `query:` / `passage:` prefixes
- Top K: 3
- Hit@3: **7/8**
- Distance: smaller is closer. Compare within one search, not across searches.

| # | Category | Question | Expected | Top 3 files (distance) | Hit@3 | Top-1 snippet |
|---|---|---|---|---|---|---|
| Q1 | menu | What pastries do you sell? | menu_food.txt | 1. menu_food.txt (0.174)<br>2. menu_drinks.txt (0.205)<br>3. allergens.txt (0.206) | yes | The Wandering Kettle - Food Menu ALL DAY PLATES Soft scrambled eggs on sourdough - $6.20 Mushroom toast with thyme - $6.60 Soup of the day w... |
| Q2 | prices | How much does a flat white cost? | menu_drinks.txt | 1. menu_drinks.txt (0.213)<br>2. faq.txt (0.223)<br>3. menu_food.txt (0.224) | yes | The Wandering Kettle - Drink Menu ESPRESSO BAR Espresso - $2.80 Americano - $3.20 Flat White - $4.00 Cafe Latte - $4.20 Mocha - $4.60 Every... |
| Q3 | allergens | I have a severe nut allergy. Is the almond croissant safe for me? | allergens.txt | 1. allergens.txt (0.151)<br>2. menu_food.txt (0.185)<br>3. faq.txt (0.228) | yes | The Wandering Kettle - Ingredients and Dietary Notes PLEASE TELL US Tell the person at the register before you order. The kitchen is small a... |
| Q4 | hours | Are you open on Wednesdays? | hours_access.txt | 1. menu_drinks.txt (0.182)<br>2. hours_access.txt (0.182)<br>3. menu_food.txt (0.190) | yes | The Wandering Kettle - Drink Menu ESPRESSO BAR Espresso - $2.80 Americano - $3.20 Flat White - $4.00 Cafe Latte - $4.20 Mocha - $4.60 Every... |
| Q5 | accessibility | Is the cafe accessible for someone in a wheelchair? | hours_access.txt | 1. menu_drinks.txt (0.220)<br>2. faq.txt (0.226)<br>3. allergens.txt (0.229) | no | The Wandering Kettle - Drink Menu ESPRESSO BAR Espresso - $2.80 Americano - $3.20 Flat White - $4.00 Cafe Latte - $4.20 Mocha - $4.60 Every... |
| Q6 | pets | Can I bring my pet? | faq.txt | 1. faq.txt (0.205)<br>2. allergens.txt (0.228)<br>3. menu_drinks.txt (0.235) | yes | The Wandering Kettle - Questions We Get Asked CAN I STAY AND WORK? Yes, on most days. We ask for one order every ninety minutes, and we ask... |
| Q7 | staff policy | How long is a staff member's break during a long shift? | staff_handbook.txt | 1. staff_handbook.txt (0.200)<br>2. menu_drinks.txt (0.220)<br>3. faq.txt (0.228) | yes | The Wandering Kettle - Notes for Staff OPENING Arrive forty minutes before the door opens. Switch on the espresso machine first, because it... |
| Q8 | paraphrase (no keyword overlap) | Where can I plug in my phone? | faq.txt | 1. faq.txt (0.227)<br>2. menu_drinks.txt (0.231)<br>3. staff_handbook.txt (0.235) | yes | The Wandering Kettle - Questions We Get Asked CAN I STAY AND WORK? Yes, on most days. We ask for one order every ninety minutes, and we ask... |

Note: each result is an entire file, so the top-1 snippet is usually just the
file's title line. The answer is somewhere inside ~1,200-1,700 characters of text.
