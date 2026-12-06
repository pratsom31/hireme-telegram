"""
HireMe (Telegram edition): a job watcher that scores roles against your CV and tells you on Telegram.

    watch     Adzuna + Arbeitnow + company job boards (LinkedIn via RapidAPI is optional)
    filter    deal-breakers, must-haves, stale postings, ghost-job check
    remember  core.memory (never scores the same posting twice)
    score     career-ops style evaluation via core.llm (Groq by default)
    deliver   core.telegram — top matches with buttons; reply "cv 12" to get
              a tailored CV + cover letter as PDFs; "review 12" gives a CV review before you apply

Run from the repo root:

    python -m bots.hireme                 # normal run (replies, then scan)
    python -m bots.hireme --dry-run       # show what would happen; sends/saves nothing
    python -m bots.hireme --sample        # use bundled fictional jobs (no API keys)
    python -m bots.hireme --replies-only  # just answer Telegram replies
    python -m bots.hireme --setup my_cv.md
    python -m bots.hireme --test          # send a hello message
"""
from __future__ import annotations

import hashlib
import html
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List

from core import config as C
from core import llm
from core.memory import Memory, now_iso
from core.telegram import Telegram, TelegramError, h

from . import documents, language, liveness, replies, scoring, sources
from .profile import cv_text, load_profile
from .tracker import Tracker

HELP = (
    "🤖 <b>HireMe</b> scans job boards every 4h, scores each role against your CV "
    "(out of 5) and posts the best here.\n\n"
    "Reply with:\n"
    "<code>12</code> or <code>cv 12</code> — tailored CV + cover letter (PDF); add a note to rewrite it, e.g. <code>cv 12 shorter</code>\n"
    "<code>review 12</code> — CV review against job 12 before you apply: strengths, gaps, how to cover them\n"
    "<code>applied 12</code> · <code>follow-up 12</code> · <code>interview 12</code> · <code>offer 12</code> · "
    "<code>rejected 12</code> · <code>skip 12</code>\n"
    "<code>tracker</code> — your pipeline")

# A live run with no usable job source exits with this code, so the GitHub Actions run is marked failed.
NO_SOURCES_EXIT = 2
DEFAULT_PACK_SCORE = 4.2                       # auto apply pack at/above this score; HIREME_PACK_SCORE
DEFAULT_PACK_MAX = 3                           # packs per run; HIREME_PACK_MAX
DEFAULT_LLM_BUDGET = 25                        # jobs scored per run; HIREME_LLM_BUDGET overrides (raise only after a real run proves it safe)
DEFAULT_SCORE_SECONDS = 480                    # stop scoring 8 min after the process started; HIREME_SCORE_SECONDS
DEFAULT_RUN_SECONDS = 840                      # whole-run allowance (job timeout is 15 min); HIREME_RUN_SECONDS
PACK_MIN_REMAINING = 300                       # skip apply packs with less than this left
RATE_LIMIT_STOP = 2                            # consecutive rate-limited jobs before scoring stops
TELEGRAM_DOWN_EXIT = 4                         # matches could not be delivered: the Actions run goes red
MODEL_DOWN_EXIT = 3                            # scoring stopped: the AI model is unavailable
NO_SOURCE_ALERT_KEY = "no_source_alert_sent"   # memory flag: one Telegram alert per outage
MODEL_ALERT_KEY = "model_alert_sent"           # memory flag: one alert per model outage
LAST_MSG_KEY = "last_msg_at"                   # when HireMe last sent ANY message (for the 24 h heartbeat)
HEARTBEAT_HOURS = 24
RATE_ALERT_KEY = "rate_alert_sent"             # memory flag: one alert per rate-limit outage
DEFAULT_MAX_MSGS = 5                           # cards per run; HIREME_MAX_MSGS overrides the profile
DIGEST_MAX_LEN = 3800                          # stay under Telegram's 4096-char message limit


def _state_path() -> Path:
    return Path(C.env("HIREME_STATE") or C.state_dir() / "hireme.json")


def format_job(num: int, job: dict, ev: dict) -> str:
    age = liveness.age_days(job.get("posted", ""))
    age_txt = (" · posted %dd ago" % age) if age >= 1 else (" · posted today" if age >= 0 else "")
    lines = [
        "🎯 <b>#%d · %.1f/5</b> · %s" % (num, ev.get("score", 0), scoring.verdict(ev.get("score", 0))),
        "<b>%s</b> — %s" % (h(job["title"]), h(job["company"])),
        "📍 %s%s · 🔎 %s%s" % (h(job.get("location") or "?"),
                              (" · 💶 " + h(job["salary"])) if job.get("salary") else "",
                              job["source"], age_txt),
        "🧭 %s · 🛡 %s" % (h(ev.get("archetype", "")),
                           h((ev.get("legitimacy") or {}).get("tier", "?"))),
    ]
    if ev.get("why"):
        lines.append("✅ " + h(ev["why"]))
    for g in (ev.get("gaps") or [])[:2]:
        if isinstance(g, dict) and g.get("gap"):
            lines.append("⚠️ %s → %s" % (h(g["gap"]), h(g.get("mitigation", ""))))
    return "\n".join(lines)


def buttons(num: int, url: str):
    rows = [[("📄 CV + letter", "hm:cv:%d" % num), ("🔍 Review", "hm:review:%d" % num),
             ("✅ Applied", "hm:applied:%d" % num), ("🙈 Skip", "hm:skip:%d" % num)]]
    if url and url.startswith("http"):
        rows.append([("Open job ↗", url)])
    return rows


