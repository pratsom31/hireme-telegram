"""HireMe phase 1: alert cap + digest, LLM reliability. Offline; no live state."""
import json

import pytest

from core import config, llm
from bots.hireme import bot as hm, scoring


class FakeTG:
    fail_digest = False

    def __init__(self):
        self.sent, self.dry_run, self.configured, self.chat_id = [], False, True, "42"

    def send(self, text, buttons=None, chat_id=None, preview=True):
        if self.fail_digest and text.startswith("📋"):
            from core.telegram import TelegramError
            raise TelegramError("telegram sendMessage failed: Bad Gateway")
        self.sent.append(text)

    def send_file(self, path, caption="", chat_id=None):
        self.sent.append("FILE:" + path.name)

    def answer_callback(self, *a, **k):
        pass

    def updates(self, offset=None):
        return []


def _job(n):
    return {"id": "t:%d" % n, "source": "Test", "url": "https://example.com/j/%d" % n,
            "title": "Role %d" % n, "company": "Co %d" % n, "location": "Barcelona",
            "description": "Sales development role. " * 20, "posted": ""}


def _ev(score=4.0):
    return {"score": score, "archetype": "SDR", "why": "ok", "gaps": [],
            "legitimacy": {"tier": "High Confidence"}}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "load_dotenv", lambda *a, **k: None)
    for n in ("RAPIDAPI_KEY", "ADZUNA_APP_ID", "ADZUNA_APP_KEY", "HIREME_BOT_TOKEN",
              "HIREME_CHAT_ID", "HIREME_MAX_MSGS", "HIREME_UPDATE"):
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setenv("PROFILE_PATH", str(config.ROOT / "sample_profile.json"))
    monkeypatch.setenv("STATE_DIR", str(tmp_path))
    monkeypatch.setenv("HIREME_STATE", str(tmp_path / "hm.json"))
    monkeypatch.setenv("RAPIDAPI_KEY", "test-not-a-real-key")   # a source counts as ready; scan is faked
    monkeypatch.setenv("HIREME_SOURCES", "linkedin")
    monkeypatch.setenv("HIREME_PACK_MAX", "0")        # apply packs only in the tests that ask for them
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setenv("HIREME_LIVENESS", "0")
    monkeypatch.setattr(llm, "available", lambda: True)
    fakes = []
    monkeypatch.setattr(hm.Telegram, "from_env",
                        staticmethod(lambda dry_run=False, bot="": fakes.append(FakeTG()) or fakes[-1]))
    return fakes


def _run_with(monkeypatch, jobs, evaluate):
    monkeypatch.setattr(hm, "scan", lambda profile, samples, log: jobs)
    monkeypatch.setattr(scoring, "evaluate", evaluate)
    return hm.run([])


def test_default_cap_is_5_cards_plus_one_digest_of_the_rest(env, monkeypatch):
    jobs = [_job(i) for i in range(21)]
    # profile max_messages_per_run=10 must not win: the env/default cap does
    assert _run_with(monkeypatch, jobs, lambda j, p, c, u: _ev(5 - int(j["id"][2:]) * 0.01)) == 0
    sent = env[0].sent
    cards = [t for t in sent if t.startswith("🎯")]
    digests = [t for t in sent if t.startswith("📋")]
    assert len(cards) == 5 and len(digests) == 1 and len(sent) == 6
    lines = [l for l in digests[0].splitlines()[1:] if not l.startswith("🕒")]
    assert digests[0].splitlines()[-1].startswith("🕒 Last scan")      # heartbeat
    assert len(lines) == 16 and all("example.com/j/" in l and "·" in l for l in lines)
    assert "#6 ·" in lines[0]                          # numbered, so `cv 6` works from the digest


def test_hireme_max_msgs_variable_changes_the_cap(env, monkeypatch):
    monkeypatch.setenv("HIREME_MAX_MSGS", "2")
    _run_with(monkeypatch, [_job(i) for i in range(6)], lambda j, p, c, u: _ev())
    sent = env[0].sent
    assert sum(t.startswith("🎯") for t in sent) == 2 and sum(t.startswith("📋") for t in sent) == 1


def test_no_digest_when_everything_fits(env, monkeypatch):
    _run_with(monkeypatch, [_job(i) for i in range(3)], lambda j, p, c, u: _ev())
    assert [t[:1] for t in env[0].sent] == ["🎯"] * 3


