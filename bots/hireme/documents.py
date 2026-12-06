"""Tailored CV + cover letter for one job, rendered to PDF.

The LLM may re-order, re-word and trim what's already in your CV to fit the
job's keywords. It may NOT add employers, titles, dates, degrees or skills
you don't have: the output is checked against the profile and anything new
is dropped (career-ops rule #1: never invent experience).
"""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Tuple

from fpdf import FPDF

from core import llm
from core.config import output_dir

SYSTEM = """You tailor a candidate's real CV to one job posting and write a short cover letter.
Hard rules:
- Use ONLY facts in the CV. Never add employers, titles, dates, degrees, metrics or skills that aren't there.
- You may reorder, trim and rephrase bullets to mirror the job's language and keywords.
- Cover letter: 180-250 words, first person, plain and specific, no corporate buzzwords
  ("synergy", "passionate", "rockstar", "leverage"), no phone number, no placeholders.
- Write in the job posting's language."""

PROMPT = """CV (source of truth)
{cv}

JOB
{title} at {company} ({location})
{description}

EVALUATION NOTES
Matches: {matches}
Gaps: {gaps}
ATS keywords: {keywords}

Return JSON:
{{
  "summary": "2-3 line professional summary tailored to this job",
  "skills": ["skills from the CV, most relevant first", ...],
  "experience": [{{"title": "...", "company": "...", "dates": "...", "bullets": ["...", ...]}}],
  "cover_letter": "full letter text, paragraphs separated by blank lines, ending with the candidate's name"
}}"""

_REPL = {"–": "-", "—": "-", "‘": "'", "’": "'", "“": '"', "”": '"',
         "•": "-", "…": "...", " ": " ", "→": "->", "·": "-"}


def _latin1(text: str) -> str:
    """fpdf core fonts are latin-1 only; keep accents, swap smart punctuation."""
    for a, b in _REPL.items():
        text = text.replace(a, b)
    return text.encode("latin-1", "replace").decode("latin-1")


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:40] or "job"


def tailor(job: dict, evaluation: dict, profile: dict, cv: str, use_llm: bool,
           note: str = "") -> dict:
    base = profile.get("cv") or {}
    if not use_llm:
        return {"summary": base.get("summary", ""), "skills": base.get("skills", []),
                "experience": base.get("experience", []),
                "cover_letter": _template_letter(job, profile), "engine": "template (no LLM key)"}
    prompt = PROMPT.format(
        cv=cv[:7000], title=job["title"], company=job["company"],
        location=job.get("location", ""), description=job.get("description", "")[:5000],
        matches="; ".join(evaluation.get("matches") or []),
        gaps="; ".join(g.get("gap", "") for g in evaluation.get("gaps") or [] if isinstance(g, dict)),
        keywords=", ".join(evaluation.get("keywords") or []))
    if note:   # e.g. "shorter": a style request only, the no-invention rules above still apply
        prompt += "\n\nEXTRA REQUEST FROM THE CANDIDATE (style only; the rules above still apply): %s" \
                  % note[:120]
    out = llm.complete_json(prompt, system=SYSTEM, max_tokens=2500, purpose="pack")
    return _guard(out, profile, cv, job)


_NUM = re.compile(r"\d[\d.,]*\d|\d")
_CAP = re.compile(r"[A-Z][A-Za-z0-9&'’\-]*")
_COMMON_CAPS = {"i", "dear", "hi", "hello", "team", "regards", "sincerely", "thanks", "thank",
                "kind", "best", "yours", "hiring", "mr", "ms", "mrs", "re", "cv",
                "january", "february", "march", "april", "may", "june", "july", "august",
                "september", "october", "november", "december", "monday", "tuesday",
                "wednesday", "thursday", "friday", "saturday", "sunday"}


def _words(text: str) -> set:
    return {w.lower() for w in re.findall(r"[A-Za-z0-9&'’\-]+", text or "")}


def _nums(text: str) -> set:
    return {n.strip(".,") for n in _NUM.findall(text or "")}


def _sentences(text: str) -> list:
    return [x for x in re.split(r"(?<=[.!?])\s+", (text or "").strip()) if x]


