# HireMe (Telegram edition)

A job watcher that runs on **your own fork on GitHub Actions** and talks to you on Telegram.
It fetches jobs, throws out the ones that do not fit you (wrong language, deal-breakers, expired postings),
scores the rest against your CV with an AI model, and sends the best ones as Telegram cards with links.
Reply to a card and it writes a tailored CV and cover letter, or reviews your CV against that job **before** you apply.

You bring your own keys. Nothing is shared with anyone: no server of ours, no database, no account.

> Cost: **$0** on a public fork (GitHub Actions is free for public repos; Groq, Adzuna and Telegram have free tiers).
> It never applies for you. You open the link and press apply yourself.

## What it does

| You do | It does |
|---|---|
| nothing | every 4 hours: fetch from Adzuna, Arbeitnow and a list of company job boards (and optionally LinkedIn, Remotive, Jobicy), filter, score in two stages (quick AI check, then a deeper score), send up to 5 cards plus one digest |
| `12` or `cv 12` | a tailored **CV + cover letter as PDFs** for job 12. It may reorder and rephrase what your CV says. It never adds employers, titles, dates, degrees, skills or numbers (anything it cannot find in your CV is removed and flagged "Needs review") |
| `cv 12 shorter` | the same, rewritten with your note |
| `review 12` | **CV review against job 12**: strengths (each with the line of your CV that backs it), gaps, and an honest way to cover each gap. Points the CV does not support are dropped. No inventing |
| `applied 12`, `follow-up 12`, `interview 12`, `offer 12`, `rejected 12`, `skip 12` | updates your tracker |
| `tracker` | your pipeline |
| (automatic) | a nudge when a job has sat at "cv sent" or "applied" for 7 days |

Language rules: jobs that need a language you do not list in your profile are dropped, and jobs that need Spanish are tracked quietly instead of sent (reply `tracker`).

## Set up in 10 minutes

1. **Fork** this repo (top right). Keep it public (a fork of a public repo is public).
2. **Telegram bot**: message [@BotFather](https://t.me/BotFather), send `/newbot`, copy the token. Send any message to your new bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `"chat":{"id": ...}`.
3. **Groq key** (free): [console.groq.com](https://console.groq.com) → API Keys.
4. **Adzuna keys** (free): [developer.adzuna.com](https://developer.adzuna.com) → app id and app key.
5. **Your profile**: on your computer run

   ```bash
   python3 -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   cp .env.example .env        # fill in GROQ_API_KEY, then
   python -m bots.hireme --setup my_cv.md     # .md, .txt or .pdf; creates profile.json (gitignored)
   python -m bots.hireme --dry-run            # see what it would send; nothing is sent
   ```
   `sample_profile.json` is a fictional person (Alex Rivera) showing the format.
6. **Secrets**: in your fork → Settings → Secrets and variables → Actions → New repository secret:
   `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `GROQ_API_KEY`, `ADZUNA_APP_ID`, `ADZUNA_APP_KEY`, and `PROFILE_JSON` (the whole content of `profile.json`).
7. **Turn Actions on**: the Actions tab → "I understand my workflows, go ahead and enable them". Then Actions → HireMe → Run workflow with mode `test`. You should get "HireMe connected" on Telegram. Then run it once with mode `scan`.

Optional variables (Settings → Variables): `HIREME_SOURCES` (default `adzuna,arbeitnow`; also `boards`, `linkedin`, `remotive`, `jobicy`), `HIREME_MAX_MSGS`, `LLM_PROVIDER`, `LLM_MODEL`.

## Schedule

- Full scan every 4 hours (`17 */4 * * *`).
- A reply check every 30 minutes, so `cv 12` / `review 12` are answered within about half an hour. Replies are not instant.
- **GitHub may delay or skip scheduled runs** (busy hours) and **turns scheduled workflows off after 60 days without repo activity**. Press "Run workflow" any time, or make a commit.

## Limits (read this)

- Replies take up to ~30 minutes, not seconds (no server of ours; your fork polls Telegram).
- Free tiers have limits. Groq can answer "rate limited" on busy days; the bot then stops scoring early and tells you. Adzuna's free key is for personal use.
- Your job-hunt state (tracker, seen jobs) lives in the GitHub Actions cache. It is removed if nothing uses it for 7 days. If it is lost you get some old jobs again; nothing else breaks.
- Scores and reviews are an AI's opinion. Read generated CVs and letters before you send them.
- Job sources have their own terms: Adzuna is for personal use with your own key; Remotive and Jobicy (opt-in) ask for credit and limit how often you call them. Check each before using them in a product.
- No web app, no phone app, no sharing between users. One fork = one person.

## Privacy: where your CV lives

- Your CV and profile live in **one place on GitHub: the encrypted repo secret `PROFILE_JSON`** in your fork. They are never committed (`profile.json` is gitignored).
- The CV text is sent to your AI provider (Groq by default) to score jobs and write documents, under that provider's terms.
- Generated PDFs are sent to your Telegram chat. They are not uploaded as artifacts and not committed.
- **Run logs of a public repo are public.** They contain job titles, company names and scores of what the bot found for you, never your CV, name, keys or the text of generated documents. If you do not want strangers to see which jobs you look at, use a **private** copy (see below).
- The tracker in the Actions cache holds job titles, companies, links and your statuses (applied, interview…).

### Private copy instead of a fork

Create a new private repo and push this code there (a fork cannot be made private). Private repos get 2,000 free Actions minutes a month: delete the 30-minute reply-check line from `.github/workflows/hireme.yml` to stay inside it.

## Run it on your own computer

```bash
python -m bots.hireme --sample --dry-run   # fictional jobs, no keys needed
python -m bots.hireme --dry-run            # real jobs, nothing sent or saved
python -m bots.hireme                      # a real run (needs the keys in .env)
python -m pytest -q                        # tests
```

## Licence

MIT. Ideas and parts adapted from [career-ops](https://github.com/santifer/career-ops) (MIT); see `NOTICE`.
