"""Tiny Telegram Bot API client.

    tg = Telegram.from_env(dry_run=args.dry_run)
    tg.send("<b>hello</b>", buttons=[[("Open", "cb:1")]])

In dry-run mode nothing is sent: messages are printed to stdout instead,
so you can see exactly what the bot *would* post.
"""
from __future__ import annotations

import json
import re
import time
from html import escape, unescape
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import requests

from .config import env, redact

API = "https://api.telegram.org/bot{token}/{method}"
MAX_LEN = 4000  # Telegram's hard limit is 4096

Button = Tuple[str, str]  # (label, callback_data or https:// url)


class TelegramError(RuntimeError):
    pass


def _bot_setting(bot: str, name: str) -> Optional[str]:
    """<BOT>_<NAME> if set (non-empty), else the shared TELEGRAM_<NAME>."""
    override = env("%s_%s" % (bot.upper(), name)) if bot else None
    return override or env("TELEGRAM_%s" % name)


def token_from_env(bot: str = "") -> Optional[str]:
    """Bot token: HIREME_BOT_TOKEN, else TELEGRAM_BOT_TOKEN."""
    return _bot_setting(bot, "BOT_TOKEN")


def chat_id_from_env(bot: str = "") -> Optional[str]:
    """Chat: HIREME_CHAT_ID, else TELEGRAM_CHAT_ID."""
    return _bot_setting(bot, "CHAT_ID")


def _strip_html(text: str) -> str:
    """What the user actually sees in Telegram: no tags, entities decoded."""
    return unescape(re.sub(r"<[^>]+>", "", text))


class Telegram:
    def __init__(self, token: Optional[str], chat_id: Optional[str], dry_run: bool = False):
        self.token = token
        self.chat_id = chat_id
        self.dry_run = dry_run or not (token and chat_id)
        self.sent = 0

    @classmethod
    def from_env(cls, dry_run: bool = False, bot: str = "") -> "Telegram":
        """Client for one bot. `bot` is "HIREME": its token and chat come from
        <BOT>_BOT_TOKEN and <BOT>_CHAT_ID, falling back to the shared TELEGRAM_* values."""
        return cls(token_from_env(bot), chat_id_from_env(bot), dry_run)

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    # ------------------------------------------------------------------ api
    def call(self, method: str, files=None, **params):
        if not self.token:
            raise TelegramError("bot token is not set (TELEGRAM_BOT_TOKEN or the bot's own *_BOT_TOKEN)")
        try:
            r = requests.post(API.format(token=self.token, method=method),
                              data=params, files=files, timeout=60)
            body = r.json()
        except Exception as e:  # never leak the token via the URL in tracebacks
            raise TelegramError("telegram %s failed: %s" % (method, redact(e))) from None
        if not body.get("ok"):
            if body.get("error_code") == 429:  # rate limited: wait and retry once
                time.sleep(int((body.get("parameters") or {}).get("retry_after", 5)) + 1)
                return self.call(method, files=files, **params)
            raise TelegramError("telegram %s failed: %s" % (method, redact(body.get("description"))))
        return body["result"]

    # ------------------------------------------------------------- sending
    def send(self, text: str, buttons: Optional[Sequence[Sequence[Button]]] = None,
             chat_id: Optional[str] = None, preview: bool = True) -> None:
        chunks = [text[i:i + MAX_LEN] for i in range(0, len(text), MAX_LEN)] or [""]
        for n, chunk in enumerate(chunks):
            last = n == len(chunks) - 1
            if self.dry_run:
                print("  ┌─ telegram (dry-run) " + "─" * 40)
                for line in _strip_html(chunk).splitlines():
                    print("  │ " + line)
                if buttons and last:
                    print("  │ " + "  ".join("[%s]" % b[0] for row in buttons for b in row))
                print("  └" + "─" * 61)
                continue
            params = {"chat_id": chat_id or self.chat_id, "text": chunk,
                      "parse_mode": "HTML",
                      "disable_web_page_preview": "false" if preview else "true"}
            if buttons and last:
                params["reply_markup"] = json.dumps({"inline_keyboard": [
                    [({"text": t, "url": d} if d.startswith("http") else
                      {"text": t, "callback_data": d[:64]}) for t, d in row]
                    for row in buttons]})
            self.call("sendMessage", **params)
            time.sleep(1.1)  # stay well under Telegram's per-chat rate limit
        self.sent += 1

    def send_file(self, path: Path, caption: str = "", chat_id: Optional[str] = None) -> None:
        path = Path(path)
        if self.dry_run:
            print("  📎 telegram (dry-run) would attach %s (%d KB) — %s"
                  % (path.name, max(1, path.stat().st_size // 1024), _strip_html(caption)))
            return
        with open(path, "rb") as f:
            self.call("sendDocument", files={"document": (path.name, f)},
                      chat_id=chat_id or self.chat_id, caption=caption[:1000],
                      parse_mode="HTML")

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        if self.dry_run or not callback_id:
            return
        try:
            self.call("answerCallbackQuery", callback_query_id=callback_id, text=text[:200])
        except TelegramError:
            pass  # callbacks expire after a while; not worth failing a run over

    # ------------------------------------------------------------- reading
    def updates(self, offset: Optional[int] = None) -> List[dict]:
        """Poll for new messages. Returns [] if a webhook is set on the
        bot (a webhook and polling cannot be used together)."""
        if not self.token:
            return []
        try:
            params = {"timeout": 0, "allowed_updates": json.dumps(["message", "callback_query"])}
            if offset is not None:
                params["offset"] = offset
            return self.call("getUpdates", **params)
        except TelegramError as e:
            if "webhook" in str(e).lower():
                return []
            raise


def h(text) -> str:
    """HTML-escape for Telegram messages."""
    return escape(str(text or ""), quote=False)
