"""An app's page (docs/architecture.md): one flat list, HMC's parts under "Run by HMC" and then the
app's own rows under its name, the same for an HM app and a catalogue app. Each part is one tap
away on a page of its own, `/_hmc/registry/<app>/<part>` (`/_hmc/ops/<app>/<part>` for an app HMC
runs but has not enrolled), and answers the forms on it.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from html import escape as e
from urllib.parse import quote

from . import menuweb, pages
from .i18n import t

PARTS = ("status", "deployment", "secrets", "keys", "web", "backup", "observability", "redeploy", "settings",
         "plugins", "setup")

# The part a form's answer is on, by the address it posts to: `/_hmc/ops/<app>/<verb>…` and
# `/_hmc/registry/<app>/<verb>…`. test_app_page holds every form of the page to it.
POSTS = {"start": "status", "stop": "status", "restart": "status", "limits": "status", "update": "status",
         "rollback": "status", "check": "status", "deploy": "status", "recheck": "status",
         "manifest": "deployment", "secret": "secrets", "key": "keys", "publish": "web", "retire": "web",
         "backup": "backup", "monitoring": "observability", "settings": "redeploy", "refresh": "redeploy",
         "reinstall": "redeploy", "uninstall": "redeploy", "move": "redeploy", "unmove": "redeploy",
         "finalize": "redeploy", "name": "settings", "setup": "setup"}

# The titles a saved link or the iPhone app may still name (`#hmc-section=`, settings-search.js), in
# English as they were written: the row that now holds them.
WAS = {"status": ("Status and update", "Status and deployment", "Contract"), "deployment": ("Deployment settings", "Trust configuration"),
       "secrets": ("Secrets",), "web": ("Web access", "Public name", "Traefik router"), "backup": ("Backup", "Reset data"),
       "observability": ("Observability",), "redeploy": ("Redeploy", "Unenroll"), "settings": ("Advanced", "Name", "Settings"),
       "plugins": ("Plugins",)}


@dataclass
class Part:
    """`html` is a fold as pages.fold draws it: its summary is the row, its body the page."""
    id: str
    html: str
    own: bool = False        # under the app's name, not "Run by HMC"
    was: tuple = ()          # more titles it goes by, beside WAS


def posted(path: str) -> str:
    """The part a POST to `path` belongs to; the status for one nobody named."""
    if path.startswith("/_hmc/system/web-access/"):
        return "web"
    seg = path.split("/")
    return POSTS.get(seg[4], "status") if len(seg) > 4 and seg[2] in ("ops", "registry") else "status"


def url(app: str, part: str = "", hm: bool = True) -> str:
    if part == "settings":
        return f"/_hmc/admin/apps/{quote(app)}?place=app"
    if part == "setup":          # asks the app's script, so it has an address of its own
        return f"/_hmc/ops/{quote(app)}/setup"
    return f"/_hmc/{'registry' if hm else 'ops'}/{quote(app)}" + (f"/{part}" if part else "")


def _summary(fold: str) -> str:
    return menuweb.parts(fold)[1]


def _named(fold: str, title: str) -> str:
    """The fold under another title, its answer kept."""
    old = _summary(fold)
    at = old.find('<span class="fold-sub"')
    return fold.replace(f"<summary>{old}</summary>", f"<summary>{e(title)}{old[at:] if at >= 0 else ''}</summary>", 1)


def _more(fold: str, extra: str) -> str:
    """`extra` at the end of the fold's body."""
    end = "</div></details>"
    return fold.removesuffix(end) + extra + end if extra else fold


def _opened(fold: str) -> str:
    """A fold drawn open under its own heading; one filled when opened is filled at once."""
    if not fold:
        return ""
    _, summary, body = menuweb.parts(fold)
    title = summary.partition('<span class="fold-sub"')[0].strip()
    lazy = '<div class="fold-body" data-panel-src'
    return pages.part(title, body.replace(lazy, "<div data-panel-src", 1) if body.startswith(lazy) else body)


def sections(parts: dict, row=None, trust: dict | None = None, route: str = "") -> list:
    """The page's parts in order, one that does not apply left out. `row` is an enrolled app's
    (trust and route its setup facts), None for an app HMC only runs."""
    hm = row is not None
    status, deployment = parts.get("status", ""), parts.get("deployment", "")
    if hm:
        status = _more(status or pages.fold(e(t("ops.status")), ""),
                       parts.get("menu-status", "") + pages.contract_item(row["app"], json.loads(row["gate"])))
        env = "\n".join(f"{k}: '{v}'" for k, v in (trust or {}).items())
        deployment = _more(deployment or pages.fold(e(t("dep.title")), ""),
                           pages.part(e(t("app.trust")), pages.copy_block(env)))
    web = pages.web_fold(parts, pages.part(e(t("app.router")), pages.copy_block(route)) if hm else "")
    backup = parts.get("backup", "")
    if parts.get("reset"):
        body = _opened(backup) + _opened(parts["reset"])
        backup = pages.fold(e(t("app.backup")), body) if not backup else pages.fold(
            e(t("app.backup")), body, sub=_summary(backup).partition('<span class="fold-sub">')[2].removesuffix("</span>"))
    elif backup:
        backup = _named(backup, t("app.backup"))
    logs = parts.get("logs", "")
    watched = _opened(parts.get("monitoring", "")) + _opened(logs) + parts.get("menu-observability", "")
    out = [Part("status", status, was=() if logs else ("Logs",)), Part("deployment", deployment),
           Part("secrets", parts.get("secrets", "")), Part("keys", parts.get("keys", "")), Part("web", web),
           Part("backup", backup), Part("observability", pages.fold(e(t("app.observability")), watched) if watched else "",
                was=("Logs",) if logs else ()),
           Part("redeploy", parts.get("redeploy", "")), Part("setup", parts.get("setup", ""), own=True),
           Part("settings", parts.get("settings", ""), own=True), Part("plugins", parts.get("plugins", ""), own=True)]
    return [p for p in out if p.html]


def _row(app: str, p: Part, hm: bool) -> str:
    was = e("|".join(WAS.get(p.id, ()) + p.was))
    return (f'<a class="foldsec foldlink" id="part-{p.id}" data-was="{was}" href="{e(url(app, p.id, hm))}">'
            f'{_summary(p.html)}</a>')


def draw(user, app: str, name: str, found: list, part: str = "", *, hm: bool, own: str = "", top: str = "",
         flash: str = "", error: str = "", icon: str = "") -> str:
    """The app's page, or its `part` as a page. A part the app does not have now (its operation is
    running) is answered by its status. `own` is the app's own rows after its Settings and Plugins,
    `top` what stands above the list."""
    if part:
        p = next((p for p in found if p.id == part), None) or found[0]
        title = t("app.part", name=name, part=menuweb._plain(_summary(p.html)))
        return pages.node_page(user, "registry", title, menuweb.body(p.html), url(app, "", hm), flash, error)
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    ours, its = ("".join(_row(app, p, hm) for p in found if p.own is x) for x in (False, True))
    its += own
    # a caption over one row says nothing: the app's Settings alone ends the one list
    body = err + top + (pages.group(t("app.hmc_section"), ours) + pages.group(name, its)
                        if len(menuweb.spans(its)) + its.count("foldlink") > 1 else ours + its)
    return pages.layout(name, body, user, flash=flash, here="registry", back="/_hmc/registry", icon=icon, live=True)
