"""An app's own menu nodes (contract 1.71, spec §4 Menu *An app's own nodes*; HMC#557).

an app keeps Account and its working screens; every other control is a
menu node HMC draws, never a link into the app. The app declares `menu` in its document; HMC
reads it with the governor's token when the app's group opens, checks it with the kit's
`app_menu_errors`, and appends the nodes after its own: ids under `apps/hm/<app>/menu/` and every
path rewritten to `registry/{app}/app/<path>`, so a client draws them with no code per app.

The proxy forwards only a method and path the last valid answer names (a group's `load` adds
what it answered), so HMC's admin cannot reach any other route of the app with the governor's
token. The answers are kept in memory: a restart forgets them and the next read fetches again.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import urllib.error
import urllib.request

from . import catalogue, routing

log = logging.getLogger("hmc.appmenu")

TIMEOUT = 5          # spec: an app that does not answer in 5 s adds nothing
CALL_TIMEOUT = 120   # a write (an import) may take longer than a read
_LOCK = threading.Lock()
_LAST: dict[str, dict] = {}                  # app -> its last valid menu
_LOADS: dict[tuple[str, str], list] = {}     # (app, load path) -> the children it answered


def declared(row) -> str | None:
    """The app's `menu` route, when it declares one and is enrolled."""
    if not row or row["state"] != "enrolled":
        return None
    rel = routing.contract(row).get("menu")
    return rel if isinstance(rel, str) and rel else None


def check(body) -> list[str]:
    return catalogue._reader().app_menu_errors(body)


def read(row, token: str) -> dict | None:
    """GET <menu> as the governor; the valid answer, kept, or None (logged)."""
    rel = declared(row)
    if not rel:
        return None
    st, body = call("GET", row, rel, token, timeout=TIMEOUT)
    errs = [f"HTTP {st}"] if st != 200 else check(body)
    if errs:
        log.warning("%s menu not drawn: %s", row["app"], "; ".join(errs[:3]))
        return None
    body = {**body, "children": own_facts(body["children"])}
    with _LOCK:
        _LAST[row["app"]] = body
        for k in [k for k in _LOADS if k[0] == row["app"]]:
            del _LOADS[k]
    return body


def own_facts(nodes: list) -> list:
    """The app's status facts without its version: they are drawn under HMC's own, which shows it
    (contract 2.27)."""
    return [{**n, "fields": [f for f in n["fields"] if f["key"] != "version"]}
            if n.get("place") == "status" and n.get("kind") == "facts" and n.get("fields") else n for n in nodes]


def last(row, token: str) -> dict | None:
    with _LOCK:
        body = _LAST.get(row["app"])
    return body if body is not None or not declared(row) else read(row, token)


def forget(app: str) -> None:
    with _LOCK:
        _LAST.pop(app, None)
        for k in [k for k in _LOADS if k[0] == app]:
            del _LOADS[k]


def _px(path: str) -> str:
    return "registry/{app}/app/" + path


def rewrite(app: str, nodes: list) -> list:
    """The app's nodes as a client sees them: ids under apps/hm/<app>/<place>/menu/ (contract 2.1:
    a top-level node's `place`, `app` when absent, and a child under its parent's), paths HMC's
    proxy."""
    def node(n, place):
        n = {**n, "id": f"apps/hm/{app}/{place}/menu/{n['id']}"}
        n.pop("place", None)
        for k in ("load", "read", "list"):
            if k in n:
                n[k] = _px(n[k])
        if "submit" in n:
            n["submit"] = {**n["submit"], "path": _px(n["submit"]["path"])}
        if "create" in n:
            c = n["create"]
            n["create"] = {**c, "submit": {**c["submit"], "path": _px(c["submit"]["path"])}}
        if "actions" in n:
            n["actions"] = [{**a, "path": _px(a["path"])} for a in n["actions"]]
        if "commands" in n:    # contract 2.7: node-level actions, the same proxy as an item's
            n["commands"] = [{**c, "path": _px(c["path"])} for c in n["commands"]]
        if "children" in n:
            n["children"] = [node(c, place) for c in n["children"]]
        return n
    return [node(n, n.get("place") or "app") for n in nodes]


def nodes(row, token: str) -> list:
    """The app's nodes for `GET menu/apps/<app>`: read afresh, nothing when it fails."""
    body = read(row, token)
    return rewrite(row["app"], body["children"]) if body else []


def _match(pattern: str, path: str) -> bool:
    return re.fullmatch("[^/]+".join(map(re.escape, pattern.split("{id}"))), path) is not None


