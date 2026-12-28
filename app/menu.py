"""The administration menu as data, hm-menu/1 (contract 1.21 §4 Menu, HMC#301).

Every node names a JSON route under /_hmc/api/ and its form, so a native client folds each
section natively instead of opening a web form. Built from HMC's own tables only (registry,
app_ops): no agent call, so the menu answers while the host agent is slow or down. An app's
subtree is a `load` the client fetches when the app opens; the slow reads (status, secrets,
logs) are each their own node's `read`, asked only when that node opens.

Node ids are semantic paths and stable across releases: a search result links to them."""

from __future__ import annotations

import json

from . import agent, appcontrol, appstate, autoupdate, away, catalogue, demo, host, i18n, iconset, modelcat, models, modules, offsite, ops, pages, persons, registry, routing, setup, space

SCHEMA = "hm-menu/1"
LOG_LINES = 200          # GET ops/apps/<app>/logs default; at most LOG_MAX
LOG_MAX = 1000


def T(en: str) -> dict:
    return {"en": en}


def L(key: str) -> dict:
    """A title or caption in every language HMC's own catalogue has (§13: a text per language), so
    the web page drawn from this tree keeps the words it had."""
    return {lg: tb[key] for lg, tb in i18n.tables().items() if key in tb}


def web_link(page: str, leaf: str, key: str, section: str = "") -> dict:
    """A fold of the web page that has no screen of its own on a native client: a `link` (2.7) to
    that fold, which a native client opens in its web view and the web draws as the fold itself."""
    ident = f"{page}/{leaf}"
    return {"id": ident, "title": L(key), "kind": "link", **({"section": L(section)} if section else {}),
            "href": f"/_hmc/{ident}"}


def _account(con, user) -> dict:
    from . import instances, instreq
    asks = instreq.products(con)
    # HMC#670 phase 3: a person who opens several instances of a product picks where items go
    picks = instances.choices(con, user["handle"])
    route = [{"id": "account/routing", "title": L("route.title"), "kind": "form", "read": "account/routing",
              "submit": {"method": "PUT", "path": "account/routing"},
              "form": [_f(c["product"], "enum", c["product"], choices=[a for a, _ in c["apps"]]) for c in picks]}] if picks else []
    return {"id": "account", "title": T("Account"), "kind": "group", "children": route + [
        {"id": "account/email", "title": T("Email"), "kind": "form", "read": "account",
         "submit": {"method": "PATCH", "path": "account"},
         "form": [{"key": "email", "type": "string", "label": "Email"}]},
        # contract 2.34: how app icons are drawn for this person, on every client
        {"id": "account/style", "title": L("style.title"), "kind": "form", "read": "account",
         "submit": {"method": "PATCH", "path": "account"},
         "form": [_f("style", "enum", "Style", choices=list(iconset.STYLES))]},
        # contract 2.22 Devices: a TV or a frame shows a code; the person approves it here
        {"id": "account/devices", "title": T("Screens"), "kind": "resource", "list": "account/devices",
         "create": {"submit": {"method": "POST", "path": "devices/approve"},
                    "form": [_f("code", "string", "Code on the screen")]},
         "actions": [{"id": "remove", "label": T("Remove"), "method": "DELETE", "path": "devices/{id}", "form": []}]},
        # HMC#670: an instance of an installed HM app of one's own; an admin installs or refuses it
        {"id": "account/instances", "title": L("ask.title"), "kind": "resource", "list": "account/instances",
         "create": {"submit": {"method": "POST", "path": "account/instances"},
                    "form": [_f("product", "enum", "App", choices=asks), _f("name", "string", "Instance name"),
                             _f("display", "string", "Display name"), _f("note", "string", "Note for the admin")]}}][:None if asks else 3]}


def kinds(con) -> tuple[list, list]:
    """(HM apps as (app, name), catalogue apps as (app, name)), as the web Registry groups them:
    an installed or pending app is an HM app; an adapter row, or an app HMC runs without
    registering it, is a catalogue app."""
    rows = registry.all_apps(con)
    known = {r["app"] for r in rows}
    hm = [(r["app"], r["label"] or r["name"]) for r in rows if r["state"] != "adapter"]
    cat = [(r["app"], r["label"] or r["name"]) for r in rows if r["state"] == "adapter"]
    cat += [(r["app"], r["app"]) for r in con.execute(
        "SELECT app FROM app_ops WHERE manifest IS NOT NULL ORDER BY app") if r["app"] not in known]
    return hm, cat


def menu(con, user) -> dict:
    """The caller's menu: a person who is not an admin gets Account only."""
    if not user["is_admin"]:
        return {"schema": SCHEMA, "sections": [_account(con, user)]}
    hm, cat = kinds(con)
    group = lambda kind, app, name: {"id": f"apps/{kind}/{app}", "title": T(name), "kind": "group",
                                     "load": f"menu/apps/{app}"}
    apps = {"id": "apps", "title": T("Apps"), "kind": "group", "children": [
        {"id": "apps/hmc", "title": T("HMC"), "kind": "group", "load": "menu/apps/hmc"},
        {"id": "apps/hm", "title": T("HM Apps"), "kind": "group", "children": [group("hm", a, n) for a, n in hm]},
        {"id": "apps/catalogue", "title": T("Catalogue Apps"), "kind": "group",
         "children": [group("catalogue", a, n) for a, n in cat]},
        {"id": "apps/store", "title": T("Apps catalogue"), "kind": "group", "load": "menu/catalogue"}]}
    settings = {"id": "settings", "title": T("Settings"), "kind": "group", "children": _settings()}
    return {"schema": SCHEMA, "sections": [_account(con, user), apps, settings, _system(modules.on(con), autoupdate.apps(con), _zerobyte(con), demo.on(con))]}


def _settings() -> list:
    """Settings (HMC#616): five rows in the web page's order, too few for captions (HMC#731); the web
    page is drawn from this list (menuweb.menu_folds)."""
    return [{"id": "settings/household", "title": T("Household"), "kind": "settings",
             "schema": "settings/schema", "config": "settings/config"},
            web_link("settings", "ai-tokens", "settings.ai_tokens"),
            _models(),
            web_link("settings", "alarms", "settings.notifications"),
            {"id": "settings/routing", "title": T("Routing"), "kind": "group", "load": "menu/routing"}]


def page_nodes(con, ident: str) -> list:
    """The Settings or System nodes an admin's menu holds, without the Apps section's reads: the
    web page drawn from them (menuweb) needs only its own."""
    return _settings() if ident == "settings" else _system(modules.on(con), autoupdate.apps(con), _zerobyte(con), demo.on(con))["children"]


def _f(key: str, typ: str, label: str, **k) -> dict:
    return {"key": key, "type": typ, "label": label, **k}


