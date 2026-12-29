"""The apps page of the first setup (S8 Part C2, docs/architecture.md): our own apps, deployed
from the registry on a host that has no hm repository.

**Where an app's manifest comes from.** The image: contract 1.4 §9 puts the app's half of a
deploy manifest in the OCI label `hm.deploy`. The agent pulls the chosen tag into the apps
user's store (where it will run) and returns the label unparsed; this module validates it with
the vendored hmkit reader (`deploy_errors`, the same one the app's CI ran) and adds the house's
half: image, host port, the four trust variables, `{base}`/`{origin}`/`{host}`. A label that adds
a house key is refused by the reader, so an image cannot ask for rootful, host network or a
trust anchor of its own.

**The catalogue is a fixed list**, siblings of HMC's own repository: what we publish, not what a
registry happens to hold. An app already in the registry or with a manifest here is not offered:
its updates are the Operations page's.

**Install** = `ops.deploy` (its own operation row, health, no rollback) then `registry.enroll`
at the new upstream, then the router, then admin access for the person who chose it. One
thread installs the chosen apps in order: the agent answers one request at a time.
"""
from __future__ import annotations

import copy
import ipaddress
import json
import platform
import secrets as _secrets
import socket
import sys
import threading
import urllib.parse

import re

import yaml

from . import access, agent, away, central, cloudflare, config, db, iconset, keys, offsite, oidc, ops, overrides, registry
from . import settings as hmcset, updates

NAMES = ("hmtrip", "hmtree", "hmbi", "hmedia", "hmchatops", "hmfin", "hmarchivist", "hmnews", "hmcards", "hmgames")
# one line each for the catalogue's HM apps section (HMC#311); the image carries no summary
SUMMARY = {"hmtrip": "Travel documents: a pile of files in, a timeline, map and printable kit out.",
           "hmtree": "The family tree.",
           "hmbi": "Family daily planning: calendar, timeline, school view and reminders.",
           "hmedia": "A private media archive: pictures the household keeps, searchable.",
           "hmchatops": "Run the house from Telegram: status, apps, alerts and agent sessions.",
           "hmfin": "Household budget: statements in, the month planned and projected, no sorting.",
           "hmarchivist": "The document archive: every paper named and filed into one folder tree.",
           "hmnews": "News read in full from many feeds, grouped into topics with one digest each.",
           "hmcards": "Trading cards: a photo in; the card, its value and a description out.",
           "hmgames": "Tiny games on a home screen of tiles: open one and play."}
LABEL = "hm.deploy"
PORTS = range(8200, 8300)      # host ports HMC hands out; below are the house's own


def _reader():
    """The vendored hmkit `hmcontract` (deploy_errors). Imported on use: the kit's tools
    directory is not a package."""
    path = str(config.KIT / "tools")
    if path not in sys.path:
        sys.path.insert(0, path)
    import hmcontract
    return hmcontract


def taken(con) -> set[str]:
    """Names that exist here already, enrolled or only deployed."""
    names = {r["app"] for r in registry.all_apps(con)}
    names |= {r["app"] for r in con.execute("SELECT app FROM app_ops WHERE manifest IS NOT NULL")}
    return names


def offer(con, who: str) -> tuple[list[dict], str | None]:
    """The page's rows: [{name, repo, tag, error}] for apps not here yet; or an error for
    the whole page (agent down, HMC not from a registry)."""
    left = [n for n in NAMES if n not in taken(con)]
    if not left:
        return [], None
    try:
        out = agent.read(who, "catalogue", names=left)
    except agent.Error as e:
        return [], str(e)
    rows = []
    for n in left:
        r = out["apps"].get(n) or {}
        rows.append({"name": n, "repo": r.get("repo", ""), "tag": (r.get("tags") or [None])[0],
                     "error": _why(r)})
    return rows, None


def _why(row: dict) -> str | None:
    """A row's reason in words. The registry says "name unknown" for a repository with no
    package yet; podman's whole sentence reached the page as the reason (homesrv, 2026-10-07)."""
    err = row.get("error")
    if err and "name unknown" in err:
        return "not published yet"
    if err and "unauthorized" in err:
        return "the registry refuses the apps user's credential"
    if err:
        return err
    return None if row.get("tags") else "not published yet"


def label(who: str, image: str) -> dict:
    """The image's label, parsed and checked. Raises ValueError with the reason."""
    from . import images
    return _parsed(image, images.read(who, image).get("label"))


def _parsed(image: str, raw: str | None) -> dict:
    if not raw:
        raise ValueError(f"{image} carries no {LABEL} label (contract 1.4 §9)")
    try:
        doc = json.loads(raw)
    except ValueError:
        raise ValueError(f"{image}: the {LABEL} label is not JSON")
    errs = _reader().deploy_errors(doc)
    if errs:
        raise ValueError(f"{image}: " + "; ".join(errs[:3]))
    return doc


def declared_secrets(app: str, image: str | None) -> list:
    """The label's `secrets`, for the app page's fields of the ones not set yet, from what HMC
    keeps (images.py). A label not known yet is read behind the page, which has no fields until
    then."""
    from . import images
    if not images.labelled(app, image or ""):
        return []
    row = images.known(image)
    if not row:
        images.soon(image)
        return []
    try:
        out = _parsed(image, row["label"]).get("secrets")
    except ValueError:
        return []
    return out if isinstance(out, list) else []


def needs(doc: dict) -> list[dict]:
    """The secrets a person must type: neither generated nor optional."""
    return [s for s in doc.get("secrets", []) if not s.get("generate") and not s.get("optional")]


def free_port(con, first: int | None = None) -> int:
    """The first port no app of HMC's has and nothing on the host answers on: after HMC's own data
    was restored to an earlier day, an app installed since runs on unknown to HMC. `first`: the port
    the app had on the host it is restored from, taken again when it is free."""
    used = set()
    for (m,) in con.execute("SELECT manifest FROM app_ops WHERE manifest IS NOT NULL"):
        used |= {p.get("host") for p in (json.loads(m).get("ports") or [])}
    for r in registry.all_apps(con):
        used.add(urllib.parse.urlsplit(r["upstream"] or "").port)
    for p in ([first] if first in PORTS else []) + list(PORTS):
        if p not in used and not port_answers(hmcset.get("ops.upstream"), p):
            return p
    raise ValueError(f"no free host port in {PORTS.start}-{PORTS.stop - 1}")


def _subst(text: str, app: str) -> str:
    return (text.replace("{base}", f"/{app}").replace("{origin}", config.ORIGIN)
            .replace("{host}", urllib.parse.urlsplit(config.ORIGIN).hostname or ""))


def manifest(doc: dict, app: str, image: str, host_port: int, jwks: dict, display: str | None = None) -> dict:
    """The agent manifest: the label's half, then the house's. The trust variables are
    written last, so nothing in the image can shadow them (deploy_errors refuses it too).
    `display` (contract 2.23): the install's display name, `<PREFIX>_DISPLAY_NAME`."""
    env = {k: _subst(v, app) for k, v in (doc.get("env") or {}).items()}
    prefix = doc.get("env_prefix") or doc["name"].upper()
    env.update({f"{prefix}_HMC_JWKS": json.dumps(jwks, separators=(",", ":")),
                f"{prefix}_HMC_AUD": config.ORIGIN,
                f"{prefix}_MANAGED_BY": registry.GOVERNOR,
                f"{prefix}_BASE_PATH": f"/{app}"})
    if display:
        env[f"{prefix}_DISPLAY_NAME"] = display
    m = {"image": image, "ports": [{"container": doc["port"], "host": host_port}], "env": env,
         "secrets": [], "volumes": [dict(v) for v in doc["volumes"]]}
    for k in ("readonly_root", "tmpfs", "limits", "capabilities", "run_as", "sidecars"):
        if k in doc:
            m[k] = doc[k]
    if "probe" in doc:
        m["probe"] = {**doc["probe"], "exec": [_subst(a, app) for a in doc["probe"]["exec"]]}
    if "postgres" in doc:
        m["resources"] = {"postgres": {"version": doc["postgres"]}}
    # `_HMC_AUD` is HMC's origin, and an HM app may call it there (HMChatOps' ops API client,
    # when no other address is set). In a bridge pod that name is the host's LAN address,
    # which is pasta's own, so it reached nothing (2026-11-08): resolve it to the host.
    # An IP or `localhost` origin is reached as it is, and the agent takes only DNS names.
    h = urllib.parse.urlsplit(config.ORIGIN).hostname or ""
    if "." in h and not h.replace(".", "").isdigit():
        m["host_names"] = [h]
    from . import appstate           # contract 1.65: the app key slot
    return appstate.with_key(m)


