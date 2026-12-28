"""S7a D5a: a CLI-only product's settings form (docs/architecture.md, docs/development.md).

The catalogue entry's script does the product's part inside its own image through the
agent's `run` verb; this module sends it one request and checks the answer's shape before a
page renders it, because the page trusts these fields to be what they say.
"""
import json
import re

from . import agent, catalogue

KINDS = ("list", "action", "choices", "toggle", "lines", "secret")
SAVED = ("choices", "toggle", "lines", "secret")
OP = re.compile(r"^[a-z][a-z_]{0,23}$")
LINES_MAX = 50


class Failed(Exception):
    """The script could not be asked, or answered something that is not an answer."""


def entry(app: str) -> dict | None:
    """The catalogue app's `setup`, or None for an app without one."""
    found = catalogue.entry_of(app)
    return found[1] if found and found[1].get("setup") else None


def ask(who: str, app: str, req: dict) -> dict:
    a = entry(app)
    if not a:
        raise Failed("This app has no settings form.")
    try:
        out = agent.call(who, "run", app, argv=catalogue.setup_argv(a), stdin=json.dumps(req))
    except agent.Error as e:
        raise Failed(str(e)) from None
    try:
        ans = json.loads(out["stdout"])
    except (ValueError, TypeError):
        ans = None
    if not isinstance(ans, dict):
        # stderr is the product's own output (a traceback); its last line says why
        tail = (out.get("stderr") or "").strip().splitlines()[-1:] or [f"exit {out.get('exit')}"]
        raise Failed(f"The settings script did not answer: {tail[0][:200]}")
    return ans


def _field(f) -> bool:
    if not isinstance(f, dict) or f.get("kind") not in KINDS:
        return False
    if not all(isinstance(f.get(k), str) and f[k] for k in ("name", "label")) or not OP.match(f["name"]):
        return False
    k = f["kind"]
    if k == "list":
        return (isinstance(f.get("items"), list) and isinstance(f.get("remove"), str) and OP.match(f["remove"])
                and all(isinstance(i, dict) and isinstance(i.get("id"), str) and isinstance(i.get("label"), str)
                        for i in f["items"]))
    if k == "action":
        return isinstance(f.get("input"), str) and isinstance(f.get("button"), str)
    if k == "choices":
        return (isinstance(f.get("options"), list) and isinstance(f.get("value"), list)
                and all(isinstance(o, list) and len(o) == 2 and all(isinstance(x, str) for x in o)
                        for o in f["options"]))
    if k == "toggle":
        return isinstance(f.get("value"), bool)
    if k == "lines":
        return isinstance(f.get("value"), list) and all(isinstance(x, str) for x in f["value"])
    return isinstance(f.get("set"), bool)


def read(who: str, app: str) -> list[dict]:
    ans = ask(who, app, {"op": "read"})
    if ans.get("error"):
        raise Failed(str(ans["error"])[:200])
    fields = ans.get("fields")
    if not isinstance(fields, list) or not all(_field(f) for f in fields):
        raise Failed("The settings script answered a form this HMC cannot show.")
    return fields


def values(fields: list[dict], form) -> dict:
    """What a save sends: every saved field, from the posted form (a multi-value mapping)."""
    out = {}
    for f in fields:
        n, k = f["name"], f["kind"]
        if k == "choices":
            known = {o[0] for o in f["options"]}
            out[n] = [v for v in form.getlist(n) if v in known]
        elif k == "toggle":
            out[n] = form.get(n) == "on"
        elif k == "lines":
            out[n] = line_list((form.get(n) or "").splitlines())
        elif k == "secret":
            out[n] = form.get(n) or ""
    return out


def change(who: str, app: str, req: dict) -> str:
    """One change (save, or a field's op). Restarts the app when the script asks; a stopped
    app starts. Returns the script's message; raises Failed with its refusal, or with the
    message and the restart's failure when the change was made but the restart was not."""
    ans = ask(who, app, req)
    if ans.get("error") or ans.get("ok") is not True:
        raise Failed(str(ans.get("error") or "The settings script refused.")[:200])
    msg = str(ans.get("message") or "Saved.")[:200]
    if ans.get("restart"):
        try:
            agent.call(who, "restart", app)
        except agent.Error as e:
            raise Failed(f"{msg} The restart failed: {e}"[:300]) from None
    return msg


def option_ids(f: dict) -> list[str]:
    """A `choices` field's option ids, each once, in the script's order (the order a `set` keeps)."""
    return list(dict.fromkeys(o[0] for o in f["options"]))


def line_list(v) -> list[str]:
    """A `lines` value as the menu declares it: trimmed, non-empty, at most LINES_MAX (the web
    form's own reading of its textarea, values())."""
    return [x.strip() for x in v if x.strip()][:LINES_MAX]


def checked(fields: list[dict], body: dict) -> dict:
    """What a save sends, from the menu's JSON body (contract 1.36 §4 Menu): the same values()
    the web form builds, but a wrong shape is refused instead of trimmed to fit, because a
    client that sent it has a bug the person should see. A field the body leaves out keeps what
    the script holds (a secret: empty, which keeps it). Raises ValueError naming the first
    problem; nothing is written by this function."""
    saved = {f["name"]: f for f in fields if f["kind"] in SAVED}
    for k in body:
        if k not in saved:
            raise ValueError(f"{k}: not a setting")
    out = {}
    for n, f in saved.items():
        k, has = f["kind"], n in body
        v = body.get(n)
        if k == "choices":
            ids = option_ids(f)
            if not has:
                v = [i for i in ids if i in f["value"]]
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ValueError(f"{n}: a list of choices")
            if any(x not in ids for x in v):
                raise ValueError(f"{n}: a choice this setting does not offer")
            if v != [i for i in ids if i in v]:
                raise ValueError(f"{n}: each choice once, in the order offered")
        elif k == "toggle":
            v = f["value"] if not has else v
            if not isinstance(v, bool):
                raise ValueError(f"{n}: true or false")
        elif k == "lines":
            v = line_list(f["value"]) if not has else v
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ValueError(f"{n}: a list of texts")
            if any(not x.strip() or "\n" in x or "\r" in x for x in v):
                raise ValueError(f"{n}: each line non-empty and on one line")
            if len(v) > LINES_MAX:
                raise ValueError(f"{n}: at most {LINES_MAX} lines")
            v = [x.strip() for x in v]
        else:
            v = "" if not has else v        # a secret: empty keeps the one the app holds
            if not isinstance(v, str):
                raise ValueError(f"{n}: a text")
        out[n] = v
    return out