def _models() -> dict:
    """Settings › Models (1.22): the tier, the local engine, the purposes; the catalogue, the apps'
    choices and measuring (HMC#408)."""
    return {"id": "settings/models", "title": T("Models"), "kind": "group", "children": [
        {"id": "settings/models/tier", "title": T("Tier"), "kind": "form", "read": "models/tier",
         "submit": {"method": "PUT", "path": "models/tier"},
         "form": [_f("tier", "enum", "Tier", choices=list(models.TIER_NAMES)),
                  _f("ollama", "url", "Ollama endpoint", help="Empty: a local tier takes the Ollama HMC deploys")]},
        {"id": "settings/models/engine", "title": T("Local engine"), "kind": "facts", "read": "models/engine",
         "fields": [{"key": "state", "label": T("State")}, {"key": "model", "label": T("Pulls")},
                    {"key": "missing", "label": T("Missing models")}],
         "commands": [{"id": "pull", "label": T("Pull the tier's models"), "method": "POST",
                       "path": "models/pull", "form": []}]},
        {"id": "settings/models/purposes", "title": T("Purposes"), "kind": "settings",
         "schema": "models/schema", "config": "models/config"},
        # HMC#408: the catalogue (models and prices), each app's choices, and measuring. The
        # catalogue is a resource read when it opens, the apps a group loaded when it opens: GET
        # menu reads neither, and no model, price or value is in this metadata.
        {"id": "settings/models/catalogue", "title": T("Catalogue"), "kind": "resource", "list": "models/catalogue",
         "actions": [{"id": "price", "label": T("Price"), "method": "PUT", "path": "models/catalogue/{id}/price",
                      "form": [_f("price_in", "string", "Input price per 1M tokens", help="In the household currency; a cloud model only"),
                               _f("price_out", "string", "Output price per 1M tokens"),
                               _f("as_of", "date", "Price as of", help="Empty: today")]},
                     # docs/architecture.md 3: refused while the household or an app uses it.
                     {"id": "remove", "label": T("Remove"), "method": "DELETE", "path": "models/catalogue/{id}", "form": []}],
         # docs/architecture.md 4: checked as a review's new model is.
         "create": {"submit": {"method": "POST", "path": "models/catalogue"}, "form": [
             _f("backend", "enum", "Runs on", choices=list(modelcat.ADDABLE)),
             _f("model", "string", "Model", help="As the backend names it, an Ollama one with its tag"),
             _f("functions", "set", "Functions", choices=list(modelcat.ADD_FUNCTIONS)),
             _f("price_in", "string", "Input price per 1M tokens", help="A cloud model only, optional"),
             _f("price_out", "string", "Output price per 1M tokens")]}},
        {"id": "settings/models/apps", "title": T("Per app"), "kind": "group", "load": "menu/models/apps"},
        {"id": "settings/models/measurement", "title": T("Last measurement"), "kind": "facts",
         "read": "models/measurement",
         "fields": [{"key": "state", "label": T("State")}, {"key": "progress", "label": T("Progress")},
                    {"key": "finished", "label": T("Finished")}, {"key": "result", "label": T("Result")}],
         "commands": [{"id": "measure", "label": T("Measure local models"), "method": "POST",
                       "path": "tasks/benchmark", "form": []}]}]}


def models_apps(con) -> list:
    """Settings › Models › Per app, loaded when it opens (HMC#408): per function some app
    declares, a resource of those apps, each with its own choice or the household default. The
    `set` form offers the catalogue's models for that function by their stable id."""
    from . import modelcat
    decl = models.declared(con)
    rows = modelcat.view(con)["rows"]
    out = []
    for p in models.PURPOSES:
        if not decl[p]:
            continue
        w = p.replace(".", "-")
        cands = sorted((r for r in rows if p in r["purposes"]), key=lambda r: r["rank"][p])
        ids = [modelcat.model_id(r["backend"], r["model"]) for r in cands]
        labels = {"default": "Household default", "off": "Off",
                  **{i: f'{r["model"]} ({r["backend"]})' for i, r in zip(ids, cands)}}
        out.append({"id": f"settings/models/apps/{w}", "title": T(pages.MODEL_TITLES[p]), "kind": "resource",
                    "list": f"models/choices/{w}",
                    "actions": [{"id": "set", "label": T("Choose"), "method": "PUT", "path": f"models/choices/{w}/{{id}}",
                                 "form": [_f("choice", "enum", "Model", choices=["default", *ids, "off"], choices_labels=labels),
                                          _f("local_only", "bool", "Local only", help="This app refuses a cloud model")]}]})
    return out


# --- Settings › Routing (HMC#336): the journey of docs/architecture.md for a native client ----

def routing_nodes(con) -> list:
    """Settings › Routing, loaded when it opens: every rule with its state and its one readiness
    figure (a resource read when it opens), the form that creates a rule, and a group per rule
    that loads that rule's page. Rule names and app names only: no item, score or instruction."""
    sources = [r["app"] for r in routing.apps_with(con, "classify")]
    targets = [r["app"] for r in routing.apps_with(con, "ingest")]
    overview = {"id": "settings/routing/overview", "title": T("Rules"), "kind": "resource", "list": "routing/rulesets"}
    if sources and targets:
        overview["create"] = {"submit": {"method": "POST", "path": "routing/rulesets"}, "form": [
            _f("id", "string", "Id", help="Lowercase word, kept for good"),
            _f("label", "string", "Name"),
            _f("source", "enum", "Scored in", choices=sources),
            _f("target", "enum", "Copied to", choices=targets),
            _f("hint", "string", "Label", help="Optional: one of the destination's hints. A label lets the destination be the source app"),
            _f("prompts", "lines", "Words", help="What belongs in the destination, one per line"),
            _f("examples", "lines", "Examples", help="Optional: item addresses (hm://...), one per line")]}
    node = lambda r, group: {"id": f"settings/routing/{group}/{r['id']}", "title": T(r["label"] or r["id"]),
                             "kind": "group", "load": f"menu/routing/rules/{r['id']}"}
    rules = routing.rulesets(con)
    kinds = [node(r, "kind-rules") for r in rules if routing.is_kind_rule(r)]
    each = [node(r, "rules") for r in rules if not routing.is_kind_rule(r)]
    # Kind rules (contract 2.4) first: they are set in their source app and are the usual path. The
    # scored rules and the form that creates one are the advanced path, as on the web page.
    scored = [overview, {"id": "settings/routing/rules", "title": T("Advanced: scored rules" if kinds else "Each rule"),
                         "kind": "group", "children": each}]
    return ([{"id": "settings/routing/kind-rules", "title": T("Kind rules"), "kind": "group", "children": kinds}]
            if kinds else []) + scored


def rule_nodes(con, rid: str) -> list | None:
    """One rule's page, loaded when it opens, so what it offers is the rule's state now, as the
    web card's: Measure (Measure again, Retry) unless a measurement is running, Start copying only
    while Trying with a current measurement that qualifies, Stop unless Stopped. Each write names
    the rule's revision (and Start copying its measurement) in its path, so a sheet opened before
    the rule changed is refused and writes nothing, as the web's hidden revision is."""
    from . import jobs
    rs = routing.get_ruleset(con, rid)
    if not rs:
        return None
    base, path = f"settings/routing/rules/{rid}", f"routing/rulesets/{rid}"
    if routing.is_kind_rule(rs):
        return _kind_rule_nodes(rs, f"settings/routing/kind-rules/{rid}", path, jobs.latest(con, "backfill", rid))
    rev, m, job = rs["revision"], rs["readiness"] or {}, jobs.latest(con, "measure", rid)
    w = routing.wording(rs)
    cmds = []
    out = [{"id": f"{base}/readiness", "title": T("Readiness"), "kind": "facts", "read": path,
            "fields": [{"key": k, "label": T(w["would"] if k == "would_copy" else t)} for k, t in RULE_FACTS],
            "commands": cmds},
           {"id": f"{base}/preview", "title": T(w["goes"]), "kind": "resource",
            "list": f"{path}/preview"}]
    # No page holds only a button (hmkit blocks/settings.md): an action with no input is a command
    # on the facts it acts on.
    cmd = lambda name, label, p: cmds.append({"id": name, "label": T(label), "method": "POST", "path": p, "form": []})
    if not (job and job["state"] in jobs.ACTIVE):
        title = "Retry" if job and job["state"] in ("failed", "cancelled") else "Measure again" if m else "Measure"
        cmd("measure", title, f"{path}/measure/{rev}")
    if qualifies(rs):
        cmd("start", w["start"], f"{path}/start/{rev}/{m['job_id']}")
    if offers_backfill(rs, jobs.latest(con, "backfill", rid)):
        cmd("backfill", "Copy existing", f"{path}/backfill/{rev}")
    if rs["state"] != "Stopped":
        cmd("stop", "Stop", f"{path}/stop/{rev}")
    if not cmds:
        del out[0]["commands"]
    return out