def test_no_duplicates_across_runs(env, monkeypatch):
    jobs = [_job(i) for i in range(8)]
    _run_with(monkeypatch, jobs, lambda j, p, c, u: _ev())
    first = len(env[0].sent)
    assert first == 6                                   # 5 cards + 1 digest (3 jobs)
    _run_with(monkeypatch, jobs, lambda j, p, c, u: _ev())   # same jobs still on the board
    assert env[1].sent == []                            # nothing re-sent, digest jobs included


def test_digest_stays_under_telegram_limit():
    rest = [(i, dict(_job(i), title="T" * 80, company="C" * 40), _ev()) for i in range(200)]
    text = hm.format_digest(rest)
    assert len(text) < 4096 and "more (reply" in text


# ---------------------------------------------------------------- LLM reliability
def _resp(status, body):
    class R:
        status_code, headers = status, {}
        text = json.dumps(body)

        def json(self):
            return body
    return R()


def test_groq_default_model_is_the_working_one():
    assert llm.PROVIDERS["groq"][2] == "openai/gpt-oss-120b"


def test_model_404_raises_unavailable(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: _resp(404, {"error": {"message": "no model"}}))
    with pytest.raises(llm.ModelUnavailableError):
        llm.complete_json("p")


def test_scoring_stops_after_first_model_404_and_alerts_once(env, monkeypatch):
    calls = []

    def boom(j, p, c, u):
        calls.append(j["id"])
        raise llm.ModelUnavailableError("groq HTTP 404: model does not exist")

    jobs = [_job(i) for i in range(10)]
    assert _run_with(monkeypatch, jobs, boom) == hm.MODEL_DOWN_EXIT   # run goes red, after the alert
    assert len(calls) == 1                                # not 10 failures
    alerts = [t for t in env[0].sent if "model is unavailable" in t]
    assert len(alerts) == 1
    assert _run_with(monkeypatch, jobs, boom) == hm.MODEL_DOWN_EXIT   # still down next run: no second alert
    assert not [t for t in env[1].sent if "model is unavailable" in t]
    assert len(calls) == 2                                # unscored jobs retried, one call each run


def test_bad_json_retries_once_without_json_mode_and_more_tokens(monkeypatch, capsys):
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    bodies = []

    def post(url, headers=None, json=None, timeout=0):
        bodies.append(json)
        if len(bodies) == 1:
            return _resp(400, {"error": {"message": "Failed to validate JSON",
                                         "failed_generation": "{\"a\": 1, \"b\":"}})
        return _resp(200, {"choices": [{"message": {"content": "```json\n{\"ok\": true}\n```"}}]})

    monkeypatch.setattr(llm.requests, "post", post)
    assert llm.complete_json("p", max_tokens=1200) == {"ok": True}
    assert len(bodies) == 2
    assert "response_format" in bodies[0] and "response_format" not in bodies[1]
    assert bodies[1]["max_tokens"] == 2400
    assert "discarded reply length=13" in capsys.readouterr().err   # evidence for truncation vs slip