def secret_values(doc: dict, given: dict) -> dict:
    """Generated ones made here, typed ones taken, optional empty ones left out. Raises
    ValueError naming a required one that is missing."""
    out = {}
    for s in doc.get("secrets", []):
        v = (given.get(s["name"]) or "").strip()
        if s.get("generate") and not v:
            v = _secrets.token_urlsafe(32)
        if not v and not s.get("optional"):
            raise ValueError(f"{s['name']} is required")
        if v:
            out[s["name"]] = v
    return out


# An instance (HMC#670): one HM product installed again under its own name, a deployment of its
# own (data, uid, Secrets, port, route, backup, access). The name follows an app name's rules.
_INSTANCE = registry.APP_NAME     # an instance is an app: no "-", which ops pages, uids and pods refuse


def product_of(row) -> str:
    """The product an installed app is an instance of; an app from before instances is its own."""
    return row["product"] or row["app"]


def instances(con, product: str) -> list[str]:
    """Every installed app of the product, the product's own name first."""
    names = [r["app"] for r in registry.all_apps(con) if product_of(r) == product]
    return sorted(names, key=lambda n: (n != product, n))


def instance_errors(con, product: str, name: str) -> list[str]:
    """Why `name` cannot be a new instance of the HM product; empty when it can."""
    if product not in NAMES:
        return [f"{product}: instances are for HM apps"]
    if not _INSTANCE.match(name or ""):
        return [f"{name!r}: a name is 2 to 24 of a-z and 0-9, starting with a letter"]
    others = {a["name"] for doc in entries().values() for a in doc["apps"]} | set(NAMES) - {product}
    if name in registry.RESERVED or name in others:
        return [f"{name}: reserved for another app"]
    if name in taken(con):
        return [f"{name}: already here"]
    was = away.get(con, name)
    if was and was["product"] != product:
        return [f"{name}: a restored {was['product']} waits for this name"]
    return []


def display_env(con, app: str) -> None:
    """A rename reaches the app (contract 2.23): the stored manifest's `<PREFIX>_DISPLAY_NAME`
    follows the registry's name, applied at the app's next update or restart. Only an app whose
    manifest already carries the variable, so an app installed before 2.23 is left alone."""
    m = ops.settings(con, app)["manifest"]
    row = registry.get(con, app)
    if not m or not row:
        return
    env = m.get("env") or {}
    key = next((k for k in env if k.endswith("_DISPLAY_NAME")), None)
    if key and env[key] != row["name"]:
        ops.save_settings(con, app, manifest={**m, "env": {**env, key: row["name"]}})


def default_display(title: str, product: str, name: str) -> str | None:
    """The display name an instance gets when none is typed: the product's title plus a short
    label from its name (operator, HMC#670: free text, defaulting to this). None for the product's
    own name, which keeps the contract's."""
    if name == product:
        return None
    label = name[len(product):] if name.startswith(product) else name
    return f"{title} · {label.title()}"


def _picks(apps: list[str]) -> dict:
    """Of these apps, those with a snapshot in an opened copy (offsite.restorable)."""
    con = db.connect()
    try:
        found = offsite.restorable(con)
    finally:
        con.close()
    return {a: found[a] for a in apps if a in found}


def install_one(name: str, given: dict, who: str, jwks: dict, issue, app: str | None = None,
                display: str | None = None, restore: bool = False) -> str:
    """Label -> deploy -> enroll -> route -> admin access. Returns a line for the result.
    `name` is the product; `app` the instance's name, the product's own when not given.
    `restore` puts its data back from an opened copy before its first start, and an app a
    restored HMC knows (away.py) gets its own settings and display name back either way."""
    product, app = name, app or name
    con = db.connect()
    try:
        if app in taken(con):
            return f"{app}: already here, not deployed again"
        was = away.get(con, app)
    finally:
        con.close()
    name = app
    try:
        out = agent.read(who, "catalogue", names=[product])["apps"][product]
        if not out.get("tags"):
            raise ValueError(_why(out) or "not published yet")
        image = f"{out['repo']}:{out['tags'][0]}"
        doc = label(who, image)  # the product's image; `app` is the instance's name everywhere below
        picks = _picks([app]) if restore else {}
        if restore and not picks:
            raise ValueError("no opened copy holds a snapshot of its data")
        con = db.connect()
        try:
            port = free_port(con, was and was["port"])
        finally:
            con.close()
        con = db.connect()
        try:
            own = registry.get(con, product) if app != product else None
        finally:
            con.close()
        # the name the install shows (contract 2.23): typed, or the product's title plus a label
        shown = ((display or "").strip() or (was and away.shown(was))
                 or (default_display(own["name"], product, app) if own else None))
        base = manifest(doc, app, image, port, jwks, shown)
        values = secret_values(doc, given)
        base["secrets"] = sorted(values)
        m = away.apply(was, base) if was else base
        seed = None
        if picks:
            con = db.connect()
            try:
                seed = offsite.restore_into(con, app, picks[app], who)
            finally:
                con.close()
    except (agent.Error, ValueError, offsite.Error) as e:
        op = ops._start(name, "deploy", who, None, None)
        ops._set(op, "failed", f"first setup: {e}")
        return f"{name}: not deployed: {e}"
    con = db.connect()
    try:
        ops.save_settings(con, app, health_path=f"/{app}{doc['health']}")
    finally:
        con.close()
    op = ops.deploy(app, m, values, who, baseline=base, seed=seed)
    con = db.connect()
    try:
        state = con.execute("SELECT state FROM ops WHERE id=?", (op,)).fetchone()["state"]
        if state != "ok":
            return f"{app}: deploy {state}, see Operations"
        upstream = f"http://{hmcset.get('ops.upstream')}:{port}/{app}/"
        ok, report = registry.enroll(con, who, app, upstream)
        if not ok:
            return f"{app}: deployed, not installed: {report.get('error', 'gate failed')}"
        con.execute("UPDATE apps SET product=? WHERE app=?", (product, app))
        away.back(con, app)
        row = registry.get(con, app)
        shown = shown or default_display(row["name"], product, app)
        if shown:
            registry.rename(con, who, app, shown)
            row = registry.get(con, app)
    finally:
        con.close()
    try:
        note = ops.route(app, who, m)
    except (agent.Error, ops.RouteError) as e:
        note = f"router failed: {e}"
    problem = None
    con = db.connect()
    try:
        if row["state"] == "enrolled":
            # The installer is the app's first admin (spec §7: no grant, no app). The app keeps no
            # accounts since 2.0, so this is HMC's row alone and nothing is sent to the app.
            person = installer(con, who)
            problem = access.set_level(con, who, row, person, "admin") if person else None
            from . import instreq
            asked = instreq.asker(con, app)    # HMC#670: installed from a person's request
            if asked and asked != person:
                problem = access.set_level(con, who, row, asked, "admin") or problem
            central.hold_household(con, who, app)     # docs/architecture.md
    finally:
        con.close()
    return (f"{app}: deployed and {row['state']}; {note}"
            + ("; data back from the copy" if seed else "")
            + (f"; access: {problem}" if problem else ""))

_running = threading.Lock()