def _kind_rule_nodes(rs: dict, base: str, path: str, backfill) -> list:
    """A kind rule's page: read-only facts titled by where it is set, what it would copy, and only
    Start copying (Trying), Stop or Start, and Copy existing (Live). Nothing to measure."""
    rev, state = rs["revision"], rs["state"]
    cmds = []
    out = [{"id": f"{base}/readiness", "title": T(f"Set in {rs['source']}"), "kind": "facts", "read": path,
            "fields": [{"key": k, "label": T(t)} for k, t in KIND_FACTS], "commands": cmds},
           {"id": f"{base}/preview", "title": T("Would copy"), "kind": "resource", "list": f"{path}/preview"}]
    def form(name, title):
        cmds.append({"id": name, "label": T(title), "method": "POST", "path": f"{path}/{name}/{rev}", "form": []})
    if state == "Trying":
        form("start", "Start copying")
    if offers_backfill(rs, backfill):
        form("backfill", "Copy existing")
    form("resume", "Start copying") if state == "Stopped" else form("stop", "Stop")
    return out


KIND_FACTS = (("state", "State"), ("kind", "Kind"), ("route", "Route"), ("would_copy", "Would copy"),
              ("backfill", "Copy existing"))

RULE_FACTS = (("state", "State"), ("readiness", "Readiness"), ("route", "Route"), ("threshold", "Threshold"),
              ("recall", "Recall"), ("would_copy", "Would copy"), ("measurement", "Measurement"),
              ("backfill", "Copy existing"))


def qualifies(rs: dict) -> bool:
    """The web card's offer of Start copying (pages._rule_card); routing.start_copying still checks."""
    m = rs["readiness"] or {}
    return bool(rs["ready"] and not m.get("stale") and rs["state"] == "Trying" and m.get("job_id"))


def offers_backfill(rs: dict, job) -> bool:
    """Copy existing on a Live copy rule that has none running (routing.request_backfill checks)."""
    from . import jobs
    return bool(rs["state"] == "Live" and rs["ready"] and not routing.is_label_rule(rs)
                and not (job and job["state"] in jobs.ACTIVE))


def backfill_text(job) -> str:
    """Copy existing's last run in words: its progress while it runs, else how it ended."""
    from . import jobs
    if not job:
        return "none yet"
    if job["state"] in jobs.ACTIVE:
        p = job["progress"] or {}
        n = f" ({p['completed']} of {p['total']})" if p.get("total") is not None else ""
        return f"{p.get('phase') or job['state']}{n}"
    r = job.get("result") or {}
    if job["state"] == "succeeded" and r:
        return (f"{r['copied']} copied, {r['had']} already there, {r['failed'] + r['skipped']} not copied"
                + (f", {r['unread']} not read yet" if r.get("unread") else ""))
    return job["state"] + (f": {job['error']}" if job.get("error") else "")


def rule_facts(con, rs: dict) -> dict:
    """`GET routing/rulesets/<id>`: the rule's page as text. Figures only from a current
    measurement; a job's words are HMC's own (jobs.Failure), never an app's body."""
    from . import jobs
    m = rs["readiness"] or {}
    current = bool(m) and routing.readiness_progress(rs) not in ("Not measured", "Check again")
    job = jobs.latest(con, "measure", rs["id"])
    if not job:
        measurement = "none yet"
    elif job["state"] in jobs.ACTIVE:
        p = job["progress"] or {}
        n = f" ({p['completed']} of {p['total']})" if p.get("total") is not None else ""
        measurement = f"{p.get('phase') or job['state']}{n}"
    else:
        measurement = job["state"] + (f": {job['error']}" if job.get("error") else "")
    if routing.is_kind_rule(rs):
        would = routing.kind_preview(con, rs)["count"] if rs["state"] == "Trying" else 0
        return {"backfill": backfill_text(jobs.latest(con, "backfill", rs["id"])), "state": rs["state"],
                "kind": rs["kind"], "route": routing.route_text(rs), "would_copy": f"{would} items" if would else ""}
    num = lambda v, f: f.format(v) if routing._finite(v) else ""
    return {"backfill": backfill_text(jobs.latest(con, "backfill", rs["id"])), "state": rs["state"], "readiness": routing.readiness_progress(rs),
            "route": routing.route_text(rs),
            "threshold": num(rs.get("threshold"), "{}") if current else "",
            "recall": num(m.get("recall"), "{:.1%}") if current else "",
            "would_copy": (f"{int(m.get('would_copy', 0))} of {int(m.get('source_count', 0))}"
                           if current and "would_copy" in m else ""),
            "measurement": measurement}


def rule_preview(con, rs: dict) -> list:
    """`GET routing/rulesets/<id>/preview`: at most PREVIEW_MAX items the current measurement
    would copy, as the web card's list; empty while the measurement is stale or missing."""
    view = next((v for v in routing.rule_views(con) if v["id"] == rs["id"]), None) or {}
    return [{"id": str(i), "title": p.get("label") or p.get("filename") or "Item",
             "facts": {"address": p.get("uri") or ""}}
            for i, p in enumerate((view.get("preview") or [])[:PREVIEW_MAX], 1)]


PREVIEW_MAX = 5


_OFFSITE_FORMS = {
    "s3": [_f("endpoint", "url", "Endpoint"), _f("bucket", "string", "Bucket"),
           _f("access_key_id", "string", "Access key ID"), _f("secret_access_key", "secret", "Secret access key")],
    "sftp": [_f("host", "string", "Host"), _f("port", "int", "Port", default=22), _f("user", "string", "User"),
             _f("path", "string", "Folder"), _f("known_hosts", "string", "Host key", help="A known_hosts line; empty trusts the first")],
    "mega": [_f("mega_user", "string", "MEGA email"), _f("mega_password", "secret", "MEGA password"),
             _f("mega_code", "string", "Two-factor code", help="Empty without two-factor")]}


def _zerobyte(con) -> str | None:
    """The registered app that is zerobyte, None while it is not installed."""
    return next((a["name"] for doc in catalogue.entries().values() for a in doc["apps"]
                 if (a.get("key") or {}).get("kind") == "zerobyte" and registry.get(con, a["name"])), None)


