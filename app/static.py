"""Static files under /_hmc/static/, each served at a content-hashed URL.

hmkit webapp.md §3: iOS caches a home-screen icon by URL and never re-fetches
it, and an unhashed asset leans on the browser's heuristic cache. A hashed URL
can be `immutable`, and a changed file is a new URL by construction.
"""
from __future__ import annotations

import hashlib
import mimetypes
import re

from . import config

DIR = config.APP_DIR / "static"
_HASHES: dict[str, str] = {}
_NAME = re.compile(r"^([a-z0-9_-]+(?:-[0-9]+)?)\.([0-9a-f]{8})\.([a-z0-9]+)$")

mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("image/svg+xml", ".svg")


def digest(name: str) -> str:
    if name not in _HASHES:
        _HASHES[name] = hashlib.sha256((DIR / name).read_bytes()).hexdigest()[:8]
    return _HASHES[name]


def url(name: str) -> str:
    stem, ext = name.rsplit(".", 1)
    return f"/_hmc/static/{stem}.{digest(name)}.{ext}"


def resolve(hashed: str) -> tuple[bytes, str] | None:
    m = _NAME.match(hashed)
    if not m:
        return None
    name = f"{m.group(1)}.{m.group(3)}"
    path = DIR / name
    if not path.is_file() or digest(name) != m.group(2):
        return None
    return path.read_bytes(), mimetypes.guess_type(name)[0] or "application/octet-stream"


def shell() -> list[str]:
    """Every asset a page loads: the service worker precaches exactly this."""
    return [url(n) for n in ("tokens.css", "primitives.css", "hmc.css",
                             "hmc.js", "settings-search.js", "icon.svg", "icon-180.png")]