# ------------------------------------------------------------------ replies
def collect_updates(tg: Telegram, mem: Memory) -> List[dict]:
    """Updates come from polling Telegram (getUpdates). HIREME_UPDATE (an update as JSON) is
    only for tests and custom setups."""
    raw = C.env("HIREME_UPDATE")
    if raw:
        try:
            data = json.loads(raw)
            return data if isinstance(data, list) else [data]
        except json.JSONDecodeError:
            C.warn("HIREME_UPDATE is not valid JSON; ignoring")
            return []
    if tg.dry_run:
        return []
    offset = mem.get("update_offset")
    ups = tg.updates(offset=offset + 1 if offset is not None else None)
    if ups:
        mem.set("update_offset", max(u["update_id"] for u in ups))
    return ups


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _count(items) -> dict:
    out: dict = {}
    for x in items:
        out[x] = out.get(x, 0) + 1
    return out


def send_pack(num: int, job: dict, ev: dict, tg: Telegram, tracker: Tracker, profile: dict,
              cv: str, use_llm: bool, note: str = ""):
    """Tailored CV + cover letter for one job, sent as two PDFs with the buttons
    Applied / Skip / Regenerate. The human still opens the link and presses apply.
    Every version is recorded on the tracker entry (file names, SHA-256, engine, note)."""
    t_start = time.monotonic()
    tailored = documents.tailor(job, ev, profile, cv, use_llm, note)
    cv_pdf, letter_pdf = documents.render(job, tailored, profile)
    took = int(time.monotonic() - t_start)             # writing + rendering, for the "how long does a pack take" record
    print("pack #%d: written and rendered in %ds (%s)" % (num, took, tailored.get("engine") or llm.describe()))
    tg.send_file(cv_pdf, "📄 CV for <b>%s</b> — %s" % (h(job["title"]), h(job["company"])))
    tg.send_file(letter_pdf, "✉️ Cover letter")
    kw = ", ".join((ev.get("keywords") or [])[:12])
    link = ('\n🔗 <a href="%s">Open the job and apply</a>' % html.escape(job["url"], quote=True)
            if (job.get("url") or "").startswith("http") else "")
    review = tailored.get("review") or []
    warn = ("\n⚠️ <b>Needs review:</b> I removed %d claim(s) with names or numbers not found in your "
            "CV (or the job's company, title and location) (e.g. %s)." % (len(review), h(review[0][:90]))) if review else ""
    tg.send("⚠️ Generated text — read the CV and the letter before you send them. I check employers, "
            "titles, dates, skills, numbers and names against your CV, but cannot guarantee every claim.%s%s%s\n"
            "Reply <code>cv %d shorter</code> (any note) to rewrite it."
            % (warn, ("\n🔑 ATS keywords: " + h(kw)) if kw else "", link, num),
            buttons=[[("✅ Applied", "hm:applied:%d" % num), ("🙈 Skip", "hm:skip:%d" % num),
                      ("🔁 Regenerate", "hm:cv:%d" % num)]], preview=False)
    tracker.add_version(num, {"cv_file": cv_pdf.name, "letter_file": letter_pdf.name,
                              "cv_sha256": _sha256(cv_pdf), "letter_sha256": _sha256(letter_pdf),
                              "engine": tailored.get("engine") or llm.describe(), "note": note, "seconds": took,
                              "review": [str(x)[:200] for x in review[:8]]})
    rec = tracker.get(num)
    if rec and rec["status"] in ("new", "cv sent"):
        tracker.set_status(num, "cv sent")
    return cv_pdf, letter_pdf


def format_review(num: int, job: dict, rv: dict) -> str:
    """The review as one Telegram message (HTML), kept under the 4096-character limit."""
    lines = ["🔍 <b>CV review · #%d %s — %s</b>" % (num, h(job["title"]), h(job["company"]))]
    if rv.get("verdict"):
        lines.append("<b>%s</b>" % h(rv["verdict"]))
    if rv.get("strengths"):
        lines.append("\n✅ <b>Strengths</b>")
        for s in rv["strengths"]:
            lines.append("• %s%s" % (h(s["point"]), (" — <i>%s</i>" % h(s["evidence"])) if s.get("evidence") else ""))
    if rv.get("gaps"):
        lines.append("\n⚠️ <b>Gaps and how to cover them</b>")
        for g in rv["gaps"]:
            lines.append("• %s → %s" % (h(g["gap"]), h(g.get("cover") or "mention willingness to learn; do not claim it")))
    if rv.get("tips"):
        lines.append("\n✏️ <b>Edits before you apply</b>")
        lines += ["• " + h(x) for x in rv["tips"]]
    if rv.get("dropped"):
        lines.append("\n🛡 Removed %d point(s) that the CV does not support." % rv["dropped"])
    lines.append("\nChecked against your CV, but read it yourself. Reply <code>cv %d</code> for the CV + letter." % num)
    return "\n".join(lines)[:3900]