def _offsite(zb: str | None = None) -> list:
    """System › Off-site copies: what is connected decides which connect forms show. Local
    files only (offsite.connected), no zerobyte call: the schedules are their own `list`."""
    n = lambda leaf, title, kind, **k: {"id": f"system/offsite/{leaf}", "title": T(title), "kind": kind, **k}
    connected = [k for k in offsite.KINDS if offsite.connected(k)]
    # No page holds only a button: the Google Drive actions are commands on the targets they act on.
    commands = [{"id": "gdrive-client-remove", "label": T("Remove the Google client"), "method": "POST",
                 "path": "system/offsite/gdrive/client/delete", "form": [],
                 "confirm": {"word": "delete", "label": T("Type delete to remove the Google client")}}]
    if "gdrive" not in connected:
        commands += [{"id": "gdrive", "label": T("Connect Google Drive"), "method": "POST",
                      "path": "system/offsite/gdrive/connect", "form": []},
                     {"id": "gdrive-cancel", "label": T("Cancel the Drive approval"), "method": "POST",
                      "path": "system/offsite/gdrive/cancel", "form": []}]
    out = [n("state", "Off-site state", "facts", read="system/offsite",
             fields=[{"key": "mode", "label": T("Backup")}] + [{"key": k, "label": T(offsite.LABEL[k])} for k in offsite.KINDS]
             + [{"key": "device", "label": T("Drive approval")}, {"key": "sftp_public", "label": T("SFTP key to authorise")}]),
           n("targets", "Targets", "resource", list="system/offsite/targets", commands=commands, actions=[
               {"id": a, "label": T(t), "method": "POST", "path": f"system/offsite/targets/{{id}}/{a}", "form": [],
                "confirm": {"word": a, "label": T(f"Type {a}: {why}")}}
               for a, t, why in (("disconnect", "Disconnect", "copies there stop, the copy stays"),
                                 ("recreate", "Recreate", "zerobyte's repository row is made again"))])]
    # A copy runs after its schedule's backup; running one again is zerobyte's own Backup now, so
    # this is the way to its app page, whose admin link opens zerobyte (a link stays on HMC, 2.7).
    if zb:
        out.append(n("zerobyte", "zerobyte", "link", href=f"/_hmc/registry/{zb}"))
    if connected:
        out.append(n("schedules", "Schedules", "resource", list="system/offsite/schedules", actions=[
            {"id": "set", "label": T("Copy to"), "method": "PUT", "path": "system/offsite/schedules/{id}",
             "form": [_f(k, "bool", offsite.LABEL[k]) for k in connected]}]))
    out += [n("gdrive-client", "Google client", "form", submit={"method": "PUT", "path": "system/offsite/gdrive/client"},
              form=[_f("client_id", "string", "Client ID"), _f("client_secret", "secret", "Client secret")])]
    for k, fields in _OFFSITE_FORMS.items():
        if k not in connected:
            out.append(n(k, f"Connect {offsite.LABEL[k]}", "form",
                         submit={"method": "POST", "path": f"system/offsite/connect/{k}"},
                         form=fields + [_f("restic_password", "secret", "Restic password",
                                           help="Opens an existing repository; empty makes a new one")]))
    return out


def _exceptions() -> list[dict]:
    """System › Observability › Exceptions (HMC#681): the exceptions caught, each approved (kept to
    be filed) or dismissed, Scan now as a command, and the opt-in schedule with its caps."""
    from . import settings
    n = lambda leaf, title, kind, **k: {"id": f"system/{leaf}", "title": T(title), "kind": kind, **k}
    field = lambda key, typ, **k: _f(key.split(".", 1)[1], typ, settings.KEYS[key][3], help=settings.KEYS[key][4], **k)
    return [
        n("exceptions", "Exceptions", "resource", list="system/troubleshoot/reports",
          commands=[{"id": "run", "label": T("Scan now"), "method": "POST", "path": "system/troubleshoot/run",
                     "form": []}],
          actions=[{"id": a, "label": T(a.capitalize()), "method": "POST",
                    "path": f"system/troubleshoot/reports/{{id}}/{a}", "form": []} for a in ("approve", "dismiss")]),
        n("exceptions-schedule", "Exception scan schedule", "form", read="system/troubleshoot",
          submit={"method": "PUT", "path": "system/troubleshoot"},
          form=[field("troubleshoot.mode", "enum", choices=[c for c, _ in settings.CHOICES["troubleshoot.mode"]]),
                field("troubleshoot.every", "int"), field("troubleshoot.month_cap", "string"),
                field("troubleshoot.run_max", "int")])]


def _system(on: set, deployed: list | None = None, zb: str | None = None, is_demo: bool = False) -> dict:
    """System (1.22): every fold of the web System page, as nodes, in the page's captioned
    groups (`section`, HMC#616); a fold with no native screen is a `link` to it (web_link). The web page
    is drawn from this list (menuweb.menu_folds)."""
    n = lambda leaf, title, kind, **k: {"id": f"system/{leaf}", "title": T(title), "kind": kind, **k}
    caption = lambda key, nodes: [{**x, "section": L(key)} for x in nodes]
    return {"id": "system", "title": T("System"), "kind": "group", "children": [
        *caption("sys.running", [
        web_link("system", "version", "ver.page", "sys.running"),
        *([n("updates", "Updates", "resource", list="system/updates"),
           n("updates-auto", "Automatic updates", "form", read="system/updates/auto",
             submit={"method": "PUT", "path": "system/updates/auto"},
             form=[_f("window", "string", "Update window",
                      help="Local time, HH:MM-HH:MM. A minor or patch release goes on its own inside it; "
                           "a failed one is rolled back, and each outcome goes to the alarm chat")]
             + [_f(a, "bool", name, **({"help": "Other apps from here on: products other makers release"}
                                        if not hm and (i == 0 or deployed[i - 1][2]) else {}))
                for i, (a, name, hm) in enumerate(deployed or [])])] if "updates" in on else []),
        n("host", "Host", "group", children=_host()),
        *([n("offsite", "Off-site copies", "group", children=_offsite(zb))] if "backup" in on else []),
        *([{**n("demo", "", "group", children=_demo()), "title": L("demo.title")}] if is_demo else []),
        n("space", "Space", "group", children=_space()),
        n("house", "House checks", "resource", list="system/house",
          create={"submit": {"method": "POST", "path": "system/house/ask"},
                  "form": [_f("scope", "enum", "Ask the model for", choices=["all", "chosen"],
                              help="all: propose checks; chosen: pick the optimal set")]},
          commands=[{"id": "accept-chosen", "label": T("Accept the chosen checks"), "method": "POST",
                     "path": "system/house/accept-chosen", "form": []}],
          actions=[{"id": a, "label": T(a.capitalize()), "method": "POST", "path": f"system/house/{{id}}/{a}", "form": []}
                   for a in ("accept", "reject")]),
        *([n("monitoring", "Monitoring", "form", read="system/monitoring", submit={"method": "PUT", "path": "system/monitoring"},
             form=[_f("enrolled", "bool", "Monitor HMC with its dashboards")]),
           *_exceptions()] if "monitoring" in on else []),
        ]),
        *caption("sys.access", [
        n("cloudflare", "Cloudflare", "form", read="system/cloudflare", submit={"method": "PUT", "path": "system/cloudflare"},
          form=[_f("zone", "string", "Zone"), _f("token", "secret", "API token", help="Empty: check the kept one again")]),
        web_link("system", "certificate", "cert.title", "sys.access"),
        # the network map and each resource's subnet policy: a page of its own, lost from System
        # when the page became this tree (HMC#616) and reachable only by its address since
        {"id": "system/web-access", "title": L("wa.title"), "kind": "link", "href": "/_hmc/system/web-access"},
        n("policy", "Host policy", "form", read="system/policy", submit={"method": "PUT", "path": "system/policy"},
          form=[_f(k, "string", label, help=hint) for k, label, hint in pages.POLICY_FIELDS]
          + [_f("passphrase", "secret", "Host policy passphrase")]),
        n("recovery", "Recovery code", "form", read="system/recovery", submit={"method": "POST", "path": "system/recovery"},
          form=[_f("passphrase", "secret", "Your passphrase")], once="code",
          confirm={"word": "new", "label": T("Type new: the old recovery code stops working")}),
        n("policy-passphrase", "Host policy passphrase", "form", submit={"method": "POST", "path": "system/policy/passphrase"},
          form=[_f("passphrase", "secret", "Current passphrase"), _f("new_passphrase", "secret", "New passphrase")]),
        web_link("system", "tokens", "tok.title", "sys.access")
        ]),
        *caption("sys.devices", [
        # HMC#673: TVs in developer mode; HMC installs HMTv on them and pairs each as a screen
        n("tvs", "TVs", "resource", list="system/tvs",
          create={"submit": {"method": "POST", "path": "tvs"},
                  "form": [_f("name", "string", "Name"), _f("host", "string", "Address", help="The TV's IPv4 address"),
                           _f("passphrase", "secret", "Passphrase", help="Shown by the TV's Developer Mode app"),
                           _f("person", "string", "Whose screen", help="Empty: yours")]},
          actions=[{"id": "install", "label": T("Install HMTv"), "method": "POST", "path": "tvs/{id}/install", "form": []},
                   {"id": "remove", "label": T("Remove"), "method": "DELETE", "path": "tvs/{id}", "form": []}]),
        # hmradio#2: a page of its own, so a radio that is off never slows the System page down
        {"id": "system/radio", "title": L("radio.title"), "kind": "link", "href": "/_hmc/system/radio"},
        n("tv-package", "HMTv package", "form", read="tvs/package", submit={"method": "PUT", "path": "tvs/package"},
          form=[_f("file", "file", "Package (.ipk)")]),
        # contract 2.7 `link`: pages HMC serves itself that the web System page reaches by a row, where
        # a native client has no screen of its own; it opens them in its web view (HMC#616 phase 1)
        n("files", "File manager", "link", href="/_hmc/files")
        ]),
        *caption("sys.records", [
        n("audit", "Audit", "link", href="/_hmc/audit"),
        n("diag", "Diagnostic reports", "link", href="/_hmc/diag")
        ]),
        *caption("sys.advanced", [
        web_link("system", "operations", "sys.defaults", "sys.advanced"),
        n("modules", "Modules", "form", read="system/modules", submit={"method": "PUT", "path": "system/modules"},
          form=[_f(m, "bool", t, help=f"{what} {modules.installs(prods)}")
                for m, t, what, prods in modules.MODULES]),
        web_link("system", "loadtests", "task.loadtests", "sys.advanced"),
        n("declarations", "Declarations", "group", children=_declarations())
        ])]}


