"""What an update brings: the release offered, the one running, what is new
and what may break, short, each said once. The version numbers alone ("hold, major 6 to 9: read its
release notes") told the reader to go and find out for themselves.

Two sources, both read on the updates tick and kept per release, never at page render:
- our own images carry their changelog in the `hm.changes` label (contract §9, hmkit
  tools/changes-label): the entries above the running version, read from the newest image;
- a catalogue app names where its releases are written (`notes:`): `github:<owner>/<repo>` reads
  that release's text from GitHub, any https URL is only linked.

A third-party release text is free prose. What's new is its first bullets; a breaking change is a
bullet or a section that says so. A major version step is said as a possible break whatever the
text says, because a registry tag is the only thing HMC knows for certain.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from . import updates

NEW_MAX = 4          # bullets shown as what's new: the item is a summary, the link has the rest
BREAK_MAX = 3
LINE_MAX = 140
GITHUB = "https://api.github.com/repos/{repo}/releases/tags/{tag}"
_BREAK = re.compile(r"\b(breaking|incompatib\w*|no longer|removed?|drops? support|migrat\w+|deprecat\w+)\b", re.I)
_CACHE: dict = {}    # (source, newest, running) -> notes; a release's text does not change


def _clean(line: str) -> str:
    """One markdown line as plain text: no bullet, link targets, emphasis or code marks."""
    s = re.sub(r"^\s*(?:[-*+]|\d+\.)\s+", "", line)
    s = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"\s*(?:by @[\w-]+ )?in https://\S+$", "", s)   # GitHub's generated "by @x in <pr url>"
    s = re.sub(r"[*_`]+", "", s).strip()
    return s if len(s) <= LINE_MAX else s[:LINE_MAX - 1].rstrip() + "…"


def parse_text(body: str) -> dict:
    """{new, breaking} from a release's markdown. Bullets under a heading that says breaking are
    breaking; so is any bullet that says so itself. The rest, in order, is what's new."""
    new, breaking, in_break = [], [], False
    for raw in (body or "").splitlines():
        if re.match(r"^\s*#{1,6}\s", raw) or re.match(r"^\s*\*\*[^*]+\*\*:?\s*$", raw):
            in_break = bool(re.search(r"breaking|upgrade notes|migration", raw, re.I))
            continue
        if not re.match(r"^\s*(?:[-*+]|\d+\.)\s+\S", raw):
            continue
        text = _clean(raw)
        if not text:
            continue
        (breaking if in_break or _BREAK.search(text) else new).append(text)
    return {"new": new[:NEW_MAX], "more": max(0, len(new) - NEW_MAX), "breaking": breaking[:BREAK_MAX]}


def parse_label(raw: str | None, running: str, newest: str) -> dict | None:
    """The `hm.changes` entries between the running release (excluded) and the newest (included),
    newest first. None when the label is missing or unreadable."""
    try:
        entries = json.loads(raw) if raw else None
    except ValueError:
        return None
    if not isinstance(entries, list):
        return None
    lo, hi = updates.numbers(running), updates.numbers(newest)
    new, breaking = [], []
    for x in entries:
        if not isinstance(x, dict) or not isinstance(x.get("title"), str):
            continue
        v = updates.numbers(str(x.get("version") or ""))
        if not v or not (lo < v <= hi):
            continue
        new.append(_clean(x["title"]))
        if isinstance(x.get("breaking"), str) and x["breaking"].strip():
            breaking.append(_clean(x["breaking"]))
    return {"new": new[:NEW_MAX], "more": max(0, len(new) - NEW_MAX), "breaking": breaking[:BREAK_MAX]}


def _github(repo: str, tag: str, fetch=None) -> dict | None:
    """The release's text for `tag` or `v<tag>`, None when neither is published or GitHub is out
    of reach (an anonymous host shares 60 requests an hour, so a miss is not retried this tick)."""
    fetch = fetch or _fetch
    for t in dict.fromkeys((tag, tag if tag.startswith("v") else f"v{tag}")):
        got = fetch(GITHUB.format(repo=repo, tag=t))
        if got is not None:
            return {"body": got.get("body") or "", "url": got.get("html_url")}
    return None


def _fetch(url: str) -> dict | None:
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "hmc"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read(1 << 20))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _major_step(running: str, newest: str) -> str | None:
    cur, new = updates.numbers(running), updates.numbers(newest)
    if len(cur) >= 2 and len(new) >= 2:
        if new[0] != cur[0]:
            return f"Major version {cur[0]} to {new[0]}: check the release notes before updating."
        if cur[0] == 0 and new[1] != cur[1]:
            return f"0.x release {cur[0]}.{cur[1]} to {new[0]}.{new[1]}: a 0.x minor may break."
    return None


def notes(source: str | None, running: str, newest: str, label: str | None = None, fetch=None) -> dict:
    """{new: [..], more: n, breaking: [..], known: bool, url}. `label` is the newest image's
    hm.changes; `source` the catalogue's `notes:`. `known` is False when nothing was readable,
    so the reader is told the notes are missing rather than that nothing changed."""
    key = (source, label is not None and hash(label), newest, running)
    if key in _CACHE:
        return _CACHE[key]
    out, url = None, None
    if label is not None:
        out = parse_label(label, running, newest)
    elif source and source.startswith("github:"):
        repo = source.removeprefix("github:")
        url = f"https://github.com/{repo}/releases"
        got = _github(repo, newest, fetch)
        if got is not None:
            out, url = parse_text(got["body"]), got["url"] or url
    elif source and source.startswith("https://"):
        url = source
    res = {"new": [], "more": 0, "breaking": [], "known": out is not None, "url": url, **(out or {})}
    step = _major_step(running, newest)
    if step and not res["breaking"]:
        res["breaking"] = [step]
    if out is not None or not (source or "").startswith("github:"):
        _CACHE[key] = res       # a GitHub miss is asked again on the next tick
    return res


def facts(n: dict) -> list[dict]:
    """The item's facts after Running and Available: What's new and Breaking changes, one line
    each (a client lists the lines), and where the full notes are."""
    if n["new"]:
        new = "\n".join(n["new"]) + (f"\nand {n['more']} more" if n["more"] else "")
    else:
        new = "Fixes and small changes" if n["known"] else "Not listed"
    out = [{"label": "What's new", "value": new},
           {"label": "Breaking changes", "value": "\n".join(n["breaking"]) if n["breaking"]
            else "None noted" if n["known"] else "Unknown"}]
    if n.get("url"):
        out.append({"label": "Release notes", "value": n["url"]})
    return out


def sentence(name: str, running: str, newest: str, n: dict) -> str:
    """The notification's one sentence: versions, then what's new and what may break."""
    s = f"{name} {running} to {newest}"
    if n["new"]:
        s += ": " + "; ".join(n["new"][:2]) + (" and more" if len(n["new"]) > 2 or n["more"] else "")
    s += "."
    if n["breaking"]:
        s += " Breaking: " + n["breaking"][0].rstrip(".") + "."
    return s