def install(chosen: list[tuple[str, dict]], who: str, jwks: dict, issue) -> bool:
    """Start one thread for all chosen apps; False when an install is already running."""
    if not _running.acquire(blocking=False):
        return False

    def body():
        try:
            for name, given, *inst in chosen:     # (product, secrets[, instance, display, restore])
                app = (inst + [None])[0] or name
                try:
                    ops._claim(app)
                except ops.Busy:
                    continue
                try:
                    line = install_one(name, given, who, jwks, issue, app, (inst + [None, None])[1],
                                       *inst[2:3])
                except Exception as e:      # one app's failure must not stop the next
                    line = f"{name}: internal error: {e!r}"
                finally:
                    ops._release(app)
                con = db.connect()
                try:
                    db.audit(con, who, "setup-app", app, line[:300])
                finally:
                    con.close()
        finally:
            _running.release()
    threading.Thread(target=body, name="setup-apps", daemon=True).start()
    return True


# ------------------------------------------------------------ third-party entries (S7a Part A)
# `catalogue/<product>.yaml`, reviewed files; the format and the reasons are in
# docs/development.md. Loaded and checked here; the manifests are checked again by the
# agent's own `validate` in tests/test_catalogue.py and at install.

ENTRIES = config.ROOT / "catalogue"
SIGNIN = ("oidc", "header", "own", "none")
PEOPLE = ("role", "onoff", "admins", "none")
PLACEHOLDERS = ("tz", "origin", "zone", "public", "lan", "hmc", "root")
_PRODUCT = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
_PLACE = re.compile(r"\{([a-z]+)\}")
_TOP = {"product", "title", "summary", "tile", "deploy", "signin", "people", "cannot",
        "blocked_by", "apps"}
# optional at the top: `icon`, a file in app/static/ (square, 64 viewBox) that is the product's
# tile on Home and in the catalogue; without it the tile takes the first letter of the name.
# `frame: true`: the product draws no way back to HMC, so its tile opens it in a frame under HMC's
# bar (/_hmc/open/<app>). Only for a product that lets its own origin frame it.
_TOP_OPT = {"icon", "frame"}
_LINE = re.compile(r"^\d+(\.\d+)?$")
_ICON = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
_APP = {"name", "health", "path", "port", "manifest"}
_APP_OPT = {"admin", "key", "setup",   # S7a D2: the break-glass secret and the key step; D5a: setup
            "scrape",                   # HMC#231: Prometheus scrapes this path on the app's port
            "files",                    # hm#325 step 3: its configuration files (appfiles.py)
            "notes",                    # where its releases are written (releasenotes.py)
            "line",                     # the newest release line it is supported on (updates.in_line)
            "latest",                   # true: majors and 0.x minors need no decision (updates.decide)
            "mounts",                   # a person's list of further host folders (mounts.py)
            "admin_page"}               # its admin page, linked from HMC (below, ADMIN_PAGE)
_NOTES = re.compile(r"^(github:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+|https://\S+)$")
_SCRIPT = re.compile(r"^[a-z][a-z0-9-]{0,23}\.setup\.(py|sh)$")
_ADMIN = {"secret", "user", "where"}
# `admin_page`: where the product's own administration is, so HMC links it on the app's page and,
# for an admin, on Home ("admin pages shall be exposed as links on hmc page
# automatically"). `{public}` is the app on HMC's origin (path: true), `{lan}` / `{lans}` its own
# port on HMC's LAN address over http / https. `{own}` is the app's own hostname, hm<app> in the
# zone, for a product whose sign-in is bound to that name (zerobyte's BASE_URL): its login sets a
# Secure cookie, so the {lan} link served the page and never kept a session.
ADMIN_PAGE = re.compile(r"^\{(public|lan|lans|own)\}(/[A-Za-z0-9._~-]+)*/?$")