def _demo() -> list:
    """System › Demo, on a demo only (demo.py): what the last reset did, and its schedule."""
    n = lambda leaf, title, kind, **k: {"id": f"system/demo/{leaf}", "title": T(title), "kind": kind, **k}
    return [n("state", "State", "facts", read="system/demo",
              fields=[{"key": k, "label": T(t)} for k, t in (
                  ("kept_at", "Start state kept"), ("last_reset", "Last reset"), ("next_reset", "Next reset"),
                  ("waiting", "Waiting for the host"), ("error", "Last error"))],
              commands=[{"id": "keep", "label": T("Keep the current state as the start state"), "method": "POST",
                         "path": "system/demo/keep", "form": []},
                        {"id": "reset", "label": T("Reset now"), "method": "POST", "path": "system/demo/reset", "form": [],
                         "confirm": {"word": "reset", "label": T("Type reset: everything since the kept state is lost")}}]),
            n("schedule", "Schedule", "form", read="system/demo", submit={"method": "PUT", "path": "system/demo"},
              form=[_f("every", "enum", "Hours between resets", choices=[str(x) for x in demo.EVERY]),
                    _f("at", "string", "At", help="HH:MM, the household's time")])]


def _host() -> list:
    """System › Host (docs/architecture.md Part A): the web fold's state and buttons,
    on the ops API a ChatOps token also uses. Reboot and shut down ask for their word."""
    n = lambda leaf, title, kind, **k: {"id": f"system/host/{leaf}", "title": T(title), "kind": kind, **k}
    # No page holds only a button (hmkit blocks/settings.md): each action is a command on the state.
    commands = [{"id": a.replace("_", "-"), "label": T(label), "method": "POST", "path": f"ops/host/{a}", "form": [],
                 **({"confirm": {"word": a, "label": T(f"Type {a}: {why}")}} if why else {})}
                for a, (label, why) in host.ACTIONS.items()]
    commands.append({"id": "cancel", "label": T("Cancel the scheduled action"), "method": "POST",
                     "path": "ops/host/cancel", "form": []})
    return [n("state", "State", "facts", read="ops/host", commands=commands,
              fields=[{"key": k, "label": T(t)} for k, t in host.FIELDS])]


def _declarations() -> list:
    """System › Declarations (docs/architecture.md): the export, then plan and apply
    of a pasted document, the same routes as the web fold. Apply asks for the word `apply`."""
    n = lambda leaf, title, kind, **k: {"id": f"system/declarations/{leaf}", "title": T(title), "kind": kind, **k}
    doc = [_f("document", "lines", "Document", help="The JSON document, as exported")]
    return [n("export", "Export", "facts", read="declarations/facts",
              fields=[{"key": k, "label": T(t)} for k, t in (
                  ("settings", "Settings"), ("secrets", "Secrets set (names only)"), ("apps", "Apps"))]),
            n("plan", "Plan a document", "form", submit={"method": "POST", "path": "declarations/plan"}, form=doc),
            n("apply", "Apply a document", "form", submit={"method": "POST", "path": "declarations/apply"}, form=doc,
              confirm={"word": "apply", "label": T("Type apply: HMC writes the settings and starts the app work")})]


def _space() -> list:
    """System › Space (HMC#338): the disk and what could be freed. A safe class asks for the word
    `clean`; a manual one (never run by the schedule) for its own name, as the web fold does."""
    n = lambda leaf, title, kind, **k: {"id": f"system/space/{leaf}", "title": T(title), "kind": kind, **k}
    out = [n("state", "Disk and images", "facts", read="system/space",
             fields=[{"key": k, "label": T(t)} for k, t in (
                 ("measured", "Measured"), ("state", "State"), ("filesystems", "Filesystems"), ("images", "Image stores"),
                 ("apps", "Largest apps"), ("journal", "Journal"), ("last_cleanup", "Last cleanup"))],
             commands=[{"id": "measure", "label": T("Measure now"), "method": "POST", "path": "system/space/measure",
                        "form": []}]),
           n("cleanable", "Safe to clean", "resource", list="system/space/cleanable",
             actions=[{"id": "clean", "label": T("Clean"), "method": "POST", "path": "system/space/cleanable/{id}/clean",
                       "form": [], "confirm": {"word": "clean", "label": T("Type clean")}}])]
    for cls in space.MANUAL:
        out.append(n(cls.replace("_", "-"), f"Manual: {space.LABEL[cls].lower()}", "resource",
                     list=f"system/space/manual/{cls}",
                     actions=[{"id": "clean", "label": T("Clean"), "method": "POST",
                               "path": f"system/space/manual/{cls}/{{id}}/clean", "form": [],
                               "confirm": {"word": cls, "label": T(f"Type {cls}: {space.CONSEQUENCE[cls]}")}}]))
    out.append(n("settings", "Space settings", "settings", schema="system/space/settings/schema",
                 config="system/space/settings/config"))
    return out


def store(con) -> list:
    """The Apps catalogue (1.23): a group per tier (catalogue.TIERS, HMC#311), in each a group
    per product, its nodes loaded when it opens, because they list the product's versions from
    its registry (an agent call, one product at a time)."""
    return [{"id": f"apps/store/{key}", "title": T(title), "kind": "group",
             "children": [{"id": f"apps/store/{key}/{c['product']}", "title": T(c["title"]), "kind": "group",
                           "load": f"menu/catalogue/{c['product']}"} for c in rows]}
            for (key, title, _), rows in catalogue.sections(con)]


STORE_FACTS = (("state", "State"), ("summary", "What it is"), ("apps", "Apps"), ("cannot", "What HMC cannot promise"))


