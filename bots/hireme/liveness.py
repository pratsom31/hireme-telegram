"""Ghost-job / liveness check, run BEFORE scoring so we don't spend LLM
calls on dead postings.

The classifier is a Python port of career-ops' liveness-core.mjs
(MIT, (c) 2026 Santiago Fernández de Valderrama — see NOTICE).

Fail-open: if a board blocks us or the network hiccups the job is kept as
"uncertain". Better one stale link than a missed role.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import List, Tuple

from bs4 import BeautifulSoup

from core import http

HARD_EXPIRED_PATTERNS = [re.compile(p, re.I) for p in (
    r"job (is )?no longer available",
    r"job.*no longer open",
    r"position has been filled",
    r"this job has expired",
    r"job posting has expired",
    r"no longer accepting applications",
    r"this (position|role|job) (is )?no longer",
    r"this job (listing )?is closed",
    r"job (listing )?not found",
    r"the page you are looking for doesn.t exist",
    r"applications?\s+(?:(?:have|are|is)\s+)?closed",
    r"closed on \d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)",
    r"closed on (?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*\s+\d{1,2}",
    r"diese stelle (ist )?(nicht mehr|bereits) besetzt",
    r"offre (expirée|n'est plus disponible)",
    r"oferta (ya )?no (est[aá] )?disponible",
    r"esta oferta (ha )?caducad",
)]
LISTING_PAGE_PATTERNS = [re.compile(p, re.I) for p in (
    r"\d+\s+jobs?\s+found", r"search for jobs page is loaded")]
EXPIRED_URL_PATTERNS = [re.compile(r"[?&]error=true", re.I)]
APPLY_PATTERNS = [re.compile(p, re.I) for p in (
    r"\bapply\b", r"\bsolicitar\b", r"\binscr[ií]bete\b", r"\bbewerben\b", r"\bpostuler\b",
    r"submit application", r"easy apply", r"start application", r"ich bewerbe mich")]
MIN_CONTENT_CHARS = 300


def _first(patterns, text: str):
    return next((p for p in patterns if p.search(text or "")), None)


def classify(status: int = 0, final_url: str = "", body_text: str = "",
             apply_controls: List[str] = ()) -> Tuple[str, str]:
    """Returns (result, reason); result is 'active', 'expired' or 'uncertain'."""
    if status in (404, 410):
        return "expired", "HTTP %d" % status
    if _first(EXPIRED_URL_PATTERNS, final_url):
        return "expired", "redirected to an error page"
    p = _first(HARD_EXPIRED_PATTERNS, body_text)
    if p:
        return "expired", "page says: %s" % p.pattern
    if any(_first(APPLY_PATTERNS, c) for c in apply_controls):
        return "active", "apply button visible"
    p = _first(LISTING_PAGE_PATTERNS, body_text)
    if p:
        return "expired", "bounced to a search page"
    if len(body_text.strip()) < MIN_CONTENT_CHARS:
        return "expired", "page is empty"
    return "uncertain", "content present, no apply button found"


def check(url: str) -> Tuple[str, str]:
    if not url:
        return "uncertain", "no url"
    try:
        r = http.get(url, timeout=15)
    except Exception:
        return "uncertain", "could not reach page"
    if r.status_code in (404, 410):
        return classify(status=r.status_code)
    if r.status_code >= 400:  # 403/429 = blocked, not dead
        return "uncertain", "board blocked the check (HTTP %d)" % r.status_code
    soup = BeautifulSoup(r.text, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    controls = [el.get_text(" ", strip=True) for el in soup.select("button, a, input[type=submit]")]
    controls += [el.get("value", "") for el in soup.select("input[type=submit]")]
    return classify(r.status_code, r.url, soup.get_text(" ", strip=True), controls)


def age_days(posted: str) -> float:
    """Days since posting, or -1 if unknown."""
    if not posted:
        return -1
    try:
        dt = datetime.fromisoformat(posted.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 86400
    except ValueError:
        return -1
