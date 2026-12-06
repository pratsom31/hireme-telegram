"""Language rules: does a posting need a language the candidate cannot work in?

* Candidate languages come from the profile ("English (native)", "Hindi (fluent)", "Spanish (in progress)").
  A language marked in progress / learning / basic / beginner is NOT a working language.
* A posting that REQUIRES a language the candidate lacks is dropped before any AI call, except Spanish:
  Spanish-required (or Spanish-written) postings are kept but tagged, so the app can show them in a
  separate "Spanish" filter instead of the main deck.
* "a plus", "nice to have", "advantage", "desirable" … cancel a match (the language is not required).
This is a cheap text rule, not a translator: it errs towards keeping a posting (a missed drop costs one AI
call; a wrong drop loses a job).
"""
from __future__ import annotations

import re
from typing import List, Optional, Set, Tuple

from . import rules

# language -> words that name it (lowercase, whole words)
LANGUAGES = rules.load()["languages"]["names"]
# market words in a TITLE that imply a language
MARKET_WORDS = rules.load()["languages"]["market_words"]

SOFTENERS = re.compile(r"\b(a plus|plus|welcome|welcomed|helpful|preferably|preferable|ideally|not required|not necessary|"
                       r"no need|not needed|not a requirement|is a bonus|nice to have|nice-to-have|advantage|desirable|bonus|preferred|"
                       r"an asset|asset|beneficial|would be great|optional|appreciated|valued|valorable|"
                       r"se valorar\w*|deseable)\b")
NOT_A_NEED = re.compile(r"\s*(?:market|markets|clients?|customers?|companies|culture|speaking (?:clients|customers|countries)|"
                        r"teams?\b(?! member))")
LEARNING = re.compile(r"in progress|learning|basic|beginner|elementary|a1|a2|studying")


def parse_candidate(profile: dict) -> Tuple[Set[str], Set[str]]:
    """(working languages, learning languages) from profile["languages"]."""
    can: Set[str] = set()
    learning: Set[str] = set()
    for item in profile.get("languages") or []:
        text = str(item).lower()
        for lang, names in LANGUAGES.items():
            if any(re.search(r"\b%s\b" % re.escape(n), text) for n in names):
                (learning if LEARNING.search(text) else can).add(lang)
    if not can and not learning:
        can.add("english")
    return can, learning


def _alts(lang: str) -> str:
    return "(?:%s)" % "|".join(re.escape(n) for n in LANGUAGES[lang])


def _requirement_patterns(lang: str) -> List["re.Pattern"]:
    a = _alts(lang)
    strong = r"(?:fluent|fluency|native|proficien\w*|advanced|excellent|strong|business[- ]level|professional|working|good|very good|full)"
    need = r"(?:fluent|fluency|native|mother tongue|c1|c2|b2|bilingual|required|mandatory|essential|must|needed)"
    return [re.compile(p) for p in (
        r"\b%s[- ]speaking\b" % a,
        r"\b%s[- ]speakers?\b" % a,
        r"\b(?:speak|speaking|command of|knowledge of)\b(?!\s+(?:with|to)\b)[^.\n]{0,15}\b%s\b" % a,
        r"\b%s\b[^.\n]{0,25}\b%s\b" % (strong, a),
        r"\b%s\b[^.\n]{0,20}\b%s\b" % (a, need),
        r"\b%s language\b" % a,
        r"\blanguages?\s*[:\-–]\s*[^.\n]{0,60}\b%s\b" % a,
    )]


_PATTERNS = {lang: _requirement_patterns(lang) for lang in LANGUAGES}


