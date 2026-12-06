"""MVP milestone tests: language rules, Adzuna paging, prompt languages. Offline."""
import pytest

from bots.hireme import language, scoring, sources

PROFILE = {"languages": ["English (native)", "Bengali (native)", "Hindi (fluent)", "Spanish (in progress)"],
           "targets": {"roles": ["Sales Engineer"], "seniority": ["junior"], "remote": "any"},
           "location": "Barcelona"}

# (title, description, expected blocker or None, spanish flag)
DROPS = [
    ("Swedish-speaking SDR", "Outbound sales.", "swedish"),
    ("Account Manager", "Fluent in German and English required.", "german"),
    ("BDR", "French speaker with excellent English.", "french"),
    ("SDR Dutch Market", "Join our growing team.", "dutch"),
    ("AE", "Native Italian required.", "italian"),
    ("SDR", "Languages: English, Norwegian", "norwegian"),
    ("SDR DACH", "Outbound prospecting", "german"),
    ("Sales Engineer", "You are a Danish speaker and love tech.", "danish"),
    ("Data Scientist", "Strong command of Portuguese is mandatory.", "portuguese"),
    ("SDR Nordics", "Own the region.", "swedish"),
    ("Account Executive", "Finnish language skills are essential.", "finnish"),
    ("BDR", "Business-level German is a must.", "german"),
]
KEEPS = [
    ("AI Engineer", "Python, ML. German is a plus."),
    ("Sales Engineer", "Work in English. We have offices in Germany, France and Italy."),
    ("ML Engineer", "English-only team. Italian nice to have."),
    ("SDR", "Our German-based startup builds tools. You write English every day."),
    ("Account Manager", "Excellent English. French would be an advantage."),
    ("BDR", "Hindi or Bengali speakers welcome. English required."),
    ("Data Scientist", "We value strong English and Python skills."),
    ("Sales Engineer", "Remote across Europe, all communication in English."),
]


@pytest.mark.parametrize("title,desc,blocker", DROPS)
def test_required_foreign_language_is_dropped(title, desc, blocker):
    assert language.check({"title": title, "description": desc}, PROFILE)[0] == blocker


@pytest.mark.parametrize("title,desc", KEEPS)
def test_english_roles_and_soft_mentions_are_never_dropped(title, desc):
    assert language.check({"title": title, "description": desc}, PROFILE) == (None, False)


def test_spanish_required_or_written_goes_to_the_spanish_filter_not_the_drop_list():
    assert language.check({"title": "Account Manager", "description": "Spanish fluent required, English"}, PROFILE) == (None, True)
    es = ("Buscamos un comercial con experiencia en ventas para la empresa. Se ofrece contrato indefinido y las "
          "funciones incluyen la gestión de clientes en el mercado español, con un equipo de más de diez personas "
          "que trabajan en la oficina de Barcelona para el desarrollo de negocio y la captación de nuevos clientes.")
    assert language.check({"title": "Comercial", "description": es}, PROFILE) == (None, True)


def test_spanish_stops_being_special_once_the_candidate_speaks_it():
    p = dict(PROFILE, languages=["English (native)", "Spanish (fluent)"])
    assert language.check({"title": "AM", "description": "Spanish fluent required"}, p) == (None, False)


def test_candidate_languages_are_parsed_and_described():
    can, learning = language.parse_candidate(PROFILE)
    assert can == {"english", "bengali", "hindi"} and learning == {"spanish"}
    assert "Spanish" in language.describe_candidate(PROFILE) and "not working level" in language.describe_candidate(PROFILE)


def test_the_score_prompt_carries_the_candidate_languages(monkeypatch):
    seen = {}
    monkeypatch.setattr(scoring.llm, "complete_json", lambda prompt, **k: seen.update(p=prompt) or {"scores": {}})
    scoring.evaluate_llm({"source": "x", "title": "t", "company": "c", "description": "d"}, PROFILE, "cv")
    assert "Working languages: Bengali, English, Hindi" in seen["p"] and "REQUIRES a language" in seen["p"]


