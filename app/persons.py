"""The people an app found in its items (contract 2.8 `people`, HMC#619).

An app that names people in its items declares `people`: `GET` answers its list (id, local name, the
bound household handle or null, a state, a count) and `PUT <people>/<id>` changes one. HMC reads the
list on the events poll as it reads `kinds`, keeps the last answer per app in `app_people`, and
shows it on a Persons page where the admin decides what the app only proposes: add the person to
the household without a sign-in, say it is a household person already there, or say it is no person.
An app cannot create a household person; only HMC can, so only HMC's button does.

A binding is never dropped here: the app owns the local name and HMC only ever sends `handle`, a
`state`, or a `name` the admin typed. A failed read keeps the last answer, so a page and an
Attention item do not blink while an app restarts.
"""
from __future__ import annotations

import json
import re
import time
import unicodedata
from urllib.parse import quote

from . import accounts, db, registry, routing

STATES = ("proposed", "bound", "ignored")
ACTIONS = ("add", "same", "ignore", "undo", "name")
NAME_MAX = 120

# A name with no ASCII letter at all (a Russian one) would fold to nothing, and a handle starts
# with a letter: the Cyrillic letters are carried over as the passport writes them.
CYRILLIC = dict(zip("абвгдезийклмнопрстуфыэъь", "abvgdezijklmnoprstufye\0\0"))
CYRILLIC.update({"ж": "zh", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ю": "yu", "я": "ya", "ё": "e"})


def declared(row) -> str | None:
    """The app's upstream URL of `people`, when it is enrolled and declares one."""
    if not row or row["state"] != "enrolled":
        return None
    return routing.route(row, "people")


def read(con, issue, row) -> bool:
    """Read the app's `people` and keep the answer whole. A failed or invalid answer keeps the last
    one; an app that stopped declaring `people` loses its row. True when a fresh answer is kept."""
    url = declared(row)
    app = row["app"]
    if not url:
        con.execute("DELETE FROM app_people WHERE app=?", (app,))
        return False
    st, b = routing._call("GET", url, issue(routing.GOVERNOR), timeout=10)
    from . import measure
    if st != 200 or measure._contract.people_errors(b):
        return False
    con.execute("INSERT INTO app_people(app, label, people, at) VALUES (?,?,?,?) "
                "ON CONFLICT(app) DO UPDATE SET label=excluded.label, people=excluded.people, at=excluded.at",
                (app, b["label"], json.dumps(b["people"]), int(time.time())))
    return True


def last(con, app: str) -> dict | None:
    """{label, at, people} as last read, people ordered proposed first, then by name."""
    r = con.execute("SELECT * FROM app_people WHERE app=?", (app,)).fetchone()
    if not r:
        return None
    order = {s: i for i, s in enumerate(STATES)}
    people = sorted(json.loads(r["people"]), key=lambda p: (order[p["state"]], p["name"].casefold()))
    return {"label": r["label"], "at": r["at"], "people": people}


def proposed(con, app: str) -> int:
    got = last(con, app)
    return sum(1 for p in got["people"] if p["state"] == "proposed") if got else 0


def attention_items(con) -> list[dict]:
    """One yellow item per app with a person it only proposes; it clears when nothing is proposed
    (it is derived from the last read). Attention is the admin's, and it goes to Telegram as any
    item does."""
    out = []
    for r in con.execute("SELECT app FROM app_people ORDER BY app").fetchall():
        n = proposed(con, r["app"])
        row = registry.get(con, r["app"])
        if not n or not declared(row):
            continue
        name = row["label"] or row["name"] or row["app"]
        found = f"{n} new person" if n == 1 else f"{n} new people"
        out.append({"key": f"people:{r['app']}", "severity": "yellow", "text": f"{name} found {found}.",
                    "href": f"/_hmc/apps/{r['app']}/people", "subject": name, "status": "New people",
                    "reason": "Decide whether each is in the household, the same as someone, or no person.",
                    "facts": [{"label": "Proposed", "value": str(n)}]})
    return out


# --- the household handle ----------------------------------------------------------

def _fold(name: str) -> str:
    """ASCII fold, lowercase, only [a-z0-9]."""
    out = "".join(CYRILLIC.get(c, c) for c in name.casefold()).replace("\0", "")
    out = unicodedata.normalize("NFKD", out).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", out)


def handle_for(con, name: str) -> str:
    """The household handle a person's name becomes: folded, a letter first, a number on a clash.
    It always passes `accounts.handle_problem`."""
    base = _fold(name)
    if not base or not base[0].isalpha():
        base = "p" + base
    if len(base) < 2:
        base = "person"
    base = base[:28]
    n = 1
    while True:
        cand = base if n == 1 else f"{base}{n}"
        if not accounts.handle_problem(cand) and not accounts.get(con, cand):
            return cand
        n += 1


# --- the buttons -------------------------------------------------------------------

def put(con, issue, row, pid: str, body: dict) -> tuple[int, dict | None]:
    """`PUT <people>/<id>` as HMC's own service call; a good answer refreshes the kept list, which a
    merge changes (the merged id is gone)."""
    url = declared(row)
    if not url:
        return 404, {"error": "the app declares no people"}
    st, ans = routing._call("PUT", f"{url.rstrip('/')}/{quote(pid, safe='')}", issue(routing.GOVERNOR),
                            json.dumps(body).encode(), "application/json", timeout=20)
    if st == 200:
        read(con, issue, row)
    return st, ans if isinstance(ans, dict) else None


def _fail(st: int, ans: dict | None, app: str) -> str:
    if ans and isinstance(ans.get("error"), str) and 400 <= st < 500:
        return ans["error"]
    return f"{app} did not answer." if not st else f"{app} answered {st}."


def _find(con, app: str, pid: str) -> dict | None:
    got = last(con, app)
    return next((p for p in got["people"] if p["id"] == pid), None) if got else None


def act(con, issue, actor: str, row, pid: str, action: str, value: str = "") -> tuple[bool, str]:
    """One button of the Persons page, as the admin `actor`. (True, flash code) or (False, why).
    add: a household person without sign-in named as the person is, then the binding.
    same: bind to the household person `value`; the app merges into one already bound to it.
    ignore, undo: the name is no person, and back.  name: the local name `value`."""
    app = row["app"]
    p = _find(con, app, pid)
    if not p:
        return False, f"{app} has no such person any more."
    if action == "add":
        if p["state"] != "proposed":
            return False, "Only a proposed person is added."
        handle = handle_for(con, p["name"])
        problem = accounts.create(con, actor, handle, p["name"], "", sign_in=False)
        if problem:
            return False, problem
        st, ans = put(con, issue, row, pid, {"handle": handle})
        if st != 200:
            return False, _fail(st, ans, app) + f" {handle} is in the household; use Same as."
        db.audit(con, actor, "people.add", f"{app}/{pid}", json.dumps({"handle": handle, "name": p["name"]}))
        return True, "person_added"
    if action == "same":
        target = accounts.get(con, value)
        if not target or target["disabled"]:
            return False, "Choose a household person."
        st, ans = put(con, issue, row, pid, {"handle": target["handle"]})
        if st != 200:
            return False, _fail(st, ans, app)
        merged = isinstance(ans, dict) and ans.get("id") not in (None, pid)
        if p["state"] == "proposed" and not merged and ans and ans.get("name") != target["display"]:
            # the name becomes the household's at this moment; a refusal (taken) keeps the local one
            put(con, issue, row, pid, {"name": target["display"]})
        db.audit(con, actor, "people.same", f"{app}/{pid}",
                 json.dumps({"handle": target["handle"], "merged": merged, "name": p["name"]}))
        return True, "person_same"
    if action in ("ignore", "undo"):
        if p["state"] != ("proposed" if action == "ignore" else "ignored"):
            return False, "That person is not " + ("proposed." if action == "ignore" else "ignored.")
        st, ans = put(con, issue, row, pid, {"state": "ignored" if action == "ignore" else "proposed"})
        if st != 200:
            return False, _fail(st, ans, app)
        db.audit(con, actor, f"people.{action}", f"{app}/{pid}", json.dumps({"name": p["name"]}))
        return True, "person_ignored" if action == "ignore" else "person_undone"
    if action == "name":
        name = " ".join(value.split())
        if not name or len(name) > NAME_MAX:
            return False, f"A name is 1 to {NAME_MAX} characters."
        if name == p["name"]:
            return True, "person_named"
        st, ans = put(con, issue, row, pid, {"name": name})
        if st != 200:
            return False, _fail(st, ans, app)
        db.audit(con, actor, "people.name", f"{app}/{pid}", json.dumps({"from": p["name"], "to": name}))
        return True, "person_named"
    return False, "Unknown action."