def required_languages(title: str, description: str) -> Set[str]:
    """Languages the posting REQUIRES (soft mentions are ignored)."""
    title_l = (title or "").lower()
    raw = ("%s\n%s" % (title or "", description or ""))[:8000]
    text = raw.lower()
    found: Set[str] = set()
    for lang, pats in _PATTERNS.items():
        for pat in pats:
            for m in pat.finditer(text):
                around = text[max(0, m.start() - 60):m.end() + 60]
                if SOFTENERS.search(around):
                    continue
                if NOT_A_NEED.match(text[m.end():m.end() + 40]):      # "German market", "French clients"
                    continue
                if lang == "polish" and not re.search(r"Polish|POLISH|polski|Polski", raw[m.start():m.end()]):
                    continue                                          # the verb "polish the pitch"
                found.add(lang)
                break
            if lang in found:
                break
    for lang, words in MARKET_WORDS.items():
        if any(re.search(r"\b%s\b" % w, title_l) for w in words):
            found.add(lang)
    # a language at the end of the title or in brackets: "Account Manager (HVM) - French", "SDR (German)"
    for lang, names in LANGUAGES.items():
        if lang in ("english", "hindi", "bengali"):
            continue
        a = _alts(lang)
        if re.search(r"[-–—|,:/]\s*%s(?:[- ]speaking)?\s*\)?\s*$" % a, title_l) or re.search(r"\(\s*%s(?:[- ]speaking)?\s*\)" % a, title_l):
            found.add(lang)
    # a language named in the title as a market/team ("Dutch Market", "French Desk")
    for lang, names in LANGUAGES.items():
        if lang in ("english", "hindi", "bengali"):
            continue
        if re.search(r"\b%s\b[^|\n]{0,15}\b(?:market|team|desk|region)\b" % _alts(lang), title_l):
            found.add(lang)
    return found


_ES = set("el la los las de que y en un una para con por se del al es su sus más como pero también".split())
_EN = set("the and to of a in for with is you your our we are will be as on at or by".split())


def looks_spanish(text: str) -> bool:
    words = re.findall(r"[a-záéíóúñü]+", (text or "").lower()[:2500])
    if len(words) < 30:
        return False
    es, en = sum(w in _ES for w in words), sum(w in _EN for w in words)
    return es / len(words) > 0.12 and es > 2 * en


_STOP = {
    "german": set("der die das und ist nicht mit für wir sie ein eine den dem von zu auf bei als auch oder werden sich".split()),
    "french": set("le la les des est une pour dans que qui nous vous avec sur pas au aux ce vos notre être sont".split()),
    "italian": set("il lo gli le di che è per con una sono non nel della degli alla più come anche nostro siamo".split()),
    "portuguese": set("os as não com são do dos das você nós também mais está você uma".split()),
    "dutch": set("de het een en van is dat niet voor met zijn we je wij ook bij naar worden als".split()),
    "catalan": set("els les amb per és una que del dels als això també som tots nostre ens i al nostres han".split()),
    "spanish": _ES,
}


def written_language(text: str) -> Optional[str]:
    """The non-English, non-Spanish language a posting is written in, or None (stopword ratio)."""
    words = re.findall(r"[a-zàâçéèêëîïôöûüùäßãõíóúñ]+", (text or "").lower()[:2500])
    if len(words) < 30:
        return None
    en = sum(w in _EN for w in words)
    best, best_n = None, 0
    for lang, stop in _STOP.items():
        n = sum(w in stop for w in words)
        if n > best_n:
            best, best_n = lang, n
    if best and best != "spanish" and best_n / len(words) > 0.12 and best_n > 2 * en:
        return best
    return None


def check(job: dict, profile: dict) -> Tuple[Optional[str], bool]:
    """(language that makes the posting unusable | None, spanish required or written in Spanish)."""
    can, learning = parse_candidate(profile)
    req = required_languages(job.get("title", ""), job.get("description", ""))
    body = "%s %s" % (job.get("title", ""), job.get("description", ""))
    written = written_language(body)
    if written:
        req = set(req) | {written}
    spanish = "spanish" in req or (not written and looks_spanish(body))
    # the candidate cannot work in Spanish yet (learning): that goes to the Spanish filter, not to "drop"
    blockers = sorted(l for l in req if l not in can and l != "spanish")
    if "spanish" in can:
        spanish = False
    return (blockers[0] if blockers else None), spanish and "spanish" not in can


def describe_candidate(profile: dict) -> str:
    can, learning = parse_candidate(profile)
    s = "Working languages: %s." % (", ".join(sorted(x.title() for x in can)) or "English")
    if learning:
        s += " Still learning (not working level): %s." % ", ".join(sorted(x.title() for x in learning))
    return s
