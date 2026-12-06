# Walkthrough: `review N`

`review N` checks your CV against one job **before you apply**. It does not rewrite your CV (that is `cv N`).

## Try it

1. Wait for a card, e.g. **#12**, or reply `tracker` to list your jobs.
2. Reply `review 12`, or press **🔍 Review** on the card.
3. In about 10 seconds you get one message:

```
🔍 CV review · #12 AI Engineer — Northwind Robotics
Apply after small fixes: strong Python and LLM work, no Kubernetes shown.

✅ Strengths
• Python and LLM pipelines — Built a scheduled scraping + LLM scoring pipeline
• Telegram bot delivery — Shipped bots end to end

⚠️ Gaps and how to cover them
• Kubernetes → Do a short course first; say in the letter that you are learning it. Do not claim it.

✏️ Edits before you apply
• Move the pipeline bullet to the top of your latest role.

Checked against your CV, but read it yourself. Reply cv 12 for the CV + letter.
```
(Example text, fictional profile.)

## What to check

- Every strength names the line of your CV that proves it. If one is wrong, tell me via an issue.
- If the message ends with "🛡 Removed N point(s) that the CV does not support", the AI claimed something your CV does not contain and the bot dropped it.
- Without an AI key you get a keyword-only version ("Keyword match only").
- Unknown number: "No job #N in the tracker". The tracker keeps the last 400 jobs.

## How it works (for learners)

`documents.review()` asks the model for JSON (verdict, strengths with evidence, gaps with a way to cover each, tips), then runs the same check as the CV pack: any strength or tip containing a number or a capitalised name that is not in your CV is removed. The code is in `bots/hireme/documents.py`; tests in `tests/test_review.py`.
