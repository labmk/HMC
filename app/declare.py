"""Declarations: one server's desired state as a document HMC exports and applies (hm#325 step 1,
docs/architecture.md).

A consumer repository (hm for homesrv) keeps the export in git; HMC has no git and reads the
document it is given. **Never a secret value**: secrets are listed by name, set or not.

- `settings`: every non-secret value of the settings config (`/_hmc/api/settings/config`) that is
  not a default, by the same words.
- `secrets`: names of the secret settings that are set.
- `apps`: each app HMC deployed: image repository, tag, overrides (the delta over the image's
  baseline, overrides.py), public host, and the configuration `files` its catalogue entry lists
  (appfiles.py), each as its lines.

`plan` compares a wanted document with the current one. A key the wanted document leaves out is
left alone, so a partial document is a valid one. Settings apply through the settings config's
own write; app changes through the operations the pages use (web.py), a change that cannot be
applied listed with `apply: False` and its `why`.
"""
from __future__ import annotations

from . import appfiles, ops

VERSION = 1


def apps(con) -> dict:
    """{app: {image, tag, overrides, public}} for every app with an HMC-held manifest."""
    edge = {r["app"]: r["host"] for r in con.execute("SELECT app, host FROM app_edge")}
    out = {}
    for row in con.execute("SELECT app FROM app_ops WHERE manifest IS NOT NULL ORDER BY app"):
        s = ops.settings(con, row["app"])
        image = (s["manifest"] or {}).get("image") or ""
        out[row["app"]] = {"image": ops.repo_of(image), "tag": ops.repo_tag(image),
                           "overrides": s["overrides"] or {}, "public": edge.get(row["app"])}
    return out


def export(cfg: dict, app_state: dict) -> dict:
    """The document for a settings config (`{"values": ...}`) and `apps(con)`."""
    vals = cfg["values"]
    return {"declarations": VERSION,
            "settings": {w: e["value"] for w, e in sorted(vals.items())
                         if "value" in e and e.get("source") != "default"},
            "secrets": sorted(w for w, e in vals.items() if "set" in e and e["set"]),
            "apps": {a: {k: v for k, v in st.items() if k != "files_error"}
                     for a, st in app_state.items()}}


def errors(doc) -> list[str]:
    if not isinstance(doc, dict):
        return ["expected a JSON object"]
    out = []
    if doc.get("declarations") != VERSION:
        out.append(f"declarations: expected {VERSION}")
    for part, kind in (("settings", dict), ("secrets", list), ("apps", dict)):
        if part in doc and not isinstance(doc[part], kind):
            out.append(f"{part}: expected {'an object' if kind is dict else 'a list'}")
    for app, want in (doc.get("apps") or {}).items() if isinstance(doc.get("apps"), dict) else ():
        if not isinstance(want, dict):
            out.append(f"apps.{app}: expected an object")
            continue
        out += [f"apps.{app}.{k}: unknown key" for k in sorted(set(want) - set(FIELDS) - {"files"})]
        if "files" in want:
            if not isinstance(want["files"], dict):
                out.append(f"apps.{app}.files: expected an object")
            else:
                for key, lines in sorted(want["files"].items()):
                    out += ([f"apps.{app}.files.{key}: not one of its files"] if not appfiles.declared(app, key)
                            else appfiles.lines_errors(f"apps.{app}.files.{key}", lines))
        for k, kind, said in (("image", str, "a string"), ("tag", str, "a string"),
                              ("overrides", dict, "an object")):
            if k in want and not isinstance(want[k], kind):
                out.append(f"apps.{app}.{k}: expected {said}")
        if "public" in want and want["public"] is not None and not isinstance(want["public"], str):
            out.append(f"apps.{app}.public: expected a hostname or null")
    unknown = set(doc) - {"declarations", "settings", "secrets", "apps"}
    out += [f"{k}: unknown key" for k in sorted(unknown)]
    return out


def plan(current: dict, wanted: dict, why: dict | None = None) -> list[dict]:
    """[{part, key, from, to, apply, why?}]: what applying `wanted` would change. Empty: nothing.
    `why` maps a change's key (`app` for an install, `app.field`, or `app` for all of its
    fields) to the reason it is not applied."""
    why = why or {}
    out = []
    have = current["settings"]
    for w, v in sorted(wanted.get("settings", {}).items()):
        if have.get(w) != v:
            out.append({"part": "settings", "key": w, "from": have.get(w), "to": v, "apply": True})
    for w in sorted(set(wanted.get("secrets", [])) - set(current["secrets"])):
        out.append({"part": "secrets", "key": w, "from": "unset", "to": "set", "apply": False,
                    "why": "a secret is asked, never in the document"})
    cur = current["apps"]
    for app, want in sorted(wanted.get("apps", {}).items()):
        if app not in cur:
            out.append(_held({"part": "apps", "key": app, "from": None, "to": "installed"}, why.get(app)))
            out += [_held({"part": "files", "key": f"{app}:{k}", "from": "absent", "to": appfiles.size(v)},
                          "after the install; apply again") for k, v in sorted((want.get("files") or {}).items())]
            continue
        have_files = cur[app].get("files") or {}
        for k, v in sorted((want.get("files") or {}).items()):
            if v != have_files.get(k):
                out.append(_held({"part": "files", "key": f"{app}:{k}", "from": appfiles.size(have_files.get(k)),
                                  "to": appfiles.size(v)},
                                 why.get(f"{app}.files") or why.get(app)))
        for field in FIELDS:
            if field in want and want[field] != cur[app].get(field):
                key = f"{app}.{field}"
                out.append(_held({"part": "apps", "key": key, "from": cur[app].get(field),
                                  "to": want[field]}, why.get(key) or why.get(app)))
    return out


FIELDS = ("image", "tag", "overrides", "public")


def _held(change: dict, reason: str | None) -> dict:
    return {**change, "apply": reason is None, **({"why": reason} if reason else {})}


def app_steps(changes: list[dict]) -> dict:
    """{app: {field: to}} for the applicable app changes; an install is `{"install": True}`,
    changed files `{"files": [key]}` (their content is the document's)."""
    out: dict = {}
    for c in changes:
        if c["part"] == "files" and c["apply"]:
            app, _, key = c["key"].partition(":")
            out.setdefault(app, {}).setdefault("files", []).append(key)
        if c["part"] != "apps" or not c["apply"]:
            continue
        app, _, field = c["key"].partition(".")
        out.setdefault(app, {})[field or "install"] = c["to"] if field else True
    return out


def settings_body(changes: list[dict]) -> dict:
    """The settings config PUT body for the applicable changes."""
    return {c["key"]: {"value": c["to"]} for c in changes if c["part"] == "settings" and c["apply"]}
