"""New models from the providers' own lists: what a held key reaches, compared with the catalogue.

The feed (modelfeed.py) is kept by hand and the review (modelreview.py) is a model's opinion, which
favours the names it learned: neither showed a release on the day it happened. A provider's model
list does. A model is new when it is a newer version of a line the catalogue knows (`claude-opus`,
`gpt-sol`, `gemini-flash-lite`), or the newest of a line the catalogue does not know in a
generation at least as new as the provider's newest known one. It gets the functions of its line's
newest known model, and no price: the feed or a person sets that. Snapshots, previews, aliases
and trade variants (`-healthcare`) are skipped, and so is anything the household removed. Nothing is switched.

It runs on the tick once a day and from the "Check for new models" button, which reads the feed first."""
from __future__ import annotations

import json
import re
import time

from . import db, house, modelcat, modelfeed, modelreview, models

STATE = "ai.model_new_state"      # JSON: checked (epoch s), added [names], failed [providers]
EVERY = 86400
ACTOR = modelfeed.ACTOR
_DATED = re.compile(r"-(\d{8}|\d{4}-\d{2}-\d{2}|\d{4}|\d{3})$")
_SKIP = re.compile(r"latest|preview|exp|chat|-pro\b|live|tts|audio|image|robotics|computer|healthcare|customtools|learnlm|research|instruct|turbo")
_ANTHROPIC = re.compile(r"claude-([a-z]+)-(\d{1,2})(?:-(\d{1,2}))?$")
_OTHERS = re.compile(r"(gpt|gemini)-(\d+)(?:\.(\d+))?(?:-([a-z]+(?:-[a-z]+)*))?$")


def parse(backend: str, model: str) -> tuple[str, tuple[int, int]] | None:
    """(line, version) of a released model, or None for a snapshot, a preview or an unknown name."""
    if _SKIP.search(model):
        return None
    if backend == "anthropic":
        m = _ANTHROPIC.match(_DATED.sub("", model))
        return (m[1], (int(m[2]), int(m[3] or 0))) if m else None
    if _DATED.search(model):
        return None
    m = _OTHERS.match(model)
    return (m[4] or "", (int(m[2]), int(m[3] or 0))) if m else None


def newer(backend: str, ids: list[str], known: dict[str, list[str]]) -> list[tuple[str, list[str]]]:
    """[(model, functions)] to add. known: {model: functions} of every catalogue row of this
    backend, the removed ones too, so a removed model neither returns nor counts as missing."""
    best: dict[str, tuple] = {}         # line -> (version, functions) the catalogue has
    for model, fns in known.items():
        p = parse(backend, model)
        if p and (p[0] not in best or p[1] > best[p[0]][0]):
            best[p[0]] = (p[1], fns)
    top = max((v for v, _ in best.values()), default=(0, 0))
    new: dict[str, tuple] = {}          # line -> (version, -length, model): the newest one, its shortest name
    for model in ids:
        p = parse(backend, model)
        if not p or model in known or not modelreview.NAME.fullmatch(model):
            continue
        line, version = p
        if version <= best[line][0] if line in best else version[0] < top[0]:
            continue
        new[line] = max(new.get(line, ((0, 0), 0, "")), (version, -len(model), model))
    return [(m, best[line][1] if line in best else list(modelcat.ADD_FUNCTIONS))
            for line, (_, _, m) in sorted(new.items())]


def state(con) -> dict:
    row = con.execute("SELECT value FROM settings WHERE key=?", (STATE,)).fetchone()
    try:
        return json.loads(row["value"]) if row else {}
    except ValueError:
        return {}


def check(con, now: float | None = None, lists: dict | None = None, actor: str = ACTOR) -> dict:
    """Ask each provider whose key is held and add what is new; returns the stored state. The
    network calls come before the first write, so no lock is held across them."""
    answers = {b: lister(house.key(con, b)) for b, lister in (lists or modelreview.LISTS).items() if house.key(con, b)}
    added, failed = [], []
    for backend, ids in answers.items():
        if ids is None:
            failed.append(modelcat.PROVIDER_NAME[backend])
            continue
        known = {r["model"]: json.loads(r["review_purposes_json"] or r["purposes_json"]) for r in con.execute(
            "SELECT model, purposes_json, review_purposes_json FROM models_catalogue WHERE backend=?", (backend,))}
        for model, fns in newer(backend, ids, known):
            con.execute("INSERT INTO models_catalogue(model, backend, purposes_json, review_purposes_json) "
                        "VALUES (?,?,?,?)", (model, backend, json.dumps(fns), json.dumps(fns)))
            db.audit(con, actor, "models.catalogue-add", model, f"{backend}: {', '.join(fns)} (provider's list)")
            added.append(model)
    s = {"checked": int(time.time() if now is None else now), "asked": len(answers), "added": added, "failed": failed}
    con.execute("INSERT INTO settings(key, value, at, by) VALUES (?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, at=excluded.at, by=excluded.by",
                (STATE, json.dumps(s), s["checked"], actor))
    return s


def tick(force: bool = False, actor: str = ACTOR) -> None:
    """The daily check, after the feed's own poll so a listed price is there; force is the button."""
    try:
        con = db.connect(create=False)
    except Exception:
        return
    try:
        if force:
            modelfeed.poll(con, force=True)
        if force or time.time() - state(con).get("checked", 0) >= EVERY:
            check(con, actor=actor)
    finally:
        con.close()


def newest(con, backend: str, model: str) -> str:
    """The newest catalogue model of `model`'s line, not removed or shutting down; else `model`."""
    p = parse(backend, model)
    rows = [r["model"] for r in con.execute(
        "SELECT model FROM models_catalogue WHERE backend=? AND removed_at IS NULL AND COALESCE(retires_on, '')=''", (backend,))]
    line = [(q[1], m) for m in rows if p and (q := parse(backend, m)) and q[0] == p[0] and q[1] >= p[1]]
    return max(line)[1] if line else model
