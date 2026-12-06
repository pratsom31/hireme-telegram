"""Score a job against the profile, career-ops style.

The LLM fills in a structured evaluation (archetype, CV match with gaps,
level, comp, culture, red flags, posting legitimacy). The global score is
computed HERE from fixed weights, so it doesn't depend on model arithmetic:

    cv_match 35% · north_star 25% · comp 15% · culture 15% · red_flags 10%

Score meaning (same bands as career-ops):
    4.5+     strong match, apply now
    4.0–4.4  good match, worth applying
    3.5–3.9  decent, apply only for a specific reason
    < 3.5    not delivered (default min_score)

Rubric and archetypes adapted from career-ops (MIT) — see NOTICE.
"""
from __future__ import annotations

import json
import re
from typing import Dict, Tuple

from core import llm
from core.config import env

from . import language, rules

WEIGHTS: Dict[str, float] = rules.load()["scoring"]["weights"]
ARCHETYPES = rules.load()["scoring"]["archetypes"]

SYSTEM = """You are a blunt, fair career coach evaluating one job posting for one candidate.
Rules:
- Never invent experience the CV doesn't show. Gaps are fine; name them.
- Each dimension is scored 1-5 (decimals allowed). For red_flags, 5 = no red flags.
- comp: 5 = top of market, 3 = market rate or not stated, 1 = well below / unpaid.
- Legitimacy is about whether the posting looks real and active. Present signals, not accusations.
- Be concise: every text field max ~25 words."""

PROMPT = """CANDIDATE PROFILE
Target roles: {roles}
Target archetypes: {archetypes}
Seniority: {seniority} · Location/remote: {location} / {remote} · Min salary: {min_salary}
Deal-breakers: {deal_breakers}
{languages}
If the posting REQUIRES a language outside these working languages, set cv_match to 1.5 at most and
add it as a gap. A language listed as "a plus" is not a requirement.

CANDIDATE CV
{cv}

JOB POSTING ({source}, posted {posted})
Title: {title}
Company: {company}
Location: {job_location}
Salary: {salary}
Description:
{description}

Return JSON with exactly these keys:
{{
  "archetype": one of {archetype_list},
  "scores": {{"cv_match": n, "north_star": n, "comp": n, "culture": n, "red_flags": n}},
  "summary": "what the role really is, one line",
  "why": "why it is or isn't a fit for THIS candidate, one line",
  "matches": ["requirement -> where the CV shows it", ...max 4],
  "gaps": [{{"gap": "...", "mitigation": "..."}}, ...max 3],
  "level": "level the JD asks for vs the candidate's natural level",
  "legitimacy": {{"tier": "High Confidence" | "Proceed with Caution" | "Suspicious",
                  "signals": ["...", ...max 3]}},
  "keywords": ["ATS keyword", ...10-15]
}}"""


def prefilter(job: dict, profile: dict) -> Tuple[bool, str]:
    """Cheap checks before spending an LLM call."""
    t = profile["targets"]
    blob = " ".join([job.get("title", ""), job.get("description", ""), job.get("company", "")]).lower()
    for bad in t.get("deal_breakers") or []:
        if bad.lower() in blob:
            return False, "deal-breaker: %s" % bad
    for must in t.get("must_have") or []:
        if must.lower() not in blob:
            return False, "missing must-have: %s" % must
    if len(job.get("description", "")) < 80:
        return False, "description too short to judge"
    return True, ""


def global_score(scores: dict) -> float:
    total = 0.0
    for k, w in WEIGHTS.items():
        try:
            v = float(scores.get(k, 3))
        except (TypeError, ValueError):
            v = 3.0
        total += max(1.0, min(5.0, v)) * w
    return round(total + 1e-9, 1)  # round half up (4.35 -> 4.4)


def verdict(score: float) -> str:
    if score >= 4.5:
        return "Strong match — apply now"
    if score >= 4.0:
        return "Good match — worth applying"
    if score >= 3.5:
        return "Decent — apply if there's a specific reason"
    return "Weak match"


def evaluate_llm(job: dict, profile: dict, cv: str) -> dict:
    t = profile["targets"]
    prompt = PROMPT.format(
        roles=", ".join(t.get("roles") or []) or "any",
        archetypes=", ".join(t.get("archetypes") or []) or "any",
        seniority=", ".join(t.get("seniority") or []) or "any",
        location=profile.get("location", ""), remote=t.get("remote", ""),
        min_salary=t.get("min_salary_eur") or "not set",
        deal_breakers=", ".join(t.get("deal_breakers") or []) or "none",
        languages=language.describe_candidate(profile),
        cv=cv[:6000], source=job["source"], posted=job.get("posted") or "unknown",
        title=job["title"], company=job["company"], job_location=job.get("location", ""),
        salary=job.get("salary") or "not stated",
        description=job.get("description", "")[:6000],
        archetype_list=json.dumps(ARCHETYPES),
    )
    ev = llm.complete_json(prompt, system=SYSTEM, max_tokens=1200, purpose="score")
    ev.setdefault("scores", {})
    ev["score"] = global_score(ev["scores"])
    ev["engine"] = llm.describe()
    return ev


TRIAGE_PROMPT = """Rate how well this job fits the candidate, 1 (no) to 5 (strong). Reply JSON: {{"fit": <1-5>}}.
Candidate wants: {roles}. Seniority: {seniority}. Where: {location}. {languages}
Skills: {skills}
Deal-breakers: {deal_breakers}
Job: {title} at {company} ({job_location}). {description}"""