def test_adzuna_reads_more_than_page_one_and_stops_when_a_page_is_short(monkeypatch):
    monkeypatch.setenv("ADZUNA_APP_ID", "i")
    monkeypatch.setenv("ADZUNA_APP_KEY", "k")
    monkeypatch.setenv("HIREME_ADZUNA_PAGES", "3")
    urls = []

    class R:
        status_code = 200
        def __init__(self, n): self.n = n
        def json(self): return {"results": [{"id": "%d-%d" % (len(urls), i), "title": "t", "company": {"display_name": "c"},
                                             "location": {"display_name": "x"}, "description": "d", "redirect_url": "http://e"} for i in range(self.n)]}

    def fake_get(url, params=None, timeout=0):
        urls.append(url)
        return R(2 if url.endswith("/3") else 3)         # per page = 3: pages 1,2 full, 3 short

    monkeypatch.setattr(sources.requests, "get", fake_get)
    out = sources.fetch_adzuna({"search": {"queries": [{"what": "x", "where": "Spain"}], "results_per_query": 3}})
    assert [u.rsplit("/", 1)[1] for u in urls] == ["1", "2", "3"] and len(out) == 8
    urls.clear()
    monkeypatch.setenv("HIREME_ADZUNA_PAGES", "1")
    sources.fetch_adzuna({"search": {"queries": [{"what": "x", "where": "Spain"}], "results_per_query": 3}})
    assert len(urls) == 1


# ---- Quinn M1 review fixes -------------------------------------------------
PROFILE_L = {"languages": ["English (native)", "Bengali (native)", "Hindi (fluent)", "Spanish (in progress)"]}
_PAD = " We are a growing team and you will work with customers every day to build great things together."


def _blocked(title, desc):
    from bots.hireme import language
    return language.check({"title": title, "description": desc + _PAD}, PROFILE_L)[0]


def test_negated_and_soft_mentions_are_kept():
    for d in ("German not required.", "German language not required.", "Knowledge of German or French is welcome.",
              "German is helpful.", "French preferably.", "We polish the pitch and help you sharpen it.",
              "You will speak with German clients.", "speak to French customers daily.",
              "Excellent understanding of the German market."):
        assert _blocked("Account Executive", d) is None, d


def test_foreign_language_written_postings_are_dropped():
    de = ("Wir suchen einen Vertriebsmitarbeiter für unser Team. Sie sind für die Betreuung der Kunden verantwortlich "
          "und arbeiten mit einem starken Team zusammen. Wir bieten Ihnen eine Stelle mit viel Verantwortung und "
          "eine gute Bezahlung. Sie haben Erfahrung im Vertrieb und sind nicht schüchtern, mit Kunden zu sprechen.")
    ca = ("Es requereix català i anglès. Som una empresa que busca una persona per al nostre equip de vendes, amb "
          "experiència i ganes de créixer. Els candidats han de treballar amb els clients i amb els nostres socis "
          "per a tots els projectes que ens encarreguem de gestionar durant l'any.")
    assert _blocked("Sales Rep", de) == "german"
    assert _blocked("Sales Rep", ca) == "catalan"


def test_more_languages_and_real_requirements_still_drop():
    assert _blocked("SDR", "Fluent Catalan required.") == "catalan"
    assert _blocked("SDR", "Native Ukrainian speaker needed.") == "ukrainian"
    assert _blocked("SDR", "Fluent Polish is required.") == "polish"
    assert _blocked("SDR", "Fluent German required.") == "german"


# ---- M2: company boards -----------------------------------------------------
GH = {"jobs": [
    {"id": 1, "title": "Sales Development Representative", "absolute_url": "https://boards.greenhouse.io/x/jobs/1",
     "location": {"name": "Remote - EMEA"}, "content": "&lt;p&gt;Outbound&lt;/p&gt; English", "first_published": "2026-12-01T10:00:00Z"},
    {"id": 2, "title": "Sales Development Representative", "absolute_url": "https://boards.greenhouse.io/x/jobs/2",
     "location": {"name": "New York, United States"}, "content": "x"},
    {"id": 3, "title": "VP of Sales", "absolute_url": "https://boards.greenhouse.io/x/jobs/3", "location": {"name": "Madrid"}},
    {"id": 4, "title": "Office Chef", "absolute_url": "https://boards.greenhouse.io/x/jobs/4", "location": {"name": "Madrid"}},
]}
LV = [{"id": "a1", "text": "Junior Data Scientist", "hostedUrl": "https://jobs.lever.co/x/a1", "createdAt": 1764576000000,
       "categories": {"location": "Barcelona, Spain"}, "descriptionPlain": "Python and SQL", "workplaceType": "hybrid"},
      {"id": "a2", "text": "AI Engineer", "hostedUrl": "https://jobs.lever.co/x/a2", "createdAt": 1764576000000,
       "categories": {"location": "Remote"}, "descriptionPlain": "LLMs", "workplaceType": "remote"}]
