"""What the cog's settings search can find (docs/architecture.md): the name, hint and address of
every admin page and of every field on it, answered in one request. No page is drawn, the agent is
not asked and no app is called: HMC's own pages are listed here by their catalogue keys, an app's
settings come from the contract HMC stored, its menu from the last one HMC read (`tick`).

Names only, never a configured value. tests/test_search_index.py reads the drawn pages and holds
this list to every label on them, so a field added to a page is missing here for one test run only.
"""
from __future__ import annotations

import json
import logging
import time
from urllib.parse import quote

from . import apitokens, appmenu, appstate, apppage, autoupdate, catalogue, demo, host, i18n, links, models, modules, radio
from . import pages, persons, registry, routing, settings, setup
from .i18n import t

log = logging.getLogger("hmc.searchindex")

AGAIN_S = 900        # an app that did not answer is asked again after this
_READ: dict[str, tuple] = {}      # app -> (the version whose menu was read, or None; when)

# A label is a catalogue key, `set:<key>` a setting of settings.KEYS, `=…` text that has no
# translation. Its hint is found by its key (`_hint`).
# Page id (its address is /_hmc/<id>) -> (title, module it needs, labels).
SETTINGS = {
    "settings/household": ("settings.household", "", (
        "ref.language", *(f"set:{k}" for k in ("location.country", "location.city", "location.zip", "location.address")),
        "ref.timezone", "set:ai.currency", "set:ai.kwh_price")),
    "settings/ai-tokens": ("settings.ai_tokens", "", (
        *(f"settings.{name}" for _, _, name in pages.AI_KEYS), "ref.key", "spend.title",
        "set:ai.ollama", "set:ai.threads")),
    "settings/models": ("mdl.title", "", (
        "mdl.tier", "mdl.by_purpose", "mdl.local_only", "mdl.ladder", "mdl.catalogue", "mdl.f.where", "mdl.f.function",
        "mdl.f.app", "mdl.f.sort", "mdl.sd.notice", "mdl.feed.url", "mdl.add.runs_on", "mdl.model", "mdl.add.in",
        "mdl.add.out", "mdl.rv.schedule", "mdl.rv.every")),
    "settings/alarms": ("settings.notifications", "", (
        "alarm.telegram", "alarm.token", "alarm.chat", "alarm.often", "set:attention.key_hours", "set:attention.hour_max",
        "set:attention.quiet", "set.quiet_start", "set.quiet_end",
        "push.title", "push.key", "push.key_id", "push.team_id", "push.topic")),
    "routing": ("settings.routing", "", (
        "rt.limits", "set:routing.retention_days", "set:routing.default_app",
        "set:routing.max_mb", "set:upload.part_mb")),
}
SYSTEM = {
    "system/version": ("ver.page", "", ("upd.window", "upd.auto")),
    "system/host": ("host.title", "", ()),
    "system/offsite": ("app.backup", "backup", (
        "off.title", "off.folder", "off.client_id", "off.client_secret", "off.s3", "off.bucket", "off.endpoint",
        "off.key_id", "off.secret_key", "off.address", "off.port", "off.user", "off.email", "off.password",
        "off.two_step_code", "off.restic", "bk.system")),
    "system/space": ("spc.title", "", ("spc.settings", *(f"set:{k}" for k in settings.SPACE))),
    "system/house": ("app.observability", "", ("house.title", *(f"set:{k}" for k in settings.TROUBLESHOOT))),
    "files": ("sys.files", "", ("fm.add", "fm.replace")),
    "system/cloudflare": ("sys.tunnels", "", ("=Cloudflare", "cf.zone", "cf.token", "cf.permissions", "cert.title")),
    "system/web-access": ("wa.title", "", ("net.subnets",)),
    "system/policy": ("pol.title", "", (*(f"pol.f.{k}" for k, _, _ in pages.POLICY_FIELDS), "pol.passphrase")),
    "system/recovery": ("rec.page", "", ("rec.title", "rec.passphrase", "pol.current", "pol.new")),
    "system/tokens": ("tok.title", "", ("tok.create", "pk.name", "tok.scopes", *(f"={s}" for s in apitokens.SCOPES))),
    "system/tvs": ("sys.tvs", "", ("=Add a TV", "=Name", "=Address", "=Passphrase", "=Whose screen", "=Package (.ipk)",
                                   "radio.address")),
    "system/radio": ("radio.title", "", ("radio.enabled", "radio.time", "radio.days", "radio.station", "radio.volume")),
    "audit": ("aud.title", "", ("aud.retention", "set:audit.retain_months", "aud.since", "aud.until", "aud.who", "aud.what",
                                "aud.target", "cf.result")),
    "diag": ("aud.diag", "", ()),
    "system/operations": ("operations.defaults", "", tuple(f"set:{k}" for k in settings.OPERATIONS)),
    "system/demo": ("demo.title", "demo", ("demo.every", "demo.at")),
    "system/modules": ("mod.title", "", ("mod.backup", "mod.monitoring", "mod.updates")),
    "system/loadtests": ("task.loadtests", "", (
        "task.kind.loadrun", "task.kind.inflow", "task.when", "task.at", "task.user", "task.pp", "task.minutes",
        "task.clients", "task.scale", "task.person", "task.photos", "task.art", "task.docs")),
    "system/declarations": ("decl.title", "", ("decl.document",)),
}
PEOPLE = ("people.manage", "people.display", "people.email", "people.setpw_label", "people.manage_profile", "profile.full_name",
          "profile.birth_date", "profile.retirement_age", "profile.pension", "profile.tax_class", "people.add_title",
          "people.username", "people.passphrase", "people.administrator", "people.no_sign_in")
