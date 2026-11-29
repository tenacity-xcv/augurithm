# Bot state

This branch is written by the workflows. It holds what the bot needs between runs and
what is needed to judge its work afterwards.

| Path | Content |
|---|---|
| `STATUS.md`, `status.json` | Current status: budget, counts, scores, alarms |
| `spend/YYYY-MM.jsonl` | Ledger: one line per model request with tokens and cost |
| `questions/<id>.json` | One record per question: when it was seen, which configuration was used, what it cost, later the resolution and score |
| `details/<id>.json` | Forecast details (research report, every run, reasoning). Published after the question has closed |
| `sealed/<id>.bin` | The same details, encrypted, while the question is still open |
| `alarms.json`, `meta.json` | Book-keeping |

Nothing about a forecast is readable here while its question is open.
