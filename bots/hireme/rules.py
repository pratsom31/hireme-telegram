"""The matching rules as data (bots/hireme/rules.json): role words, scoring weights and archetypes, language names.
Edit the JSON to retarget the bot to another field; no code change needed."""
import json
import re
from functools import lru_cache
from pathlib import Path

PATH = Path(__file__).parent / "rules.json"


@lru_cache(maxsize=None)
def load() -> dict:
    return json.loads(PATH.read_text(encoding="utf-8"))


def regex(pattern: str) -> "re.Pattern":
    return re.compile(pattern, re.I)
