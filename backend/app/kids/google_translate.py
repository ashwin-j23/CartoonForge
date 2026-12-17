"""Google Cloud Translation: the backup translator for dubs when every AI model is busy or today's AI budget is used.

The AI stays first: it knows the story, keeps songs rhyming and fits each line to its time on screen. Google translates
word for word, so lines that come out too long still go through the AI's shortening step (dubs.render).
Needs GOOGLE_TRANSLATE_API_KEY (Google Cloud, Cloud Translation API, billing on). Stops at MONTH_CHARS a month to stay
inside the free allowance.
"""
from __future__ import annotations

import html
import re
from datetime import datetime, timezone

import httpx

from ..db import get_db
from ..llm.router import LLMBusy
from ..settings import secret
from . import cast, languages

URL = "https://translation.googleapis.com/language/translate/v2"
MONTH_CHARS = 450_000          # the free allowance is 500,000 characters a month
CODES = {"zh-Hans": "zh-CN"}


def _month() -> str:
    return f"google_translate_{datetime.now(timezone.utc):%Y-%m}"


def ready() -> bool:
    return bool(secret("GOOGLE_TRANSLATE_API_KEY")) and int(get_db().get_setting(_month(), 0) or 0) < MONTH_CHARS


def _names(extra: list[str] | None) -> re.Pattern:
    names = {c["name"].split()[0] for c in cast.CAST.values()} | {"Croakaboo"} | {n for n in extra or [] if n}
    return re.compile(r"\b(" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + r")\b")


def translate(texts: list[str], lang: str, names: list[str] | None = None) -> list[str]:
    """The texts in `lang`, same count and order. Characters' names stay as they are in languages with Latin letters.
    Raises LLMBusy when Google can't do it, so the dub waits instead of failing."""
    key = secret("GOOGLE_TRANSLATE_API_KEY")
    if not key:
        raise LLMBusy("no Google Translate key")
    db, out, pat = get_db(), [], None if lang in languages.NON_LATIN else _names(names)
    used = int(db.get_setting(_month(), 0) or 0)
    size = sum(len(t) for t in texts)
    if used + size > MONTH_CHARS:
        raise LLMBusy(f"Google Translate: this month's free {MONTH_CHARS:,} characters are used")

    def mark(t: str) -> str:
        t = html.escape(t, quote=False).replace("\n", "<br>")
        return pat.sub(r'<span translate="no">\1</span>', t) if pat else t
    batches, cur, n = [], [], 0
    for t in texts:                                          # at most 100 texts and ~4,500 characters a request
        if cur and (len(cur) >= 100 or n + len(t) > 4500):
            batches.append(cur)
            cur, n = [], 0
        cur.append(t)
        n += len(t)
    for b in batches + ([cur] if cur else []):
        try:                                                 # the key goes in a header, never in a URL that could be logged
            r = httpx.post(URL, timeout=60, headers={"X-goog-api-key": key},
                           json={"q": [mark(t) for t in b], "source": "en", "target": CODES.get(lang, lang), "format": "html"})
        except httpx.HTTPError as e:
            raise LLMBusy(f"Google Translate not reachable ({type(e).__name__})") from None
        if r.status_code >= 400:
            raise LLMBusy(f"Google Translate refused ({r.status_code}): {r.text[:160]}".replace(key, "…"))
        got = [x.get("translatedText", "") for x in (r.json().get("data") or {}).get("translations") or []]
        if len(got) != len(b) or any(t.strip() and not g.strip() for t, g in zip(b, got)):
            raise LLMBusy("Google Translate left lines out")
        out += [_plain(g) for g in got]
    db.set_setting(_month(), used + size)
    return out


def _plain(t: str) -> str:
    t = re.sub(r"\s*<br\s*/?>\s*", "\n", t, flags=re.I)
    return html.unescape(re.sub(r"</?span[^>]*>", "", t)).strip()
