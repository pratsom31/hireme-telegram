"""Dedupe memory.

One JSON file per bot:

    {
      "seen":    {item_id: first_seen_iso},   # what we've already processed
      "pending": [item, ...],                 # matched but not delivered yet
      "kv":      {...}                        # bot-specific extras
    }

`seen` is capped (oldest dropped first) so the file stays small enough to
live in a GitHub Actions cache. Writes are atomic (temp file + rename).
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Memory:
    def __init__(self, path: Optional[Path], cap: int = 2000):
        self.path = Path(path) if path else None
        self.cap = cap
        self.data: dict = {"seen": {}, "pending": [], "kv": {}}
        if self.path and self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except Exception:
                pass  # corrupt memory = start fresh rather than crash
        self.data.setdefault("seen", {})
        self.data.setdefault("pending", [])
        self.data.setdefault("kv", {})

    # --- dedupe -----------------------------------------------------------
    @property
    def seen(self) -> dict:
        return self.data["seen"]

    @property
    def pending(self) -> list:
        return self.data["pending"]

    @property
    def kv(self) -> dict:
        return self.data["kv"]

    @property
    def is_empty(self) -> bool:
        return not self.seen and not self.pending

    def is_new(self, item_id: str) -> bool:
        return item_id not in self.seen

    def mark(self, item_id: str) -> None:
        self.seen.setdefault(item_id, now_iso())

    def new_only(self, items: Iterable[dict], key: str = "id") -> list:
        return [i for i in items if self.is_new(i[key])]

    def prune(self) -> None:
        extra = len(self.seen) - self.cap
        if extra > 0:
            for k in sorted(self.seen, key=self.seen.get)[:extra]:
                del self.seen[k]

    # --- persistence ------------------------------------------------------
    def save(self) -> None:
        if not self.path:
            return
        self.prune()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def get(self, key: str, default: Any = None) -> Any:
        return self.kv.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.kv[key] = value
