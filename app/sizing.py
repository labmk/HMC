"""Sizing grades (HMC#258, app/sizing-grades.txt): one memory limit and one storage size per app and grade.

The table in app/sizing-grades.txt is the only copy. `sized` writes the grade's memory into a manifest
just before HMC applies it, and refuses an app the table does not list, so a second number in an
app's own manifest cannot reach the pod (hmedia said 3Gi in one file and 2Gi in four others).
Storage is a budget for <root>/data/<app>: podman cannot bound a bind mount, so it is checked by
tools/sizing-check, never applied.

An operator's memory for one app wins over the grade's ("how do I override
memory or CPU for any pod ... ensure that exposed fields for the same in settings win"). It is kept
in `memory_override`, not in the manifest, so a refresh from the image's label never carries it
away and never reads the grade as a setting of theirs; the Limits fold shows both numbers, so the
second copy is visible and cannot drift unnoticed as hmedia's did. Empty or the grade's value
clears it.
"""
from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path

from . import agent, db
from . import settings as hmcset

GRADES = ("S", "M", "L")
DOC = Path(__file__).resolve().parent / "sizing-grades.txt"
SIZE = re.compile(r"^[0-9]{1,5}(Mi|Gi)$")


class Unsized(agent.Error):
    """An app with no row, or a row without a size, for the grade: nothing is applied."""


def table(text: str | None = None) -> dict[str, dict[str, dict[str, str]]]:
    """{app: {grade: {"memory": "4Gi", "storage": "250Gi"}}} from the "Per container" table."""
    text = DOC.read_text() if text is None else text
    out, inside = {}, False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line.strip() == "## Per container"
            continue
        if not inside or not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 7 or cells[0] == "app" or not re.fullmatch(r"[a-z][a-z0-9-]*", cells[0]):
            continue   # the header and its rule
        sizes = cells[1:7]
        if not all(SIZE.match(s) for s in sizes):
            raise ValueError(f"app/sizing-grades.txt: {cells[0]}: sizes are like 512Mi or 4Gi")
        out[cells[0]] = {g: {"memory": sizes[i], "storage": sizes[3 + i]} for i, g in enumerate(GRADES)}
    return out


def grade(con=None) -> str:
    return hmcset.get("space.grade", con) or "S"


def product(app: str, con=None) -> str | None:
    """The product an installed instance runs (HMC#670), None when it is its own or not here."""
    own = con is None
    try:
        if own:
            if not db.path().exists():
                return None
            con = db.connect()
        r = con.execute("SELECT product FROM apps WHERE app=?", (app,)).fetchone()
        return r[0] if r else None
    except sqlite3.Error:
        return None
    finally:
        if own and con is not None:
            con.close()


def row(app: str, con=None, text: str | None = None, image: str | None = None) -> dict[str, str]:
    """The app's sizes: its own row, else its product's. A second instance is sized before it is
    enrolled, when only its `image` says which product it is."""
    g, sizes = grade(con), table(text)
    named = (image or "").rsplit("/", 1)[-1].split("@")[0].split(":")[0]
    sizes = (sizes.get(app) or sizes.get(product(app, con)) or sizes.get(named) or {}).get(g)
    if not sizes:
        raise Unsized(f"{app}: no memory limit and storage size for grade {g} in app/sizing-grades.txt; "
                      "add its row before installing or updating it")
    return sizes


def override(app: str, con=None) -> str | None:
    """The operator's memory for this app, None when the grade's applies. No database yet reads
    as none, as settings._stored does."""
    own = con is None
    try:
        if own:
            if not db.path().exists():
                return None
            con = db.connect()
        r = con.execute("SELECT memory FROM memory_override WHERE app=?", (app,)).fetchone()
        return r[0] if r else None
    except sqlite3.Error:
        return None
    finally:
        if own and con is not None:
            con.close()


def memory(app: str, con=None, text: str | None = None, image: str | None = None) -> str:
    """The memory limit the pod gets: the operator's, else the grade's (Unsized when neither)."""
    return override(app, con) or row(app, con, text, image)["memory"]


def grade_memory(app: str, con=None) -> str | None:
    """The grade's memory for the app, None when its row has none: shown beside an override."""
    try:
        return row(app, con)["memory"]
    except Unsized:
        return None


def set_memory(con, app: str, value: str, who: str) -> str | None:
    """Save the operator's memory for the app; empty or the grade's value clears it. The override
    now in force, or None. A malformed value is ValueError, nothing written."""
    value = (value or "").strip()
    if value and (not SIZE.match(value) or int(value[:-2]) == 0):
        raise ValueError("Memory is a whole number of Mi or Gi, like 512Mi; empty for the solution size's.")
    if not value or value == grade_memory(app, con):
        con.execute("DELETE FROM memory_override WHERE app=?", (app,))
        return None
    con.execute("INSERT INTO memory_override (app, memory, by, at) VALUES (?, ?, ?, ?) ON CONFLICT(app) DO "
                "UPDATE SET memory = excluded.memory, by = excluded.by, at = excluded.at",
                (app, value, who, int(time.time())))
    return value


def sized(app: str, manifest: dict, con=None, text: str | None = None) -> dict:
    """What the agent is sent: the manifest with the operator's memory or the grade's, a CPU
    limit of its own kept. HMC stores the manifest as it was, so a refresh never reads the
    grade as a setting the operator changed against the label."""
    return {**manifest, "limits": {**(manifest.get("limits") or {}), "memory": memory(app, con, text, manifest.get("image"))}}


def shown(app: str, limits: dict | None, con=None) -> dict:
    """The limits the pod runs with, for a page or a menu read: the operator's or the grade's memory."""
    out = dict(limits or {})
    try:
        out["memory"] = memory(app, con)
    except Unsized:
        pass
    return out


def note(app: str, con=None) -> str:
    """Where the memory comes from, for a fold or a form: "yours; solution size M says 512Mi"."""
    g, mine = grade_memory(app, con), override(app, con)
    size = f"solution size {grade(con)}"
    if mine:
        return f"yours; {size} says {g or 'nothing'}"
    return f"from the {size} (System, Space)" if g else f"not sized for {size}"
