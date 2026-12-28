"""Home: the person's own launcher order and default app (HMC#446, HMC#448; hmkit contract 1.52,
spec.md §4 Home).

Kept per person on the users row, not per device, so the phone and the browser show one
arrangement. A tile's key is its app name, or `link:<id>` for a link (an app name has no colon).
A key for a tile the person cannot see now is kept but never shown: `GET apps` must not tell
anyone which apps exist (docs/architecture.md §A), and a grant that comes back finds its tile placed.
"""
import json

KEYS_MAX = 500          # spec.md §4 Home
KEY_BYTES = 128


def link_key(link_id: str) -> str:
    return f"link:{link_id}"


def stored(con, handle: str) -> dict:
    r = con.execute("SELECT home_order, home_default FROM users WHERE handle=?", (handle,)).fetchone()
    order = json.loads(r["home_order"]) if r and r["home_order"] else []
    return {"order": order, "default": r["home_default"] if r else None}


def arrange(con, handle: str, apps: list, links: list) -> tuple[list, list, dict]:
    """(apps, links, home): both lists in the person's order, each app row marked `default`, and
    Home as `GET apps` carries it, naming only what the person sees now. A tile the order does not
    name comes after the named ones, in the order it came in (apps by app, links by name)."""
    h = stored(con, handle)
    seen = [a["app"] for a in apps] + [link_key(l["id"]) for l in links]
    rank = {k: i for i, k in enumerate(h["order"])}
    tail = len(rank)
    apps = sorted(apps, key=lambda a: rank.get(a["app"], tail))           # stable: by app after
    links = sorted(links, key=lambda l: rank.get(link_key(l["id"]), tail))
    default = h["default"] if h["default"] in {a["app"] for a in apps} else None
    apps = [{**a, "default": a["app"] == default} for a in apps]
    return apps, links, {"order": [k for k in h["order"] if k in set(seen)], "default": default}


def tiles(apps: list, links: list, order: list) -> list:
    """Apps and links as one Home row, ("app"|"link", row), in `order`; unnamed tiles after, apps
    first. The web launcher draws this; `GET apps` keeps its two lists for the contract."""
    rank = {k: i for i, k in enumerate(order)}
    rows = [("app", a, a["app"]) for a in apps] + [("link", l, link_key(l["id"])) for l in links]
    return [(kind, row) for kind, row, _ in sorted(rows, key=lambda t: rank.get(t[2], len(rank)))]


def order_error(order) -> str | None:
    if not isinstance(order, list):
        return "order must be a list"
    if len(order) > KEYS_MAX:
        return f"order has more than {KEYS_MAX} tiles"
    if any(not isinstance(k, str) or not k or len(k.encode()) > KEY_BYTES for k in order):
        return f"every tile key is a string of 1 to {KEY_BYTES} bytes"
    if len(set(order)) != len(order):
        return "a tile appears twice in order"
    return None


def put(con, handle: str, body, visible_apps: set, visible_keys: set) -> str | None:
    """Replace what `body` names, keep what it leaves out. None, or why it was refused (nothing
    is then written). A new order replaces the visible tiles' places; keys of tiles the person
    cannot see now stay, after the given ones, for a grant that comes back."""
    if not isinstance(body, dict) or not body or set(body) - {"order", "default"}:
        return "Home takes order and default"
    cur = stored(con, handle)
    if "order" in body:
        err = order_error(body["order"])
        if err:
            return err
        given = set(body["order"])
        cur["order"] = list(body["order"]) + [k for k in cur["order"] if k not in given and k not in visible_keys]
        cur["order"] = cur["order"][:KEYS_MAX]
    if "default" in body:
        d = body["default"]
        if d is not None and (not isinstance(d, str) or d not in visible_apps):
            return "default must be one of your apps"
        cur["default"] = d
    con.execute("UPDATE users SET home_order=?, home_default=? WHERE handle=?",
                (json.dumps(cur["order"]), cur["default"], handle))
    return None