AB = {"jobs": [{"id": "z1", "title": "Solutions Engineer", "location": "Madrid", "jobUrl": "https://jobs.ashbyhq.com/x/z1",
                "descriptionPlain": "Customers", "publishedAt": "2026-12-02T08:00:00Z", "isRemote": False},
               {"id": "z2", "title": "Account Executive", "location": "San Francisco", "jobUrl": "https://jobs.ashbyhq.com/x/z2"}]}


def test_board_fetchers_keep_target_roles_in_spain_europe_or_remote_and_link_back(monkeypatch):
    class R:
        status_code = 200
        def __init__(self, data): self.data = data
        def json(self): return self.data
    pages = {"https://boards-api.greenhouse.io/v1/boards/g/jobs?content=true": GH,
             "https://api.lever.co/v0/postings/l?mode=json": LV,
             "https://api.ashbyhq.com/posting-api/job-board/a": AB}
    monkeypatch.setattr(sources.requests, "get", lambda url, timeout=0: R(pages[url]))
    cos = [{"name": "G", "kind": "greenhouse", "token": "g"}, {"name": "L", "kind": "lever", "token": "l"},
           {"name": "A", "kind": "ashby", "token": "a"}]
    jobs = sources.fetch_boards({}, cos)
    assert sorted(j["title"] for j in jobs) == ["AI Engineer", "Junior Data Scientist", "Sales Development Representative",
                                                "Solutions Engineer"]
    gh = [j for j in jobs if j["company"] == "G"][0]
    assert gh["url"].startswith("https://boards.greenhouse.io/") and gh["source"] == "Company site"
    assert "<" not in gh["description"] and gh["id"] == "gh:g:1"
    assert all(j["posted"] == "" for j in jobs)                 # board dates are unreliable: unknown age passes


def test_a_failing_board_does_not_stop_the_others(monkeypatch, capsys):
    class R:
        status_code = 200
        def json(self): return GH
    def get(url, timeout=0):
        if "/bad" in url:
            raise sources.requests.RequestException("boom")
        return R()
    monkeypatch.setattr(sources.requests, "get", get)
    jobs = sources.fetch_boards({}, [{"name": "Bad", "kind": "greenhouse", "token": "bad"},
                                    {"name": "G", "kind": "greenhouse", "token": "g"}])
    assert len(jobs) == 1 and "Bad" in capsys.readouterr().err


def test_companies_file_is_valid_and_editable():
    cos = sources.load_companies()
    assert 25 <= len(cos) <= 40
    assert all(c["kind"] in sources.BOARD_URLS for c in cos)
    assert len({(c["kind"], c["token"]) for c in cos}) == len(cos)


# ---- M2: remote feeds + call limits -------------------------------------------
def test_remote_feeds_credit_and_link_back_and_obey_the_daily_call_cap(monkeypatch):
    calls = []

    class R:
        status_code = 200
        def __init__(self, data): self.data = data
        def json(self): return self.data
    rem = {"jobs": [{"id": 7, "title": "Sales Development Representative", "company_name": "Acme", "url": "https://remotive.com/remote-jobs/sales/x-7",
                     "candidate_required_location": "Worldwide", "description": "<p>Outbound</p>", "publication_date": "2026-12-03T09:00:00"},
                    {"id": 8, "title": "Account Executive", "company_name": "B", "url": "https://remotive.com/remote-jobs/sales/y-8",
                     "candidate_required_location": "USA Only", "description": "x"}]}
    jb = {"jobs": [{"id": 9, "jobTitle": "Business Development Representative", "companyName": "C", "url": "https://jobicy.com/jobs/9",
                    "jobGeo": "Europe", "jobExcerpt": "Sell things", "pubDate": "2026-12-03 10:00:00"}]}
    monkeypatch.setattr(sources.requests, "get",
                        lambda url, params=None, timeout=0: calls.append(url) or R(rem if "remotive" in url else jb))
    store = {}
    monkeypatch.setattr(sources, "throttle_store", store)
    a = sources.fetch_remotive({})
    assert [j["title"] for j in a] == ["Sales Development Representative"] and a[0]["url"].startswith("https://remotive.com/")
    assert a[0]["source"] == "Remotive"
    assert sources.fetch_remotive({}) == [] and len(calls) == 1          # 6 h gap: the next run makes no call
    b = sources.fetch_jobicy({})
    assert b[0]["source"] == "Jobicy" and b[0]["url"] == "https://jobicy.com/jobs/9"
    # 4 per 24 h, whatever the schedule: simulate a run every 4 hours for two days
    store.clear()
    calls.clear()
    t0 = 1_700_000_000
    for i in range(12):
        sources._may_call("remotive", now=t0 + i * 4 * 3600) and calls.append(i)
    assert len(calls) <= 8 and all(b - a >= 2 for a, b in zip(calls, calls[1:]))
    day = [t for t in (t0 + i * 4 * 3600 for i in calls) if t0 <= t < t0 + 86400]
    assert len(day) <= 4


