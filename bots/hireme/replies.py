"""Turn Telegram replies into tracker actions.

Understood (case-insensitive, with or without a leading slash):

    12 | #12 | cv 12        tailored CV + cover letter for job #12
    cv 12 shorter           regenerate it with a note (any short text)
    review 12               CV review against job #12 before you apply
    applied 12              mark as applied      (also: follow-up, interview, offer,
    skip 12                 hide it               rejected)
    tracker | status        pipeline overview
    help

Inline buttons send callback data "hm:<action>:<num>".
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import List, Optional

ACTION_ALIASES = {
    "review": "review", "check": "review",
    "cv": "cv", "apply": "cv", "letter": "cv", "tailor": "cv",
    "applied": "applied", "sent": "applied",
    "followup": "follow-up", "follow": "follow-up",
    "interview": "interview", "offer": "offer",
    "rejected": "rejected", "reject": "rejected",
    "skip": "skipped", "skipped": "skipped", "hide": "skipped",
}
GLOBAL = {"tracker": "tracker", "status": "tracker", "pipeline": "tracker",
          "help": "help", "start": "help"}

Action = tuple   # (action, num) or (action, num, note)
NOTE_MAX = 120


def parse_text(text: str) -> Optional[Action]:
    t = (text or "").strip().lower()
    t = re.sub(r"@\w+", "", t).lstrip("/").strip().replace("follow-up", "followup")   # "/cv@my_bot 12" -> "cv 12"
    if not t:
        return None
    m = re.fullmatch(r"#?(\d{1,5})", t)
    if m:
        return "cv", int(m.group(1))
    m = re.fullmatch(r"([a-z]+)\s*#?(\d{1,5})", t)
    if m and m.group(1) in ACTION_ALIASES:
        return ACTION_ALIASES[m.group(1)], int(m.group(2))
    m = re.fullmatch(r"(cv|apply|letter|tailor)\s*#?(\d{1,5})\s+(.{1,%d})" % NOTE_MAX, t)
    if m:
        return "cv", int(m.group(2)), m.group(3).strip()   # a free-text note for the rewrite
    if t in GLOBAL:
        return GLOBAL[t], None
    return None


def parse_callback(data: str) -> Optional[Action]:
    m = re.fullmatch(r"hm:([a-z]+):(\d+)", data or "")
    if not m:
        return None
    return ACTION_ALIASES.get(m.group(1), m.group(1)), int(m.group(2))


def _iso(epoch):
    """Telegram's own message time (not when we processed it), for newest-wins against the web app."""
    try:
        return datetime.fromtimestamp(int(epoch), timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return None


def actions_from_updates(updates: List[dict], chat_id: str) -> List[dict]:
    """Keep only messages from OUR chat that look like HireMe commands."""
    out = []
    for u in updates:
        if "callback_query" in u:
            cq = u["callback_query"]
            chat = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
            act = parse_callback(cq.get("data", ""))
            if act and chat == str(chat_id):
                out.append({"action": act[0], "num": act[1], "callback_id": cq.get("id")})
            continue
        msg = u.get("message") or {}
        if str((msg.get("chat") or {}).get("id", "")) != str(chat_id):
            continue
        act = parse_text(msg.get("text", ""))
        if act:
            out.append({"action": act[0], "num": act[1], "callback_id": None,
                        "note": act[2] if len(act) > 2 else "", "at": _iso(msg.get("date"))})
    return out
