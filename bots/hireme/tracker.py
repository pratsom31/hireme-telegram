"""Application tracker, stored inside the bot's memory file.

Every delivered job gets a short number (#12) you can reply with in
Telegram. Statuses follow career-ops' canonical set, in plain English.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import List, Optional

from core.memory import Memory, now_iso
from core.telegram import h

STATUSES = ["new", "shortlisted", "cv sent", "applied", "follow-up", "interview", "offer",
            "rejected", "skipped"]
EMOJI = {"new": "🆕", "shortlisted": "⭐", "cv sent": "📄", "applied": "✅", "follow-up": "🔔", "interview": "🗣",
         "offer": "🎉", "rejected": "❌", "skipped": "🙈"}
NUDGE_STATUSES = ("cv sent", "applied")   # waiting on the user / a reply: nudge after NUDGE_DAYS
NUDGE_DAYS = 7
KEEP_JOBS = 400
KEEP_DESC = 2500                          # chars of job text kept per entry (state file stays small)
CLOSED = ("rejected", "skipped")


class Tracker:
    def __init__(self, mem: Memory):
        self.mem = mem
        self.jobs: dict = mem.kv.setdefault("jobs", {})
        self.keys: dict = mem.kv.setdefault("job_keys", {})  # company|title -> num

    def seen_key(self, key: str) -> bool:
        return key in self.keys

    def next_num(self) -> int:
        """The number the next job will get. Peeks only; nothing is reserved."""
        return int(self.mem.kv.get("next_num", 1))

    def add(self, job: dict, evaluation: dict) -> int:
        num = self.next_num()
        self.mem.kv["next_num"] = num + 1
        self.jobs[str(num)] = {
            "num": num, "status": "new", "added": now_iso(), "updated": now_iso(),
            "history": [{"status": "new", "at": now_iso()}],
            "job": {k: job.get(k) for k in ("id", "source", "title", "company", "location",
                                           "url", "salary", "posted", "description")},
            "eval": evaluation,
        }
        d = self.jobs[str(num)]["job"]
        d["description"] = (d.get("description") or "")[:KEEP_DESC]
        self.keys[job["key"]] = num
        self._trim()
        return num

    def get(self, num) -> Optional[dict]:
        return self.jobs.get(str(num))

    def set_status(self, num, status: str, at: Optional[str] = None) -> Optional[dict]:
        """Change a job's status. `at` (ISO time) is when the change really happened (a phone swipe,
        a Telegram message); the default is now. History records that time, so "newest wins"
        comparisons between the phone and Telegram use event time, not processing time."""
        rec = self.get(num)
        if rec and status in STATUSES:
            when = at or now_iso()
            if rec["status"] != status:
                rec.setdefault("history", []).append({"status": status, "at": when})
            rec["status"] = status
            rec["updated"] = when
        return rec

    @staticmethod
    def status_since(rec: dict) -> str:
        """When the entry last CHANGED status (not when a file was attached to it)."""
        hist = rec.get("history") or []
        return hist[-1]["at"] if hist else rec.get("added") or rec.get("updated") or ""

    @classmethod
    def _stint(cls, rec: dict) -> str:
        """Identifies one status stint (history length + time), so each stint nudges once."""
        return "%d:%s" % (len(rec.get("history") or []), cls.status_since(rec))

    def due_nudges(self, now: Optional[datetime] = None, days: int = NUDGE_DAYS) -> List[dict]:
        """Entries still at `cv sent` / `applied` for `days`+ days with no status change.
        Each status stint is nudged once: the next nudge needs a new status change."""
        now = now or datetime.now(timezone.utc)
        due = []
        for rec in self.jobs.values():
            if rec["status"] not in NUDGE_STATUSES:
                continue
            since = self.status_since(rec)
            try:
                age = now - datetime.fromisoformat(since.replace("Z", "+00:00"))
            except ValueError:
                continue
            if age >= timedelta(days=days) and rec.get("nudged_for") != self._stint(rec):
                due.append(rec)
        return sorted(due, key=lambda r: r["num"])

    def mark_nudged(self, num) -> None:
        rec = self.get(num)
        if rec:
            rec["nudged_for"] = self._stint(rec)

    def add_version(self, num, version: dict) -> None:
        """Record exactly which CV/letter files were produced (names, SHA-256, engine, note)."""
        rec = self.get(num)
        if rec is not None:
            rec.setdefault("versions", []).append(dict(version, at=now_iso()))
            rec["updated"] = now_iso()

    @staticmethod
    def is_sample(rec: dict) -> bool:
        j = rec.get("job") or {}
        return str(j.get("source") or "").lower() == "sample" or "(fictional)" in str(j.get("company") or "").lower()

    def purge_samples(self) -> int:
        """Drop bundled fictional jobs (source "Sample"): they must never live in, or be published from, a real tracker."""
        gone = [k for k, rec in self.jobs.items() if self.is_sample(rec)]
        for k in gone:
            del self.jobs[k]
        return len(gone)

    def retag_languages(self, profile: dict):
        """Tag tracked jobs with the language they need (once per job). Returns (checked, tagged) or None."""
        from . import language
        checked = tagged = 0
        for rec in self.jobs.values():
            ev = rec.setdefault("eval", {})
            if ev.get("lang_checked") or self.is_sample(rec):
                continue
            blocker, spanish = language.check(rec.get("job") or {}, profile)
            ev["lang_required"] = [blocker] if blocker else (["spanish"] if spanish else [])
            ev["lang_checked"] = True
            checked += 1
            tagged += 1 if ev["lang_required"] else 0
        return (checked, tagged) if checked else None

    def _trim(self) -> None:
        excess = len(self.jobs) - KEEP_JOBS
        if excess > 0:   # drop closed (rejected/skipped) entries first, oldest first, then the oldest
            order = sorted(self.jobs, key=lambda k: (self.jobs[k]["status"] not in CLOSED, int(k)))
            for k in order[:excess]:
                del self.jobs[k]

    def summary(self, limit: int = 15) -> str:
        if not self.jobs:
            return "📋 Tracker is empty — new matches will show up here."
        counts = {}
        for r in self.jobs.values():
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        head = " · ".join("%s %s %d" % (EMOJI[s], s, counts[s]) for s in STATUSES if s in counts)
        nudges = len(self.due_nudges())
        if nudges:
            head += "\n🔔 %d waiting 7+ days: reply <code>follow-up N</code>, <code>interview N</code> or <code>rejected N</code>" % nudges
        active: List[dict] = sorted(
            (r for r in self.jobs.values() if r["status"] not in ("skipped", "rejected")),
            key=lambda r: (-r["eval"].get("score", 0), -r["num"]))[:limit]
        lines = ["📋 <b>Tracker</b>", head, ""]
        for r in active:
            j = r["job"]
            lines.append("%s <b>#%d</b> %.1f · %s — %s" % (
                EMOJI[r["status"]], r["num"], r["eval"].get("score", 0),
                h(j["title"])[:60], h(j["company"])[:40]))
        lines += ["", "Reply <code>cv 12</code> for a tailored CV, "
                      "<code>applied 12</code>, <code>follow-up 12</code>, <code>interview 12</code>, <code>skip 12</code>."]
        return "\n".join(lines)
