"""Load the candidate profile (who you are + what you want).

Lookup order:
  1. $PROFILE_PATH
  2. profile.json in the repo root (gitignored — your real one)
  3. sample_profile.json (the fictional example that ships with the repo)

On GitHub Actions, store your profile as a repository secret called
PROFILE_JSON; the workflow writes it to profile.json before running, so it
never lives in the repo.
"""
from __future__ import annotations

import json
from pathlib import Path

from core.config import ROOT, env

DEFAULTS = {
    "targets": {"roles": [], "archetypes": [], "seniority": [], "deal_breakers": [],
                "must_have": []},
    "search": {"queries": [], "adzuna_country": "es", "max_age_days": 7,
               "results_per_query": 30},
    "scoring": {"min_score": 3.5, "max_llm_calls_per_run": 25, "max_messages_per_run": 10},
    "cv": {},
}


def profile_path() -> Path:
    if env("PROFILE_PATH"):
        return Path(env("PROFILE_PATH"))
    real = ROOT / "profile.json"
    return real if real.exists() else ROOT / "sample_profile.json"


def load_profile() -> dict:
    path = profile_path()
    data = json.loads(path.read_text(encoding="utf-8"))
    for key, default in DEFAULTS.items():
        if isinstance(default, dict):
            merged = dict(default)
            merged.update(data.get(key) or {})
            data[key] = merged
    data["_path"] = str(path)
    data["_is_sample"] = path.name == "sample_profile.json"
    return data


def cv_text(profile: dict) -> str:
    """Flatten the profile's CV into plain markdown for LLM prompts."""
    cv_file = profile.get("cv_file")
    if cv_file:
        p = Path(cv_file)
        if not p.is_absolute():
            p = ROOT / p
        if p.exists():
            return p.read_text(encoding="utf-8")
    cv = profile.get("cv") or {}
    lines = ["# %s" % profile.get("name", ""), profile.get("headline", ""), ""]
    if cv.get("summary"):
        lines += ["## Summary", cv["summary"], ""]
    if cv.get("skills"):
        lines += ["## Skills", ", ".join(cv["skills"]), ""]
    if cv.get("experience"):
        lines.append("## Experience")
        for job in cv["experience"]:
            lines.append("### %s — %s (%s)" % (job.get("title"), job.get("company"), job.get("dates")))
            lines += ["- " + b for b in job.get("bullets") or []]
        lines.append("")
    if cv.get("projects"):
        lines.append("## Projects")
        lines += ["- %s: %s" % (p.get("name"), p.get("description")) for p in cv["projects"]]
        lines.append("")
    if cv.get("education"):
        lines.append("## Education")
        lines += ["- %s, %s (%s)" % (e.get("degree"), e.get("school"), e.get("dates"))
                  for e in cv["education"]]
    if profile.get("languages"):
        lines += ["", "## Languages", ", ".join(profile["languages"])]
    return "\n".join(lines).strip()
