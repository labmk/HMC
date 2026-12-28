"""Interface translations: one JSON file per language in `app/i18n/` (hmkit blocks/i18n.md).
`en.json` is the key list; a missing key falls back to English, so a half-finished translation
reads as mixed language, not as blanks. The loader is HMCrunchy's.

The language is per request, held in LANG like pages.METHOD and set by web.guard:
`Accept-Language` among the shipped files, else the household language (hm/language), else
English. HMC is ~46k lines rendered through hundreds of helpers, so `t` reads the request's
language from the context instead of being threaded through every signature as the apps do.
Every HTML response carries `Vary: Accept-Language`, or a cache serves the first reader's
language to everyone.

A local variable named `t` shadows the translator (hmkit blocks/i18n.md, the hmtree dialog that
threw on open); tests/test_i18n.py fails any scope that binds `t` and calls it.
"""
from __future__ import annotations

import json
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path

DIR = Path(__file__).parent / "i18n"
FALLBACK = "en"
LANG: ContextVar[str] = ContextVar("hmc_lang", default=FALLBACK)


@lru_cache(maxsize=1)
def tables() -> dict[str, dict[str, str]]:
    out = {}
    for path in sorted(DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        out[path.stem] = {k: v for k, v in data["strings"].items() if v}
    return out


def pick(accept_language: str | None) -> str | None:
    """The first language in the header we ship, by q-value; None when there is none."""
    langs = tables()
    ranked = []
    for i, part in enumerate((accept_language or "").split(",")):
        tag, _, params = part.strip().partition(";")
        q = 1.0
        if params.strip().startswith("q="):
            try:
                q = float(params.strip()[2:])
            except ValueError:
                q = 0.0
        code = tag.strip().lower().split("-")[0]
        if code and q > 0:
            ranked.append((-q, i, code))
    for _, _, code in sorted(ranked):
        if code in langs:
            return code
    return None


def choose(accept_language: str | None, household) -> str:
    """The request's language. `household` is called only when the header names nothing we ship:
    it reads the database, and nearly every browser sends a language we do."""
    code = pick(accept_language)
    if code:
        return code
    try:
        code = (household() or "").lower()
    except Exception:  # no database yet (first setup), or unreadable: English, never a failed page
        code = ""
    return code if code in tables() else FALLBACK


def lang() -> str:
    code = LANG.get()
    return code if code in tables() else FALLBACK


def t(key: str, **kw) -> str:
    langs = tables()
    s = langs.get(lang(), {}).get(key) or langs[FALLBACK][key]
    return s.format(**kw) if kw else s