_SPELLED = (r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|"
            r"sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|a dozen|several|a decade|"
            r"decades?|many)")
_SPELLED_DURATION = re.compile(
    r"\b%s(?:[\s-]+(?:more|plus|of|and a half))?[\s-]+(?:years?|months?|decades?)\b|\b(?:a|the)\s+decade\b"
    % _SPELLED, re.I)


def _unsupported(sentence: str, words: set, nums: set, cv_low: str = "") -> list:
    """Numbers and capitalised names (employers, schools, degrees, products) in `sentence` that
    appear in the evidence: the CV plus the job's company, title and location (job-description
    words and numbers do not count). The sentence-initial word is skipped unless it is
    ALL CAPS (a plain 'Led', 'The' is not a name; 'MIT' is)."""
    bad = [n for n in _nums(sentence) if n not in nums]
    for m in _SPELLED_DURATION.finditer(sentence):      # "twelve years", "a decade": same as digits
        if m.group(0).lower() not in cv_low:
            bad.append(m.group(0))
    for m in _CAP.finditer(sentence):
        w = m.group(0)
        if len(w) < 2:
            continue
        initial = not sentence[:m.start()].strip(" \t\"'([-•*0123456789.)")
        if initial and not w.isupper():
            continue
        if w.lower() in words or w.lower() in _COMMON_CAPS or w.lower().rstrip("'s") in words:
            continue
        bad.append(w)
    return bad


def _guard(out: dict, profile: dict, cv: str, job: dict = None) -> dict:
    """Drop anything the model invented: unknown employers/titles/skills, wrong dates, and any
    sentence or bullet with a number or a capitalised name found in neither the CV nor the job
    post. Dropped text is listed in out["review"] so the pack can say "needs review"."""
    job = job or {}
    base = profile.get("cv") or {}
    # Evidence: the CV (incl. name and location) plus ONLY the job's company, title and location.
    # Tool names, products and numbers in the job DESCRIPTION do not count: a letter that claims
    # "5 years of Kubernetes" because the posting asks for it is exactly the invention to catch.
    source = "\n".join([cv, profile.get("name") or "", profile.get("location") or "",
                        job.get("title") or "", job.get("company") or "", job.get("location") or ""])
    words, nums = _words(source), _nums(source)
    review: list = []
    cv_low = cv.lower()

    def in_cv(skill: str) -> bool:      # whole-word match: the skill "c" must not match inside "can"
        return re.search(r"(?<![a-z0-9+#])%s(?![a-z0-9+#])" % re.escape(skill.lower()), cv_low) is not None

    known_skills = {s.lower() for s in base.get("skills", [])}
    out["skills"] = [s for s in out.get("skills") or []
                     if s.lower() in known_skills or in_cv(s)][:14] or base.get("skills", [])

    def clean(text: str) -> str:
        keep = []
        for sent in _sentences(text):
            bad = _unsupported(sent, words, nums, cv_low)
            if bad:
                review.append("%s (%s)" % (sent[:70], ", ".join(bad[:3])))
            else:
                keep.append(sent)
        return " ".join(keep)

    out["summary"] = clean(out.get("summary") or "") or base.get("summary", "")
    real = {((e.get("company") or "").lower(), (e.get("title") or "").lower()): e
            for e in base.get("experience", [])}
    kept = []
    for e in out.get("experience") or []:
        key = ((e.get("company") or "").lower(), (e.get("title") or "").lower())
        if key in real:
            e["dates"] = real[key].get("dates", e.get("dates"))  # dates always from source
            good = []
            for b in e.get("bullets") or []:
                bad = _unsupported(str(b), words, nums, cv_low)
                if bad:
                    review.append("%s (%s)" % (str(b)[:70], ", ".join(bad[:3])))
                else:
                    good.append(b)
            e["bullets"] = good or real[key].get("bullets", [])
            kept.append(e)
    if not real:  # CV given as free text (cv_file): nothing structured to check against
        kept = out.get("experience") or []
    out["experience"] = kept or base.get("experience", [])

    paragraphs = [p for p in (out.get("cover_letter") or "").split("\n\n") if p.strip()]
    letter, dropped = [], 0
    for para in paragraphs:
        lines = []
        for line in para.split("\n"):
            text = clean(line)
            dropped += len(_sentences(line)) - len(_sentences(text))
            if text:
                lines.append(text)
        if lines:
            letter.append("\n".join(lines))
    total = sum(len(_sentences(p)) for p in paragraphs) or 1
    if not letter or dropped * 2 > total:    # mostly invented: use the plain template instead
        review.append("cover letter replaced by the plain template (too many unverifiable claims)")
        out["cover_letter"] = _template_letter(job, profile)
    else:
        out["cover_letter"] = "\n\n".join(letter)
    out["review"] = review
    out["engine"] = llm.describe()
    return out


