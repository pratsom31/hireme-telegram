"""Configuration helpers.

Secrets come ONLY from environment variables (a local .env file is loaded
into the environment for convenience; it is gitignored). Nothing in this
module ever prints a secret value: use `redact()` on any text that might
contain one before logging it.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent

# Every secret the project knows about. Values are never logged.
SECRET_NAMES = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "HIREME_BOT_TOKEN",
    "HIREME_CHAT_ID",
    "GROQ_API_KEY",
    "RAPIDAPI_KEY",
    "ADZUNA_APP_ID",
    "ADZUNA_APP_KEY",
    # optional, only if you switch LLM provider
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "OPENROUTER_API_KEY",
)


def load_dotenv(path: Optional[Path] = None) -> None:
    """Load KEY=VALUE lines from .env into os.environ (never overrides)."""
    path = Path(path) if path else ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def env(name: str, default: Optional[str] = None) -> Optional[str]:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def env_int(name: str, default: int) -> int:
    try:
        return int(env(name, str(default)))
    except (TypeError, ValueError):
        return default


def env_flag(name: str, default: bool = False) -> bool:
    value = env(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "y", "on")


def has(*names: str) -> bool:
    """True when every named env var is set (values are not inspected)."""
    return all(env(n) for n in names)


def missing(*names: str) -> list:
    return [n for n in names if not env(n)]


def redact(text: Any) -> str:
    """Replace any known secret value inside `text` with its NAME."""
    out = str(text)
    for name in SECRET_NAMES:
        value = os.environ.get(name)
        if value and len(value) >= 4:
            out = out.replace(value, "<%s>" % name)
    return out


def log(*parts: Any) -> None:
    print(redact(" ".join(str(p) for p in parts)), flush=True)


def warn(*parts: Any) -> None:
    print(redact(" ".join(str(p) for p in parts)), file=sys.stderr, flush=True)


def load_json(path: Path, defaults: Optional[dict] = None) -> dict:
    data = dict(defaults or {})
    path = Path(path)
    if path.exists():
        try:
            data.update(json.loads(path.read_text(encoding="utf-8")))
        except Exception as e:  # a broken file should not kill a scheduled run
            warn("ignoring %s (%s)" % (path.name, e))
    return data


def state_dir() -> Path:
    d = Path(env("STATE_DIR", str(ROOT / ".state")))
    d.mkdir(parents=True, exist_ok=True)
    return d


def output_dir() -> Path:
    d = Path(env("OUTPUT_DIR", str(ROOT / "outputs")))
    d.mkdir(parents=True, exist_ok=True)
    return d