def product_nodes(con, product: str, who: str) -> list | None:
    """One product: what it is, and Install with a version per app (newest preselected) while
    it can be installed. None for a product not in the catalogue. No uninstall here: it is
    each app's Redeploy, deliberately."""
    hm = product in catalogue.NAMES         # an HM app (HMC#311): Install at its newest tag
    found = {c["product"]: c for c in (catalogue.hm_rows(con) if hm else catalogue.entry_rows(con))
             if hm or c["deploy"]}.get(product)
    if not found:
        return None
    base = f"apps/store/{found['tier']}/{product}"
    out = [{"id": f"{base}/about", "title": T("About"), "kind": "facts", "read": f"ops/catalogue/{product}",
            "fields": [{"key": k, "label": T(t)} for k, t in STORE_FACTS]}]
    if found["why"] is None:
        # HMC#670: an HM app installed already takes a further instance, under its own name
        form = ([{"key": "name", "type": "string", "label": "Instance name",
                  "help": f"Its address, /<name>/; for example {product}-anna"},
                 {"key": "display", "type": "string", "label": "Display name",
                  "help": f"Empty: the app's name and the instance's, for example {product.upper()} · Anna"}]
                if hm and found["installed"] else [] if hm else [
            {"key": v["app"], "type": "enum", "label": f"{v['app']} version", "choices": v["tags"],
             "default": v["default"], "help": f"{v['repo']}; the catalogue was tested with {v['pinned']}"}
            for v in catalogue.versions(product, who)])
        if not hm and any(a in offsite.restorable(con) for a in found["apps"]):
            form.append({"key": "restore", "type": "bool", "label": "Its data back from the opened copy",
                         "default": True})
        if hm or away.rows(con, product):
            out += _returning(con, base, product)
        title = f"Install another {found['title']}" if hm and found["installed"] else f"Install {found['title']}"
        out.append({"id": f"{base}/install", "title": T(title), "kind": "form",
                    "submit": {"method": "POST", "path": f"ops/catalogue/{product}/install"}, "form": form})
    return out


def _returning(con, base: str, product: str) -> list:
    """The product's apps a restored HMC knows and this host does not run (away.py): Install brings
    each back under its own name, with its data where an opened copy holds it."""
    waiting = [r["app"] for r in away.rows(con, product)]
    if not waiting:
        return []
    form = [{"key": "name", "type": "enum", "label": "App", "choices": waiting, "default": waiting[0]}]
    hm = product in catalogue.NAMES     # a third-party product's own Install brings its apps back
    if hm and any(a in offsite.restorable(con) for a in waiting):
        form.append({"key": "restore", "type": "bool", "label": "Its data back from the opened copy", "default": True})
    back = [{"id": f"{base}/back", "title": T("Bring back a restored app"), "kind": "form",
             "submit": {"method": "POST", "path": f"ops/catalogue/{product}/install"}, "form": form}]
    return (back if hm else []) + [
        {"id": f"{base}/forget", "title": T("Do not bring it back"), "kind": "form", "form": form[:1],
         "submit": {"method": "POST", "path": f"ops/catalogue/{product}/forget"}}]


def _backup(n) -> list:
    """Backup (1.24): an HM app, or a catalogue app HMC deployed (the web's adapter fold). Each
    form reads what is set, so a native client shows it before an edit."""
    return [n("backup", "Backup", "form", submit={"method": "PUT", "path": "registry/{app}/backup"},
              read="registry/{app}/backup", form=[{"key": "enrolled", "type": "bool", "label": "Back up this app"}]),
            n("backup-schedule", "Backup schedule", "form",
              submit={"method": "PUT", "path": "registry/{app}/backup/schedule"}, read="registry/{app}/backup/schedule",
              form=[{"key": "yaml", "type": "string", "label": "Schedule",
                     "help": "zerobyte's schedule as YAML: cron, retention"}]),
            n("backup-state", "Last backup", "facts", read="registry/{app}/backup/state",
              fields=[{"key": "cron", "label": T("Runs")}, {"key": "last", "label": T("Last copy")},
                      {"key": "next", "label": T("Next run")}],
              commands=[{"id": "run", "label": T("Back up now"), "method": "POST",
                         "path": "registry/{app}/backup/run"}])]


def _tag_field(con, app: str, who: str) -> dict:
    """Update's and Redeploy's tag as a choice of the tags the web's Update list offers (a
    phone had to type one out). A registry that does not answer leaves the typed field, so the
    form still works; an empty list is the same."""
    try:
        tags = ops.known_tags(con, app, who) if who else []
    except Exception:            # agent.Error, a registry that is down: the menu must still load
        tags = []
    if not tags:
        return {"key": "tag", "type": "string", "label": "Tag"}
    return {"key": "tag", "type": "enum", "label": "Tag", "choices": tags, "default": tags[0]}


def _run_commands(app: str, who: str) -> list:
    """What runs an app with nothing to fill in, commands of its status facts (hmkit#640): Roll
    back, and (HMC#391) Start while the unit is down, Stop while it is up (from the agent's cached
    read; the route refuses the other, so a sheet opened before the state changed writes nothing),
    Restart, the last two asking their word. HMC itself is not here: its entry is hmc_nodes."""
    cmd = lambda id_, label, **k: {"id": id_, "label": T(label), "method": "POST",
                                   "path": "ops/apps/{app}/" + id_, "poll": True, **k}
    out = [cmd("rollback", "Roll back")]
    if app == "hmc":
        return out
    try:
        unit = agent.read(who, "status", app).get("unit") if who else None
    except Exception:            # agent.Error: offer both, the route decides
        unit = None
    up = unit in ("active", "activating", "reloading")
    word = lambda w: {"word": w, "label": T(f"Type {w} to {w} {app}")}
    if not up:
        out.append(cmd("start", "Start"))
    if up or unit is None:
        out.append(cmd("stop", "Stop", confirm=word("stop")))
    return out + [cmd("restart", "Restart", confirm=word("restart"))]


def _control(n) -> list:
    """The rest of apps control: the last two hours, read when opened and never while the menu
    loads; limits read, edited and applied."""
    # contract 1.45: a series, drawn as lines; a missing sample is a gap, never 0
    return [n("status/metrics", "Last 2 hours", "series", read="ops/apps/{app}/metrics"),
            n("status/limits", "Limits", "form", read="ops/apps/{app}/limits",
              submit={"method": "PUT", "path": "ops/apps/{app}/limits"},
              form=[{"key": k, "type": "string", "label": label, "help": appcontrol.LIMITS_HELP[k]
                     + " Apply redeploys the running tag with them."}
                    for k, label in (("memory", "Memory limit"), ("cpu", "CPU limit"))], poll=True)]


# HMC's sections of every app's page, in this order (docs/architecture.md): one flat list for every
# app, web (apppage.py) and native, so an item has one obvious place. The
# app's own nodes follow as a second card captioned with its name (contract 2.9 `section`,
# operator 2026-12-12), one level up instead of behind an "App specifics" row.
# contract 2.12: the `plugins` section holds HMC's Secrets and Keys only; an app's plugins (its
# `place: plugins` nodes, and the Plugin settings of an app that declares a secret) are the
# app's, drawn in a Plugins card before its own. The section id stays, so search links keep working.
SECTIONS = (("status", "Status and update"), ("deployment", "Deployment settings"), ("plugins", "Secrets"),
            ("web", "Web access"), ("backup", "Backup"), ("observability", "Observability"), ("redeploy", "Redeploy"))
HMC_SECTION = "Run by HMC"
PLUGINS_SECTION = "Plugins"
# A flat leaf's section and its new leaf; one absent here is one of the app's own nodes.
MOVES = {"deployment": "deployment/settings", "trust": "deployment/trust", "repository": "deployment/repository",
         "secrets": "plugins/secrets", "keys": "plugins/keys", "public-name": "app/public-name",
         "router": "web/router", "backup": "backup/on", "backup-schedule": "backup/schedule",
         "backup-state": "backup/state", "monitoring": "observability/monitoring", "logs": "observability/logs",
         "status/metrics": "observability/metrics", "settings": "app/settings"}