# ------------------------------------------------------------------ CV review (`review N`)
REVIEW_SYSTEM = """You review a candidate's real CV against ONE job posting, before they apply. You do not rewrite the CV.
Hard rules:
- Strengths: only things the CV really says. Quote or closely paraphrase the CV in "evidence". Never add employers, titles, dates, degrees, numbers or skills that are not in the CV.
- Gaps: requirements of the job that the CV does not show. For each, say honestly how the candidate could cover it WITHOUT claiming experience they do not have: a real related item already in the CV, a short course or project to do first, or a sentence in the letter about willingness to learn.
- Never suggest inventing, inflating or hiding facts.
- Plain, specific, short. Write in the language of the job posting."""

REVIEW_PROMPT = """CV (source of truth)
{cv}

JOB
{title} at {company} ({location})
{description}

Return JSON:
{{
  "verdict": "one sentence: apply, apply after small fixes, or probably skip, and why",
  "strengths": [{{"point": "what fits the job", "evidence": "what the CV says that proves it"}}],
  "gaps": [{{"gap": "what the job asks that the CV does not show", "cover": "honest way to address it"}}],
  "tips": ["short, concrete edits to make to the CV or letter, using only real facts"]
}}
At most 5 strengths, 4 gaps, 3 tips."""


def review(job: dict, evaluation: dict, profile: dict, cv: str, use_llm: bool) -> dict:
    """CV review against one job. Returns {"verdict", "strengths", "gaps", "tips", "dropped", "engine"}.
    A strength whose evidence has a number or a name that is not in the CV is dropped (same guard as the pack)."""
    if not use_llm:
        gaps = [g for g in (evaluation.get("gaps") or []) if isinstance(g, dict) and g.get("gap")]
        return {"verdict": "Keyword match only (no AI key set), so this is a rough view.",
                "strengths": [{"point": str(m), "evidence": ""} for m in (evaluation.get("matches") or [])[:5]],
                "gaps": [{"gap": g["gap"], "cover": g.get("mitigation", "")} for g in gaps[:4]],
                "tips": [], "dropped": 0, "engine": "keyword match (no LLM key)"}
    out = llm.complete_json(REVIEW_PROMPT.format(
        cv=cv[:7000], title=job["title"], company=job["company"], location=job.get("location", ""),
        description=(job.get("description") or "")[:5000]), system=REVIEW_SYSTEM, max_tokens=1500, purpose="review")
    source = "\n".join([cv, profile.get("name") or "", profile.get("location") or ""])
    words, nums, cv_low = _words(source), _nums(source), cv.lower()
    strengths, dropped = [], 0
    for s in (out.get("strengths") or [])[:5]:
        if not isinstance(s, dict):
            continue
        text = "%s. %s" % (s.get("point", ""), s.get("evidence", ""))
        if _unsupported(text, words, nums, cv_low) or not s.get("evidence"):
            dropped += 1                  # claims something the CV does not contain
            continue
        strengths.append({"point": str(s.get("point", ""))[:200], "evidence": str(s.get("evidence", ""))[:240]})
    gaps = [{"gap": str(g.get("gap", ""))[:200], "cover": str(g.get("cover", ""))[:300]}
            for g in (out.get("gaps") or [])[:4] if isinstance(g, dict) and g.get("gap")]
    tips = []
    for tip in (out.get("tips") or [])[:3]:
        if str(tip).strip() and not _unsupported(str(tip), words, nums, cv_low):
            tips.append(str(tip)[:240])
        else:
            dropped += 1
    return {"verdict": str(out.get("verdict", ""))[:300], "strengths": strengths, "gaps": gaps, "tips": tips,
            "dropped": dropped, "engine": llm.describe()}