def handle(action: dict, tg: Telegram, tracker: Tracker, profile: dict, cv: str,
           use_llm: bool) -> str:
    act, num = action["action"], action.get("num")
    tg.answer_callback(action.get("callback_id"), "On it…" if act in ("cv", "review") else "Saved")
    if act == "help":
        tg.send(HELP)
        return "help"
    if act == "tracker":
        tg.send(tracker.summary())
        return "tracker"
    rec = tracker.get(num)
    if not rec:
        tg.send("🤷 No job #%s in the tracker (it may be older than the last %d)." % (num, 400))
        return "unknown #%s" % num
    job, ev = rec["job"], rec["eval"]
    if act == "review":
        tg.send("🔍 Reviewing your CV against <b>#%d %s</b>…" % (num, h(job["title"])), preview=False)
        tg.send(format_review(num, job, documents.review(job, ev, profile, cv, use_llm)),
                buttons=buttons(num, job.get("url") or ""), preview=False)
        return "review #%d" % num
    if act == "cv":
        note = (action.get("note") or "").strip()
        tg.send("✍️ Writing a tailored CV + cover letter for <b>#%d %s</b>%s…"
                % (num, h(job["title"]), (" (" + h(note) + ")") if note else ""), preview=False)
        cv_pdf, letter_pdf = send_pack(num, job, ev, tg, tracker, profile, cv, use_llm, note)
        return "cv #%d -> %s, %s" % (num, cv_pdf.name, letter_pdf.name)
    tracker.set_status(num, act)
    tg.send("%s #%d marked <b>%s</b>." % ({"applied": "✅", "follow-up": "🔔", "interview": "🗣", "offer": "🎉",
                                          "rejected": "❌", "skipped": "🙈"}.get(act, "•"),
                                         num, act))
    return "#%d -> %s" % (num, act)


# --------------------------------------------------------------------- scan
def scan(profile: dict, use_samples: bool, log: list) -> List[dict]:
    jobs: List[dict] = []
    if use_samples:
        jobs = sources.fetch_samples(profile)
        log.append("%-10s %3d jobs (bundled fictional sample)" % ("sample", len(jobs)))
        return jobs
    for name in sources.enabled_sources():
        need = C.missing(*sources.REQUIRED[name])
        if need:
            log.append("%-10s skipped (%s not set)" % (name, ", ".join(need)))
            continue
        try:
            found = sources.SOURCES[name](profile)
            jobs += found
            log.append("%-10s %3d jobs" % (name, len(found)))
            by_query: dict = {}
            for j in found:
                if j.get("query"):
                    by_query[j["query"]] = by_query.get(j["query"], 0) + 1
            if by_query:
                log.append("           by search (q1, q2… = order in your profile): " + ", ".join("%s %d" % kv for kv in by_query.items()))
        except Exception as e:
            log.append("%-10s ERROR %s" % (name, C.redact(e)[:160]))
    return jobs[:sources.cap_per_run()]


TOKEN_DAYS_KEPT = 35


def record_tokens(mem, rows: list, log: list, day: str) -> None:
    """Token counts the provider reported this run (counts and fixed words only, never text): one line per (purpose, model)
    in the run log, and a per-day total kept in memory so a week of scans and packs adds up to measured cost figures."""
    if not rows:
        return
    days = mem.kv.setdefault("token_days", {})
    today = days.setdefault(day, {})
    for r in rows:
        log.append("tokens: %-6s %s: %d calls, %d in, %d out, %d failed%s" % (
            r["purpose"] or "-", r["model"], r["calls"], r["in"], r["out"], r["failed"],
            (", %d without a usage report" % r["unreported"]) if r["unreported"] else ""))
        cur = today.setdefault("%s|%s" % (r["purpose"], r["model"]), [0, 0, 0, 0, 0])
        for i, k in enumerate(("calls", "in", "out", "failed", "unreported")):
            cur[i] += r[k]
    for old in sorted(days)[:-TOKEN_DAYS_KEPT]:
        del days[old]


def scan_warnings(lines: list) -> List[str]:
    """"linkedin   ERROR RapidAPI HTTP 429: ..." (a run-log line) -> "linkedin: RapidAPI HTTP 429: ..." (a health warning).
    The text was already redacted when the log line was made; it is cut to 100 characters here."""
    out = []
    for line in lines:
        name, sep, why = str(line).partition(" ERROR ")
        if sep and name.strip() and " " not in name.strip():
            out.append("%s: %s" % (name.strip(), why.strip()[:100]))
    return out