def sections(base: str, flat: list, name: str) -> list:
    """The flat node list an app entry builds, as HMC's section groups (empty ones left out)
    and then the app's own nodes, each captioned (`section`) so a client draws two cards. A node
    already under a section's id (`status/…`, an app's `plugins/menu/…`) stays where it is; the
    status group's own children are spread so metrics can move to Observability. The app's own
    nodes keep their `app/…` ids, which search links to."""
    def moved(n, leaf):
        new = f"{base}/{leaf}"
        out = {**n, "id": new}
        if "children" in n:
            out["children"] = [moved(c, leaf + c["id"][len(n["id"]):]) for c in n["children"]]
        return out
    nodes = []
    for n in flat:
        if n["id"] == f"{base}/status":
            nodes += n.get("children", [])
        else:
            nodes.append(n)
    found = {s: [] for s, _ in SECTIONS + (("app", ""),)}
    for n in nodes:
        leaf = n["id"][len(base) + 1:]
        if leaf in MOVES:
            n, leaf = moved(n, MOVES[leaf]), MOVES[leaf]
        head = leaf.partition("/")[0]
        if head not in found:
            n, head = moved(n, "app/" + leaf), "app"
        if leaf.startswith("plugins/menu/") or leaf == "plugins/configuration":
            head = "own-plugins"
        found.setdefault(head, []).append(n)
    # contract 2.27: the app's status facts are drawn in HMC's, its children (2.10): one card
    facts = next((n for n in found["status"] if n["id"] == f"{base}/status/facts"), None)
    own = [n for n in found["status"] if n["id"].startswith(f"{base}/status/menu/") and n.get("kind") == "facts"]
    if facts and own:
        found["status"] = [{**n, "children": n.get("children", []) + own} if n is facts else n
                           for n in found["status"] if n not in own]

    def section(s, title):
        # A lone node of the section's own name is the section itself: a group for it is a tap for nothing
        if [n["id"] for n in found[s]] in ([f"{base}/plugins/secrets"], [f"{base}/deployment/settings"],
                                           [f"{base}/redeploy"]):
            return {**found[s][0], "section": T(HMC_SECTION)}
        return {"id": f"{base}/{s}", "title": T(title), "kind": "group", "section": T(HMC_SECTION), "children": found[s]}
    return ([section(s, title) for s, title in SECTIONS if found[s]]
            + [{**n, "section": T(PLUGINS_SECTION)} for n in found.get("own-plugins", [])]
            + [{**n, "section": T(name)} for n in found["app"]])


def app_nodes(con, app: str, who: str = "") -> list | None:
    """One app's nodes, or None for an app HMC neither knows nor runs. *HM* nodes need an
    installed (or pending) app, *run* nodes an app HMC deployed (a manifest in app_ops)."""
    row = registry.get(con, app)
    hm = bool(row) and row["state"] != "adapter"
    run = ops.settings(con, app)["manifest"] is not None
    if not hm and not run and not row:
        return None
    base = ("apps/hm/" if hm else "apps/catalogue/") + app
    n = lambda leaf, title, kind, **k: {"id": f"{base}/{leaf}", "title": T(title), "kind": kind, **k}
    out = []
    tag = _tag_field(con, app, who) if run else None
    if run:
        out.append(n("status", "Status", "group", children=[
            n("status/facts", "Status", "facts", read="ops/apps/{app}", commands=_run_commands(app, who),
              fields=[{"key": "tag", "label": T("Version")}, {"key": "version", "label": T("App version")},
                      {"key": "state", "label": T("State")}, {"key": "image", "label": T("Image")},
                      {"key": "limits", "label": T("Limits")}, {"key": "last_op", "label": T("Last operation")}]),
            n("status/update", "Update", "form", submit={"method": "POST", "path": "ops/apps/{app}/update"},
              form=[{**tag, "help": "The same tag applies saved deployment settings"}]
              + ([{"key": "unsaved", "type": "bool", "label": T("The app is down: update without a snapshot"),
                   "default": False}] if ops.backup_down(ops.history(con, app, 1)) else []),
              poll=True)] + (_control(n) if app != "hmc" else [])))
    if hm:
        out.append(n("public-name", "Public name", "form", submit={"method": "PATCH", "path": "registry/{app}"},
                     read="registry/{app}/public-name", form=[{"key": "label", "type": "string", "label": "Name", "help": "Empty: the app's own name"}]))
        items = appstate.declared(json.loads(row["contract"])) if row["state"] == "enrolled" else None
        for place, title in (("plugins", "Plugin settings"), ("app", "Settings")):
            if appstate.placed(items or [], place):
                q = f"?place={place}"
                out.append(n(f"{place}/configuration", title, "settings", schema="registry/{app}/settings/schema" + q,
                             config="registry/{app}/settings/config" + q))
        if persons.declared(row):
            # contract 2.8: the people the app found, decided on HMC's page (it alone makes a household
            # person); `sub` is how many wait for that decision
            out.append(n("people", "Persons", "link", href=f"/_hmc/apps/{app}/people", sub="registry/{app}/people/count"))
    if run and app != "hmc":
        out.append(n("secrets", "Secrets", "resource", list="ops/apps/{app}/secrets",
                     create={"submit": {"method": "POST", "path": "ops/apps/{app}/secrets"}, "poll": True,
                             "form": [{"key": "name", "type": "string", "label": "Name",
                                       "help": "A new NAME_IN_CAPITALS, the environment variable the app reads"},
                                      {"key": "value", "type": "secret", "label": "Value",
                                       "help": "Empty: HMC generates one; Reveal shows it"}]},
                     actions=[{"id": "set", "label": T("Replace value"), "method": "PUT",
                               "path": "ops/apps/{app}/secrets/{id}",
                               "form": [{"key": "value", "type": "secret", "label": "New value"}], "poll": True},
                              {"id": "delete", "label": T("Delete"), "method": "POST",
                               "path": "ops/apps/{app}/secrets/{id}/delete", "form": [], "poll": True,
                               "confirm": {"word": "delete", "label": T("Type delete to remove this secret")}},
                              {"id": "reveal", "label": T("Reveal"), "method": "POST",
                               "path": "ops/apps/{app}/secrets/{id}/reveal",
                               "form": [{"key": "passphrase", "type": "secret", "label": "Your passphrase"},
                                        {"key": "reason", "type": "string", "label": "Reason",
                                         "help": "8 to 200 characters; audited and sent to the Alarm chat"}],
                               "once": "value"}]))
        out.append(n("deployment", "Deployment settings", "settings", schema="ops/apps/{app}/deployment/schema",
                     config="ops/apps/{app}/deployment/config"))
    if hm:
        for leaf, title in (("router", "Traefik router"), ("trust", "Trust configuration")):
            out.append(n(leaf, title, "facts", read=f"registry/{{app}}/{leaf}",
                         fields=[{"key": "text", "label": T(title)}]))
    on = modules.on(con)
    if (hm or (row and run)) and "backup" in on:
        out += _backup(n)
    if hm and "monitoring" in on:
        out.append(n("monitoring", "Monitoring", "form", submit={"method": "PUT", "path": "registry/{app}/monitoring"},
                     read="registry/{app}/monitoring",
                     form=[{"key": "enrolled", "type": "bool", "label": "Monitor this app"}]))
    found = catalogue.entry_of(app) if run and not hm else None
    if found and (found[1].get("admin") or found[1].get("key")):
        out.append(n("keys", "Keys", "group", children=[
            n("keys/state", "Held", "facts", read="ops/apps/{app}/keys",
              fields=[{"key": "admin", "label": T("Admin secret")}, {"key": "key", "label": T("Key")}])]
            + ([n("keys/create", "Create key", "form", submit={"method": "POST", "path": "ops/apps/{app}/key"},
                  form=[], poll=True)] if found[1].get("key") else [])))
    if run and app != "hmc" and setup.entry(app):
        # The product's own settings (HMC#301, contract 1.36): the script runs in a one-off
        # container, so reading them is a load of their own, never part of this list.
        out.append(n("settings", "Settings", "group", load="menu/apps/{app}/settings"))
    if run:
        out.append(n("logs", "Logs", "log", read="ops/apps/{app}/logs"))
    if run and app != "hmc":
        out.append(n("redeploy", "Redeploy", "form", submit={"method": "POST", "path": "ops/apps/{app}/reinstall"},
                     form=[tag,
                           {"key": "keep_data", "type": "bool", "label": "Keep the data", "default": True}],
                     poll=True, confirm={"word": app, "label": T(f"Type {app} to redeploy it")}))
    return out


