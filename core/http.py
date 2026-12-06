"""HTTP GET with browser impersonation when curl_cffi is installed.

Some sites block plain Python clients; curl_cffi mimics a real
browser's TLS fingerprint. If it's not installed we fall back to requests
so the rest of the project (APIs, Telegram, LLMs) still works.
"""
from __future__ import annotations

from typing import Optional

try:
    from curl_cffi import requests as _browser  # type: ignore
except Exception:  # pragma: no cover - optional dependency
    _browser = None

import requests as _plain

DEFAULT_HEADERS = {"Accept-Language": "es-ES,es;q=0.9,en;q=0.8"}


class Response:
    def __init__(self, status_code: int, text: str, url: str):
        self.status_code = status_code
        self.text = text
        self.url = url


def get(url: str, impersonate: Optional[str] = "chrome", timeout: int = 30,
        headers: Optional[dict] = None, params: Optional[dict] = None) -> Response:
    hdrs = dict(DEFAULT_HEADERS, **(headers or {}))
    if _browser is not None and impersonate:
        r = _browser.get(url, impersonate=impersonate, timeout=timeout,
                         headers=hdrs, params=params)
    else:
        hdrs.setdefault("User-Agent",
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36")
        r = _plain.get(url, timeout=timeout, headers=hdrs, params=params)
    return Response(r.status_code, r.text, str(r.url))


def fetch(url: str, impersonate: Optional[str] = "chrome", **kw) -> str:
    """GET and raise on HTTP errors; returns the body text."""
    r = get(url, impersonate=impersonate, **kw)
    if r.status_code >= 400:
        raise RuntimeError("HTTP %s for %s" % (r.status_code, url.split("?")[0]))
    return r.text