LINK = ("links.add_title", "links.id", "links.name", "links.address", "links.src_site", "links.src_upload", "links.src_none",
        "links.icon_file")
# An app's parts (apppage.PARTS) as (title, labels); `run` parts need a manifest HMC deploys.
RUN = {
    "status": ("ops.status", ("ops.update_to", "ops.type_stop", "ops.type_restart", "ops.mem_limit", "ops.cpu_limit")),
    "deployment": ("dep.title", ("dep.repo", "ops.mem_limit", "ops.cpu_limit", "dep.env", "dep.manifest")),
    "secrets": ("app.secrets", ("sec.create", "sec.value", "sec.purpose")),
    "redeploy": ("ops.redeploy", ("ops.tag", "ops.health_path", "ops.deadline", "ops.data_back", "ops.type_name",
                                  "ops.keep", "ops.aside")),
}

PLACES = {"status": "ops.status", "observability": "app.observability", "plugins": "app.plugins"}


def _hint(key: str) -> str:
    table = i18n.tables()[i18n.FALLBACK]
    found = next((k for k in (f"{key}.hint", f"{key}_hint") if k in table and "{" not in table[k]), None)
    return i18n.t(found) if found else ""


def _say(label: str, **kw) -> tuple[str, str]:
    """(the label as its page writes it, its hint)."""
    if label.startswith("="):
        return label[1:], ""
    if label.startswith("set:"):
        key = label[4:]
        return pages.setting_say(key, settings.KEYS[key][3], settings.KEYS[key][4])
    return i18n.t(label, **kw), _hint(label)


class _Index:
    def __init__(self):
        self.out, self.seen = [], set()

    def add(self, trail: tuple, href: str, label: str, hint: str = "", at: bool = True) -> None:
        """`at`: the label is on the page `href`, and opening the entry goes to it there."""
        label = " ".join(label.split())
        to = href + (f"#hmc-find={quote(label, safe='')}" if at else "")
        if not label or to in self.seen or (at and trail and trail[-1] == label):    # its page says it
            return
        self.seen.add(to)
        self.out.append({"label": label, "path": " › ".join(trail), "href": to, **({"hint": hint} if hint else {})})

    def page(self, trail: tuple, href: str, title: str, labels=(), **kw) -> tuple:
        """The page itself and what is on it; the trail of anything further below."""
        self.add(trail, href, title, at=False)
        for label in labels:
            self.add((*trail, title), href, *_say(label, **kw))
        return (*trail, title)