# HMC#472: HMC's own entry has every leaf a catalogue app has, so its limits are where every
# other app's are. Where one cannot apply to HMC the node is still there, a fact saying why and
# where it lives instead; tests/test_menu.py::test_hmc_parity holds the two lists together.
HMC_WHY = {
    "stop": "HMC cannot stop itself and still serve this menu. On the host, as the hmc user: systemctl --user stop hmc.service.",
    "rollback": "HMC rolls itself back: an update or a limits change that is not healthy in 90 s puts the previous one back.",
    "secrets": "HMC's secrets key and tunnel token are in its hmc.yaml, written by hmc-install; never shown here.",
    "redeploy": "An update is HMC's redeploy. A broken install is repaired on the host with hmc-install.",
}


def hmc_nodes(who: str = "") -> list:
    """HMC's own app entry (HMC#472). The update, limits and restart go through the agent
    (hmc_update, hmc_limits, host.schedule restart_hmc): HMC's manifest is the installer's
    hmc.yaml, not an app_ops row, and only the agent can restart HMC and watch it come back."""
    base = "apps/hmc"
    n = lambda leaf, title, kind, **k: {"id": f"{base}/{leaf}", "title": T(title), "kind": kind, **k}
    why = lambda leaf, title: n(leaf, title, "facts", read="system/hmc",
                                fields=[{"key": "why_" + leaf, "label": T(title)}])
    try:
        from . import selfupdate
        newer = selfupdate.newer(agent.read(who, "hmc_status").get("tags") or []) if who else []
    except Exception:            # agent.Error: the typed field, the route decides
        newer = []
    tag = ({"key": "tag", "type": "enum", "label": "Tag", "choices": newer, "default": newer[0]} if newer
           else {"key": "tag", "type": "string", "label": "Tag"})
    return [
        n("status", "Status", "group", children=[
            n("status/facts", "Status", "facts", read="system/hmc",
              fields=[{"key": k, "label": T(label)} for k, label in (
                  ("version", "Version"), ("image", "Image"), ("limits", "Limits"),
                  ("agent", "Agent version"), ("last_op", "Last operation"),
                  ("why_rollback", "Roll back"), ("why_stop", "Stop"))],
              # as System > Host's Restart HMC: no word, the agent waits 5 s
              commands=[{"id": "restart", "label": T("Restart"), "method": "POST", "path": "ops/host/restart_hmc"}]),
            n("status/update", "Update", "form", submit={"method": "POST", "path": "system/update"},
              form=[{**tag, "help": "Not healthy in 90 s: the agent puts the running version back"}]),
            n("status/metrics", "Last 2 hours", "series", read="ops/apps/hmc/metrics"),
            n("status/limits", "Limits", "form", read="ops/apps/hmc/limits",
              submit={"method": "PUT", "path": "ops/apps/hmc/limits"},
              form=[{"key": k, "type": "string", "label": label, "help": appcontrol.LIMITS_HELP[k]
                     + " Apply restarts HMC with them; not healthy in 90 s, the previous ones come back."}
                    for k, label in (("memory", "Memory limit"), ("cpu", "CPU limit"))])]),
        why("secrets", "Secrets"),
        n("deployment", "Deployment settings", "facts", read="system/hmc",
          fields=[{"key": k, "label": T(label)} for k, label in (
              ("repository", "Image repository"), ("limits", "Limits"), ("health", "Checks after a change"),
              ("why_deployment", "Where the rest lives"))]),
        n("repository", "Image repository", "form", read="system/hmc",
          submit={"method": "POST", "path": "system/repository"},
          form=[{"key": "repository", "type": "string", "label": "Image repository",
                 "help": "Where HMC and the App Store's HM apps come from, host/path without a tag. HMC restarts "
                         "at the same version; not healthy in 90 s, the previous image comes back. A new "
                         "address must be in the agent's Registries first."}]),
        n("logs", "Logs", "log", read="ops/apps/hmc/logs"),
        why("redeploy", "Redeploy"),
    ]


def setup_nodes(con, app: str, who: str) -> list | None:
    """A catalogue app's Settings (HMC#301, contract 1.36), the form its setup script describes
    (app/setup.py), as the web Settings fold shows it: a `list` is a resource whose item action
    is the field's remove op, an `action` a one-input form, and every saved field (`choices`
    a `set`, `toggle` a `bool`, `lines` a `lines`, `secret` a `secret`) one form that saves
    them together, because the script replaces them all at once. None for an app HMC does not
    run or that has no setup; raises setup.Failed when the script cannot be asked (the route
    answers 502, as the other lazy reads do). Field names are in the paths, never `{id}`: a
    menu path may name only {app}, and {id} only an item action's."""
    if app == "hmc" or ops.settings(con, app)["manifest"] is None or not setup.entry(app):
        return None
    row = registry.get(con, app)
    base = ("apps/hm/" if row and row["state"] != "adapter" else "apps/catalogue/") + app + "/app/settings"
    api = f"ops/apps/{{app}}/setup"
    out, form = [], []
    for f in setup.read(who, app):
        name, label, k = f["name"], f["label"], f["kind"]
        hint = {"help": f["hint"]} if f.get("hint") else {}
        if k == "list":
            out.append({"id": f"{base}/{name}", "title": T(label), "kind": "resource", "list": f"{api}/{name}",
                        "actions": [{"id": "remove", "label": T("Remove"), "method": "POST",
                                     "path": f"{api}/{name}/{{id}}", "form": []}]})
        elif k == "action":
            out.append({"id": f"{base}/{name}", "title": T(label), "kind": "form",
                        "submit": {"method": "POST", "path": f"{api}/{name}"},
                        "form": [_f("value", "string", f["input"], **hint)]})
        elif k == "choices":
            ids = setup.option_ids(f)
            if ids:      # a set with nothing to pick is not a form input (contract 1.36)
                labels = {o[0]: o[1] for o in reversed(f["options"])}
                form.append(_f(name, "set", label, choices=ids, choices_labels=labels,
                               default=[i for i in ids if i in f["value"]], **hint))
        elif k == "toggle":
            form.append(_f(name, "bool", label, default=f["value"], **hint))
        elif k == "lines":
            form.append(_f(name, "lines", label, max=setup.LINES_MAX, default=setup.line_list(f["value"]), **hint))
        else:
            # never the key: only whether one is held, and that an empty field keeps it
            form.append(_f(name, "secret", label, help=" ".join(filter(None, (
                f.get("hint"), "Set; leave empty to keep it." if f["set"] else "Not set.")))))
    if form:
        out.append({"id": f"{base}/options", "title": T("Options (saving restarts the app)"), "kind": "form",
                    "submit": {"method": "POST", "path": api}, "form": form})
    return out
