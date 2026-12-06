"""Setup wizard: turn your CV into profile.json in about a minute.

    python -m bots.hireme --setup path/to/cv.md      (.md, .txt or .pdf)

With an LLM key set, your CV is read and the profile is drafted for you;
you then confirm the few things a CV can't tell us (target roles, where,
salary floor, deal-breakers). Without a key it starts from the sample.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from core import config as C
from core import llm

from .profile import DEFAULTS

ROOT = C.ROOT
SAMPLE = ROOT / "sample_profile.json"
TARGET = ROOT / "profile.json"

EXTRACT = """Turn this CV into JSON with this exact shape (use only facts in the CV;
leave a field empty rather than guessing):
{{
  "name": "", "headline": "one line", "location": "", "email": "", "links": [],
  "languages": [],
  "targets": {{"roles": ["3-5 job titles this person should search for"], "archetypes": [],
               "seniority": [], "remote": "", "min_salary_eur": null,
               "must_have": [], "deal_breakers": []}},
  "cv": {{"summary": "", "skills": [],
          "experience": [{{"title": "", "company": "", "dates": "", "bullets": []}}],
          "education": [{{"degree": "", "school": "", "dates": ""}}],
          "projects": [{{"name": "", "description": ""}}]}}
}}

CV:
{cv}"""


def _read_cv(path: Path) -> str:
    if path.suffix.lower() == ".pdf":
        try:
            from pypdf import PdfReader  # optional: pip install pypdf
        except ImportError:
            raise SystemExit("Reading PDFs needs `pip install pypdf` (or pass a .md/.txt CV).")
        return "\n".join(p.extract_text() or "" for p in PdfReader(str(path)).pages)
    return path.read_text(encoding="utf-8")


def _ask(prompt: str, default: str) -> str:
    raw = input("%s [%s]: " % (prompt, default)).strip()
    return raw or default


def _list(prompt: str, current) -> list:
    raw = _ask(prompt + " (comma-separated)", ", ".join(current or []))
    return [x.strip() for x in raw.split(",") if x.strip()]


def wizard(cv_path: Optional[str] = None) -> int:
    C.load_dotenv()
    print("\n🤖 HireMe setup — press Enter to keep the [suggested] value.\n")
    profile = json.loads(SAMPLE.read_text(encoding="utf-8"))
    profile.pop("_comment", None)
    if TARGET.exists():
        profile = json.loads(TARGET.read_text(encoding="utf-8"))
        print("Updating your existing profile.json.")
    elif cv_path:
        text = _read_cv(Path(cv_path).expanduser())
        if llm.available():
            print("Reading your CV with %s…" % llm.describe())
            drafted = llm.complete_json(EXTRACT.format(cv=text[:12000]), max_tokens=3000, purpose="setup")
            for k, v in drafted.items():
                if v:
                    profile[k] = v
        else:
            print("No LLM key set, so I can't read the CV for you. Starting from the sample;")
            print("edit the 'cv' section of profile.json by hand afterwards.")
    for key, default in DEFAULTS.items():
        merged = dict(default)
        merged.update(profile.get(key) or {})
        profile[key] = merged

    t, s = profile["targets"], profile["search"]
    profile["name"] = _ask("Your name", profile.get("name", ""))
    t["roles"] = _list("Job titles to look for", t.get("roles"))
    where = _ask("Where (city/country, or 'Remote')", profile.get("location", "") or "Remote")
    t["remote"] = _ask("Remote preference (remote / hybrid / on-site / any)", t.get("remote") or "any")
    t["min_salary_eur"] = int(_ask("Minimum salary in EUR/year (0 = don't care)",
                                   str(t.get("min_salary_eur") or 0)) or 0) or None
    t["deal_breakers"] = _list("Deal-breakers (words that rule a job out)", t.get("deal_breakers"))
    s["adzuna_country"] = _ask("Adzuna country code (es, gb, de, fr, us, …)", s.get("adzuna_country", "es"))
    s["queries"] = [{"what": r, "where": where} for r in t["roles"][:4]]
    profile["scoring"]["min_score"] = float(_ask("Only send jobs scoring at least (1-5)",
                                                 str(profile["scoring"].get("min_score", 3.5))))

    TARGET.write_text(json.dumps(profile, indent=2, ensure_ascii=False), encoding="utf-8")
    print("\n✅ Saved %s (gitignored — it never gets committed)." % TARGET.name)
    print("Next:")
    print("  1. python -m bots.hireme --dry-run      # see what it finds")
    print("  2. For the cloud: GitHub repo → Settings → Secrets → Actions → New secret")
    print("     name PROFILE_JSON, value = the whole contents of profile.json\n")
    return 0