_TRIAGE_CANDIDATES = ("openai/gpt-oss-20b", "llama-3.1-8b-instant", "llama-3.2-3b-preview", "gemma2-9b-it",
                      "llama3-8b-8192", "qwen/qwen3-32b")
_triage_pick = {}


def triage_model() -> str:
    """The small model for stage 1 ('' = triage off). Only on Groq, where the strong model's daily limit is tight.
    HIREME_TRIAGE_MODEL names one; otherwise the first of a short list that the provider's /models says exists."""
    if not llm.available() or llm.provider() != "groq":
        return ""
    m = env("HIREME_TRIAGE_MODEL", "") or ""
    if m.lower() in ("off", "none", "0"):
        return ""
    if m:
        return m
    if "m" not in _triage_pick:
        _triage_pick["m"] = ""
        try:
            import requests
            base, key_env, _ = llm.PROVIDERS["groq"]
            r = requests.get(env("LLM_BASE_URL", base) + "/models", timeout=20,
                             headers={"Authorization": "Bearer " + (env(key_env) or "")})
            have = {x.get("id") for x in r.json().get("data", [])} if r.status_code == 200 else set()
            _triage_pick["m"] = next((c for c in _TRIAGE_CANDIDATES if c in have), "")
        except Exception:
            pass
    return _triage_pick["m"]


AI_FAMILY = rules.regex(rules.load()["scoring"]["ai_family"])
SENIOR = rules.regex(rules.load()["scoring"]["senior"])

# Sales-side roles the candidate wants. "manager" in these titles is not seniority, so SENIOR must not see it.
# "Senior Account Manager", "Head of Customer Success Manager" etc. are still cut: the other words stay visible.
ACCOUNT_ROLES = rules.regex(rules.load()["scoring"]["account_roles"])


def protected_title(title: str, profile: dict) -> bool:
    """A title in the candidate's AI/ML + solutions/sales-engineer family (or close to a target role) that is not
    senior: the quick check must not drop it; the strong model decides."""
    if not title:
        return False
    plain = ACCOUNT_ROLES.sub(" ", title)
    if SENIOR.search(plain):
        return False
    if AI_FAMILY.search(title) or ACCOUNT_ROLES.search(title):
        return True
    roles = ((profile or {}).get("targets") or {}).get("roles") or []
    words = lambda t: set(re.findall(r"[a-z][a-z+#.]{1,}", (t or "").lower()))
    tw = words(title)
    return any(len(words(r) & tw) / max(1, len(words(r))) > 0.6 for r in roles)


def triage_status() -> str:
    """"ok" | "off" (switched off on purpose or not Groq) | "none" (no usable small model found)."""
    if not llm.available() or llm.provider() != "groq" or (env("HIREME_TRIAGE_MODEL", "") or "").lower() in ("off", "none", "0"):
        return "off"
    return "ok" if triage_model() else "none"


def triage(job: dict, profile: dict, cv: str, model: str) -> float:
    """Stage 1: one cheap call, a 1-5 fit. Small prompt (no CV text), so it costs a fraction of a full score."""
    t = profile["targets"]
    skills = ", ".join(((profile.get("cv") or {}).get("skills") or [])[:12])
    prompt = TRIAGE_PROMPT.format(
        roles=", ".join(t.get("roles") or []) or "any", seniority=", ".join(t.get("seniority") or []) or "any",
        location=profile.get("location", ""), languages=language.describe_candidate(profile), skills=skills or "n/a",
        deal_breakers=", ".join(t.get("deal_breakers") or []) or "none",
        title=job["title"], company=job["company"], job_location=job.get("location", ""),
        description=(job.get("description") or "")[:900])
    out = llm.complete_json(prompt, max_tokens=900, model_override=model, purpose="quick")
    return float(out.get("fit"))


def _words(text: str) -> set:
    return set(re.findall(r"[a-z][a-z+#.]{1,}", (text or "").lower()))


def evaluate_heuristic(job: dict, profile: dict, cv: str) -> dict:
    """Keyword-overlap fallback used when no LLM key is configured
    (e.g. a dry-run on a fresh clone). Clearly labelled in the output."""
    t = profile["targets"]
    title = job["title"].lower()
    role_hit = max((len(_words(r) & _words(title)) / max(1, len(_words(r)))
                    for r in t.get("roles") or ["x"]), default=0)
    skills = [s.lower() for s in (profile.get("cv") or {}).get("skills", [])]
    desc = job.get("description", "").lower()
    skill_hits = [s for s in skills if s in desc]
    skill_ratio = len(skill_hits) / max(1, min(len(skills), 6))
    scores = {
        "cv_match": 1 + 4 * min(1.0, skill_ratio),
        "north_star": 1 + 4 * role_hit,
        "comp": 3.5 if job.get("salary") else 3.0,
        "culture": 3.5 if re.search(r"remote|hybrid|flexible", desc) else 3.0,
        "red_flags": 2.0 if re.search(r"commission only|unpaid|rockstar|ninja", desc) else 4.5,
    }
    return {
        "archetype": "Other", "scores": scores, "score": global_score(scores),
        "summary": job["title"], "engine": "heuristic (no LLM key set)",
        "why": "keyword match: %s" % (", ".join(skill_hits[:5]) or "none"),
        "matches": skill_hits[:4], "gaps": [], "level": "",
        "legitimacy": {"tier": "Proceed with Caution", "signals": ["not assessed (heuristic mode)"]},
        "keywords": skill_hits,
    }


def evaluate(job: dict, profile: dict, cv: str, use_llm: bool) -> dict:
    if use_llm:
        return evaluate_llm(job, profile, cv)
    return evaluate_heuristic(job, profile, cv)
