"""`review N`: a CV review against one job, with the same never-invent guard as the CV pack."""
from bots.hireme import bot as hm
from bots.hireme import documents, replies
from bots.hireme.profile import load_profile, cv_text
from bots.hireme.tracker import Tracker
from core import llm
from core.memory import Memory

JOB = {"id": "t:1", "source": "t", "title": "AI Engineer", "company": "Acme Labs", "location": "Barcelona",
       "url": "https://example.com/j/1", "description": "Build LLM pipelines. 5 years of Kubernetes required.",
       "posted": "", "key": "acme|ai"}
EV = {"score": 4.0, "matches": ["Python"], "gaps": [{"gap": "Kubernetes", "mitigation": "learn it"}]}


def _profile():
    p = load_profile()
    return p, cv_text(p)


def test_parse_review_text_and_button():
    assert replies.parse_text("review 12") == ("review", 12)
    assert replies.parse_text("/review@my_bot #7") == ("review", 7)
    assert replies.parse_callback("hm:review:5") == ("review", 5)


def test_invented_strength_is_dropped(monkeypatch):
    p, cv = _profile()
    monkeypatch.setattr(llm, "complete_json", lambda *a, **k: {
        "verdict": "Apply after small fixes.",
        "strengths": [{"point": "Python and LLM work", "evidence": "Built a scheduled scraping + LLM scoring pipeline"},
                      {"point": "Kubernetes expert", "evidence": "Ran 40 clusters at Google"}],
        "gaps": [{"gap": "Kubernetes", "cover": "Do a short course first; say you are learning it."}],
        "tips": ["Move the pipeline bullet to the top."]})
    rv = documents.review(JOB, EV, p, cv, True)
    assert [s["point"] for s in rv["strengths"]] == ["Python and LLM work"]
    assert rv["dropped"] == 1
    assert rv["gaps"][0]["gap"] == "Kubernetes"


def test_no_llm_gives_keyword_review():
    p, cv = _profile()
    rv = documents.review(JOB, EV, p, cv, False)
    assert rv["strengths"][0]["point"] == "Python" and rv["gaps"][0]["gap"] == "Kubernetes"
    assert "no LLM" in rv["engine"]


def test_handle_review_sends_one_message_with_buttons(monkeypatch, tmp_path):
    from core.telegram import Telegram
    p, cv = _profile()
    mem = Memory(None, cap=100)
    tr = Tracker(mem)
    tr.add(JOB, EV)
    tg = Telegram("t", "1", dry_run=True)
    sent = []
    monkeypatch.setattr(tg, "send", lambda text, **k: sent.append((text, k)))
    monkeypatch.setattr(tg, "answer_callback", lambda *a, **k: None)
    out = hm.handle({"action": "review", "num": 1}, tg, tr, p, cv, False)
    assert out == "review #1"
    assert len(sent) == 2 and "CV review" in sent[1][0] and sent[1][1]["buttons"]


def test_review_unknown_job_says_so(monkeypatch):
    from core.telegram import Telegram
    p, cv = _profile()
    tr = Tracker(Memory(None, cap=100))
    tg = Telegram("t", "1", dry_run=True)
    sent = []
    monkeypatch.setattr(tg, "send", lambda text, **k: sent.append(text))
    monkeypatch.setattr(tg, "answer_callback", lambda *a, **k: None)
    assert hm.handle({"action": "review", "num": 99}, tg, tr, p, cv, False).startswith("unknown")
    assert "No job #99" in sent[0]