def deliver(matches: list, tg: Telegram, tracker: Tracker, mem: Memory,
            max_msgs: int, log: list, heartbeat: str = "", pack=None, state: dict = None,
            pack_min: float = DEFAULT_PACK_SCORE, pack_max: int = DEFAULT_PACK_MAX) -> List[int]:
    """Send the matches to Telegram. Returns the job numbers that were sent.

    A job enters the tracker only after its message went out, so a failed send
    can't leave a numbered job that was never shown. When a send fails, delivery
    stops for this run and the unsent jobs are un-marked, so the next run scores
    and sends them again. Matches past max_msgs stay in the tracker (reply
    `tracker` to see them), as before.
    """
    delivered: List[int] = []
    rest: List[tuple] = []                      # (job, evaluation) not sent as cards
    failure = None
    packs = 0
    packs_stopped = False
    for j, ev in matches:
        if len(delivered) >= max_msgs:
            rest.append((j, ev))            # digest below; tracked only once the digest is sent
            continue
        if failure is not None:
            mem.seen.pop(j["id"], None)     # un-mark: next run scores and sends it again
            continue
        num = tracker.next_num()
        try:
            tg.send(format_job(num, j, ev), buttons=buttons(num, j["url"]), preview=False)
        except TelegramError as e:
            failure = C.redact(str(e))[:400]
            mem.seen.pop(j["id"], None)
            continue
        tracker.add(j, ev)
        mem.save()                          # persist each success right away
        delivered.append(num)
        if pack and not packs_stopped and packs < pack_max and ev.get("score", 0) >= pack_min:
            packs += 1
            try:
                pack(num, j, ev)            # a failed pack never blocks the cards
            except llm.RateLimitError as e:
                packs_stopped = True        # the provider is limiting us: no more packs this run
                log.append("apply pack for #%d rate-limited; remaining packs skipped: %s"
                           % (num, C.redact(e)[:120]))
                try:
                    tg.send("⚠️ AI provider rate limit: CV + letter for #%d and the other top matches were "
                            "skipped this run. Reply <code>cv %d</code> later to get them." % (num, num))
                except TelegramError:
                    pass
            except Exception as e:
                log.append("apply pack for #%d failed: %s" % (num, C.redact(e)[:160]))
            mem.save()
    if failure:
        log.append("telegram send failed; unsent matches kept for next run: %s" % failure)
        if state is not None:
            state["telegram_failed"] = failure
    elif rest:
        base = tracker.next_num()           # numbers the digest lines will get (sequential)
        numbered = [(base + i, j, ev) for i, (j, ev) in enumerate(rest)]
        try:
            tg.send(format_digest(numbered, heartbeat), preview=False)
        except TelegramError as e:
            # not shown, so not seen: the next run scores and sends them again
            for j, _ in rest:
                mem.seen.pop(j["id"], None)
            log.append("telegram send failed (digest); %d match(es) retried next run: %s"
                       % (len(rest), C.redact(str(e))[:400]))
            if state is not None:
                state["telegram_failed"] = C.redact(str(e))[:400]
        else:
            for j, ev in rest:
                tracker.add(j, ev)          # kept for `tracker`; also stops repeats
    if delivered or (rest and not failure):
        shown = [(n, j, ev) for n, (j, ev) in zip(delivered, matches[:len(delivered)])]
        best = max([ev.get("score", 0) for _, ev in matches] or [0])
        lines = ["#%d · %.1f · %s — %s" % (n, ev.get("score", 0), j["title"], j["company"]) for n, j, ev in shown[:8]]
        extra = len(rest) if (rest and not failure) else 0
        if extra:
            lines.append("…and %d more in the list (see Tracker)." % extra)
    return delivered


def format_digest(rest: list, heartbeat: str = "") -> str:
    """One message listing the matches that did not get a card: #number, score, title,
    company and link. Every job is numbered, so `cv 12` works on a digest line too."""
    head = "📋 <b>%d more match%s</b> — reply <code>cv N</code> for a CV + letter, " \
           "<code>tracker</code> for all." % (len(rest), "" if len(rest) == 1 else "es")
    lines, used = [], len(head) + len(heartbeat) + 1
    for i, (num, j, ev) in enumerate(rest):
        url = j.get("url") or ""
        title = "%s — %s" % (h(j["title"]), h(j["company"]))
        line = "#%d · %.1f · %s" % (num, ev.get("score", 0), title)
        if url.startswith("http"):
            line += ' · <a href="%s">link</a>' % html.escape(url, quote=True)
        if used + len(line) + 1 > DIGEST_MAX_LEN:
            lines.append("…and %d more (reply <code>tracker</code>)." % (len(rest) - i))
            break
        lines.append(line)
        used += len(line) + 1
    return head + "\n" + "\n".join(lines) + (("\n" + heartbeat) if heartbeat else "")




