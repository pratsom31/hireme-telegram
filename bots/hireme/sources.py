"""Job sources. Each returns a list of normalised job dicts:

    {id, source, title, company, location, url, description,
     salary, posted, remote}

LinkedIn (via RapidAPI)
    Default API: "LinkedIn Job Search API" (fantastic.jobs) on RapidAPI.
    Swap to another RapidAPI job API (e.g. JSearch) with RAPIDAPI_HOST and
    RAPIDAPI_PATH; the normaliser understands both response shapes.

Adzuna
    Free official API: https://developer.adzuna.com  (app id + app key).
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Callable, Dict, List

import requests

from core.config import env, env_int, redact

from . import rules

FIXTURES = Path(__file__).parent / "fixtures" / "sample_jobs.json"


def _clean(text) -> str:
    text = re.sub(r"<[^>]+>", " ", str(text or ""))
    return re.sub(r"\s+", " ", text).strip()


def _first(d: dict, *keys, default=""):
    for k in keys:
        v = d.get(k)
        if v not in (None, "", []):
            return v
    return default


def _loc(v) -> str:
    if isinstance(v, list):
        return ", ".join(_loc(x) for x in v[:3])
    if isinstance(v, dict):
        return v.get("display_name") or v.get("city") or ", ".join(
            str(x) for x in v.values() if isinstance(x, str))[:80]
    return str(v or "")


def job_key(title: str, company: str) -> str:
    """Same role reposted on two boards -> same key (cross-source dedupe)."""
    norm = lambda s: re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()
    return hashlib.sha1(("%s|%s" % (norm(company), norm(title))).encode()).hexdigest()[:12]


# --------------------------------------------------------------- LinkedIn
def normalise_rapidapi(item: dict) -> dict:
    title = _first(item, "title", "job_title")
    company = _first(item, "organization", "company", "employer_name", "company_name")
    if isinstance(company, dict):
        company = company.get("name", "")
    salary = _first(item, "salary_raw", "salary", "job_salary")
    if isinstance(salary, dict):
        v = salary.get("value") or {}
        salary = " ".join(str(x) for x in (v.get("minValue"), v.get("maxValue"),
                                           salary.get("currency")) if x)
    if not salary and item.get("job_min_salary"):
        salary = "%s–%s %s" % (item.get("job_min_salary"), item.get("job_max_salary"),
                               item.get("job_salary_currency") or "")
    location = _first(item, "locations_derived", "location", "job_city", "locations_raw")
    rid = _first(item, "id", "job_id", "url")
    arrangement = _first(item, "ai_work_arrangement")
    remote = arrangement in ("Remote Solely", "Remote OK") or bool(
        _first(item, "remote_derived", "job_is_remote", default=False))
    return {
        "id": "linkedin:%s" % rid,
        "source": "LinkedIn",
        "title": _clean(title),
        "company": _clean(company),
        "location": _clean(_loc(location)),
        "url": _first(item, "url", "job_apply_link", "linkedin_job_url", "job_google_link"),
        "description": _clean(_first(item, "description_text", "job_description",
                                     "description")),
        "salary": _clean(salary),
        "posted": str(_first(item, "date_posted", "job_posted_at_datetime_utc", "date_created")),
        "remote": remote,
    }


def fetch_linkedin(profile: dict) -> List[dict]:
    key = env("RAPIDAPI_KEY")
    if not key:
        raise RuntimeError("RAPIDAPI_KEY not set")
    host = env("RAPIDAPI_HOST", "linkedin-job-search-api.p.rapidapi.com")
    path = env("RAPIDAPI_PATH", "/active-jb")
    headers = {"x-rapidapi-key": key, "x-rapidapi-host": host}
    out: List[dict] = []
    limit = profile["search"].get("results_per_query", 30)
    days = profile["search"].get("max_age_days", 7)
    time_frame = "24h" if days <= 1 else "7d" if days <= 7 else "6m"
    for q in profile["search"]["queries"]:
        if "jsearch" in host:
            params = {"query": "%s in %s" % (q.get("what"), q.get("where", "")),
                      "num_pages": 1, "date_posted": "week"}
        else:
            params = {"title": '"%s"' % q.get("what"), "time_frame": time_frame,
                      "limit": min(limit, 100), "description_format": "text"}
            if q.get("where") and q["where"].lower() != "remote":
                params["location"] = '"%s"' % q["where"]
            if (q.get("where") or "").lower() == "remote":
                params["ai_work_arrangement"] = "Remote Solely"
        r = requests.get("https://%s%s" % (host, path), headers=headers, params=params,
                         timeout=45)
        if r.status_code >= 400:
            raise RuntimeError("RapidAPI HTTP %s: %s" % (r.status_code, redact(r.text[:160])))
        data = r.json()
        items = data.get("data", data) if isinstance(data, dict) else data
        out += [normalise_rapidapi(i) for i in (items or []) if isinstance(i, dict)]
    return out


# ----------------------------------------------------------------- Adzuna
def normalise_adzuna(item: dict) -> dict:
    lo, hi = item.get("salary_min"), item.get("salary_max")
    salary = ""
    if lo or hi:
        salary = "%s–%s (%s)" % (int(lo or 0), int(hi or 0),
                                 "estimate" if str(item.get("salary_is_predicted")) == "1"
                                 else "stated")
    return {
        "id": "adzuna:%s" % item.get("id"),
        "source": "Adzuna",
        "title": _clean(item.get("title")),
        "company": _clean((item.get("company") or {}).get("display_name")),
        "location": _clean((item.get("location") or {}).get("display_name")),
        "url": item.get("redirect_url") or "",
        "description": _clean(item.get("description")),
        "salary": salary,
        "posted": item.get("created") or "",
        "remote": None,
    }


# Adzuna's `where` filters within the chosen country; passing the country's own
# name matches nothing, so treat it as a country-wide search (drop `where`).
COUNTRY_NAMES = {"es": "spain", "gb": "united kingdom", "de": "germany", "fr": "france",
                 "it": "italy", "pt": "portugal", "nl": "netherlands", "us": "united states"}


def fetch_adzuna(profile: dict) -> List[dict]:
    app_id, app_key = env("ADZUNA_APP_ID"), env("ADZUNA_APP_KEY")
    if not (app_id and app_key):
        raise RuntimeError("ADZUNA_APP_ID / ADZUNA_APP_KEY not set")
    s = profile["search"]
    country = s.get("adzuna_country", "es")
    out: List[dict] = []
    for qi, q in enumerate(s["queries"], 1):
        params = {"app_id": app_id, "app_key": app_key, "what": q.get("what", ""),
                  "results_per_page": min(s.get("results_per_query", 30), 50),
                  "max_days_old": s.get("max_age_days", 7), "sort_by": "date",
                  "content-type": "application/json"}
        where = (q.get("where") or "").strip()
        if where.lower() == "remote":
            params["what"] = "%s remote" % params["what"]
        elif where and where.lower() != COUNTRY_NAMES.get(country, country):
            params["where"] = where
        per_page = params["results_per_page"]
        for page in range(1, max(1, env_int("HIREME_ADZUNA_PAGES", 2)) + 1):     # page 1 alone kept returning the same ~150 jobs
            r = requests.get("https://api.adzuna.com/v1/api/jobs/%s/search/%d" % (country, page),
                             params=params, timeout=45)
            if r.status_code >= 400:
                raise RuntimeError("Adzuna HTTP %s: %s" % (r.status_code, redact(r.text[:160])))
            results = r.json().get("results", [])
            for i in results:
                job = normalise_adzuna(i)
                job["query"] = "q%d" % qi             # search number, not its text: Actions masks secret text in logs
                out.append(job)
            if len(results) < per_page:
                break                                  # no further page
    return out


# -------------------------------------------------------------- Arbeitnow
# Free public job-board API (no key). Terms (shown in its own response): free public
# API, "please do not abuse", a link back is appreciated, commercial use needs a fee.
# Personal use, one request per run, and every card links to the job on arbeitnow.com.
ARBEITNOW_URL = "https://www.arbeitnow.com/api/job-board-api"


def _role_overlap(title: str, roles: List[str]) -> float:
    words = lambda t: set(re.findall(r"[a-z][a-z+#.]{1,}", (t or "").lower()))
    tw = words(title)
    return max((len(words(r) & tw) / max(1, len(words(r))) for r in roles), default=0.0)


def normalise_arbeitnow(item: dict) -> dict:
    from datetime import datetime, timezone
    created = item.get("created_at")
    try:
        posted = datetime.fromtimestamp(int(created), timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        posted = ""
    return {
        "id": "arbeitnow:%s" % item.get("slug"),
        "source": "Arbeitnow",
        "title": _clean(item.get("title")),
        "company": _clean(item.get("company_name")),
        "location": _clean(item.get("location")),
        "url": item.get("url") or "",
        "description": _clean(item.get("description")),
        "salary": "",
        "posted": posted,
        "remote": bool(item.get("remote")),
    }


def fetch_arbeitnow(profile: dict) -> List[dict]:
    """Latest page (<=300 jobs), kept only when the title resembles one of the target roles."""
    r = requests.get(ARBEITNOW_URL, timeout=45)
    if r.status_code >= 400:
        raise RuntimeError("Arbeitnow HTTP %s: %s" % (r.status_code, redact(r.text[:160])))
    roles = (profile.get("targets") or {}).get("roles") or []
    jobs = [normalise_arbeitnow(i) for i in r.json().get("data", []) if isinstance(i, dict)]
    return [j for j in jobs if j["id"] != "arbeitnow:None" and _role_overlap(j["title"], roles) > 0.5]


# --------------------------------------------------------------- company boards
# Public job-board JSON of Greenhouse, Lever and Ashby: the company's own postings, no key, no login.
# Which companies is an editable list in companies.json ({"name", "kind", "token"}); each job links
# back to the company's own page. One request per company per run.
COMPANIES_FILE = Path(__file__).resolve().parents[2] / "companies.json"
BOARD_URLS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/%s/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/%s?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/%s",
}
ROLE_TITLE = rules.regex(rules.load()["roles"]["title"])          # the role words come from rules.json
ROLE_EXCLUDE = rules.regex(rules.load()["roles"]["exclude"])


def role_ok(title: str, profile: dict = None) -> bool:
    """A title is a target role when it matches the built-in role words or overlaps a role from the profile."""
    if not title or ROLE_EXCLUDE.search(title):
        return False
    if ROLE_TITLE.search(title):
        return True
    roles = ((profile or {}).get("targets") or {}).get("roles") or []
    return _role_overlap(title, roles) > 0.6


SPAIN = re.compile(r"\b(spain|españa|madrid|barcelona|valencia|sevilla|seville|málaga|malaga|bilbao|zaragoza|"
                   r"alicante|palma|granada|girona|tarragona)\b", re.I)
WIDE = re.compile(r"\b(emea|europe|european|eu|eea|worldwide|anywhere|global|globally|iberia)\b", re.I)
EU_PLACES = re.compile(r"\b(ireland|dublin|germany|berlin|munich|hamburg|frankfurt|cologne|k[oö]ln|france|paris|netherlands|"
                       r"amsterdam|rotterdam|italy|milan|rome|portugal|lisbon|porto|belgium|brussels|austria|vienna|poland|"
                       r"warsaw|krak[oó]w|wroclaw|sweden|stockholm|denmark|copenhagen|finland|helsinki|czech\w*|prague|"
                       r"romania|bucharest|greece|athens|hungary|budapest|croatia|zagreb|bulgaria|sofia|lithuania|vilnius|"
                       r"latvia|riga|estonia|tallinn|slovakia|bratislava|slovenia|luxembourg|malta|cyprus)\b", re.I)
NOT_EU = re.compile(r"\b(americas?|amer|apac|asia|pacific|middle east|mena|latam|latin america|north america|united states|"
                    r"usa?|us|canada|india|brazil|mexico|colombia|australia|singapore|japan|new york|nyc|sf|san francisco|"
                    r"seattle|austin|boston|chicago|toronto|london|united kingdom|uk|england|scotland|turkey|israel|dubai|uae|"
                    r"switzerland|norway)\b", re.I)


def place_ok(location: str, remote: bool = False) -> bool:
    """Spain, an EU city or country, anywhere remote in Europe/EMEA/worldwide, or plain "Remote".
    Not: the UK, Switzerland, Norway, the Americas, Asia, the Middle East (a move outside the EU)."""
    loc = location or ""
    if SPAIN.search(loc):
        return True
    wide = WIDE.search(loc)
    if NOT_EU.search(loc) and not wide:
        return False
    if wide:
        return True
    if EU_PLACES.search(loc):
        return True
    bare = re.sub(r"\b(remote|hybrid|fully|work from home|wfh|home ?office|or)\b|[^a-z]+", " ", loc, flags=re.I).strip()
    return bool(re.search(r"\bremote\b", loc, re.I) or remote) and not bare


def load_companies() -> List[dict]:
    try:
        data = json.loads(COMPANIES_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for c in data if isinstance(data, list) else []:
        if isinstance(c, dict) and c.get("kind") in BOARD_URLS and re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", str(c.get("token", ""))):
            out.append({"name": str(c.get("name") or c["token"])[:60], "kind": c["kind"], "token": c["token"]})
    return out


def normalise_board(kind: str, company: str, item: dict) -> dict:
    if kind == "greenhouse":
        loc = (item.get("location") or {}).get("name", "")
        return {"id": "gh:%s:%s" % (company, item.get("id")), "title": _clean(item.get("title")), "location": _clean(loc),
                "url": item.get("absolute_url") or "", "description": _clean(__import__("html").unescape(item.get("content") or "")),
                "posted": item.get("first_published") or item.get("updated_at") or "", "remote": bool(re.search(r"remote", loc, re.I))}
    if kind == "lever":
        cat = item.get("categories") or {}
        posted = ""
        try:
            from datetime import datetime, timezone
            posted = datetime.fromtimestamp(int(item.get("createdAt")) / 1000, timezone.utc).isoformat()
        except (TypeError, ValueError, OSError):
            pass
        return {"id": "lv:%s:%s" % (company, item.get("id")), "title": _clean(item.get("text")), "location": _clean(cat.get("location")),
                "url": item.get("hostedUrl") or "", "description": _clean(item.get("descriptionPlain") or item.get("description")),
                "posted": posted, "remote": str(item.get("workplaceType") or "").lower() == "remote"}
    loc = item.get("location") or ""
    if isinstance(loc, dict):
        loc = loc.get("name", "")
    sec = ", ".join(str(x.get("location", "")) if isinstance(x, dict) else str(x) for x in (item.get("secondaryLocations") or []))
    return {"id": "ab:%s:%s" % (company, item.get("id")), "title": _clean(item.get("title")),
            "location": _clean("%s %s" % (loc, sec)), "url": item.get("jobUrl") or "",
            "description": _clean(item.get("descriptionPlain") or item.get("descriptionHtml")),
            "posted": item.get("publishedAt") or "", "remote": bool(item.get("isRemote"))}


def board_jobs(co: dict, payload, profile: dict = None) -> List[dict]:
    kind = co["kind"]
    items = payload.get("jobs", []) if isinstance(payload, dict) else payload
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        j = normalise_board(kind, co["token"], it)
        if not j["url"] or not j["title"] or not role_ok(j["title"], profile):
            continue
        if not place_ok(j["location"], j["remote"]):
            continue
        # Company boards carry no reliable posting date (a role can stay open for months): unknown age passes the age rule.
        j.update(source="Company site", company=co["name"], salary="", posted="")
        out.append(j)
    return out


def fetch_boards(profile: dict, companies: List[dict] = None) -> List[dict]:
    """Postings of every company in companies.json that look like a target role in Spain/Europe/remote."""
    import sys
    jobs: List[dict] = []
    failed = []
    for co in companies if companies is not None else load_companies():
        try:
            r = requests.get(BOARD_URLS[co["kind"]] % co["token"], timeout=30)
            if r.status_code >= 400:
                raise RuntimeError("HTTP %s" % r.status_code)
            jobs += board_jobs(co, r.json(), profile)
        except (requests.RequestException, RuntimeError, ValueError) as e:
            failed.append("%s (%s)" % (co["name"], redact(e)))
    if failed:
        print("boards: %d board(s) failed: %s" % (len(failed), "; ".join(failed[:8])), file=sys.stderr)
    return jobs


# --------------------------------------------------------------- remote feeds (opt-in: add to HIREME_SOURCES)
# Remotive and Jobicy publish free remote-job feeds. Their terms: credit the source, link back to the original
# posting (every job here keeps its own url and source label), no re-publishing, and a low call rate
# (Remotive: at most 4 requests per day; we use the same cap for Jobicy). The cap is kept in the bot's memory
# (kv), set by the run through `throttle_store`; without it the fetchers make no call at all.
throttle_store = None
MIN_GAP_SECONDS = 6 * 3600          # 4 calls a day at most
REMOTIVE_URL = "https://remotive.com/api/remote-jobs"
JOBICY_URL = "https://jobicy.com/api/v2/remote-jobs"


def _may_call(name: str, now: float = None) -> bool:
    import time
    now = time.time() if now is None else now
    if throttle_store is None:
        return False
    calls = [t for t in throttle_store.get("feed_calls_" + name, []) if now - t < 86400]
    if len(calls) >= 4 or (calls and now - max(calls) < MIN_GAP_SECONDS):
        throttle_store["feed_calls_" + name] = calls
        return False
    throttle_store["feed_calls_" + name] = calls + [now]
    return True


def normalise_remotive(item: dict) -> dict:
    return {"id": "remotive:%s" % item.get("id"), "source": "Remotive", "title": _clean(item.get("title")),
            "company": _clean(item.get("company_name")), "location": _clean(item.get("candidate_required_location")) or "Remote",
            "url": item.get("url") or "", "description": _clean(item.get("description")),
            "salary": _clean(item.get("salary")), "posted": item.get("publication_date") or "", "remote": True}


def fetch_remotive(profile: dict) -> List[dict]:
    if not _may_call("remotive"):
        return []
    n = len(throttle_store.get("feed_calls_remotive", []))
    category = "sales" if n % 2 else "data"                    # alternate between the two categories we care about
    r = requests.get(REMOTIVE_URL, params={"category": category, "limit": 100}, timeout=45)
    if r.status_code >= 400:
        raise RuntimeError("Remotive HTTP %s" % r.status_code)
    jobs = [normalise_remotive(i) for i in r.json().get("jobs", []) if isinstance(i, dict)]
    return [j for j in jobs if j["url"] and role_ok(j["title"], profile)
            and place_ok(j["location"], True)]


def normalise_jobicy(item: dict) -> dict:
    geo = item.get("jobGeo") or ""
    return {"id": "jobicy:%s" % item.get("id"), "source": "Jobicy", "title": _clean(item.get("jobTitle")),
            "company": _clean(item.get("companyName")), "location": _clean(geo) or "Remote", "url": item.get("url") or "",
            "description": _clean(item.get("jobDescription") or item.get("jobExcerpt")), "salary": "",
            "posted": str(item.get("pubDate") or "").replace(" ", "T"), "remote": True}


def fetch_jobicy(profile: dict) -> List[dict]:
    if not _may_call("jobicy"):
        return []
    r = requests.get(JOBICY_URL, params={"count": 50, "geo": "europe"}, timeout=45)
    if r.status_code >= 400:
        raise RuntimeError("Jobicy HTTP %s" % r.status_code)
    jobs = [normalise_jobicy(i) for i in r.json().get("jobs", []) if isinstance(i, dict)]
    return [j for j in jobs if j["url"] and role_ok(j["title"], profile)]


# --------------------------------------------------------------- fixtures
def fetch_samples(profile: dict) -> List[dict]:
    """Fictional jobs used by --sample and by dry-runs without API keys."""
    from datetime import datetime, timedelta, timezone
    jobs = json.loads(FIXTURES.read_text(encoding="utf-8"))
    for j in jobs:
        days = j.pop("posted_days_ago", 1)
        j["posted"] = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    return jobs


SOURCES: Dict[str, Callable[[dict], List[dict]]] = {
    "linkedin": fetch_linkedin,
    "adzuna": fetch_adzuna,
    "arbeitnow": fetch_arbeitnow,
    "boards": fetch_boards,
    "remotive": fetch_remotive,
    "jobicy": fetch_jobicy,
}
REQUIRED = {"linkedin": ("RAPIDAPI_KEY",), "adzuna": ("ADZUNA_APP_ID", "ADZUNA_APP_KEY"),
            "arbeitnow": (), "boards": (), "remotive": (), "jobicy": ()}


override = None            # sources chosen in the app (prefs.apply); None = the HIREME_SOURCES variable


def enabled_sources() -> List[str]:
    if override:
        return [s for s in override if s in SOURCES]
    spec = (env("HIREME_SOURCES", "adzuna,arbeitnow") or "").lower()
    return [s.strip() for s in spec.split(",") if s.strip() in SOURCES]


def cap_per_run() -> int:
    return env_int("HIREME_MAX_JOBS", 1000)