def _strings(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for x in v.values():
            yield from _strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from _strings(x)


def entry_errors(doc, product: str | None = None) -> list[str]:
    """What is wrong with one entry, as `$.path: reason` lines; empty when it is sound.
    The manifest's own shape is the agent's to judge, not repeated here."""
    if not isinstance(doc, dict):
        return ["$: expected a mapping"]
    errs = [f"$.{k}: unknown key" for k in sorted(set(doc) - _TOP - _TOP_OPT)]
    errs += [f"$.{k}: required" for k in sorted(_TOP - set(doc))]
    if errs:
        return errs
    if not isinstance(doc["product"], str) or not _PRODUCT.match(doc["product"]):
        errs.append("$.product: lower-case name, at most 24 characters")
    elif product and doc["product"] != product:
        errs.append(f"$.product: {doc['product']!r} is not the file's name {product!r}")
    for k in ("title", "summary"):
        if not isinstance(doc[k], str) or not 1 <= len(doc[k]) <= 120:
            errs.append(f"$.{k}: 1 to 120 characters")
    icon = doc.get("icon")
    if icon is not None and not (isinstance(icon, str) and _ICON.match(icon)
                                 and all((config.APP_DIR / "static" / f"icon-{s}-{icon}.svg").is_file()
                                         for s in iconset.STYLES)):
        errs.append("$.icon: a drawing with app/static/icon-<style>-<icon>.svg in every style")
    if not isinstance(doc.get("frame", False), bool):
        errs.append("$.frame: true or false")
    for k in ("tile", "deploy"):
        if not isinstance(doc[k], bool):
            errs.append(f"$.{k}: true or false")
    si = doc["signin"]
    if not isinstance(si, dict) or si.get("kind") not in SIGNIN:
        errs.append(f"$.signin.kind: one of {', '.join(SIGNIN)}")
    else:
        need = {"oidc": {"kind", "redirect", "client_id", "client_secret"},
                "header": {"kind", "header"}}.get(si["kind"], {"kind"})
        # oidc.py: `pkce: false` only for a product that cannot send PKCE, never by default
        if si["kind"] == "oidc" and "pkce" in si:
            if si["pkce"] is not False:
                errs.append("$.signin.pkce: false, or left out")
            need = need | {"pkce"}
        if set(si) != need:
            errs.append(f"$.signin: {si['kind']} takes exactly {', '.join(sorted(need))}")
        if si["kind"] == "oidc" and not str(si.get("redirect", "")).startswith("/"):
            errs.append("$.signin.redirect: a path on the product, from /")
    if doc["people"] not in PEOPLE:
        errs.append(f"$.people: one of {', '.join(PEOPLE)}")
    if doc["people"] == "none" and doc["tile"]:
        errs.append("$.people: none means no tile; a tile is shown per person")
    # "What an adapter cannot promise is written on it" (docs/architecture.md): never empty.
    if (not isinstance(doc["cannot"], list) or not doc["cannot"]
            or any(not isinstance(c, str) or not c for c in doc["cannot"])):
        errs.append("$.cannot: at least one sentence")
    blocked = doc["blocked_by"]
    if blocked is not None and (not isinstance(blocked, str) or not blocked):
        errs.append("$.blocked_by: null or the missing capability")
    apps = doc["apps"]
    if not isinstance(apps, list):
        return errs + ["$.apps: a list"]
    if doc["deploy"] and blocked is None and not apps:
        errs.append("$.apps: a deployable entry names at least one app")
    if not doc["deploy"] and apps:
        errs.append("$.apps: an adapter-only entry deploys nothing")
    names = []
    for i, a in enumerate(apps):
        at = f"$.apps[{i}]"
        if not isinstance(a, dict) or not _APP <= set(a) <= _APP | _APP_OPT:
            errs.append(f"{at}: {', '.join(sorted(_APP))}, and optionally {', '.join(sorted(_APP_OPT))}")
            continue
        # The agent's own rule (registry.APP_NAME): a hyphen reached the agent as wifi-db
        # and would have been refused at install, not in CI (2026-10-10).
        if not isinstance(a["name"], str) or not registry.APP_NAME.match(a["name"]):
            errs.append(f"{at}.name: lower-case letters and digits, 2 to 24")
        elif a["name"] in ("carry", "keys", "restore"):
            # an install body names each app's version beside these (contract 1.23)
            errs.append(f"{at}.name: carry, keys and restore are the install body's own")
        names.append(a["name"])
        if a["health"] is not None and not (isinstance(a["health"], str) and a["health"].startswith("/")):
            errs.append(f"{at}.health: null or a path from /")
        if a["port"] is not None and not (isinstance(a["port"], int) and 1 <= a["port"] <= 65535):
            errs.append(f"{at}.port: null or 1 to 65535")
        if not isinstance(a["path"], bool):
            errs.append(f"{at}.path: true or false")
        if a["health"] is not None and a["port"] is None:
            errs.append(f"{at}.health: needs a port to ask on")
        m = a["manifest"]
        if not isinstance(m, dict) or not isinstance(m.get("image"), str):
            errs.append(f"{at}.manifest: a mapping with an image")
            continue
        tag = m["image"].rsplit("/", 1)[-1].partition(":")[2]
        if not tag or tag == "latest":
            errs.append(f"{at}.manifest.image: a pinned tag, never latest")
        for text in _strings(m):
            for ph in _PLACE.findall(text):
                if ph not in PLACEHOLDERS:
                    errs.append(f"{at}.manifest: unknown placeholder {{{ph}}}")
                elif ph == "public" and a["path"] is not True:
                    errs.append(f"{at}.manifest: {{public}} is the app's /<app>/ address; it needs path: true")
                elif ph == "lan" and not a["port"]:
                    errs.append(f"{at}.manifest: {{lan}} is the app's own port on the LAN; it needs a port")
        if "scrape" in a and not (isinstance(a["scrape"], str) and a["scrape"].startswith("/") and a["port"]
                                  and a["port"] >= 1025):
            errs.append(f"{at}.scrape: a path from /, on a port from 1025 (the agent's monitor.put)")
        if "notes" in a and not (isinstance(a["notes"], str) and _NOTES.match(a["notes"])):
            errs.append(f"{at}.notes: github:<owner>/<repo> or an https address")
        if "line" in a and not (isinstance(a["line"], str) and _LINE.match(a["line"])
                                and updates.in_line(tag, a["line"])):
            errs.append(f"{at}.line: a quoted major or major.minor that the pinned tag is in")
        if "latest" in a and a["latest"] is not True:
            errs.append(f"{at}.latest: true, or left out")
        errs += _files_errors(at, a)
        errs += _key_errors(at, a, si)
        errs += _setup_errors(at, a)
        errs += _mounts_errors(at, a)
    if len(set(names)) != len(names):
        errs.append("$.apps: each name once")
    sound = [a for a in apps if isinstance(a, dict) and _APP <= set(a) <= _APP | _APP_OPT]
    if isinstance(si, dict) and si.get("kind") in ("oidc", "header") and doc["deploy"] and blocked is None:
        errs += _signin_errors(si, sound)
    return errs


def _files_errors(at: str, a: dict) -> list[str]:
    """`files`: `<volume>/<path>` in one of the app's own volumes, a folder ending in `/`."""
    if "files" not in a:
        return []
    fs = a["files"]
    if not isinstance(fs, list) or not fs or any(not isinstance(f, str) for f in fs):
        return [f"{at}.files: a list of <volume>/<path>"]
    vols = {v.get("name") for v in (a["manifest"].get("volumes") or []) if isinstance(v, dict) and "mount" in v
            and "path" not in v and "shared" not in v}
    errs = []
    for f in fs:
        segs = f.rstrip("/").split("/")
        if len(segs) < 2 and not f.endswith("/") or any(x in ("", ".", "..") for x in segs):
            errs.append(f"{at}.files: {f!r} is not <volume>/<path>")
        elif segs[0] not in vols:
            errs.append(f"{at}.files: {f!r} is not in one of the app's own volumes")
    return errs + ([f"{at}.files: each path once"] if len(set(fs)) != len(fs) else [])


def _key_errors(at: str, a: dict, si) -> list[str]:
    """`admin`: one of the app's own generated secrets, never the OIDC pair (HMC registers that
    one), with the product's user name (null: a token alone) and where it signs in. `key`: a
    step HMC knows (keys.STEPS), which signs in with the admin secret."""
    errs = []
    held = set((a["manifest"] or {}).get("secrets") or []) if isinstance(a["manifest"], dict) else set()
    if "admin_page" in a:
        v = a["admin_page"]
        m = ADMIN_PAGE.match(v) if isinstance(v, str) and len(v) <= 100 and "/." not in v else None
        if not m:
            errs.append(f"{at}.admin_page: {{public}}, {{lan}}, {{lans}} or {{own}} and a path, such as {{public}}/admin")
        elif m[1] == "public" and a["path"] is not True:
            errs.append(f"{at}.admin_page: {{public}} needs path: true")
        elif m[1] == "own" and a["path"] is not False:
            errs.append(f"{at}.admin_page: {{own}} is the app's own hostname; it needs path: false")
        elif m[1] in ("lan", "lans") and not a["port"]:
            errs.append(f"{at}.admin_page: {{{m[1]}}} is the app's own port; it needs a port")
    if "admin" in a:
        ad = a["admin"]
        if not isinstance(ad, dict) or set(ad) != _ADMIN:
            return [f"{at}.admin: exactly {', '.join(sorted(_ADMIN))}"]
        pair = {si.get("client_id"), si.get("client_secret")} if isinstance(si, dict) else set()
        if ad["secret"] not in held or ad["secret"] in pair:
            errs.append(f"{at}.admin.secret: one of the app's secrets, not the OIDC pair")
        if ad["user"] is not None and not (isinstance(ad["user"], str) and ad["user"]):
            errs.append(f"{at}.admin.user: null or the product's admin user name")
        if not isinstance(ad["where"], str) or not 1 <= len(ad["where"]) <= 120:
            errs.append(f"{at}.admin.where: where it signs in, 1 to 120 characters")
    if "key" in a:
        k = a["key"]
        if not isinstance(k, dict) or set(k) != {"kind", "name"} or k.get("kind") not in keys.KINDS:
            errs.append(f"{at}.key: kind ({', '.join(keys.KINDS)}) and name")
        elif not isinstance(k["name"], str) or not registry.APP_NAME.match(k["name"]):
            errs.append(f"{at}.key.name: lower-case letters and digits, 2 to 24")
        if "admin" not in a:
            errs.append(f"{at}.key: needs admin, the secret the step signs in with")
        if a["port"] is None:
            errs.append(f"{at}.key: needs a port to ask on")
    return errs


_MOUNTS = {"file", "config", "under", "roots"}


def _mounts_errors(at: str, a: dict) -> list[str]:
    """`mounts` (app/mounts.py): the list file and the config file, both of the app's `files`, the
    container folder the person's folders appear under, and the host folders they may lie below.
    The agent holds the same roots as a grant (grants()), which is what admits a path."""
    if "mounts" not in a:
        return []
    mt = a["mounts"]
    if not isinstance(mt, dict) or set(mt) != _MOUNTS:
        return [f"{at}.mounts: exactly {', '.join(sorted(_MOUNTS))}"]
    errs = [f"{at}.mounts.{k}: one of the app's `files`" for k in ("file", "config")
            if mt[k] not in (a.get("files") or [])]
    if not isinstance(mt["under"], str) or not re.match(r"^/[a-z][a-z0-9/_-]{0,60}$", mt["under"]):
        errs.append(f"{at}.mounts.under: a container folder")
    roots = mt["roots"]
    if (not isinstance(roots, list) or not roots or any(
            not isinstance(r, str) or not re.match(r"^(\{root\})?/[A-Za-z0-9._/-]{1,100}$", r)
            or ".." in r.split("/") or r.rstrip("/") in ("", "/", "{root}") for r in roots)):
        errs.append(f"{at}.mounts.roots: host folders, such as {{root}}/data")
    elif not (a["manifest"].get("rootful") and (a["manifest"].get("host") or {}).get("paths")):
        errs.append(f"{at}.mounts: needs a rootful app with host paths (the agent grants them only there)")
    return errs


def _setup_errors(at: str, a: dict) -> list[str]:
    """S7a D5a `setup`: a script beside the entries (`<name>.setup.py`, reviewed like them) and
    the argv that runs it in the app's image, the script's text standing in for `{script}`
    once. What the script answers is checked when it answers (app/setup.py)."""
    if "setup" not in a:
        return []
    st = a["setup"]
    if not isinstance(st, dict) or set(st) != {"script", "run"}:
        return [f"{at}.setup: exactly run and script"]
    errs = []
    if not isinstance(st["script"], str) or not _SCRIPT.match(st["script"]):
        errs.append(f"{at}.setup.script: <name>.setup.py or .setup.sh in catalogue/")
    elif not (ENTRIES / st["script"]).is_file():
        errs.append(f"{at}.setup.script: catalogue/{st['script']} is missing")
    run = st["run"]
    if (not isinstance(run, list) or not 2 <= len(run) <= 15
            or not all(isinstance(x, str) and x for x in run)
            or sum(x.count("{script}") for x in run) != 1 or run[0] == "{script}"):
        errs.append(f"{at}.setup.run: a command, 2 to 15 strings, with {{script}} once as an argument")
    return errs


def setup_argv(a: dict) -> list[str]:
    """The `run` argv of a catalogue app's setup, with the script's text in place."""
    text = (ENTRIES / a["setup"]["script"]).read_text()
    return [x.replace("{script}", text) for x in a["setup"]["run"]]


def _signin_errors(si: dict, apps: list[dict]) -> list[str]:
    """OIDC: both client secrets named, and one routed app holds both (the client's redirect is
    its public address). Header: a routed app to put forwardAuth on."""
    routed = [a for a in apps if a["path"] is True]
    if not routed:
        return [f"$.signin: {si['kind']} needs an app with path: true"]
    if si["kind"] == "header":
        return []
    pair = (si.get("client_id"), si.get("client_secret"))
    if not all(isinstance(s, str) and s for s in pair) or pair[0] == pair[1]:
        return ["$.signin: client_id and client_secret name two of the app's secrets"]
    holders = [a["name"] for a in routed
               if set(pair) <= set((a["manifest"] or {}).get("secrets") or [])]
    if len(holders) != 1:
        return ["$.signin: exactly one app with path: true lists client_id and client_secret in its secrets"]
    return []


# (directory, every file's name, mtime and size) -> parsed entries. An app page asked
# entry_of() 11 times and each call parsed all eight files: 1.1 s of a 1.16 s render
# (2026-10-15). The files only change with the image; the stat key still catches an edit.
_entries_cache: tuple[tuple, dict] | None = None


def entries() -> dict[str, dict]:
    """{product: entry} for every catalogue file. Raises ValueError naming the file and
    its first errors: a bad entry is a bug in this repository, never skipped quietly.
    Parsed once per change of the files; callers get a deep copy, never the cached dicts."""
    global _entries_cache
    files = sorted(ENTRIES.glob("*.yaml"))
    key = (str(ENTRIES), tuple((f.name, st.st_mtime_ns, st.st_size) for f in files
                               for st in (f.stat(),)))
    if _entries_cache is None or _entries_cache[0] != key:
        out = {}
        for f in files:
            doc = yaml.safe_load(f.read_text())
            errs = entry_errors(doc, f.stem)
            if errs:
                raise ValueError(f"catalogue/{f.name}: " + "; ".join(errs[:3]))
            out[f.stem] = doc
        _entries_cache = (key, out)
    return copy.deepcopy(_entries_cache[1])


# The agent's own copy of these (S7a D4a): agent/grants.json, checked equal to grants() in CI.
HOST_CAPABILITIES = ("DAC_READ_SEARCH", "FSETID", "SETFCAP", "SYS_ADMIN", "SYS_RAWIO")


def grants() -> dict:
    """What the deployable catalogue needs from the agent's allowlist: each image repository,
    the rootful and host-network apps, and every host grant exactly as its entry asks. It ships
    as agent/grants.json (a catalogue change carries its grant in the same
    PR, so a new host deploys the catalogue with no root edit)."""
    out = {"registries": set(), "rootful": set(), "host_network": set(), "host": {}}
    for doc in entries().values():
        if not doc.get("deploy"):
            continue
        for a in doc["apps"]:
            m, name = a["manifest"], a["name"]
            out["registries"].add(m["image"].rsplit(":", 1)[0].split("@", 1)[0])
            if m.get("rootful"):
                out["rootful"].add(name)
            if m.get("network") == "host":
                out["host_network"].add(name)
            h = m.get("host")
            if h:
                out["host"][name] = {
                    "paths": {x["path"]: "ro" if x.get("readonly", True) else "rw" for x in h.get("paths", [])},
                    "devices": list(h.get("devices", [])),
                    "capabilities": sorted(c for c in m.get("capabilities", []) if c in HOST_CAPABILITIES),
                    **({"roots": {r: "rw" for r in a["mounts"]["roots"]}} if a.get("mounts") else {}),
                    **({"podman_socket": True} if h.get("podman_socket") else {})}
    return {**{k: sorted(out[k]) for k in ("registries", "rootful", "host_network")},
            "host": dict(sorted(out["host"].items()))}


def fill(m: dict, values: dict) -> dict:
    """The manifest with every {placeholder} replaced. Raises ValueError for one with no
    value, so a manifest never reaches the agent with a brace in it."""
    missing = set()

    def one(text: str) -> str:
        def sub(mo):
            if values.get(mo.group(1)) is None:
                missing.add(mo.group(1))
                return mo.group(0)
            return str(values[mo.group(1)])
        return _PLACE.sub(sub, text)

    def walk(v):
        if isinstance(v, str):
            return one(v)
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return v

    out = walk(m)
    if missing:
        raise ValueError("no value for " + ", ".join(f"{{{p}}}" for p in sorted(missing)))
    return out


# ------------------------------------------------------------ install an entry (S7a Part D1)
# The rules and their reasons are in docs/architecture.md, "D1 rules".

def public(app: str) -> str:
    """An app's address on HMC's origin, no trailing slash: `{public}` in its manifest."""
    return f"{config.ORIGIN.rstrip('/')}/{app}"


def _held(doc: dict) -> set[str]:
    si = doc["signin"]
    return {si["client_id"], si["client_secret"]} if si["kind"] == "oidc" else set()


def product_secrets(doc: dict) -> dict:
    """One value per secret name across the product's apps, so two apps that share a name
    (UniFi's MONGO_PASS) get the same value. The OIDC pair is left to `oidc.register`."""
    names = {s for a in doc["apps"] for s in (a["manifest"].get("secrets") or [])}
    return {n: _secrets.token_urlsafe(32) for n in sorted(names - _held(doc))}


def descriptor(doc: dict) -> dict:
    return {"adapter": doc["product"], "signin": doc["signin"]["kind"], "people": doc["people"],
            "tile": doc["tile"], "cannot": doc["cannot"]}


def entry_rows(con) -> list[dict]:
    """The Operations page's catalogue: every entry, with why it cannot be installed (None
    when it can). No agent call: whether a hand pod holds a name is asked at install."""
    here = taken(con)
    out = []
    for product, doc in entries().items():
        names = [a["name"] for a in doc["apps"]]
        if not doc["deploy"]:
            why = "adapter only: HMC never deploys it"
        elif doc["blocked_by"]:
            why = f"blocked: {doc['blocked_by']}"
        elif any(n in here for n in names):
            # HMC already runs it, and Part E redeploys it.
            why = "already in HMC: " + ", ".join(n for n in names if n in here)
        else:
            why = None
        out.append({"product": product, "title": doc["title"], "summary": doc["summary"],
                    "cannot": doc["cannot"], "apps": names, "why": why, "tile": doc["tile"],
                    "installed": any(n in here for n in names), "tier": tier(doc), "deploy": doc["deploy"],
                    "icon": iconset.file(doc.get("icon"))})
    return out


def icons() -> dict[str, str]:
    """{HMC app name: icon file in app/static/, in the person's style} for every app of an entry
    that declares an `icon`. Home asks once per render, not entry_of() per tile: that call copies every entry."""
    return {a["name"]: iconset.file(doc["icon"]) for doc in entries().values() if doc.get("icon")
            for a in doc["apps"]}


def framed() -> set[str]:
    """HMC app names whose entry says `frame: true`: Home opens them under HMC's bar."""
    return {a["name"] for doc in entries().values() if doc.get("frame") for a in doc["apps"]}


# The catalogue's three tiers (HMC#311), in the page's order. There are
# no adapters any more: every tile is something HMC deploys. The tier of a third-party entry is
# derived from its sign-in, so it cannot say more control than HMC actually has.
TIERS = (("hm", "HM apps", "Full control: HMC deploys and routes them, signs people in, and "
          "edits each app's own settings."),
         ("system", "Deploy, expose and system settings", "HMC deploys and routes them, signs "
          "people in and sets their roles; the product keeps its own settings."),
         ("deploy", "Deploy and expose", "HMC deploys and routes them; sign-in and settings stay "
          "the product's own."))


def tier(doc: dict) -> str:
    return "system" if doc["signin"]["kind"] in ("oidc", "header") else "deploy"


def hm_icon(name: str) -> str | None:
    """An HM app's picture, installed or not (iconset.py). hmedia is software, not a deployment:
    the App Store shows it as HMFoto."""
    return iconset.file("hmfoto" if name == "hmedia" else name)


def arm_unavailable(who: str, names: list[str]) -> dict[str, str]:
    """Unavailable HM releases on ARM, using the same read as the installer."""
    if not names or platform.system() != "Linux" or platform.machine() not in ("aarch64", "arm64"):
        return {}
    try:
        apps = agent.read(who, "catalogue", names=names)["apps"]
    except agent.Error as exc:
        return dict.fromkeys(names, str(exc))
    return {name: why for name in names if (why := _why(apps.get(name) or {}))}


def hm_rows(con, who: str | None = None, product: str | None = None) -> list[dict]:
    """The HM apps tier: our own apps (NAMES), in entry_rows' shape. Installed from the image's
    label by install(), the first setup's path, not install_product()."""
    here = taken(con)
    names = [product] if product else list(NAMES)
    unavailable = arm_unavailable(who, names) if who else {}
    # Installed, an HM app is still offered: a further instance under its own name (HMC#670).
    return [{"product": n, "title": n, "summary": SUMMARY[n], "cannot": [], "apps": [n], "tile": True,
             "icon": hm_icon(n), "why": unavailable.get(n), "installed": n in here, "tier": "hm", "deploy": True,
             "instances": instances(con, n)}
            for n in names]


def sections(con, who: str | None = None) -> list[tuple[tuple, list[dict]]]:
    """[(TIERS row, rows)], every tier listed, an empty one too. An adapter-only entry (no
    deploy) is not in any: the catalogue offers only what HMC deploys."""
    rows = hm_rows(con, who) + [c for c in entry_rows(con) if c["deploy"]]
    return [(t, [c for c in rows if c["tier"] == t[0]]) for t in TIERS]


def listed_tags(who: str, image: str) -> list[str]:
    """A catalogue image's releases from its own registry, newest first, shaped as its pin
    (agent `tags` with `like`). The operator chooses the version (2026-10-30): HMC lists a
    third-party registry and does not police what the product publishes. Raises agent.Error."""
    repo, _, pinned = image.rpartition(":")
    return list(agent.read(who, "tags", repo=repo, like=pinned)["tags"])


def versions(product: str, who: str) -> list[dict]:
    """Per app of the entry: {app, repo, pinned, tags, default, error}. `default` is the newest
    listed release, inside the entry's `line` when it has one; the pin when none is listed. Every
    listed tag stays on offer: the line moves the preselection, not the operator's choice."""
    out = []
    for a in entries()[product]["apps"]:
        repo, _, pinned = a["manifest"]["image"].rpartition(":")
        try:
            tags, error = listed_tags(who, a["manifest"]["image"]), None
        except agent.Error as e:
            tags, error = [], str(e)
        tags = tags or [pinned]
        if pinned not in tags:
            tags.append(pinned)
        out.append({"app": a["name"], "repo": repo, "pinned": pinned, "tags": tags,
                    "default": next((t for t in tags if updates.in_line(t, a.get("line"))), pinned),
                    "error": error})
    return out


def tag_errors(doc: dict, tags: dict) -> list[str]:
    """A chosen tag per app of the entry: a real tag, never `latest` (an update and a rollback
    need a version that stays put)."""
    names = {a["name"] for a in doc["apps"]}
    errs = [f"{k}: not an app of {doc['product']}" for k in tags if k not in names]
    errs += [f"{k}: a version tag, never latest" for k, v in tags.items()
             if k in names and (not isinstance(v, str) or not ops.TAG.match(v) or v == "latest")]
    return errs


def _preflight(doc: dict, who: str) -> str | None:
    """Why the product cannot start, before anything is written; None when it can."""
    if not doc["deploy"] or doc["blocked_by"]:
        return doc["blocked_by"] or "adapter only, never deployed"
    con = db.connect()
    try:
        here = sorted(a["name"] for a in doc["apps"] if a["name"] in taken(con))
    finally:
        con.close()
    if here:
        return f"already in HMC: {', '.join(here)}"
    for a in doc["apps"]:
        owner = agent.call(who, "status", a["name"]).get("owner")
        if owner != "absent":
            return f"{a['name']} already runs on this host ({owner}); taking it over is Part E"
    for a in doc["apps"]:
        # A hand pod under another name holds the port (homesrv's `monhost` runs Prometheus and
        # Grafana on 9091 and 3000): the agent sees no app of that name, and the deploy would
        # start a second one that cannot bind (2026-10-10).
        if a["port"] and port_answers(hmcset.get("ops.upstream"), a["port"]):
            return f"port {a['port']} for {a['name']} is in use on this host; taking it over is Part E"
    return None


def port_answers(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _tz() -> str | None:
    con = db.connect()
    try:
        return central.ref_fields(central.get_ref(con, "hm/timezone")).get("value") or None
    finally:
        con.close()


def app_manifest(a: dict, tz: str | None) -> dict:
    """One app's manifest with the house's values in: what install deploys and what "image
    and latest manifest" takes as the new baseline (S7a D2)."""
    # {lan}: where HMC itself asks the app (health, key step), for a product that checks the
    # Origin of a request against a list (zerobyte's TRUSTED_ORIGINS, S7a D4)
    m = fill(a["manifest"], {"tz": tz, "origin": config.ORIGIN, "zone": cloudflare.default_zone(),
                             "public": public(a["name"]) if a["path"] is True else None,
                             "lan": f"http://{hmcset.get('ops.upstream')}:{a['port']}" if a["port"] else None,
                             # {hmc}: HMC itself on the LAN, for a product that calls HMC back
                             # (zerobyte's pre-backup webhook, HMC#62)
                             "hmc": f"http://{hmcset.get('ops.upstream')}:{config.LAN_PORT}",
                             # {root}: the host's data root, "" on homesrv (/), /srv/hm from
                             # hmc-install; the agent fills the same name in its grants
                             "root": _services().HOST_ROOT})
    # An app that asks HMC's origin itself (Vaultwarden's OIDC discovery) must resolve its name
    # to this host: the agent's host_names, refused on host network, which needs none.
    if m.get("network") != "host" and "{origin}" in json.dumps(a["manifest"].get("env") or {}):
        m["host_names"] = [urllib.parse.urlsplit(config.ORIGIN).hostname]
    return m


def health_path(a: dict) -> str:
    return ((f"/{a['name']}" if a["path"] is True else "") + a["health"]) if a["health"] else ""


STARTERS = ENTRIES / "starters"


def starters(app: str) -> dict[str, list[str]]:
    """{<volume>/<path>: lines}: the files `catalogue/starters/<app>/` holds, written on a first
    install where the volume has none (ops.deploy). A product whose image ships no usable config
    (Prometheus, the blackbox prober, Grafana's data source) did not start on a new host without
    them (docs/architecture.md, 2026-11-08). Each is one of the app's `files`, so the
    declarations carry it from then on (tests/test_catalogue.py)."""
    root = STARTERS / app
    if not root.is_dir():
        return {}
    # {origin}: HMC's own address, which a product that must be told its sign-in provider names in
    # a file (FileBrowser's issuerUrl) cannot read from an environment
    return {p.relative_to(root).as_posix(): p.read_text().replace("{origin}", config.ORIGIN).split("\n")
            for p in sorted(root.rglob("*")) if p.is_file()}


def _browser_reaches(host: str | None) -> bool:
    """False for a host only this server or a container resolves: loopback, localhost, *.internal."""
    if not host or host == "localhost" or host.endswith((".internal", ".localhost")):
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


def admin_url(a: dict, row=None) -> str:
    """An app's `admin_page` with an address the person's browser reaches, or "" without one.
    `{lan}` is the host and port HMC registered the app at (`apps.upstream`), not `ops.upstream`:
    that is `host.containers.internal`, which only a container resolves, so the Resilio, UniFi and
    Forgejo links of 2.86.0 opened nothing (2.86.1). A loopback or container-only host is no
    better for a browser, so that app shows no link rather than a dead one. Not `net.local_hosts`:
    that lists this server's LAN address too, the one the links need, and 2.86.1 hid all three (2.87.1)."""
    how, path = ADMIN_PAGE.match(a["admin_page"])[1], a["admin_page"].split("}", 1)[1]
    if how == "public":
        return public(a["name"]) + path
    if how == "own":
        return f"https://{own_host(a['name'])}{path}"
    up = urllib.parse.urlsplit(row["upstream"] if row else "")
    if not _browser_reaches(up.hostname):
        return ""
    host = f"[{up.hostname}]" if ":" in up.hostname else up.hostname
    return f"{'https' if how == 'lans' else 'http'}://{host}:{up.port or a['port']}{path}"


def own_host(app: str) -> str:
    """The hostname an `{own}` app keeps: hm<app> in the zone, the name the house gives it."""
    return f"hm{app}.{cloudflare.default_zone()}"


def own_label(app: str) -> str | None:
    """The first label of the app's own hostname when its catalogue entry has one (`{own}`):
    Traefik's subnet policy is named after it, not after the app."""
    found = entry_of(app)
    return f"hm{app}" if found and str(found[1].get("admin_page", "")).startswith("{own}") else None


def admin_pages(con) -> list[dict]:
    """[{app, title, url, icon}] for every installed catalogue app that declares an admin page."""
    out = []
    for doc in entries().values():
        for a in doc["apps"]:
            row = registry.get(con, a["name"]) if a.get("admin_page") else None
            if row and (url := admin_url(a, row)):
                out.append({"app": a["name"], "title": doc["title"], "url": url, "icon": iconset.file(doc.get("icon"))})
    return sorted(out, key=lambda x: x["title"].lower())


def entry_of(app: str) -> tuple[dict, dict] | None:
    """(entry, its app) for a catalogue app of this HMC version, None for any other app."""
    for doc in entries().values():
        for a in doc["apps"]:
            if a["name"] == app:
                return doc, a
    return None


def _keys_after_start(con, app: str, a: dict, values: dict, who: str,
                      carried: frozenset = frozenset(), key: str | None = None) -> str:
    """D2, after the first healthy start: hold the admin secret and show it once to the
    installer, then the key step. Returns what to add to the install line.
    Part E: a carried admin secret is held, never shown (the operator already has it); a
    carried key is held instead of running the step, and then a generated admin secret is not
    held at all (the existing admin is the operator's)."""
    ad = a.get("admin")
    if not ad:
        return ""
    value = values.get(ad["secret"])
    if ad["secret"] in carried:
        kept = keys.hold(con, app, "admin", value, f"carried over at install by {who}")
        note = f"; {app} admin secret " + ("carried over" if kept else "not kept: HMC has no secrets key")
    elif key is not None:
        # Existing data keeps its own admin: Grafana and zerobyte read an admin from the
        # environment only on an empty database, so a generated value would be revealed as a
        # password that opens nothing.
        note = f"; {app} admin: the instance's own, not held"
    else:
        kept = keys.hold(con, app, "admin", value, f"generated at install by {who}")
        person = installer(con, who)
        shown = access.keep_reveal(con, app, person, value, ad["user"] or ad["secret"], ad["where"]) \
            if value and person else False
        if shown:
            note = f"; {app} admin secret on " + ("your" if person == who else f"{person}'s") + " Apps page, once"
        elif kept:
            note = f"; {app} admin secret held, shown to no one: no person installed it"
        else:
            note = f"; {app} admin secret not kept: HMC has no secrets key"
    if key is not None:
        kept = keys.hold(con, app, "key", key, f"carried over at install by {who}")
        db.audit(con, who, "app-key", app, "key carried over" if kept else "key not kept: HMC has no secrets key")
        note += "; key: " + ("carried over" if kept else "not kept: HMC has no secrets key")
    elif a.get("key"):
        note += f"; key: {keys.run_step(app, a['key'], ad['user'], who)}"
    return note


def _services():
    from . import services          # services imports this module
    return services


CARRY_MAX = 4096


def installer(con, who: str) -> str | None:
    """The person an install's admin access and one-time reveal go to: the signed-in installer,
    or, for an API token (`token:<name>`), the person who made the token. A token an agent made
    names no person, and then nobody gets either: the People page grants the app. Found on
    homesrv's Grafana redeploy (2026-10-10), which stored admin access for `token:claude-part-e`."""
    if who.startswith("token:"):
        r = con.execute("SELECT created_by FROM api_tokens WHERE name=?", (who[6:],)).fetchone()
        who = r["created_by"] if r else ""
    return who if con.execute("SELECT 1 FROM users WHERE handle=?", (who,)).fetchone() else None


def carry_errors(doc: dict, carry: dict, given_keys: dict) -> list[str]:
    """Part E: what a redeploy onto existing data may bring along. `carry` names secrets of the
    product (never the OIDC pair, which only `oidc.register` makes); `given_keys` names apps of
    the entry that have a key step. Values are non-empty strings; nothing else is accepted."""
    names = set(product_secrets(doc))
    stepped = {a["name"] for a in doc["apps"] if a.get("key")}
    errs = []
    for what, given, allowed in (("carry", carry, names), ("keys", given_keys, stepped)):
        if not isinstance(given, dict):
            errs.append(f"{what}: an object")
            continue
        for k, v in given.items():
            if k not in allowed:
                errs.append(f"{what}: {k} is not one of {', '.join(sorted(allowed)) or 'nothing'}")
            elif not isinstance(v, str) or not v or len(v) > CARRY_MAX or "\n" in v:
                errs.append(f"{what}: {k} must be a non-empty single-line string")
    return errs


def install_entry(product: str, who: str, carry: dict | None = None, given_keys: dict | None = None,
                  patch: dict | None = None, restore: bool = False, tags: dict | None = None) -> str:
    """Every app of the entry, in its order: adapter row, OIDC client, deploy (which routes
    it), the installer's admin access. Returns the line for the audit and the page.
    `carry` and `given_keys` are Part E's: values of the instance being redeployed.
    `patch` is {app: overrides} on the catalogue baseline (D5b: the light tier's 8Gi cap),
    stored as the operator's, so an update keeps it and Deployment settings show it.
    `restore` puts each app's data back from the newest snapshot in an opened copy before its
    first start (docs/architecture.md); an entry with no snapshot of any of its apps is refused.
    `tags` is {app: tag}, the version the admin chose; an app not named runs the entry's pin."""
    doc = entries().get(product)
    if not doc:
        return f"{product}: not in the catalogue"
    carry, given_keys, tags = carry or {}, given_keys or {}, tags or {}
    bad = carry_errors(doc, carry, given_keys) + tag_errors(doc, tags)
    if bad:
        return f"{product}: not installed: {'; '.join(bad)}"
    try:
        why = _preflight(doc, who)
    except agent.Error as e:
        why = str(e)
    if why:
        return f"{product}: not installed: {why}"
    picks = {}
    if restore:
        picks = _picks([a["name"] for a in doc["apps"]])
        if not picks:
            return f"{product}: not installed: no opened copy holds a snapshot of its data"
    tz = _tz()
    secrets = {**product_secrets(doc), **carry}
    si = doc["signin"]
    done, notes = [], ""
    for a in doc["apps"]:
        app, routed = a["name"], a["path"] is True
        mine = dict(secrets)
        con = db.connect()
        try:
            m = app_manifest(a, tz)
            if tags.get(app):
                m = {**m, "image": m["image"].rpartition(":")[0] + ":" + tags[app]}
            upstream = f"http://{hmcset.get('ops.upstream')}:{a['port']}/" if a["port"] else ""
            # Removed again below if the client cannot be made: no row for nothing deployed.
            registry.add_adapter(con, who, app, doc["title"] if routed else app, upstream,
                                 f"/{app}" if routed else "", descriptor(doc),
                                 si["header"] if si["kind"] == "header" and routed else None)
            if si["kind"] == "oidc" and _held(doc) <= set(m.get("secrets") or []):
                mine[si["client_id"]], mine[si["client_secret"]] = oidc.register(
                    con, who, app, public(app) + si["redirect"], si.get("pkce", True))
            ops.save_settings(con, app, health_path=health_path(a))
        except ValueError as e:
            con.execute("DELETE FROM apps WHERE app=? AND state='adapter'", (app,))
            return f"{product}: {app} not deployed: {e}" + _roll_back(done, who, picks)
        finally:
            con.close()
        values_ = {k: v for k, v in mine.items() if k in (m.get("secrets") or [])}
        base = m
        con = db.connect()
        try:
            was = away.get(con, app)
            # The data brings its own admin back, so what opened it on the old host is held again
            # rather than a new value shown as a password that opens nothing.
            own_keys = {w: keys.held(con, app, w) for w in ("admin", "key")} if app in picks else {}
        finally:
            con.close()
        if was:
            m = away.apply(was, base)
        if (patch or {}).get(app):
            m = overrides.merge(m, patch[app])
        seed = None
        if app in picks:
            con = db.connect()
            try:
                seed = offsite.restore_into(con, app, picks[app], who)
            except offsite.Error as e:
                return f"{product}: {app} not deployed: {e}" + _roll_back(done + [app], who, picks)
            finally:
                con.close()
        # a restored copy brings its own configuration; a starter is for an empty volume
        op = ops.deploy(app, m, values_, who, baseline=base, seed=seed,
                        starters=None if seed else starters(app))
        con = db.connect()
        try:
            row = con.execute("SELECT state, detail FROM ops WHERE id=?", (op,)).fetchone()
        finally:
            con.close()
        if row["state"] != "ok":
            why = (row["detail"] or "").splitlines()[0][:200] if row["detail"] else "see Operations"
            return f"{product}: {app} deploy {row['state']}: {why}" + _roll_back(done + [app], who, picks)
        con = db.connect()
        try:
            # Nothing to push to an adapter (D3): the level is HMC's record, applied.
            person = installer(con, who)
            if person:
                access._store(con, app, person, "admin", None)
                db.audit(con, who, "access", f"{app}:{person}", "admin (installed it)",
                         fields={"app": app, "person": person, "level": "admin", "detail": "admin (installed it)"})
        finally:
            con.close()
        con = db.connect()
        try:
            # A failed key step leaves the app running (plan, Part D): it is only noted.
            if own_keys.get("admin") or own_keys.get("key"):
                notes += f"; {app}: its admin secret and key as before"
            else:
                notes += _keys_after_start(con, app, a, values_, who, frozenset(carry), given_keys.get(app))
            if was and was["label"]:
                registry.rename(con, who, app, was["label"])
            away.back(con, app)
        finally:
            con.close()
        done.append(app)
    back = [a for a in done if a in picks]
    return (f"{product}: installed ({', '.join(done)})"
            + (f"; data back from the copy: {', '.join(back)}" if back else "") + notes)


def _roll_back(apps: list[str], who: str, restored=()) -> str:
    """Undo a failed install's apps, newest first, data kept: a half-installed app had no
    manifest HMC held, so neither Update nor the setup form could reach it, and Install
    refused it as already in HMC; only Uninstall cleared it (ci, 2026-11-09). Data `restored` from
    a copy is moved aside instead: the next try brings it again, and only into an empty directory.
    Returns the line's tail, which says whether Install can simply be tried again."""
    left = []
    for app in reversed(apps):
        op = ops.uninstall(app, who, data="aside" if app in restored else "keep")
        con = db.connect()
        try:
            if con.execute("SELECT state FROM ops WHERE id=?", (op,)).fetchone()["state"] != "ok":
                left.append(app)
        finally:
            con.close()
    if left:
        return f"; not undone: {', '.join(left)}, uninstall it before installing again"
    return "; undone, data kept: install again once fixed" if apps else ""


def _install_held(product: str, who: str, carry: dict | None = None, given_keys: dict | None = None,
                  patch: dict | None = None, restore: bool = False, tags: dict | None = None) -> str:
    """The entry's install with `_running` already held by the caller; the audit row written."""
    names = [a["name"] for a in (entries().get(product) or {"apps": []})["apps"]]
    held = []
    try:
        for n in names:
            ops._claim(n)
            held.append(n)
        line = install_entry(product, who, carry, given_keys, patch, restore, tags)
    except ops.Busy as e:
        line = f"{product}: not installed: {e}"
    except Exception as e:          # the line must reach the audit whatever failed
        line = f"{product}: internal error: {e!r}"
    finally:
        for n in held:
            ops._release(n)
    con = db.connect()
    try:
        db.audit(con, who, "catalogue-install", product, line[:300],
                 result="ok" if installed(line) else "denied" if ": not installed: " in line else "fail")
    finally:
        con.close()
    return line


def install_product(product: str, who: str, carry: dict | None = None, given_keys: dict | None = None,
                    restore: bool = False, tags: dict | None = None) -> bool:
    """The entry's install on its own thread, under the same lock as the first setup's:
    the agent answers one request at a time. False when an install is already running."""
    if not _running.acquire(blocking=False):
        return False

    def body():
        try:
            _install_held(product, who, carry, given_keys, restore=restore, tags=tags)
        finally:
            _running.release()
    threading.Thread(target=body, name=f"install-{product}", daemon=True).start()
    return True


def install_waiting(product: str, who: str, patch: dict | None = None) -> str:
    """The entry's install on the caller's thread, after any running install instead of
    refusing (D5b: the AI engine follows the first setup's apps). Returns the audit line."""
    with _running:
        return _install_held(product, who, patch=patch)


def install_state(con, product: str) -> dict:
    """What the product page says about installing it: whether an install is running now, and
    the last one's line. Without it the page said "Install started" and a refusal reached only
    the audit log: ci was refused twice and the page never showed why (2026-11-09)."""
    running = any(t.name == f"install-{product}" and t.is_alive() for t in threading.enumerate())
    row = con.execute("SELECT ts, detail, result FROM audit WHERE action='catalogue-install' "
                      "AND target=? ORDER BY id DESC LIMIT 1", (product,)).fetchone()
    return {"running": running, "last": dict(row) if row else None}


def installed(line: str) -> bool:
    """Whether `install_entry`'s line reports the whole product deployed."""
    return ": installed (" in line