def route(app: str, body: dict | None, method: str, path: str):
    """("load", group) for a group's load, ("read", node) for a read, ("write", w) for the form,
    create, action or command (2.7) naming this method and path, or None: the proxy forwards nothing else."""
    if not body:
        return None
    with _LOCK:
        loaded = {p: c for (a, p), c in _LOADS.items() if a == app}

    def walk(ns):
        for n in ns:
            if method == "GET":
                if "load" in n and _match(n["load"], path):
                    return "load", n
                if any(_match(n[k], path) for k in ("read", "list") if k in n):
                    return "read", n
            if "submit" in n and n["submit"]["method"] == method and _match(n["submit"]["path"], path):
                return "write", n
            c = n.get("create")
            if c and c["submit"]["method"] == method and _match(c["submit"]["path"], path):
                return "write", c
            for a in n.get("actions", []):
                if a["method"] == method and _match(a["path"], path):
                    return "write", a
            for c in n.get("commands", []):
                if c["method"] == method and _match(c["path"], path):
                    return "write", c
            r = walk(n.get("children", []) + loaded.get(n.get("load"), []))
            if r:
                return r
        return None
    return walk(body["children"])


def find(app: str, body: dict | None, ident: str) -> dict | None:
    """The app's own node by its own id, in its last valid menu or a group's last load: what
    HMC's web page draws and posts to (HMC#557 phase 2b). None for an id neither names."""
    if not body:
        return None
    with _LOCK:
        loaded = {p: c for (a, p), c in _LOADS.items() if a == app}

    def walk(ns):
        for n in ns:
            if n["id"] == ident:
                return n
            r = walk(n.get("children", []) + loaded.get(n.get("load"), []))
            if r:
                return r
        return None
    return walk(body["children"])


def parent(app: str, body: dict | None, ident: str) -> dict | None:
    """The node holding the app's node `ident` as a child, None at the top or when unknown."""
    if not body:
        return None

    def walk(ns, up):
        for n in ns:
            if n["id"] == ident:
                return up
            r = walk(n.get("children", []), n)
            if r:
                return r
        return None
    return walk(body["children"], None)


def text(v) -> str:
    """A title or label, a text per language (§13) or a plain string: English, else the first."""
    if isinstance(v, dict):
        return str(v.get("en") or next(iter(v.values()), ""))
    return "" if v is None else str(v)


def loaded(app: str, group: dict, answer) -> tuple[list | None, list[str]]:
    """A group's load answered: checked as an app menu with every child under the group, kept so
    the proxy knows its routes, and rewritten for the client."""
    errs = check(answer)
    if not errs:
        errs = [f"{c['id']!r} is not under {group['id']!r}" for c in answer["children"]
                if not c["id"].startswith(group["id"] + "/")]
    if errs:
        log.warning("%s menu %s load not drawn: %s", app, group["id"], "; ".join(errs[:3]))
        return None, errs
    with _LOCK:
        _LOADS[(app, group["load"])] = answer["children"]
    return rewrite(app, answer["children"]), []


def call(method: str, row, path: str, token: str, actor: str = "", body=None, ctype: str | None = None,
         length: int | None = None, query: str = "", timeout: float = CALL_TIMEOUT) -> tuple[int, object]:
    """One call to the app as the governor, `X-HM-Actor` naming the person (a record, never
    authority). (0, {error}) when the app does not answer."""
    url = row["upstream"] + path.lstrip("/") + (f"?{query}" if query else "")
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    if actor:
        headers["X-HM-Actor"] = actor
    if ctype:
        headers["Content-Type"] = ctype
    if length is not None:
        headers["Content-Length"] = str(length)
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None
    except (urllib.error.URLError, OSError, ValueError) as e:
        return 0, {"error": str(e)}


def files_of(w: dict) -> list[dict]:
    return [x for x in w.get("form") or [] if x.get("type") == "file"]


def accepts(x: dict, mime: str) -> bool:
    return not x.get("accepts") or any(a == mime or (a.endswith("/*") and mime.startswith(a[:-1]))
                                       for a in x["accepts"])


def multipart(values: dict, files: list[tuple[str, str, str, object, int]]) -> tuple[object, int, str]:
    """(chunks, length, content type): each file as a part under its key, read 1 MB at a time from
    its spooled copy, then every other value in one `body` part, as spec §4 Menu's `file` input."""
    import secrets
    b = secrets.token_hex(16)
    heads = []
    for key, name, mime, _f, _size in files:
        safe = name.replace('"', "").replace("\r", "").replace("\n", "") or "upload"
        heads.append((f'--{b}\r\nContent-Disposition: form-data; name="{key}"; filename="{safe}"\r\n'
                      f"Content-Type: {mime}\r\n\r\n").encode())
    tail = (f'--{b}\r\nContent-Disposition: form-data; name="body"\r\nContent-Type: application/json\r\n\r\n'
            f"{json.dumps(values)}\r\n--{b}--\r\n").encode()
    length = sum(len(h) + size + 2 for h, (*_, size) in zip(heads, files)) + len(tail)

    def chunks():
        for h, (_k, _n, _m, f, _s) in zip(heads, files):
            yield h
            f.seek(0)
            while block := f.read(routing.CHUNK):
                yield block
            yield b"\r\n"
        yield tail
    return chunks(), length, f"multipart/form-data; boundary={b}"
