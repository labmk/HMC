"""Model shutdowns (HMC#491, docs/operations.md): a cloud provider ends a model on a date, and
whatever still uses it then stops working.

OpenAI's notice of 2026-11-25 ended GPT-5, GPT-5 mini, GPT-5 nano, GPT-5 pro, o3 and o3-pro on
2026-12-11, by e-mail only: no API lists a model's end date, so HMC cannot learn it alone. The
person pastes the notice; HMC finds the catalogue's own model names and the date in it, without
asking a model (the notice spells "GPT-5 mini", the catalogue "gpt-5-mini"; both are one name
here). The person chooses each replacement. From NOTICE_DAYS before the date Needs attention says
who uses a retiring model; on the date every household row and app override still on it moves to
its replacement, audited as `hmc`, and one with no replacement turns red instead of guessing.
"""
from __future__ import annotations

import datetime
import re

from . import db, models

NOTICE_DAYS = 30
ACTOR = "hmc"   # the governor (routing.GOVERNOR): the switch pushes with its token
_MONTHS = {m: i + 1 for i, m in enumerate(("january", "february", "march", "april", "may", "june", "july",
                                           "august", "september", "october", "november", "december"))}
_ISO = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")
_MDY = re.compile(r"\b(" + "|".join(_MONTHS) + r")\s+(\d{1,2}),?\s+(20\d\d)\b")
_DMY = re.compile(r"\b(\d{1,2})\.?\s+(" + "|".join(_MONTHS) + r")\s+(20\d\d)\b")


def init(con) -> None:
    cols = {r[1] for r in con.execute("PRAGMA table_info(models_catalogue)")}
    if "retires_on" not in cols:
        con.execute("ALTER TABLE models_catalogue ADD COLUMN retires_on TEXT NOT NULL DEFAULT ''")
    if "replacement" not in cols:
        con.execute("ALTER TABLE models_catalogue ADD COLUMN replacement TEXT NOT NULL DEFAULT ''")


# A variant word after a name makes it another model: "GPT-5 mini" is not gpt-5.
_VARIANT = r"(?![ \t]*[-_]?[ \t]*(?:mini|nano|pro|turbo|preview|max|lite)\b)"


def _pattern(model: str) -> re.Pattern:
    """The name as a notice may spell it: any case, a space where the catalogue has - or _, and a
    whole name ("gpt-5" is not inside "gpt-5-mini", "gpt-5.1" or "GPT-5 mini")."""
    parts = [re.escape(x) for x in re.split(r"[-_ ]+", model.strip().lower()) if x]
    return re.compile(r"(?<![\w.-])" + r"[ \t]*[-_ ][ \t]*".join(parts) + r"(?![\w]|[.-]\w)" + _VARIANT)


def _date(text: str) -> str:
    """The first date the notice names, as YYYY-MM-DD; "" when it names none."""
    low = text.lower()
    found = []
    for m in _ISO.finditer(low):
        found.append((m.start(), int(m[1]), int(m[2]), int(m[3])))
    for m in _MDY.finditer(low):
        found.append((m.start(), int(m[3]), _MONTHS[m[1]], int(m[2])))
    for m in _DMY.finditer(low):
        found.append((m.start(), int(m[3]), _MONTHS[m[2]], int(m[1])))
    for _, y, mo, d in sorted(found):
        try:
            return datetime.date(y, mo, d).isoformat()
        except ValueError:
            continue
    return ""


# "migrate to the GPT-6.2 series": a name after one of these on its line is the way out, not a shutdown.
_CUE = re.compile(r"migrat|replac|successor|instead|upgrad|switch|move to|recommend")


def _after_cue(low: str, at: int) -> bool:
    return bool(_CUE.search(low[low.rfind("\n", 0, at) + 1:at]))


def parse(con, text: str) -> dict:
    """{"date", "models": [(model, backend)]}: the catalogue's cloud models the notice names, and its
    first date. Longer names claim their text first, so "gpt-5-mini" never also counts as "gpt-5"."""
    low = text.lower()
    cloud = [(r["model"], r["backend"]) for r in con.execute(
        "SELECT model, backend FROM models_catalogue WHERE removed_at IS NULL ORDER BY rowid")
        if r["backend"] in models.CLOUD]
    taken: list[tuple[int, int]] = []
    hits = set()
    for model, backend in sorted(cloud, key=lambda mb: -len(mb[0])):
        for m in _pattern(model).finditer(low):
            if any(a <= m.start() < b for a, b in taken) or _after_cue(low, m.start()):
                continue
            taken.append(m.span())
            hits.add((model, backend))
    return {"date": _date(text), "models": [mb for mb in cloud if mb in hits]}


def _row(con, backend: str, model: str):
    return con.execute("SELECT * FROM models_catalogue WHERE backend=? AND model=? AND removed_at IS NULL",
                       (backend, model)).fetchone()