def test_bad_json_retry_happens_only_once(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    n = []
    monkeypatch.setattr(llm.requests, "post",
                        lambda *a, **k: n.append(1) or _resp(400, {"error": {"message": "Failed to validate JSON"}}))
    with pytest.raises(llm.JSONValidationError):
        llm.complete_json("p")
    assert len(n) == 2


def test_digest_href_is_attribute_escaped():
    job = dict(_job(1), url='https://example.com/a"onmouseover="x&y=1')
    text = hm.format_digest([(7, job, _ev())])
    assert 'href="https://example.com/a&quot;onmouseover=&quot;x&amp;y=1"' in text
    assert 'a"onmouseover' not in text


def test_failed_digest_send_keeps_jobs_unseen_and_retries_next_run(env, monkeypatch):
    jobs = [_job(i) for i in range(8)]
    FakeTG.fail_digest = True
    try:
        _run_with(monkeypatch, jobs, lambda j, p, c, u: _ev())
    finally:
        FakeTG.fail_digest = False
    first = env[0].sent
    assert sum(t.startswith("🎯") for t in first) == 5 and not any(t.startswith("📋") for t in first)
    _run_with(monkeypatch, jobs, lambda j, p, c, u: _ev())    # digest works now
    second = env[1].sent
    assert [t[:1] for t in second] == ["🎯"] * 3              # the 3 unsent jobs come back, once
    assert second[0].startswith("🎯 <b>#6 ")
    _run_with(monkeypatch, jobs, lambda j, p, c, u: _ev())
    assert env[2].sent == []                                  # and then never again


def test_groq_400_model_gone_is_unavailable_but_json_400_is_not(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    for msg in ("The model `x` has been decommissioned and is no longer supported.",
                "The model `x` does not exist or you do not have access to it."):
        monkeypatch.setattr(llm.requests, "post", lambda *a, m=msg, **k: _resp(400, {"error": {"message": m}}))
        with pytest.raises(llm.ModelUnavailableError):
            llm.complete("p")
    monkeypatch.setattr(llm.requests, "post",
                        lambda *a, **k: _resp(400, {"error": {"message": "Failed to validate JSON"}}))
    with pytest.raises(llm.JSONValidationError):
        llm.complete("p")


# ---------------------------------------------------------------- budget + pre-rank
def _titled(n, title):
    return dict(_job(n), title=title)


def test_llm_budget_goes_to_the_best_keyword_matches_first(env, monkeypatch):
    monkeypatch.setenv("HIREME_LLM_BUDGET", "40")
    good = [_titled(i, "Sales Development Representative") for i in range(20)]
    meh = [_titled(100 + i, "Warehouse Operator") for i in range(40)]
    jobs = meh + good                      # the good ones are LAST in fetch order
    seen = []
    _run_with(monkeypatch, jobs, lambda j, p, c, u: seen.append(j["id"]) or _ev(2.0))
    assert len(seen) == 40
    assert all(("t:%d" % i) in seen for i in range(20))      # every good job was scored
    assert sum(i.startswith("t:1") and len(i) == 5 for i in seen) == 20   # plus 20 of the rest


def test_default_budget_is_25_and_env_overrides(env, monkeypatch):
    seen = []
    jobs = [_job(i) for i in range(60)]
    _run_with(monkeypatch, jobs, lambda j, p, c, u: seen.append(1) or _ev(2.0))
    assert len(seen) == 25
    monkeypatch.setenv("HIREME_LLM_BUDGET", "7")
    seen.clear()
    _run_with(monkeypatch, [_job(100 + i) for i in range(20)], lambda j, p, c, u: seen.append(1) or _ev(2.0))
    assert len(seen) == 7


def test_scoring_stops_at_the_time_limit_and_leaves_the_rest_unmarked(env, monkeypatch, capsys):
    monkeypatch.setenv("HIREME_SCORE_SECONDS", "100")
    clock = FakeClock()
    monkeypatch.setattr(hm, "time", clock)
    seen = []

    def slow(j, p, c, u):
        seen.append(j["id"])
        clock.now += 60                      # each job takes a minute
        return _ev(2.0)

    _run_with(monkeypatch, [_job(i) for i in range(10)], slow)
    assert len(seen) == 2                    # started at t=0, stopped once 100 s had passed
    assert "time limit" in capsys.readouterr().out


class FakeClock:
    """Replaces the `time` module in bot.py/llm.py: sleep() advances the clock instantly."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.now += s

    def __getattr__(self, name):                 # anything else (time.time, ...) is the real thing
        import time as real
        return getattr(real, name)


def _groq_429(monkeypatch, clock, retry_after="60", calls=None):
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setattr(hm, "time", clock)
    monkeypatch.setattr(llm, "time", clock)

    def post(*a, **k):
        if calls is not None:
            calls.append(clock.now)
        clock.now += 1                           # a request takes 1 s

        class R:
            status_code, text, headers = 429, "rate limited", {"retry-after": retry_after}
        return R()
    monkeypatch.setattr(llm.requests, "post", post)


def test_persistent_429_stops_fast_alerts_once_and_retries_next_run(env, monkeypatch):
    clock, calls = FakeClock(), []
    _groq_429(monkeypatch, clock, "60", calls)
    monkeypatch.setattr(hm.scoring, "evaluate", scoring.evaluate)   # the real call path, no fake scorer
    monkeypatch.setattr(hm, "scan", lambda profile, samples, log: [_job(i) for i in range(30)])
    monkeypatch.setenv("HIREME_PACK_MAX", "3")
    assert hm.run([]) == 0
    assert clock.now < 600                       # was ~12.6 min before; far below the 15-min timeout
    assert len(calls) == 6                       # 2 jobs x 3 attempts, then it stopped
    # no sleep after the last attempt of a job: 2 sleeps x 60 s per job, not 3
    assert clock.now == pytest.approx(2 * (3 * 1 + 2 * 60))
    alerts = [t for t in env[0].sent if "rate-limited" in t]
    assert len(alerts) == 1 and not any(t.startswith("FILE:") for t in env[0].sent)
    # next run, still limited: unscored jobs were not marked seen, but no second alert
    clock.now = 0
    hm.run([])
    assert not [t for t in env[1].sent if "rate-limited" in t]
    assert len(calls) == 12                      # the same jobs were tried again


def test_retry_after_over_60s_means_stop_not_wait(env, monkeypatch):
    clock, calls = FakeClock(), []
    _groq_429(monkeypatch, clock, "300", calls)
    monkeypatch.setattr(hm.scoring, "evaluate", scoring.evaluate)
    monkeypatch.setattr(hm, "scan", lambda profile, samples, log: [_job(i) for i in range(10)])
    hm.run([])
    assert len(calls) == 1 and clock.now < 5     # one request, no waiting at all
    assert len([t for t in env[0].sent if "rate-limited" in t]) == 1


def test_one_transient_429_does_not_stop_scoring(env, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(hm, "time", clock)
    n = []

    def flaky(j, p, c, u):
        n.append(1)
        if len(n) == 1:
            raise llm.RateLimitError("groq failed after 3 tries (HTTP 429)")
        return _ev(2.0)

    _run_with(monkeypatch, [_job(i) for i in range(6)], flaky)
    assert len(n) == 6 and not [t for t in env[0].sent if "rate-limited" in t]


def test_packs_skipped_when_little_time_is_left(env, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(hm, "time", clock)
    monkeypatch.setenv("HIREME_PACK_MAX", "3")
    monkeypatch.setenv("HIREME_RUN_SECONDS", "500")
    monkeypatch.setenv("HIREME_SCORE_SECONDS", "480")
    _fake_tailor(monkeypatch, [])

    def slow(j, p, c, u):
        clock.now += 450                     # one slow job leaves 50 s of the 500 s allowance
        return _ev(4.9)

    _run_with(monkeypatch, [_job(1)], slow)
    assert sum(t.startswith("🎯") for t in env[0].sent) == 1      # the card still goes out
    assert not any(t.startswith("FILE:") for t in env[0].sent)    # the pack is skipped


# ---------------------------------------------------------------- Arbeitnow source
def test_arbeitnow_normalises_and_keeps_only_role_like_titles(monkeypatch):
    from bots.hireme import sources
    data = {"data": [
        {"slug": "a-1", "company_name": "Acme", "title": "Machine Learning Engineer (m/w/d)",
         "description": "<p>Build <b>models</b></p>", "remote": True, "url": "https://www.arbeitnow.com/jobs/a-1",
         "location": "Berlin", "created_at": 1764860000},
        {"slug": "b-2", "company_name": "Shop", "title": "Warehouse Operator", "description": "x",
         "remote": False, "url": "https://www.arbeitnow.com/jobs/b-2", "location": "Köln", "created_at": 1764860000},
    ]}

    class R:
        status_code, text = 200, ""
        def json(self): return data

    monkeypatch.setattr(sources.requests, "get", lambda *a, **k: R())
    jobs = sources.fetch_arbeitnow({"targets": {"roles": ["Machine Learning Engineer", "Data Scientist"]}})
    assert [j["id"] for j in jobs] == ["arbeitnow:a-1"]
    j = jobs[0]
    assert j["source"] == "Arbeitnow" and j["description"] == "Build models" and j["remote"] is True
    assert j["posted"].startswith("2025-12-04") and j["url"].startswith("https://www.arbeitnow.com/")
    assert "arbeitnow" in sources.SOURCES and sources.REQUIRED["arbeitnow"] == ()


# ---------------------------------------------------------------- apply pack
def _fake_tailor(monkeypatch, prompts):
    def fake(prompt, system="", **kw):
        prompts.append(prompt)
        return {"summary": "Sales graduate.", "skills": ["Sales"], "experience": [],
                "cover_letter": "Hello team.\n\nKind regards"}
    monkeypatch.setattr(llm, "complete_json", fake)


def test_apply_pack_only_for_high_scores_max_three_with_buttons_and_versions(env, monkeypatch):
    monkeypatch.setenv("HIREME_PACK_MAX", "3")
    _fake_tailor(monkeypatch, [])
    scores = {0: 4.6, 1: 4.5, 2: 4.4, 3: 4.3, 4: 4.25, 5: 3.9}
    _run_with(monkeypatch, [_job(i) for i in range(6)], lambda j, p, c, u: _ev(scores[int(j["id"][2:])]))
    sent = env[0].sent
    files = [t for t in sent if t.startswith("FILE:")]
    assert len(files) == 6                                  # 3 packs x (CV + letter), not 5 or 6
    assert sum("Generated text" in t for t in sent) == 3
    assert all(f.endswith(".pdf") for f in files)
    # the pack follows its own card: card #1, then its files, then the next card
    assert [t[:1] for t in sent[:4]] == ["🎯", "F", "F", "⚠"]


def test_pack_versions_recorded_with_hash_and_note_regenerates(env, monkeypatch, tmp_path):
    from bots.hireme import replies
    from bots.hireme.tracker import Tracker
    from core.memory import Memory
    prompts = []
    _fake_tailor(monkeypatch, prompts)
    monkeypatch.setenv("HIREME_PACK_MAX", "1")
    _run_with(monkeypatch, [_job(1)], lambda j, p, c, u: _ev(4.8))
    mem = Memory(tmp_path / "hm.json", cap=100)
    rec = Tracker(mem).get(1)
    v = rec["versions"][0]
    assert len(v["cv_sha256"]) == 64 and v["cv_file"].startswith("cv-") and v["note"] == ""
    assert rec["status"] == "cv sent"
    # `cv 1 shorter` parses to a note and regenerates with it in the prompt
    assert replies.parse_text("cv 1 shorter") == ("cv", 1, "shorter")
    assert replies.parse_text("12") == ("cv", 12)               # unchanged
    assert replies.parse_text("applied 3") == ("applied", 3)    # unchanged
    from bots.hireme.profile import load_profile
    prof = load_profile()
    tg = FakeTG()
    tr = Tracker(mem)
    hm.handle({"action": "cv", "num": 1, "note": "shorter"}, tg, tr, prof, "cv text", True)
    assert "shorter" in prompts[-1]
    assert [x["note"] for x in tr.get(1)["versions"]] == ["", "shorter"]


def test_pack_failure_never_blocks_the_cards(env, monkeypatch):
    monkeypatch.setenv("HIREME_PACK_MAX", "3")
    monkeypatch.setattr(llm, "complete_json", lambda *a, **k: (_ for _ in ()).throw(llm.LLMError("boom")))
    assert _run_with(monkeypatch, [_job(i) for i in range(3)], lambda j, p, c, u: _ev(4.9)) == 0
    assert sum(t.startswith("🎯") for t in env[0].sent) == 3


# ---------------------------------------------------------------- tracker
def _tracker(tmp_path):
    from bots.hireme.tracker import Tracker
    from core.memory import Memory
    return Tracker(Memory(tmp_path / "t.json", cap=100))


def _add(tr, n, title="Role"):
    return tr.add(dict(_job(n), key="k%d" % n, title="%s %d" % (title, n)), _ev())


def test_status_history_and_followup_status(tmp_path):
    tr = _tracker(tmp_path)
    n = _add(tr, 1)
    tr.set_status(n, "cv sent")
    tr.set_status(n, "cv sent")                      # same status again: no duplicate entry
    tr.set_status(n, "follow-up")
    assert [h["status"] for h in tr.get(n)["history"]] == ["new", "cv sent", "follow-up"]
    from bots.hireme import replies
    assert replies.parse_text("follow-up 4") == ("follow-up", 4)
    assert replies.parse_text("/followup 4") == ("follow-up", 4)
    assert replies.parse_callback("hm:followup:4") == ("follow-up", 4)


def test_nudge_after_7_days_once_not_every_run(tmp_path):
    from datetime import datetime, timedelta, timezone
    tr = _tracker(tmp_path)
    a, b, c = _add(tr, 1), _add(tr, 2), _add(tr, 3)
    tr.set_status(a, "applied")
    tr.set_status(b, "cv sent")
    tr.set_status(c, "interview")                    # not a nudge status
    t0 = datetime.now(timezone.utc)
    assert tr.due_nudges(t0 + timedelta(days=6, hours=23)) == []
    day7 = t0 + timedelta(days=7, minutes=1)
    assert [r["num"] for r in tr.due_nudges(day7)] == [a, b]
    for r in tr.due_nudges(day7):
        tr.mark_nudged(r["num"])
    assert tr.due_nudges(day7 + timedelta(days=1)) == []       # not one per run
    tr.add_version(a, {"cv_file": "x"})                         # attaching a file is not a status change
    assert tr.due_nudges(day7 + timedelta(days=30)) == []
    tr.set_status(a, "follow-up")
    tr.set_status(a, "applied")                                 # a NEW stint at applied nudges again later
    assert [r["num"] for r in tr.due_nudges(day7 + timedelta(days=8))] == [a]


def test_run_sends_one_nudge_and_summary_counts(env, monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from bots.hireme.tracker import Tracker
    from core.memory import Memory
    mem = Memory(tmp_path / "hm.json", cap=100)
    tr = Tracker(mem)
    n = _add(tr, 1)
    tr.set_status(n, "applied")
    tr.get(n)["history"][-1]["at"] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    mem.save()
    _run_with(monkeypatch, [], lambda j, p, c, u: _ev())
    assert sum("for 7+ days" in t for t in env[0].sent) == 1
    _run_with(monkeypatch, [], lambda j, p, c, u: _ev())
    assert not any("for 7+ days" in t for t in env[1].sent)
    text = Tracker(Memory(tmp_path / "hm.json", cap=100)).summary()
    assert "applied 1" in text


def test_tracker_stays_bounded_and_drops_closed_entries_first(tmp_path):
    from bots.hireme import tracker as T
    tr = _tracker(tmp_path)
    for i in range(T.KEEP_JOBS + 5):
        n = _add(tr, i)
        tr.jobs[str(n)]["job"]["description"] = "x" * 10
    assert len(tr.jobs) == T.KEEP_JOBS
    big = dict(_job(9999), key="big", description="y" * 100000)
    n = tr.add(big, _ev())
    assert len(tr.get(n)["job"]["description"]) == T.KEEP_DESC
    victim = sorted(tr.jobs, key=int)[10]
    tr.set_status(victim, "skipped")
    _add(tr, 123456)
    assert victim not in tr.jobs                        # the closed entry went before older open ones


# ---------------------------------------------------------------- anti-invention guard
def _guard_inputs(monkeypatch):
    from bots.hireme import documents
    from bots.hireme.profile import cv_text, load_profile
    monkeypatch.setenv("PROFILE_PATH", str(config.ROOT / "sample_profile.json"))
    prof = load_profile()
    job = {"title": "Sales Development Representative", "company": "Acme Cloud",
           "location": "Madrid", "description": "Outbound prospecting for our SaaS platform."}
    return documents, prof, cv_text(prof), job


def _out(prof, **over):
    real = prof["cv"]["experience"][1]                       # Account Executive, Example SaaS Ltd
    out = {"summary": "Account executive with B2B software experience.",
           "skills": ["Python", "SQL"],
           "experience": [dict(real, bullets=list(real["bullets"]))],
           "cover_letter": "Dear Acme Cloud hiring team,\n\nI sold B2B software at Example SaaS Ltd. "
                           "I would like to help your SaaS platform grow.\n\nBest regards,\nAlex Rivera"}
    out.update(over)
    return out


def test_guard_keeps_a_truthful_pack_untouched(monkeypatch):
    documents, prof, cv, job = _guard_inputs(monkeypatch)
    out = documents._guard(_out(prof), prof, cv, job)
    assert out["review"] == []
    assert "Example SaaS Ltd" in out["cover_letter"] and out["summary"].startswith("Account executive")


def test_guard_drops_invented_bullet_degree_summary_and_letter_claims(monkeypatch):
    documents, prof, cv, job = _guard_inputs(monkeypatch)
    real = prof["cv"]["experience"][1]
    bad = _out(
        prof,
        summary="9 years of Kubernetes at scale. Holds a PhD in physics from MIT.",
        experience=[dict(real, bullets=["Led a team of 40 engineers and closed $12M in ARR",
                                        "Ran discovery calls and wrote proposals for technical buyers"])],
        cover_letter="Dear Acme Cloud hiring team,\n\nI spent 12 years at Google as CTO. "
                     "I sold B2B software at Example SaaS Ltd.\n\nBest regards,\nAlex Rivera")
    out = documents._guard(bad, prof, cv, job)
    text = out["summary"] + " " + out["cover_letter"] + " " + " ".join(out["experience"][0]["bullets"])
    for invented in ("Kubernetes", "PhD", "MIT", "$12M", "40 engineers", "Google", "CTO", "12 years"):
        assert invented not in text, invented
    assert out["experience"][0]["bullets"] == ["Ran discovery calls and wrote proposals for technical buyers"]
    assert "Example SaaS Ltd" in out["cover_letter"]              # the true sentence survives
    assert len(out["review"]) >= 4                                # everything dropped is listed


def test_guard_replaces_a_mostly_invented_letter_with_the_template(monkeypatch):
    documents, prof, cv, job = _guard_inputs(monkeypatch)
    out = documents._guard(_out(prof, cover_letter="I founded Initech in 2011. I won the Nobel Prize."),
                           prof, cv, job)
    assert "Initech" not in out["cover_letter"] and "Nobel" not in out["cover_letter"]
    assert any("template" in r for r in out["review"])


def test_guard_skill_match_is_whole_word(monkeypatch):
    documents, prof, cv, job = _guard_inputs(monkeypatch)
    out = documents._guard(_out(prof, skills=["c", "Rust", "Python", "sql"]), prof, cv, job)
    assert out["skills"] == ["Python", "sql"]        # "c" is inside "scikit-learn" etc. but is not a skill


def test_pack_message_asks_for_review_and_lists_removed_claims(env, monkeypatch):
    monkeypatch.setenv("HIREME_PACK_MAX", "1")
    prompts = []

    def fake(prompt, system="", **kw):
        return {"summary": "Fluent Kubernetes veteran of 9 years.", "skills": ["Python"], "experience": [],
                "cover_letter": "Hello team.\n\nKind regards"}
    monkeypatch.setattr(llm, "complete_json", fake)
    _run_with(monkeypatch, [_job(1)], lambda j, p, c, u: _ev(4.9))
    msg = [t for t in env[0].sent if "Generated text" in t][0]
    assert "read the CV and the letter before you send" in msg and "I only used what" not in msg
    assert "Needs review" in msg


# ---------------------------------------------------------------- 24 h heartbeat
def test_heartbeat_after_24h_of_silence_once_and_not_before(env, monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from core.memory import Memory
    path = tmp_path / "hm.json"

    def set_last(hours_ago):
        mem = Memory(path, cap=100)
        mem.set("last_msg_at", (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat())
        mem.save()

    set_last(23)
    _run_with(monkeypatch, [], lambda j, p, c, u: _ev())
    assert env[0].sent == []                                   # only 23 h quiet: stay silent
    set_last(25)
    _run_with(monkeypatch, [], lambda j, p, c, u: _ev())
    assert [t[:1] for t in env[1].sent] == ["🕒"] and "running" in env[1].sent[0]
    _run_with(monkeypatch, [], lambda j, p, c, u: _ev())       # the heartbeat itself reset the clock
    assert env[2].sent == []


def test_first_run_starts_the_clock_without_a_message(env, monkeypatch, tmp_path):
    from core.memory import Memory
    _run_with(monkeypatch, [], lambda j, p, c, u: _ev())
    assert env[0].sent == [] and Memory(tmp_path / "hm.json", cap=100).get("last_msg_at")


def test_any_message_resets_the_heartbeat_clock(env, monkeypatch, tmp_path):
    from core.memory import Memory
    _run_with(monkeypatch, [_job(1)], lambda j, p, c, u: _ev(4.0))
    assert env[0].sent and Memory(tmp_path / "hm.json", cap=100).get("last_msg_at")


# ---------------------------------------------------------------- step-3 follow-ups
def test_telegram_failure_logs_the_full_cause(env, monkeypatch, capsys):
    from core.telegram import TelegramError
    cause = "telegram sendMessage failed: " + "x" * 300 + " END"
    monkeypatch.setattr(FakeTG, "send", lambda self, *a, **k: (_ for _ in ()).throw(TelegramError(cause)))
    assert _run_with(monkeypatch, [_job(1)], lambda j, p, c, u: _ev()) == hm.TELEGRAM_DOWN_EXIT
    assert " END" in capsys.readouterr().out                    # not cut at 160 characters


def test_telegram_failure_keeps_matches_for_the_next_run(env, monkeypatch):
    from core.telegram import TelegramError
    jobs = [_job(i) for i in range(3)]
    orig = FakeTG.send
    monkeypatch.setattr(FakeTG, "send", lambda self, *a, **k: (_ for _ in ()).throw(TelegramError("down")))
    assert _run_with(monkeypatch, jobs, lambda j, p, c, u: _ev()) == hm.TELEGRAM_DOWN_EXIT
    monkeypatch.setattr(FakeTG, "send", orig)
    assert _run_with(monkeypatch, jobs, lambda j, p, c, u: _ev()) == 0
    assert sum(t.startswith("🎯") for t in env[1].sent) == 3    # nothing was lost, nothing doubled


def test_per_search_counts_use_numbers_not_masked_text(monkeypatch):
    from bots.hireme import sources
    monkeypatch.setenv("ADZUNA_APP_ID", "a")
    monkeypatch.setenv("ADZUNA_APP_KEY", "b")

    class R:
        status_code, text = 200, ""
        def json(self):
            return {"results": [{"id": 1, "title": "t", "company": {"display_name": "c"},
                                 "location": {"display_name": "l"}, "redirect_url": "u",
                                 "description": "d", "created": ""}]}
    monkeypatch.setattr(sources.requests, "get", lambda *a, **k: R())
    prof = {"search": {"queries": [{"what": "Secret Query One"}, {"what": "Secret Query Two"}],
                       "adzuna_country": "es"}}
    jobs = sources.fetch_adzuna(prof)
    assert [j["query"] for j in jobs] == ["q1", "q2"]


def test_groq_failed_to_generate_json_retries_once(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    bodies = []

    def post(url, headers=None, json=None, timeout=0):
        bodies.append(json)
        if len(bodies) == 1:
            return _resp(400, {"error": {"message": "Failed to generate JSON. Please adjust your prompt."}})
        return _resp(200, {"choices": [{"message": {"content": "{\"ok\": 1}"}}]})
    monkeypatch.setattr(llm.requests, "post", post)
    assert llm.complete_json("p", max_tokens=100) == {"ok": 1} and len(bodies) == 2
    assert "response_format" not in bodies[1] and bodies[1]["max_tokens"] == 200


def test_rate_limit_inside_a_pack_stops_the_remaining_packs_with_one_line(env, monkeypatch):
    monkeypatch.setenv("HIREME_PACK_MAX", "3")
    calls = []

    def limited(*a, **k):
        calls.append(1)
        raise llm.RateLimitError("groq failed after 3 tries (HTTP 429)")
    monkeypatch.setattr(llm, "complete_json", limited)
    assert _run_with(monkeypatch, [_job(i) for i in range(3)], lambda j, p, c, u: _ev(4.9)) == 0
    assert len(calls) == 1                                       # packs 2 and 3 were not even tried
    assert sum(t.startswith("🎯") for t in env[0].sent) == 3     # all cards still delivered
    assert sum("rate limit" in t for t in env[0].sent) == 1


def test_pack_min_remaining_is_300_seconds():
    assert hm.PACK_MIN_REMAINING == 300


def test_job_description_is_not_evidence_for_tools_or_numbers(monkeypatch):
    documents, prof, cv, _ = _guard_inputs(monkeypatch)
    job = {"title": "Sales Development Representative", "company": "Acme Cloud", "location": "Madrid",
           "description": "We use Kubernetes and Terraform. 5 years of experience required."}
    out = documents._guard(_out(
        prof, summary="Comfortable with Kubernetes and Terraform.",
        cover_letter="Dear Acme Cloud hiring team,\n\nI have 5 years of experience with Kubernetes. "
                     "I sold B2B software at Example SaaS Ltd.\n\nBest regards,\nAlex Rivera"), prof, cv, job)
    text = out["summary"] + out["cover_letter"]
    assert "Kubernetes" not in text and "Terraform" not in text and "5 years" not in text
    assert "Acme Cloud" in out["cover_letter"] and "Example SaaS Ltd" in out["cover_letter"]  # company/title ok


def test_spelled_out_years_are_flagged_like_digits(monkeypatch):
    documents, prof, cv, job = _guard_inputs(monkeypatch)
    out = documents._guard(_out(
        prof, cover_letter="Dear Acme Cloud hiring team,\n\nI have twelve years of sales leadership behind me. "
                           "Over a decade I built teams. I sold B2B software at Example SaaS Ltd.\n\n"
                           "Best regards,\nAlex Rivera"), prof, cv, job)
    assert "twelve years" not in out["cover_letter"] and "decade" not in out["cover_letter"]
    assert "Example SaaS Ltd" in out["cover_letter"]


def test_pack_skipped_for_lack_of_time_sends_one_line(env, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(hm, "time", clock)
    monkeypatch.setenv("HIREME_PACK_MAX", "3")
    monkeypatch.setenv("HIREME_RUN_SECONDS", "500")
    monkeypatch.setenv("HIREME_SCORE_SECONDS", "480")
    _fake_tailor(monkeypatch, [])

    def slow(j, p, c, u):
        clock.now += 450                      # 50 s of the 500 s allowance left (< 300)
        return _ev(4.9)

    _run_with(monkeypatch, [_job(1), _job(2)][:1], slow)
    sent = env[0].sent
    notes = [t for t in sent if "CV + letter skipped" in t]
    assert len(notes) == 1 and "#1" in notes[0] and "cv 1" in notes[0]
    assert not any(t.startswith("FILE:") for t in sent)