def run(args: List[str]) -> int:
    started = time.monotonic()          # deadlines count from process start, not from after the scan
    C.load_dotenv()
    llm.usage_reset()                   # token counts below are this run only
    dry = "--dry-run" in args
    tg = Telegram.from_env(dry_run=dry, bot="HIREME")
    if not dry and not tg.configured:
        print("Telegram not configured (needs a bot token and chat ID: TELEGRAM_* or HIREME_*) "
              "— running as dry-run.")
        dry = tg.dry_run = True
    profile = load_profile()
    cv = cv_text(profile)
    use_llm = llm.available()
    mem = Memory(None if dry else _state_path(), cap=5000)
    tracker = Tracker(mem)
    if not dry:                          # remember when we last spoke, so a silent day is visible
        _send = tg.send

        def send_and_note(*a, **k):
            r = _send(*a, **k)
            mem.set(LAST_MSG_KEY, now_iso())
            return r
        tg.send = send_and_note
    log: List[str] = []
    samples_run = "--sample" in args
    if not samples_run:
        purged = tracker.purge_samples()                     # fictional jobs never belong in a real tracker
        if purged:
            print("removed %d fictional sample job(s) from the tracker" % purged)
    # the iPhone web app, when configured; never for a fictional-sample run
    warns: List[str] = []   # printed to stderr at the end, so they stand out in a terminal or CI log

    print("--- HireMe run %s%s ---" % (datetime.now().isoformat(timespec="seconds"),
                                       " (dry-run: nothing sent, memory not saved)" if dry else ""))
    print("profile: %s%s" % (Path(profile["_path"]).name,
                             "  ← fictional example; run --setup with your CV" if profile["_is_sample"] else ""))
    print("scoring: %s" % (llm.describe() if use_llm else
                           "heuristic keyword match (no %s set)" % llm.PROVIDERS[llm.provider()][1]))

    if "--test" in args:
        tg.send("✅ HireMe connected. Reply <code>help</code> any time.")
        return 0

    # 1. replies first, so a "cv 12" never waits behind a slow scan
    try:
        # read replies from this bot's own chat (HIREME_CHAT_ID, or the shared chat)
        for a in replies.actions_from_updates(collect_updates(tg, mem), tg.chat_id or ""):
            try:
                log.append("reply: " + handle(a, tg, tracker, profile, cv, use_llm))
            except Exception as e:
                log.append("reply %s failed: %s" % (a, C.redact(e)[:160]))
                tg.send("⚠️ Couldn't do that (%s). Send it again to retry." % h(C.redact(e)[:120]))
    except TelegramError as e:
        log.append("could not read replies: %s" % e)
    if "--replies-only" in args:
        record_tokens(mem, llm.usage_rows(), log, now_iso()[:10])
        for line in log:
            print(line)
        if not dry:
            mem.save()
        return 0

    # 1b. nudge: entries stuck at `cv sent` / `applied` for 7+ days, once per status stint
    if "--replies-only" not in args:
        for rec in tracker.due_nudges():
            j = rec["job"]
            try:
                tg.send("🔔 <b>#%d %s — %s</b> has been <b>%s</b> for 7+ days.\nAny news? "
                        "Reply <code>follow-up %d</code>, <code>interview %d</code> or <code>rejected %d</code>."
                        % (rec["num"], h(j["title"]), h(j["company"]), h(rec["status"]),
                           rec["num"], rec["num"], rec["num"]),
                        buttons=[[("🔔 Followed up", "hm:followup:%d" % rec["num"]),
                                  ("🗣 Interview", "hm:interview:%d" % rec["num"]),
                                  ("❌ Rejected", "hm:rejected:%d" % rec["num"])]], preview=False)
                tracker.mark_nudged(rec["num"])
                log.append("nudge: #%d (%s)" % (rec["num"], rec["status"]))
            except TelegramError as e:
                log.append("nudge for #%d failed (will retry): %s" % (rec["num"], C.redact(str(e))[:120]))
                break

    # 1c. jobs tracked before the language rules existed: tag them once (never delete: the deck must not shrink)
    if "--replies-only" not in args and not samples_run:
        retagged = tracker.retag_languages(profile)
        if retagged:
            log.append("language rules applied to %d tracked job(s): %d tagged as needing another language"
                       % (retagged[0], retagged[1]))

    # 2. watch
    no_keys = not any(not C.missing(*sources.REQUIRED[s]) for s in sources.enabled_sources())
    use_samples = "--sample" in args or (dry and no_keys)
    if use_samples and "--sample" not in args:
        log.append("no job-board keys set: using bundled fictional jobs for this dry-run")
    sources.throttle_store = mem.kv           # remote feeds keep their per-day call count here
    n_log = len(log)
    jobs = scan(profile, use_samples, log)
    warns += scan_warnings(log[n_log:])                       # a source that raised: show it in the health report (Status), not only the run log
    if not dry:
        mem.save()                            # remote-feed call counts survive a run that dies later

    # Loud, not silent: a live run with no usable job source used to exit 0 having fetched
    # nothing. Now it warns, exits NO_SOURCES_EXIT (so the Actions run fails), and alerts once.
    enabled = sources.enabled_sources()
    ready = [s for s in enabled if not C.missing(*sources.REQUIRED[s])]
    no_source_ready = not ready and not use_samples
    if no_source_ready:
        keys = sorted({k for s in enabled for k in sources.REQUIRED[s]})
        warns.append("no job source is ready (sources: %s; missing keys: %s). HireMe fetched "
                        "0 jobs and checked nothing. Set the API keys and re-run."
                        % (", ".join(enabled) or "none enabled", ", ".join(keys) or "none"))
        if not dry and tg.configured and not mem.get(NO_SOURCE_ALERT_KEY):
            try:
                tg.send("⚠️ <b>HireMe ran but fetched 0 jobs.</b> No job source is ready "
                        "(missing keys: %s). Check the API keys in your GitHub secrets."
                        % h(", ".join(keys) or "none"))
                mem.set(NO_SOURCE_ALERT_KEY, True)   # one alert per outage, not one per run
            except TelegramError as e:
                log.append("telegram alert failed (will retry next run): %s" % C.redact(str(e))[:160])
    elif ready and not dry:
        mem.kv.pop(NO_SOURCE_ALERT_KEY, None)         # healthy again: the next outage alerts once

    if "--dry-run" not in args and profile["_is_sample"]:
        warns.append("scoring against the fictional sample profile (sample_profile.json), not "
                        "your CV. Set PROFILE_JSON (GitHub) or create profile.json (local).")

    # 3. filter + remember
    sc = profile["scoring"]
    max_age = profile["search"].get("max_age_days", 7) * 2
    fresh, seen_keys, reasons = [], set(), {}
    per_source: dict = {}                      # source -> {"fetched", "new", "seen"} (acceptance criterion 1)
    for j in jobs:
        j["key"] = sources.job_key(j["title"], j["company"])
        st = per_source.setdefault(j.get("source") or "?", {"fetched": 0, "new": 0, "seen": 0})
        st["fetched"] += 1
        if not mem.is_new(j["id"]) or tracker.seen_key(j["key"]) or j["key"] in seen_keys:
            reasons["already seen"] = reasons.get("already seen", 0) + 1
            st["seen"] += 1
            continue
        st["new"] += 1
        seen_keys.add(j["key"])
        ok, why = scoring.prefilter(j, profile)
        if ok:
            blocker, spanish = language.check(j, profile)
            if blocker:
                ok, why = False, "needs %s" % blocker      # the reason is the language, not the posting's text
                print("language drop: %s | %s | %s" % (blocker, j.get("title", "")[:70], j.get("company", "")[:40]))
            j["lang_required"] = ["spanish"] if spanish else []
        if ok and liveness.age_days(j.get("posted", "")) > max_age:
            ok, why = False, "older than %d days" % max_age
        if not ok:
            reasons[why.split(":")[0]] = reasons.get(why.split(":")[0], 0) + 1
            mem.mark(j["id"])
            continue
        fresh.append(j)

    # 4. ghost-job check (skipped for the fictional sample — their URLs aren't real)
    alive = []
    check_live = C.env_flag("HIREME_LIVENESS", True) and not use_samples
    for j in fresh:
        if check_live:
            res, why = liveness.check(j["url"])
            j["liveness"] = res
            if res == "expired":
                reasons["expired posting"] = reasons.get("expired posting", 0) + 1
                mem.mark(j["id"])
                continue
        alive.append(j)

    # 5. score
    # HIREME_LLM_BUDGET (default 40) replaces the profile's max_llm_calls_per_run. Jobs are
    # pre-ranked with the free keyword score so the budget goes to the likeliest ones first.
    budget = C.env_int("HIREME_LLM_BUDGET", DEFAULT_LLM_BUDGET)
    alive.sort(key=lambda j: -scoring.evaluate_heuristic(j, profile, cv)["score"])
    deadline = started + C.env_int("HIREME_SCORE_SECONDS", DEFAULT_SCORE_SECONDS)
    run_deadline = started + C.env_int("HIREME_RUN_SECONDS", DEFAULT_RUN_SECONDS)
    # Two stages (MVP M2): a small model reads every candidate (1-5 fit), the strong model only the best few.
    # Candidates the small model rates low are dropped; those beyond the strong-model slots wait (backlog).
    ai_stats = {"triaged": 0, "low": 0, "deep": 0, "backlog": 0, "triage_model": "", "wait_s": 0}
    tmodel = scoring.triage_model() if use_llm else ""
    if use_llm and not tmodel and scoring.triage_status() == "none":
        ai_stats["triage_note"] = "no quick-check model available"
        log.append("quick check unavailable: the provider lists none of the small models; using the strong model on the keyword order")
        warns.append("no quick-check model available (set HIREME_TRIAGE_MODEL)")
    if tmodel and len(alive) > 1:
        ai_stats["triage_model"] = tmodel
        keep, t0, n0, processed, fails = [], time.monotonic(), len(alive), 0, 0
        min_fit = float(C.env("HIREME_TRIAGE_MIN", "3") or 3)
        cache = mem.kv.setdefault("triage_fit", {})          # a job that waits for the strong model is not re-read every run
        for j in alive[:C.env_int("HIREME_TRIAGE_BUDGET", 60)]:
            if time.monotonic() > deadline:
                break
            try:
                fit = cache[j["id"]] if j["id"] in cache else scoring.triage(j, profile, cv, tmodel)
            except llm.ModelUnavailableError as e:
                log.append("triage model unavailable (%s); using the strong model on the keyword-ranked list" % C.redact(e)[:120])
                warns.append("triage model %s unavailable" % tmodel)
                keep = []
                ai_stats["triage_model"] = ""
                break
            except llm.RateLimitError:
                log.append("triage rate-limited; the rest wait for the next run")
                break
            except Exception as e:
                processed += 1
                fails += 1
                keep.append((3.0, j))              # a failed triage never drops a job
                log.append("triage failed for %s: %s" % (j["id"], C.redact(e)[:100]))
                if fails >= 3 and not ai_stats["triaged"]:       # the small model does not work here: stop wasting calls
                    log.append("triage stopped: the quick-check model gives no usable answer; strong model on the keyword order")
                    warns.append("quick-check model %s gave no usable answers" % tmodel)
                    keep, ai_stats["triage_model"] = [], ""
                    break
                continue
            cache[j["id"]] = fit
            j["triage_fit"] = fit
            ai_stats["triaged"] += 1
            processed += 1
            if fit < min_fit and scoring.protected_title(j["title"], profile):
                ai_stats["kept_ai"] = ai_stats.get("kept_ai", 0) + 1
                log.append("quick check kept (fit %.1f, AI/ML or solutions/sales-engineer title): %s | %s" % (fit, j["title"][:60], j["company"][:30]))
                keep.append((min_fit, j))
                continue
            if fit < min_fit:
                ai_stats["low"] += 1
                reasons["low fit (quick check)"] = reasons.get("low fit (quick check)", 0) + 1
                log.append("quick check dropped (fit %.1f): %s | %s" % (fit, j["title"][:60], j["company"][:30]))
                mem.mark(j["id"])
                cache.pop(j["id"], None)
                continue
            keep.append((fit, j))
        if len(cache) > 400:                                  # keep the newest entries only
            for k in list(cache)[:len(cache) - 400]:
                cache.pop(k, None)
        ai_stats["wait_s"] = int(time.monotonic() - t0)
        if ai_stats["triage_model"]:
            keep.sort(key=lambda x: -x[0])         # stable: ties keep the keyword order
            deep_n = C.env_int("HIREME_DEEP_BUDGET", 10)
            ordered = [j for _, j in keep]
            ai_stats["passed_waiting"] = max(0, len(ordered) - deep_n)
            ai_stats["unread"] = n0 - processed
            ai_stats["backlog"] = ai_stats["passed_waiting"] + ai_stats["unread"]
            alive = ordered[:deep_n]
            budget = min(budget, deep_n)
            log.append("quick check (%s): %d read, %d low fit dropped, %d go to the strong model, %d wait "
                       "(%d passed the check, %d not read yet) (%ds)"
                       % (tmodel, ai_stats["triaged"], ai_stats["low"], len(alive), ai_stats["backlog"],
                          ai_stats["passed_waiting"], ai_stats["unread"], ai_stats["wait_s"]))
    scored = []
    model_down = None
    timed_out = False
    rate_limited = False
    consecutive_429 = 0
    for j in alive[:budget]:
        if time.monotonic() > deadline:
            timed_out = True
            log.append("scoring stopped after the time limit; the rest wait for the next run")
            break
        try:
            ev = scoring.evaluate(j, profile, cv, use_llm)
        except llm.ModelUnavailableError as e:
            # The same model/key fails for every job: stop, don't log one error per job.
            model_down = C.redact(e)[:200]
            log.append("scoring stopped: model unavailable (%s); %d job(s) left unscored for the next run"
                       % (model_down, len(alive[:budget]) - len(scored)))
            break
        except llm.RateLimitError as e:
            consecutive_429 += 1
            log.append("score rate-limited for %s: %s" % (j["id"], C.redact(e)[:120]))
            if consecutive_429 >= RATE_LIMIT_STOP or e.retry_after:
                rate_limited = True
                log.append("scoring stopped: the AI provider is rate-limiting us; %d job(s) retried "
                           "next run, apply packs skipped" % (len(alive[:budget]) - len(scored)))
                break
            continue
        except Exception as e:  # leave unmarked: retried next run
            log.append("score failed for %s: %s" % (j["id"], C.redact(e)[:120]))
            continue
        consecutive_429 = 0
        mem.mark(j["id"])
        ev["lang_required"] = list(j.get("lang_required") or [])
        if j.get("triage_fit") is not None:
            ev["triage_fit"] = j["triage_fit"]
            log.append("scored %.1f (quick check %.1f): %s | %s" % (ev.get("score", 0), j["triage_fit"], j["title"][:60], j["company"][:30]))
        scored.append((j, ev))
    if rate_limited:
        warns.append("LLM rate limit: scoring stopped early")
        if not dry and tg.configured and not mem.get(RATE_ALERT_KEY):
            try:
                tg.send("⚠️ <b>HireMe is being rate-limited by the AI provider (Groq).</b>\n"
                        "Scoring stopped early to save run time; nothing was lost, unscored jobs are "
                        "retried next run. If this repeats, lower <code>HIREME_LLM_BUDGET</code>.")
                mem.set(RATE_ALERT_KEY, True)        # one alert per outage, not one per run
            except TelegramError as e:
                log.append("telegram alert failed (will retry next run): %s" % C.redact(str(e))[:160])
    elif scored and not dry:
        mem.kv.pop(RATE_ALERT_KEY, None)
    if model_down:
        warns.append("LLM model unavailable: %s" % model_down)
        if not dry and tg.configured and not mem.get(MODEL_ALERT_KEY):
            try:
                tg.send("⚠️ <b>HireMe could not score jobs: the AI model is unavailable.</b>\n"
                        "%s\nNothing was lost; unscored jobs are retried next run. Check "
                        "<code>LLM_MODEL</code> / the Groq key in GitHub." % h(model_down))
                mem.set(MODEL_ALERT_KEY, True)       # one alert per outage, not one per run
            except TelegramError as e:
                log.append("telegram alert failed (will retry next run): %s" % C.redact(str(e))[:160])
    elif scored and not dry:
        mem.kv.pop(MODEL_ALERT_KEY, None)            # healthy again: the next outage alerts once
    ai_stats["deep"] = len(scored)
    mem.kv["last_scan_ai"] = ai_stats
    waiting = len(alive) - len(scored)
    if waiting > 0:
        log.append("%d jobs waiting for the next run (budget %d/run%s)"
                   % (waiting, budget, ", time limit hit" if timed_out else ""))

    # 6. deliver
    min_score = float(sc.get("min_score", 3.5))
    matches = sorted([x for x in scored if x[1]["score"] >= min_score],
                     key=lambda x: -x[1]["score"])
    # Spanish-required (or Spanish-written) matches never reach Telegram or the main deck: they are tracked
    # quietly (see `tracker`)
    spanish_matches = [x for x in matches if x[1].get("lang_required")]
    matches = [x for x in matches if not x[1].get("lang_required")]
    # HIREME_MAX_MSGS (repo variable, default 5) replaces the profile's max_messages_per_run,
    # which is no longer read, so the CV secret need not change
    max_msgs = C.env_int("HIREME_MAX_MSGS", DEFAULT_MAX_MSGS)
    heartbeat = "🕒 Last scan %s UTC · %d fetched · %d scored · %d waiting" % (
        datetime.utcnow().strftime("%d %b %H:%M"), len(jobs), len(scored), waiting)
    skipped_for_time: List[int] = []

    def pack_fn(n, j, ev):
        if rate_limited or model_down:
            log.append("apply pack for #%d skipped (AI provider limited)" % n)
        elif run_deadline - time.monotonic() < PACK_MIN_REMAINING:
            log.append("apply pack for #%d skipped (under %ds left in this run)" % (n, PACK_MIN_REMAINING))
            skipped_for_time.append(n)
        else:
            send_pack(n, j, ev, tg, tracker, profile, cv, use_llm)

    state: dict = {}
    delivered = deliver(
        matches, tg, tracker, mem, max_msgs, log, heartbeat,
        pack=pack_fn, state=state,
        pack_min=float(C.env("HIREME_PACK_SCORE", str(DEFAULT_PACK_SCORE)) or DEFAULT_PACK_SCORE),
        pack_max=C.env_int("HIREME_PACK_MAX", DEFAULT_PACK_MAX))

    if skipped_for_time and not dry:
        try:
            tg.send("⏱ Not enough run time left: CV + letter skipped for %s — reply <code>cv N</code> "
                    "(e.g. <code>cv %d</code>) to get it." % (", ".join("#%d" % n for n in skipped_for_time),
                                                              skipped_for_time[0]))
        except TelegramError as e:
            log.append("telegram send failed (skipped-pack notice): %s" % C.redact(str(e))[:160])

    for j, ev in spanish_matches:
        tracker.add(j, ev)
    if spanish_matches:
        log.append("%d Spanish-required match(es) tracked quietly (reply `tracker` to see them)" % len(spanish_matches))
    log.append("%d fetched → %d new after filters → %d live → %d scored → %d ≥ %.1f → %d sent"
               % (len(jobs), len(fresh), len(alive), len(scored), len(matches), min_score,
                  len(delivered)))
    if reasons:
        log.append("dropped: " + ", ".join("%s %d" % kv for kv in sorted(reasons.items())))
    for j, ev in sorted(scored, key=lambda x: -x[1]["score"]):
        log.append("  %.1f  %-45s %s" % (ev["score"], (j["title"] + " — " + j["company"])[:45], j["source"]))

    # 7. dry-run demo of the reply flow on the best match
    if dry and delivered:
        log.append("dry-run: simulating your reply 'cv %d'" % delivered[0])
        print("\n".join(log))
        log = ["reply: " + handle({"action": "cv", "num": delivered[0]}, tg, tracker, profile,
                                   cv, use_llm)]

    # 24 h heartbeat: if nothing at all has been sent for a day, say the bot is alive (once)
    if not dry and tg.configured:
        last = mem.get(LAST_MSG_KEY)
        if not last:
            mem.set(LAST_MSG_KEY, now_iso())            # first run with this feature: start the clock
        else:
            try:
                quiet = datetime.now(timezone.utc) - datetime.fromisoformat(str(last).replace("Z", "+00:00"))
            except ValueError:
                quiet = timedelta(0)
            if quiet >= timedelta(hours=HEARTBEAT_HOURS):
                try:
                    tg.send("🕒 HireMe is running — nothing new to send in the last %d h. Last scan %s UTC: "
                            "%d fetched · %d new · %d scored · %d waiting."
                            % (HEARTBEAT_HOURS, datetime.utcnow().strftime("%d %b %H:%M"), len(jobs),
                               len(fresh), len(scored), waiting), preview=False)
                    log.append("heartbeat sent (quiet for %dh+)" % HEARTBEAT_HOURS)
                except TelegramError as e:
                    log.append("heartbeat failed (will retry next run): %s" % C.redact(str(e))[:120])

    by_source = " · ".join("%s %d fetched, %d new, %d seen" % (n, v["fetched"], v["new"], v["seen"])
                           for n, v in sorted(per_source.items()))
    if by_source:
        log.append("by source: " + by_source)
        mem.kv["last_scan_sources"] = per_source
    if not use_samples:
        usage = mem.kv.get("usage") if isinstance(mem.kv.get("usage"), dict) else {}
        month = datetime.utcnow().strftime("%Y-%m")
        if usage.get("month") != month:
            usage = {"month": month, "runs": 0, "minutes": 0}
        usage["runs"] += 1
        usage["minutes"] += int((time.monotonic() - started) // 60) + 2        # +2: GitHub rounds up and setup takes about a minute
        mem.kv["usage"] = usage
        record_tokens(mem, llm.usage_rows(), log, now_iso()[:10])

    for line in log:
        print(line)
    for w in warns:
        print("⚠️  WARNING: %s" % w, file=sys.stderr)
    if not dry:
        mem.save()
    if no_source_ready and not dry:
        return NO_SOURCES_EXIT
    if model_down and not dry:
        return MODEL_DOWN_EXIT
    # matches that could not be delivered (Telegram unreachable): stay unmarked for the next run,
    # and make the Actions run red so it is not mistaken for a quiet day
    return TELEGRAM_DOWN_EXIT if (state.get("telegram_failed") and not dry) else 0


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if "--setup" in args:
        from .setup import wizard
        i = args.index("--setup")
        return wizard(args[i + 1] if len(args) > i + 1 else None)
    if "--help" in args or "-h" in args:
        print(__doc__)
        return 0
    return run(args)