def _purposes(ix: _Index, trail: tuple) -> None:
    """Each function under the short name its cell has, its full name the hint."""
    for p in models.PURPOSES:
        ix.add(trail, "/_hmc/settings/models", " ".join(x for x in pages._head(p) if x), pages.title_say(p))


def _form(ix: _Index, trail: tuple, href: str, w: dict) -> None:
    for x in w.get("form") or []:
        ix.add(trail, href, pages.menu_text(x.get("label")) or x["key"], pages.menu_text(x.get("help")))
    if w.get("confirm"):
        ix.add(trail, href, pages.menu_text(w["confirm"].get("label")))


def _own(ix: _Index, app: str, trail: tuple, nodes: list, loaded: dict, on: str = "") -> None:
    """The app's own nodes: each a page, or on the part of the app's page that draws it. `on` is
    the part the nodes are under already, "menu" under a page of the app's own."""
    for n in nodes:
        title, last = pages.menu_text(n.get("title")) or n["id"], n["id"].rsplit("/", 1)[-1]
        if n.get("kind") == "link":
            continue
        kids = n.get("children", []) + loaded.get((app, n.get("load")), [])
        if on == "plugins" and last == "plugins" and kids:      # pages.plugin_rows: the row says it
            _own(ix, app, trail, kids, loaded, on)
            continue
        place = "" if on == "menu" else on or (n["place"] if n.get("place") in PLACES else "")
        here = place and n.get("kind") == "facts" and (place != "plugins" or last == "state")
        href = (apppage.url(app, place) if here else pages.group_url(app, n["id"]) if n.get("kind") == "group"
                else pages.menu_url(app, n["id"]))
        under = trail
        if place and not on:
            under = (*trail, i18n.t(PLACES[place]))
            if place == "plugins" and last == "plugins" and kids:
                _own(ix, app, under, kids, loaded, place)
                continue
        ix.add(under, href, title, at=bool(here))
        below = (*under, title)
        for w in (n, n.get("create") or {}, *n.get("actions", []), *n.get("commands", [])):
            _form(ix, below, href, w)
        _own(ix, app, below, kids, loaded, "menu")


def _app(ix: _Index, con, app: str, name: str, row, on: set) -> None:
    from . import ops
    hm = row is not None and row["state"] != "adapter"
    manifest = ops.settings(con, app)["manifest"]
    base = (t("view.registry"),)
    ix.add(base, apppage.url(app, "", hm), name, at=False)
    trail = (*base, name)
    def part(p, title, labels=(), **kw):
        return ix.page(trail, apppage.url(app, p, hm), i18n.t(title), labels, **kw)
    if manifest is not None:
        for p, (title, labels) in RUN.items():
            at = part(p, title, tuple(x for x in labels if x not in ("ops.type_stop", "ops.type_restart")))
            if p == "status":
                for verb in ("stop", "restart"):
                    ix.add(at, apppage.url(app, p, hm), t(f"ops.type_{verb}", word=verb, app=app))
            if p == "secrets":
                for s in manifest.get("secrets") or []:
                    ix.add(at, apppage.url(app, p, hm), s if isinstance(s, str) else str(s.get("name") or ""))
        found = None if hm else catalogue.entry_of(app)
        if found and (found[1].get("admin") or found[1].get("key")):
            part("keys", "keys.title", ("keys.admin", "keys.key"))
        if app != "hmc" and setup.entry(app):
            part("setup", "setup.title")
    elif hm:
        part("status", "ops.status")
    part("web", "app.web", ("net.subnets",))
    if row is not None and "backup" in on:
        part("backup", "app.backup")
    part("observability", "app.observability")
    if not hm:
        return
    at = part("settings", "bar.settings", ("app.name_label",))
    doc = json.loads(row["contract"] or "{}")
    items = (appstate.declared(doc) if row["state"] == "enrolled" else None) or []
    for place, p in (("app", "settings"), ("plugins", "plugins")):
        mine = appstate.placed(items, place)
        if mine and place == "plugins":
            at = part("plugins", "app.plugins")
        for x in mine:
            group = str(x.get("group") or "")
            if group:
                ix.add(at, apppage.url(app, p), group)
            ix.add((*at, group) if group else at, apppage.url(app, p), pages.menu_text(x.get("label")) or x["key"],
                   pages.menu_text(x.get("help") or x.get("description") or x.get("hint")))
    if persons.declared(row):
        ix.add(trail, f"/_hmc/apps/{app}/people", t("persons.link"), at=False)
    with appmenu._LOCK:
        body, loaded = appmenu._LAST.get(app), dict(appmenu._LOADS)
    if body and appmenu.declared(row):
        if any(n.get("place") == "plugins" for n in body["children"]):
            part("plugins", "app.plugins")
        _own(ix, app, trail, body["children"], loaded)