def _template_letter(job: dict, profile: dict) -> str:
    cv = profile.get("cv") or {}
    return (
        "Dear %s hiring team,\n\n"
        "I'm applying for the %s role. %s\n\n"
        "The parts of my background most relevant to you: %s.\n\n"
        "I'd be glad to talk through how I could help.\n\n"
        "Best regards,\n%s"
    ) % (job.get("company") or "", job.get("title") or "", cv.get("summary", ""),
         ", ".join((cv.get("skills") or [])[:6]), profile.get("name", ""))


class _Doc(FPDF):
    def __init__(self):
        super().__init__(format="A4")
        self.set_margins(18, 16, 18)
        self.set_auto_page_break(True, 16)
        self.add_page()

    def heading(self, text: str, size: int = 11):
        self.ln(2)
        self.set_font("Helvetica", "B", size)
        self.set_text_color(40, 40, 110)
        self.cell(0, 6, _latin1(text.upper()), new_x="LMARGIN", new_y="NEXT")
        self.set_draw_color(200, 200, 215)
        self.line(self.l_margin, self.get_y(), self.w - self.r_margin, self.get_y())
        self.ln(1.5)
        self.set_text_color(20, 20, 20)

    def para(self, text: str, size: float = 9.5, style: str = ""):
        self.set_font("Helvetica", style, size)
        self.multi_cell(0, 4.6, _latin1(text), new_x="LMARGIN", new_y="NEXT")


def render(job: dict, tailored: dict, profile: dict) -> Tuple[Path, Path]:
    stem = "%s-%s-%s" % (_slug(profile.get("name")), _slug(job.get("company")), date.today())
    out = output_dir()

    cv = _Doc()
    cv.set_font("Helvetica", "B", 17)
    cv.cell(0, 8, _latin1(profile.get("name", "")), new_x="LMARGIN", new_y="NEXT")
    contact = " | ".join(x for x in [profile.get("location"), profile.get("email")] +
                         list(profile.get("links") or []) if x)
    cv.para(contact, 8.5)
    cv.para(profile.get("headline", ""), 10, "I")
    cv.heading("Summary")
    cv.para(tailored.get("summary", ""))
    if tailored.get("skills"):
        cv.heading("Skills")
        cv.para(" - ".join(tailored["skills"]))
    if tailored.get("experience"):
        cv.heading("Experience")
        for e in tailored["experience"]:
            cv.para("%s - %s" % (e.get("title", ""), e.get("company", "")), 10, "B")
            cv.para(e.get("dates", ""), 8.5, "I")
            for b in e.get("bullets") or []:
                cv.para("-  " + b)
            cv.ln(1)
    base = profile.get("cv") or {}
    if base.get("projects"):
        cv.heading("Projects")
        for p in base["projects"]:
            cv.para("%s: %s" % (p.get("name"), p.get("description")))
    if base.get("education"):
        cv.heading("Education")
        for e in base["education"]:
            cv.para("%s, %s (%s)" % (e.get("degree"), e.get("school"), e.get("dates")))
    if profile.get("languages"):
        cv.heading("Languages")
        cv.para(", ".join(profile["languages"]))
    cv_path = out / ("cv-%s.pdf" % stem)
    cv.output(str(cv_path))

    letter = _Doc()
    letter.para(profile.get("name", ""), 12, "B")
    letter.para(contact, 8.5)
    letter.ln(4)
    letter.para(date.today().strftime("%d %B %Y"))
    letter.ln(2)
    letter.para("Re: %s - %s" % (job.get("title"), job.get("company")), 10, "B")
    letter.ln(2)
    for chunk in (tailored.get("cover_letter") or "").split("\n\n"):
        letter.para(chunk.strip(), 10.5)
        letter.ln(2)
    letter_path = out / ("cover-letter-%s.pdf" % stem)
    letter.output(str(letter_path))
    return cv_path, letter_path
