# Part A: naive keyword match vs semantic search

Both methods search the same chunks from `improved_index.py`. The keyword method counts shared content words (stop words removed); the semantic method is the embedding search in ChromaDB.

## "Can I bring my pet?"

- Correct section: `faq.txt > ANIMALS`
- Content words in the question: bring, pet
- **keyword top-1 correct: False | semantic top-1 correct: True**

| Rank | Keyword match | Semantic search (distance) |
|---|---|---|
| 1 | faq.txt#07 [TAKEAWAY] (matched: bring) | faq.txt#05 [ANIMALS] (0.173) |
| 2 |  | faq.txt#06 [CHILDREN] (0.189) |
| 3 |  | faq.txt#00 [CAN I STAY AND WORK?] (0.191) |

Semantic top-1 text: _The Wandering Kettle - Questions We Get Asked > ANIMALS Dogs are welcome on the small terrace at the top of the stairs, but not inside the room itself. There is a water bowl by the terrace door. Assistance animals are we..._

## "Where can I plug in my phone?"

- Correct section: `faq.txt > POWER OUTLETS`
- Content words in the question: phone, plug
- **keyword top-1 correct: False | semantic top-1 correct: False**

| Rank | Keyword match | Semantic search (distance) |
|---|---|---|
| 1 | (no match) | faq.txt#01 [IS THERE WIRELESS INTERNET?] (0.200) |
| 2 |  | faq.txt#04 [PAYMENT] (0.212) |
| 3 |  | faq.txt#07 [TAKEAWAY] (0.213) |

Semantic top-1 text: _The Wandering Kettle - Questions We Get Asked > IS THERE WIRELESS INTERNET? Yes. The network is called kettle-guest and the password is printed on the back of the paper coaster under your cup. It changes every month._

