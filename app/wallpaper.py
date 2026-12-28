"""Wallpaper (contract 2.22, hmkit spec.md §4 Wallpaper and §11 `wallpaper`; HMC#673).

One image to fill a screen, from a source an app offers (an album, favourites, today's meme). The
app scales it to the asked size; HMC never decodes an image, it picks one not answered to this
person or device in the last day and passes the bytes through.
"""
from __future__ import annotations

import random
import time
import urllib.error
import urllib.parse
import urllib.request

from . import access, catalogue, routing

DAY = 24 * 3600
IMAGE_MAX = 20 * 1048576
SIZE = range(64, 8193)
TYPES = ("image/jpeg", "image/png", "image/webp")


def init(con) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS wallpaper_choice (
        owner  TEXT PRIMARY KEY,
        source TEXT NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS wallpaper_shown (
        owner TEXT NOT NULL,
        image TEXT NOT NULL,
        at    INTEGER NOT NULL,
        PRIMARY KEY (owner, image))""")


def _get(url: str, token: str, timeout: float) -> tuple[int, dict | None]:
    return routing._call("GET", url, token, None, None, timeout, max_reply=1048576)


def sources(con, issue, handle: str, timeout: float = routing.SEARCH_DEADLINE) -> list[dict]:
    """Every source of the person's apps that declare `wallpaper`, as `{app, id, title}`."""
    rd = catalogue._reader()
    out = []
    for r in access.visible(con, handle):
        url = routing.route(r, "wallpaper")
        if not url:
            continue
        st, b = _get(url, issue(handle), timeout)
        if st == 200 and not rd.wallpaper_sources_errors(b):
            out += [{"app": r["app"], "id": s["id"], "title": s["title"]} for s in b["sources"]]
    return out


def _image(url: str, token: str) -> tuple[str, bytes] | None:
    """(content type, bytes) of one image, at most IMAGE_MAX + 1 bytes read, else None."""
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return (r.headers.get("Content-Type") or "").split(";")[0].strip().lower(), r.read(IMAGE_MAX + 1)
    except (urllib.error.URLError, OSError, ValueError):
        return None


def chosen(con, owner: str) -> str | None:
    r = con.execute("SELECT source FROM wallpaper_choice WHERE owner=?", (owner,)).fetchone()
    return r["source"] if r else None


def choose(con, owner: str, source: str | None) -> None:
    if source:
        con.execute("INSERT OR REPLACE INTO wallpaper_choice(owner, source) VALUES (?,?)", (owner, source))
    else:
        con.execute("DELETE FROM wallpaper_choice WHERE owner=?", (owner,))


def _size(v) -> int | None:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if n in SIZE else None


def pick(con, issue, handle: str, owner: str, source: str | None, w, h, now: float | None = None):
    """(status, body bytes or an error dict, headers). `owner` is the handle, or `device:<id>`."""
    now = time.time() if now is None else now
    w, h = _size(w), _size(h)
    if not w or not h:
        return 400, {"error": "w and h are pixels, 64 to 8192"}, {}
    srcs = sources(con, issue, handle)
    names = [f"{s['app']}/{s['id']}" for s in srcs]
    want = source or chosen(con, owner)
    name = want if want in names else (names[0] if names and not source else None)
    if not name:
        return 404, {"error": "no wallpaper source"}, {}
    app, sid = name.split("/", 1)
    row = next(r for r in access.visible(con, handle) if r["app"] == app)
    st, b = _get(routing.route(row, "wallpaper") + "?source=" + urllib.parse.quote(sid), issue(handle), 10)
    if st != 200 or catalogue._reader().wallpaper_images_errors(b) or not b["images"]:
        return (404, {"error": "the source has no image"}, {}) if st == 200 else (502, {"error": f"{app} failed"}, {})
    con.execute("DELETE FROM wallpaper_shown WHERE at < ?", (int(now) - DAY,))
    seen = {r["image"] for r in con.execute("SELECT image FROM wallpaper_shown WHERE owner=?", (owner,))}
    fresh = [i for i in b["images"] if f"{name}/{i['id']}" not in seen] or b["images"]
    img = random.choice(fresh)
    url = row["upstream"] + img["image"].lstrip("/")
    url += ("&" if "?" in url else "?") + f"w={w}&h={h}"
    got = _image(url, issue(handle))
    if got is None:
        return 502, {"error": f"{app} failed"}, {}
    ctype, data = got
    if ctype not in TYPES or len(data) > IMAGE_MAX:
        return 502, {"error": f"{app} answered no image"}, {}
    con.execute("INSERT OR REPLACE INTO wallpaper_shown(owner, image, at) VALUES (?,?,?)",
                (owner, f"{name}/{img['id']}", int(now)))
    head = {"Content-Type": ctype, "Cache-Control": "no-store"}
    if img.get("uri"):
        head["X-HM-Uri"] = img["uri"]
    return 200, data, head


def describe(srcs: list, chosen_: str | None) -> dict:
    """GET wallpaper/sources: `chosen` as `{app, id}`, null when it is not listed any more."""
    hit = next((s for s in srcs if f"{s['app']}/{s['id']}" == chosen_), None)
    return {"sources": srcs, "chosen": {"app": hit["app"], "id": hit["id"]} if hit else None}
