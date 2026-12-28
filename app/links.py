"""Links: the minimal way into HMC (HMC#25, docs/architecture.md).

A link is a tile on the launcher that opens something HMC does not govern:
a LAN tool, a third-party app with its own sign-in. HMC runs no gate against
it and pushes nothing to it, so it cannot promise anything about what is
behind it; it only decides who sees the tile. That is kept per person, like
an app's level, because a tile shown to everyone tells everyone the thing
exists (docs/architecture.md §A, "no grant, no app").
"""
from __future__ import annotations

import hashlib
import re
import time
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from . import db

ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def check(link_id: str, name: str, url: str) -> str | None:
    if not ID.match(link_id):
        return "id: lowercase letters, digits and dashes, up to 32"
    if not name.strip() or len(name) > 40:
        return "name: 1 to 40 characters"
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.netloc:
        return "address must start with http:// or https://"
    return None


def create(con, actor: str, link_id: str, name: str, url: str) -> str | None:
    problem = check(link_id, name, url)
    if problem:
        return problem
    if con.execute("SELECT 1 FROM links WHERE id=?", (link_id,)).fetchone() or \
            con.execute("SELECT 1 FROM apps WHERE app=?", (link_id,)).fetchone():
        return f"{link_id} is already taken"
    con.execute("INSERT INTO links(id, name, url, created_at) VALUES (?,?,?,?)",
                (link_id, name.strip(), url.strip(), int(time.time())))
    db.audit(con, actor, "link.create", link_id, url)
    return None


def update(con, actor: str, link_id: str, name: str, url: str) -> str | None:
    """Name and address change after enrollment; the id does not, since grants
    and the icon URL hang off it. Same checks as create, so an edit cannot
    store what an add would refuse."""
    problem = check(link_id, name, url)
    if problem:
        return problem
    n = con.execute("UPDATE links SET name=?, url=? WHERE id=?", (name.strip(), url.strip(), link_id)).rowcount
    if n:
        db.audit(con, actor, "link.update", link_id, url.strip())
    return None if n else "no such link"


def delete(con, actor: str, link_id: str) -> bool:
    n = con.execute("DELETE FROM links WHERE id=?", (link_id,)).rowcount
    if n:
        db.audit(con, actor, "link.delete", link_id)
    return bool(n)


def get(con, link_id: str):
    return con.execute("SELECT * FROM links WHERE id=?", (link_id,)).fetchone()


def all_links(con):
    return con.execute("SELECT * FROM links ORDER BY name").fetchall()


def shown(con) -> set:
    return {(r["link"], r["handle"]) for r in con.execute("SELECT link, handle FROM link_access")}


def set_shown(con, actor: str, link_id: str, handle: str, on: bool) -> None:
    if on:
        con.execute("INSERT OR IGNORE INTO link_access(link, handle) VALUES (?,?)", (link_id, handle))
    else:
        con.execute("DELETE FROM link_access WHERE link=? AND handle=?", (link_id, handle))
    db.audit(con, actor, "link.access", f"{link_id}:{handle}", "on" if on else "off")


def visible(con, handle: str) -> list[dict]:
    return [{"id": r["id"], "name": r["name"], "url": r["url"], "icon": icon_url(r)} for r in con.execute(
        "SELECT l.* FROM links l JOIN link_access a ON a.link=l.id WHERE a.handle=? ORDER BY l.name",
        (handle,))]


# --- icons (HMC#32) ------------------------------------------------------
# A link's tile shows the site's own icon, fetched once from the site, or one
# the admin uploads; either can be replaced or removed later. Stored in the
# row, since a link has one icon and a few KB of BLOB beats a directory that
# a restore must remember. The type is SNIFFED from the bytes, never taken
# from the uploader or the remote server: the stored type is what HMC later
# serves the bytes as.

MAX_ICON = 256 * 1024
MAX_PAGE = 512 * 1024


def sniff(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"\x00\x00\x01\x00":
        return "image/x-icon"
    head = data[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if (head.startswith(b"<svg") or head.startswith(b"<?xml")) and b"<svg" in data[:4096].lower():
        return "image/svg+xml"
    return None


def set_icon(con, actor: str, link_id: str, data: bytes, how: str) -> str | None:
    if not data:
        return "no image received"
    if len(data) > MAX_ICON:
        return "icon: 256 KB at most"
    kind = sniff(data)
    if not kind:
        return "icon: PNG, JPEG, GIF, WebP, ICO or SVG"
    n = con.execute("UPDATE links SET icon=?, icon_type=? WHERE id=?", (data, kind, link_id)).rowcount
    if n:
        db.audit(con, actor, "link.icon", link_id, how)
    return None if n else "no such link"


def clear_icon(con, actor: str, link_id: str) -> bool:
    n = con.execute("UPDATE links SET icon=NULL, icon_type=NULL WHERE id=?", (link_id,)).rowcount
    if n:
        db.audit(con, actor, "link.icon", link_id, "removed")
    return bool(n)


def icon_url(row) -> str | None:
    """The version in the query is the content's hash, so a replaced icon is a
    new URL and the long private cache on the old one never shows stale art."""
    if not row["icon"]:
        return None
    return f"/_hmc/links/{row['id']}/icon?v={hashlib.sha256(row['icon']).hexdigest()[:10]}"


class _IconLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found: list[tuple[int, str]] = []

    def handle_starttag(self, tag, attrs):
        if tag != "link":
            return
        a = {k: (v or "") for k, v in attrs}
        rel, href = a.get("rel", "").lower().split(), a.get("href", "")
        if not href:
            return
        # apple-touch-icon first: it is the square, full-size one made for a
        # home screen, which is what a tile is. A 16px favicon scaled to 56
        # is the fallback, not the choice.
        if "apple-touch-icon" in rel or "apple-touch-icon-precomposed" in rel:
            self.found.append((0, href))
        elif "icon" in rel:
            self.found.append((1 if "svg" in a.get("type", "") or href.endswith(".svg") else 2, href))


def _get(url: str, limit: int, timeout: float = 5.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "HMC link icon", "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError("too large")
    return data


def fetch_icon(url: str, get=None) -> bytes | None:
    """The site's own icon: its <link rel=...icon> tags, best first, then
    /favicon.ico. None when nothing usable answers; the caller says so and
    the tile keeps its letter. `get` is injectable so tests never touch a
    network."""
    get = get or _get
    candidates = []
    try:
        p = _IconLinks()
        p.feed(get(url, MAX_PAGE).decode("utf-8", "replace"))
        candidates = [urljoin(url, h) for _, h in sorted(p.found, key=lambda x: x[0])]
    except Exception:
        pass
    candidates.append(urljoin(url, "/favicon.ico"))
    for c in candidates:
        if urlsplit(c).scheme not in ("http", "https"):
            continue
        try:
            data = get(c, MAX_ICON)
        except Exception:
            continue
        if sniff(data):
            return data
    return None
