"""App icons in the person's style (contract 2.34, hmkit design/webapp.md §3).

Every app is drawn twice, `app/static/icon-<style>-<drawing>.svg`, and a person picks the style once
for every client (`users.style`). HMC holds the drawings, not the apps: an app serves its icon without
a cookie, so it cannot know whose Home it is drawn on. An app with no drawing here keeps its own icon."""
from __future__ import annotations

from contextvars import ContextVar

from . import config, db, static

STYLES = ("sketchy", "brushy")
DEFAULT = STYLES[0]
# This request's style, set where the person is known (web._user, GET apps), as i18n.LANG is.
STYLE: ContextVar[str] = ContextVar("hmc_icon_style", default=DEFAULT)


def of(user) -> str:
    """A users row's style; NULL (never chosen), or a word a later HMC wrote, is the default."""
    style = user["style"] if user and "style" in user.keys() else None
    return style if style in STYLES else DEFAULT


def use(user) -> None:
    STYLE.set(of(user))


def file(*names: str | None) -> str | None:
    """The drawing's file in this request's style for the first of `names` that has one: an app's
    name, then its product, so a second instance is drawn as its product."""
    for n in names:
        f = f"icon-{STYLE.get()}-{n}.svg"
        if n and (config.APP_DIR / "static" / f).is_file():
            return f
    return None


def url(*names: str | None) -> str | None:
    f = file(*names)
    return static.url(f) if f else None


def put(con, handle: str, style) -> str | None:
    """Set the person's own style. None, or why it was refused."""
    if style not in STYLES:
        return "style: " + " or ".join(STYLES)
    con.execute("UPDATE users SET style=? WHERE handle=?", (style, handle))
    db.audit(con, handle, "account.style", handle, style)
    return None
