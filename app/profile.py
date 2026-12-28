"""The person's profile (contract 2.3, hmkit spec.md §4 Profile; HMCrunchy plan.md phase 6, E1).

Five optional facts about a person, kept once in HMC so an app that needs one (a birth date for a
retirement projection) asks it once and every later report and app finds it here. Each field was
confirmed by the operator one by one (2026-12-08); a new one is a contract minor, never added in
passing. Stored as one JSON object in `users.profile`, unset fields absent.

The person sets them on the Account page and with `PATCH account`; an app reads and sets only the
fields its document declares in `profile`, only for its task's person, with a task token."""
from __future__ import annotations

import datetime
import json
import sqlite3

from . import db

FIELDS = ("full_name", "birth_date", "retirement_age", "pension_estimate", "tax_class")
TAX_CLASSES = ("I", "II", "III", "IV", "V", "VI")


def read(con: sqlite3.Connection, handle: str, fields=FIELDS) -> dict:
    row = con.execute("SELECT profile FROM users WHERE handle=?", (handle,)).fetchone()
    try:
        held = json.loads(row["profile"] or "{}") if row else {}
    except ValueError:
        held = {}
    return {f: held.get(f) for f in fields}


def problem(f: str, v) -> str | None:
    """Why `v` is refused for field `f` (the spec's table), else None. None clears the field."""
    if f not in FIELDS:
        return f"{f}: not a profile field"
    if v is None:
        return None
    if f == "full_name":
        ok = isinstance(v, str) and 1 <= len(v.strip()) <= 200
        return None if ok else "full_name: 1 to 200 characters"
    if f == "birth_date":
        try:
            d = datetime.date.fromisoformat(v) if isinstance(v, str) and len(v) == 10 else None
        except ValueError:
            d = None
        ok = d is not None and datetime.date(1900, 1, 1) <= d <= datetime.date.today()
        return None if ok else "birth_date: a date YYYY-MM-DD, 1900 to today"
    if f == "retirement_age":
        ok = isinstance(v, int) and not isinstance(v, bool) and 50 <= v <= 80
        return None if ok else "retirement_age: whole years, 50 to 80"
    if f == "pension_estimate":
        ok = isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 100000
        return None if ok else "pension_estimate: euros a month, 0 to 100000"
    return None if v in TAX_CLASSES else "tax_class: I to VI"


def write(con: sqlite3.Connection, actor: str, handle: str, changes, allowed=FIELDS) -> str | None:
    """All or nothing: the first refusal as text, else None with every field set or cleared.
    `allowed` is the calling app's declaration; a profile field outside it is refused."""
    if not isinstance(changes, dict):
        return "profile: an object"
    for f, v in changes.items():
        if f in FIELDS and f not in allowed:
            return f"{f}: not a field this app declares"
        why = problem(f, v)
        if why:
            return why
    if not changes:
        return None
    row = con.execute("SELECT profile FROM users WHERE handle=?", (handle,)).fetchone()
    try:
        held = json.loads(row["profile"] or "{}")
    except ValueError:
        held = {}
    for f, v in changes.items():
        if v is None:
            held.pop(f, None)
        else:
            held[f] = v.strip() if isinstance(v, str) else round(float(v), 2) if f == "pension_estimate" else v
    con.execute("UPDATE users SET profile=? WHERE handle=?", (json.dumps(held, sort_keys=True) if held else None, handle))
    # The fields' names only: the values are personal facts and the audit is read by admins.
    db.audit(con, actor, "profile.update", handle, ",".join(sorted(changes)))
    return None


def form_changes(form: dict) -> tuple[dict, str | None]:
    """The Account page's form as a PATCH: an empty box clears its field. (changes, problem)."""
    out: dict = {}
    for f in FIELDS:
        raw = (form.get(f) or "").strip()
        if not raw:
            out[f] = None
        elif f == "retirement_age":
            if not raw.isdigit():
                return {}, "retirement_age: whole years, 50 to 80"
            out[f] = int(raw)
        elif f == "pension_estimate":
            try:
                out[f] = float(raw.replace(",", "."))
            except ValueError:
                return {}, "pension_estimate: euros a month, 0 to 100000"
        else:
            out[f] = raw
    return out, None