def entries(con) -> list[dict]:
    """[{label, path, href, hint?}] in the request's language."""
    from . import web
    ix, on = _Index(), set(modules.on(con)) | ({"demo"} if demo.on(con) else set())
    ix.page((), "/_hmc/people", t("view.people"), PEOPLE)
    ix.add((), "/_hmc/registry", t("view.registry"), at=False)
    ix.add((t("view.registry"),), "/_hmc/registry/catalogue", t("apps.store"), at=False)
    add_link = (t("view.registry"), t("links.add_title"))
    for key in LINK:
        ix.add(add_link if key != LINK[0] else add_link[:1], "/_hmc/registry", *_say(key))
    for link in links.all_links(con):
        ix.add((t("view.registry"), t("links.title")), "/_hmc/registry", link["name"])
    rows = {r["app"]: r for r in registry.all_apps(con)}
    names = {a: r["label"] or r["name"] for a, r in rows.items()}
    for r in con.execute("SELECT app FROM app_ops WHERE manifest IS NOT NULL ORDER BY app"):
        names.setdefault(r["app"], r["app"])
    for app, name in names.items():
        _app(ix, con, app, name, rows.get(app), on)
    for view, table in (("settings", SETTINGS), ("system", SYSTEM)):
        ix.add((), f"/_hmc/{view}", t(f"view.{view}"), at=False)
        for ident, (title, needs, labels) in table.items():
            if needs and needs not in on:
                continue
            if ident == "system/radio" and not settings.get(radio.KEY, con):
                continue        # without an address its page is the TVs page, which asks for it
            at = ix.page((t(f"view.{view}"),), f"/_hmc/{ident}", i18n.t(title), labels)
            if ident == "settings/ai-tokens":
                for currency in sorted({r["currency"] for r in web._limits_view(con)}):
                    ix.add(at, "/_hmc/settings/ai-tokens", t("spend.limit", currency=currency), t("spend.limits_hint"))
            if ident == "settings/models":
                _purposes(ix, at)
            if ident == "system/host":
                for a, (_, why) in host.ACTIONS.items():
                    if why:
                        ix.add(at, "/_hmc/system/host", t("host.type", word=a, why=t(f"host.{a}.why")))
            if ident == "system/version":
                for _, name, _ in autoupdate.apps(con):
                    ix.add(at, "/_hmc/system/version", name)
    return ix.out


def tick() -> None:
    """Read the menu of an app whose menu this version of it was never read, with the lists of
    nodes its groups load, so the search finds an app's own settings before anyone opened its page.
    An app that does not answer is asked again later."""
    from . import db, web
    con = db.connect()
    try:
        rows = [r for r in registry.all_apps(con) if appmenu.declared(r)]
    finally:
        con.close()
    for row in rows:
        app, version = row["app"], str(routing.contract(row).get("version") or "")
        seen, at = _READ.get(app, (None, 0))
        if seen == version or time.time() - at < AGAIN_S:
            continue
        token = web._issue(registry.GOVERNOR)
        body = appmenu.read(row, token)
        _READ[app] = (version if body else None, time.time())
        for group in _groups(body["children"] if body else []):
            status, answer = appmenu.call("GET", row, group["load"], token, timeout=appmenu.TIMEOUT)
            if status == 200:
                appmenu.loaded(app, group, answer)


def _groups(nodes: list):
    for n in nodes:
        if n.get("load") and "{" not in n["load"]:
            yield n
        yield from _groups(n.get("children", []))