def note(con, actor: str, backend: str, model: str, retires_on: str, replacement: str | None = None) -> None:
    """Record (or with an empty date, clear) a model's end date and its replacement. The replacement
    is another catalogue model of the same backend that does not retire first; None keeps it."""
    r = _row(con, backend, model)
    if not r:
        raise LookupError(f"{model} is not in the catalogue.")
    if retires_on:
        try:
            datetime.date.fromisoformat(retires_on)
        except ValueError:
            raise ValueError("The date is YYYY-MM-DD.") from None
    rep = r["replacement"] if replacement is None else replacement.strip()
    if rep:
        if rep == model:
            raise ValueError(f"{model} cannot replace itself.")
        t = _row(con, backend, rep)
        if not t:
            raise ValueError(f"{rep} is not a {backend} model in the catalogue: add it first.")
        if t["retires_on"] and retires_on and t["retires_on"] <= retires_on:
            raise ValueError(f"{rep} shuts down on {t['retires_on']} too.")
    if not retires_on:
        rep = ""
    if (r["retires_on"], r["replacement"]) == (retires_on, rep):
        return
    con.execute("UPDATE models_catalogue SET retires_on=?, replacement=? WHERE backend=? AND model=?",
                (retires_on, rep, backend, model))
    db.audit(con, actor, "models.shutdown", model,
             f"{backend} on {retires_on}{', replaced by ' + rep if rep else ''}" if retires_on else f"{backend} cleared")


def note_notice(con, actor: str, text: str) -> dict:
    """Paste a provider's notice: every catalogue model it names gets its date. Raises ValueError
    when it names no catalogue model or no date, so nothing half-read is stored."""
    got = parse(con, text)
    if not got["models"]:
        raise ValueError("The notice names no cloud model in the catalogue.")
    if not got["date"]:
        raise ValueError("The notice names no date (2026-12-11 or December 11, 2026).")
    for model, backend in got["models"]:
        note(con, actor, backend, model, got["date"])
    return got


def retiring(con) -> list[dict]:
    """Every catalogue model with an end date, soonest first, with who uses it now."""
    from . import modelcat
    return [{"model": r["model"], "backend": r["backend"], "retires_on": r["retires_on"],
             "replacement": r["replacement"], "users": modelcat.users(con, r["backend"], r["model"])}
            for r in con.execute("SELECT * FROM models_catalogue WHERE removed_at IS NULL AND retires_on != '' "
                                 "ORDER BY retires_on, model")]


def replacements(con, backend: str, model: str) -> list[str]:
    """What may replace a model: the same backend's catalogue models that do not retire."""
    return [r["model"] for r in con.execute(
        "SELECT model FROM models_catalogue WHERE backend=? AND model!=? AND removed_at IS NULL AND retires_on='' "
        "ORDER BY model", (backend, model))]


def _today(today: datetime.date | None) -> datetime.date:
    return today or datetime.date.today()


def switch(con, today: datetime.date | None = None) -> list[str]:
    """On or after the date, move every row still on a retiring model to its replacement.
    Returns "who: purpose old -> new" lines; a model with no replacement is left for Needs attention."""
    now = _today(today).isoformat()
    moved = []
    rows, own = models.current(con), models.overrides(con)
    for m in retiring(con):
        if m["retires_on"] > now or not m["replacement"] or not m["users"]:
            continue
        key = (m["backend"], m["model"])
        household = {p: r for p, r in rows.items()
                     if r["value"] and (r["value"].get("backend"), r["value"].get("model")) == key}
        if household:
            values = {p: models.check(p, m["backend"], m["replacement"], r["value"].get("endpoint") or "",
                                      r["local_only"], con) for p, r in household.items()}
            models.save(con, ACTOR, values, {p: r["local_only"] for p, r in household.items()},
                        {p for p, r in household.items() if r["auto"]})
            moved += [f"household: {p} {m['model']} -> {m['replacement']}" for p in household]
        for (app, p), o in own.items():
            v = o["value"] or {}
            if (v.get("backend"), v.get("model")) != key:
                continue
            value = models.check(p, m["backend"], m["replacement"], v.get("endpoint") or "", o["local_only"], con)
            models.set_override(con, ACTOR, app, p, value, o["local_only"], o["auto"])
            moved.append(f"{app}: {p} {m['model']} -> {m['replacement']}")
    for line in moved:
        db.audit(con, ACTOR, "models.shutdown-switch", line.split(":")[0], line)
    return moved


def tick() -> None:
    try:
        con = db.connect(create=False)
    except Exception:
        return
    try:
        switch(con)
    finally:
        con.close()


def attention_items(con, today: datetime.date | None = None) -> list[dict]:
    """A used model within NOTICE_DAYS of its end: yellow with a replacement, red without one or
    once the date has passed and something still uses it."""
    from . import attention
    day = _today(today)
    out = []
    for m in retiring(con):
        if not m["users"]:
            continue
        end = datetime.date.fromisoformat(m["retires_on"])
        left = (end - day).days
        if left > NOTICE_DAYS:
            continue
        gone = left <= 0
        red = gone or not m["replacement"]
        then = (f"it switches to {m['replacement']} that day" if m["replacement"] and not gone
                else "choose a replacement on the Models page")
        text = (f"{m['model']} {'shut down on' if gone else 'shuts down on'} {m['retires_on']} and is still used "
                f"({'; '.join(m['users'])}): {then}.")
        out.append(attention._item(f"shutdown:{m['backend']}:{m['model']}", "red" if red else "yellow", text,
                                   "/_hmc/admin/models#mc-shutdowns", "Models",
                                   "Model shut down" if gone else "Model shuts down",
                                   then[0].upper() + then[1:] + ".",
                                   [attention.fact("Model", m["model"]), attention.fact("Date", m["retires_on"]),
                                    attention.fact("Replacement", m["replacement"] or "none"),
                                    attention.fact("Used by", "; ".join(m["users"]))]))
    return out