def test_remote_feeds_make_no_call_without_a_throttle_store(monkeypatch):
    monkeypatch.setattr(sources, "throttle_store", None)
    monkeypatch.setattr(sources.requests, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))
    assert sources.fetch_remotive({}) == [] and sources.fetch_jobicy({}) == []


def test_place_and_role_rules_from_the_m2_review():
    ok = sources.place_ok
    for yes in ("Madrid", "Barcelona, Spain", "Remote", "Remote, EMEA", "Remote - Europe", "Worldwide",
                "Remote: Germany, Romania, Bosnia, Spain", "Dublin", "Amsterdam, Netherlands", "Remote - Germany"):
        assert ok(yes), yes
    for no in ("Remote - Americas", "North and South America", "Remote - Asia Pacific", "Remote - Middle East",
               "Remote - UK", "London, UK", "Remote - United States", "US-NYC; US-SF; US-Chicago", "San Francisco Austin, New York",
               "Chicago, US Remote, SF, NYC", "Zurich, Switzerland"):
        assert not ok(no), no
    for yes in ("Account Executive", "Customer Success Manager", "Data Analyst", "Research Scientist", "MLOps Engineer",
                "SDR (Lead Generation)", "Account Manager II"):
        assert sources.role_ok(yes, {}), yes
    for no in ("ML Engineer III", "Sales Engineer - Federal", "Senior SDR", "Lead Data Scientist", "Office Chef"):
        assert not sources.role_ok(no, {}), no
    assert sources.role_ok("Founding GTM Associate", {"targets": {"roles": ["GTM Associate"]}})   # roles from the profile count


def test_a_language_at_the_end_of_a_title_is_a_requirement():
    for t in ("Account Manager (HVM) - French", "Account Manager - German", "SDR (German)", "BDR | Italian"):
        assert _blocked(t, "Sell software to customers.") is not None, t
    assert _blocked("Account Manager - English", "Sell software.") is None


def test_triage_model_is_picked_from_what_the_provider_really_has(monkeypatch):
    from core import llm
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "provider", lambda: "groq")
    monkeypatch.setenv("HIREME_TRIAGE_MODEL", "")
    monkeypatch.setattr(scoring, "_triage_pick", {})

    class R:
        status_code = 200
        def json(self): return {"data": [{"id": "openai/gpt-oss-120b"}, {"id": "openai/gpt-oss-20b"}]}
    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: R())
    assert scoring.triage_model() == "openai/gpt-oss-20b"
    monkeypatch.setattr(scoring, "_triage_pick", {})
    monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    assert scoring.triage_model() == ""                      # unknown: quick check off, old path


def test_quick_check_protects_account_and_customer_success_managers_but_not_senior_ones():
    for t in ("Account Manager", "Customer Success Manager (Remote)", "Junior Account Manager, SaaS"):
        assert scoring.protected_title(t, {}), t
    for t in ("Senior Account Manager", "Head of Customer Success Manager", "Director, Account Manager",
              "Key Account Manager", "Sales Manager"):
        assert not scoring.protected_title(t, {}), t


def test_quick_check_protects_ai_and_solutions_titles_but_not_senior_or_unrelated():
    prof = {"targets": {"roles": ["AI Solutions Engineer", "Sales Engineer"]}}
    for t in ("Sales Engineer, AI Agent Platform", "AI Solutions Engineer: Power Platform & AI Apps",
              "Remote Cybersecurity Sales Engineer", "Junior ML Engineer", "Data Scientist", "GenAI & Cloud AI Solutions Engineer"):
        assert scoring.protected_title(t, prof), t
    for t in ("Senior AI Solutions Engineer", "Key Account Manager", "Office Chef", "ML Engineering Manager"):
        assert not scoring.protected_title(t, prof), t
