"""The attention light (HMC#47, docs/architecture.md).

"Does anything need me?" for the household. Items are DERIVED when read, from rows and files HMC
already keeps; nothing is scanned on read. An item closes by itself when its condition clears,
because it is no longer derived. Stored is only what a person or a message did: acknowledgements
(`attention_ack`) and notification state (`attention_notify`, `attention_sent`).

Item text never carries a secret: it is built from app names, setting keys, ref ids, op states
and the already scrubbed gate error phrases, never a response body or value.

Notifications go to the S6c Alarm Telegram chat through `settings.tg_send`, from `tick()`, which
rides on HMC's one periodic loop (`backup.loop`): they must fire with no admin present.
"""
from __future__ import annotations

import datetime
import json
import re
import sqlite3
import time

from . import agent, backup, config, db, inflow, ops, registry, releasenotes, selfupdate
from . import settings as hmcset

RANK = {"red": 2, "yellow": 1}
BACKUP_MAX_AGE = 48 * 3600     # a daily snapshot, plus a day of slack
UPDATES_EVERY = 900            # the governed apps' newer tags: one listing per app, seconds each
# HMC's own newer tags are looked at on every tick: one registry listing. Hourly missed a release
# published just after HMC started (1.29.1 stayed unlit for the hour after 1.29.0 booted).
REASON_MAX = 200
APP_KINDS = ("ai-escalation", "ai-loop", "gate", "health", "holding", "newer", "oom", "people", "waiting")   # keys `<kind>:<app>...` about that app

# The kernel's OOM kills of the last OOM_WINDOW, every store and the host (agent `oom.kills`):
# written by the tick, read by items(). A kill restarts a pod with no trace HMC kept otherwise:
# hmfoto was killed twice on 2026-11-16 and nothing said so. A failed look keeps the last list.
OOM_WINDOW = 86400
OOM: dict = {"at": 0.0, "kills": []}


def refresh_oom(now: float) -> None:
    try:
        out = agent.call("hmc", "oom.kills", seconds=OOM_WINDOW)
    except (agent.Error, agent.Unreachable):
        return
    OOM.update(at=now, kills=[k for k in out.get("kills") or [] if isinstance(k, dict)])


# Contract 2.14 (spec §11 `attention`): what waits on the household's admin inside an app's own
# menu, a Telegram chat to approve. any approval, Telegram chats included,
# shall show in the attention center; a waiting chat was seen only by opening the app's plugin list.
# Read on the tick with the governor's token; a failed or malformed read keeps the last good list.
WAITING: dict = {"at": 0.0, "apps": {}}     # app -> [{id, text, node}]


def refresh_waiting(con, now: float) -> None:
    import logging
    from . import appmenu, catalogue, routing, tokens
    token, declared = None, set()
    for row in registry.all_apps(con):
        rel = routing.contract(row).get("attention") if row["state"] == "enrolled" else None
        if not isinstance(rel, str) or not rel:
            continue
        declared.add(row["app"])
        token = token or tokens.load_signer().issue(registry.GOVERNOR)
        st, body = appmenu.call("GET", row, rel, token, timeout=appmenu.TIMEOUT)
        errs = [f"HTTP {st}"] if st != 200 else catalogue._reader().attention_errors(body)
        if errs:
            logging.getLogger("hmc.attention").warning("%s attention not read: %s", row["app"], "; ".join(errs[:3]))
            continue
        WAITING["apps"][row["app"]] = body["items"]
    for app in set(WAITING["apps"]) - declared:
        del WAITING["apps"][app]
    WAITING["at"] = now


def _waiting_items(names: dict) -> list[dict]:
    from . import pages
    out = []
    for app, waiting in sorted(WAITING["apps"].items()):
        if app not in names:
            continue
        for w in waiting:
            out.append(_item(f"waiting:{app}/{w['id']}", "yellow", f"{names[app]}: {w['text']}",
                             pages.menu_url(app, w["node"]), names[app],   # the node's page; a group's path redirects to its own
                             "Waiting for you", w["text"]))
    return out


def _household_tz(con):
    """The household's timezone (central ref hm/timezone), or None for HMC's own (UTC in the
    container): a kill at 02:12 in Berlin read 01:12 in the first live item."""
    import zoneinfo
    from . import central
    try:
        name = central.ref_fields(central.get_ref(con, "hm/timezone")).get("value") or ""
        return zoneinfo.ZoneInfo(name) if name else None
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, sqlite3.Error):
        return None


def _oom_items(names: dict, now: float, tz=None) -> list[dict]:
    """One red item per killed app (a pod HMC knows) or other container or host process, while
    a kill is inside the window. It closes by itself a day after the last kill."""
    groups: dict = {}
    for k in OOM["kills"]:
        if not isinstance(k.get("at"), int) or now - k["at"] > OOM_WINDOW:
            continue
        pod, box = k.get("pod"), k.get("container")
        if inflow.RUN_POD.match(pod or box or ""):
            continue             # an inflow run's throwaway instance: the run's own verdict names it
        if k.get("by_hand"):
            continue             # a `podman run` that met its own limit: no service broke, its caller saw it end
        who = pod if pod in names else (box or k.get("task") or "unknown")
        groups.setdefault(who, []).append(k)
    out = []
    for who, ks in sorted(groups.items()):
        ks.sort(key=lambda k: k["at"])
        last, n = ks[-1], len(ks)
        app = who in names
        name = names[who] if app else who
        when = datetime.datetime.fromtimestamp(last["at"], tz).strftime("%H:%M")
        times = "once" if n == 1 else f"{n} times"
        size = f", at {last['rss'] / 2 ** 30:.1f} GiB" if isinstance(last.get("rss"), int) else ""
        facts = [fact("Kills in the last day", n), fact("Last", when), fact("Process", last.get("task") or "?")]
        if last.get("container"):
            facts.append(fact("Container", last["container"]))
        if size:
            facts.append(fact("Memory at the kill", f"{last['rss'] / 2 ** 30:.1f} GiB"))
        out.append(_item(f"oom:{who}", "red",
                         f"{name} ran out of memory: the kernel killed it {times} in the last day, "
                         f"last at {when}{size}.",
                         f"/_hmc/ops/{who}" if app else "/_hmc/system", name, "Killed for memory",
                         f"The kernel killed it {times} in the last day for running out of memory; "
                         "what was in flight was lost.", facts))
    return out


# The last look for newer releases: HMC's own newer tags, per governed app with a newer release
# the tag it ran and the newest above it (`apps`, the items), and every governed app's decision
# (`plan`, updates.py: the System list and the Deployment fold's line). Written by the tick, and HMC's by the settings page that
# lists them anyway (a page must not wait on the registry for the light alone); a failed look
# keeps the previous answer rather than reading as "none".
UPDATES: dict = {"at": 0.0, "hmc": [], "apps": {}, "plan": {}, "hmc_repo": None, "hmc_notes": None,
                 "hmc_read": False}
# A failed look is tried once more after this many seconds, and is not stamped, so the next tick
# tries again. A self-update restarts the agent a second after the new HMC's first tick: that look
# failed, was stamped, and a fresh process has no previous answer, so every app's update was
# gone for UPDATES_EVERY (2.20.1, 2026-11-06).
RETRY_AFTER = 10
# The agent's installed files against this image's. A state other than 'current' is reported only
# once two checks in a row agree (`seen` is the previous one): a self-update starts the new HMC
# first and installs its agent files only once it is healthy, so the new HMC's first tick reads
# the old agent and saw drift, then the agent's restart read as unreachable (2.20.0, 2026-11-06).
BOOTSTRAP = {'state': 'unchecked', 'files': [], 'seen': None}


def refresh_bootstrap():
    import hashlib
    root = config.ROOT
    paths = {'hmc_agent.py': root/'agent/hmc_agent.py', 'VERSION': root/'VERSION',
             'hmc-agent.service': root/'agent/hmc-agent.service'}
    paths.update({'driver/'+p.name: p for p in (root/'agent/driver').glob('*.py')})
    try:
        actual = agent.call('hmc', 'bootstrap.status')['files']
        expected = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in paths.items()}
        changed = sorted(name for name in expected.keys() | actual.keys() if expected.get(name) != actual.get(name))
        seen = ('drift', tuple(changed)) if changed else ('current', ())
    except (agent.Error, OSError, KeyError, TypeError):
        seen = ('unreachable', ())
    if seen[0] == 'current' or seen == BOOTSTRAP.get('seen'):
        BOOTSTRAP.update(state=seen[0], files=list(seen[1]))
    BOOTSTRAP['seen'] = seen


def note_hmc_status(hs: dict) -> None:
    """Keep HMC's newer tags from an hmc_status answer. One with tags_error lists no tags: that is
    a failed look, not "up to date", so the previous answer stays."""
    if hs.get("repo"):
        UPDATES["hmc_repo"] = hs["repo"]
    if not hs.get("tags_error"):
        UPDATES["hmc"] = list(hs.get("tags") or [])
        UPDATES["hmc_read"] = True


def refresh_hmc() -> None:
    try:
        note_hmc_status(agent.call("hmc", "hmc_status"))
    except agent.Error:
        pass


def refresh_updates(con, now: float | None = None) -> None:
    """HMC's newer tags, then, with the updates module on, a row per HMC app (updates.decide)
    and the releases to raise. One app's failed listing keeps that app's previous row, marked
    stale: GitHub's and Docker Hub's anonymous limits are shared by the whole host, and a known
    row must not turn into "unknown" for it (hmrelwatch's rule)."""
    from . import catalogue, images, modules, updates
    refresh_hmc()
    rows = None
    for attempt in range(2):
        try:
            rows = ops.overview(con, "hmc")
            break
        except agent.Error:
            if not attempt:
                time.sleep(RETRY_AFTER)
    if rows is None:
        return          # the previous answer stays, and the next tick looks again
    plan, apps = {}, {}
    watch = "updates" in modules.on(con)
    for r in rows:
        cur = r.get("tag")
        if not watch or r["owner"] != "hmc" or r["app"] == "hmc":
            continue        # a hand app: HMC cannot update it. HMC itself: refresh_hmc
        old = UPDATES["plan"].get(r["app"])
        if r.get("tags_error") and old and old["tag"] == cur and old["decision"] != "floating":
            row = old | {"stale": r["tags_error"]}
        else:
            found = catalogue.entry_of(r["app"])
            entry = found[1] if found else {}
            tags = updates.supported(cur, r["tags_available"], entry.get("line"))
            row = {"tag": cur, **updates.decide(cur, tags, r.get("tags_error"), entry.get("latest", False)),
                   "stale": None}
        # Update as the Status fold does: our registry image through its label (image and latest
        # manifest); a local image, or a third-party one, which carries no HMC label, image only.
        local = (r.get("image") or "").startswith("localhost/")
        row["how"] = "update" if local or catalogue.entry_of(r["app"]) else "refresh"
        plan[r["app"]] = row
        if row["decision"] in ("update", "hold"):
            apps[r["app"]] = {"tag": cur, "newest": row["newest"], "how": row["how"],
                              "decision": row["decision"], "reason": row["reason"],
                              "notes": _notes(r["app"], r.get("image") or "", cur, row["newest"])}
    newer = selfupdate.newer(UPDATES["hmc"])
    if newer and UPDATES.get("hmc_repo"):
        t = max(newer, key=selfupdate.tag_key)
        run = selfupdate.current_tag()
        UPDATES["hmc_notes"] = releasenotes.notes(None, run, t, images.changes(f"{UPDATES['hmc_repo']}:{t}"))
    UPDATES["plan"], UPDATES["apps"] = plan, apps
    UPDATES["at"] = time.time() if now is None else now


def _notes(app: str, image: str, running: str, newest: str) -> dict:
    """What the newest release brings: a catalogue app from its entry's `notes:`, one of our own
    images (a sibling of HMC's repository) from the hm.changes label the newest image carries."""
    from . import catalogue, images
    found = catalogue.entry_of(app)
    if found:
        return releasenotes.notes(found[1].get("notes"), running, newest)
    repo = image.rpartition(":")[0] if ":" in image.rpartition("/")[2] else image
    mine = (UPDATES.get("hmc_repo") or "").rpartition("/")[0]
    if mine and repo.rpartition("/")[0] == mine:
        return releasenotes.notes(None, running, newest, images.changes(f"{repo}:{newest}"))
    return releasenotes.notes(None, running, newest)


def _update_items(con, names: dict, last_ok: dict) -> list[dict]:
    """Yellow "a newer release exists" items. The key carries the tag, so a later release is a new
    item (notified once, acknowledged on its own) and an acknowledged one does not hide it. An
    app's item needs the updates module; HMC's own does not, it is the core."""
    from . import modules, updates
    out = []
    newer = selfupdate.newer(UPDATES["hmc"])
    if newer:
        t = max(newer, key=selfupdate.tag_key)
        run = selfupdate.current_tag()
        n = UPDATES.get("hmc_notes") or releasenotes.notes(None, run, t)
        out.append(_item(f"newer:hmc@{t}", "yellow", releasenotes.sentence("HMC", run, t, n), "/_hmc/system",
                         "HMC", "Update available", "", _versions(t, run) + releasenotes.facts(n))
                   | {"update": {"action": "/_hmc/admin/hmc/update", "tag": t, "running": run}})
    if "updates" not in modules.on(con):
        return out
    for app, u in sorted(UPDATES["apps"].items()):
        cur = u["tag"]
        done = last_ok.get(app)
        if done and updates.newer(cur, [done]):
            cur = done      # updated since the last look: the cache must not offer what runs now
        if not updates.newer(cur, [u["newest"]]):
            continue
        # Update right here, as the Status fold's own button does; Open lands on the app page
        # with Status open
        how = u.get("how") or ("update" if u.get("local") else "refresh")
        # current, new, what's new, what may break, each once. The
        # update/hold decision is not repeated: a hold is a major step, said as a breaking change.
        n = u.get("notes") or releasenotes.notes(None, cur, u["newest"])
        facts = _versions(u["newest"], cur) + releasenotes.facts(n)
        out.append(_item(f"newer:{app}@{u['newest']}", "yellow",
                         releasenotes.sentence(names.get(app, app), cur, u["newest"], n),
                         f"/_hmc/ops/{app}/status", names.get(app, app), "Update available", "", facts)
                   | {"update": {"action": f"/_hmc/ops/{app}/{how}", "tag": u["newest"], "running": cur}})
    return out


def _item(key: str, severity: str, text: str, href: str, subject: str = "", status: str = "",
          reason: str = "", facts: list | None = None) -> dict:
    """HMC#332 (contract 1.27): `text` is the one-sentence story for a notification; the header
    (subject, status, reason) and `facts` are what a client shows, so none has to parse `text`."""
    return {"key": key, "severity": severity, "text": text, "href": href, "subject": subject,
            "status": status, "reason": reason, "facts": facts or []}


def op_reason(detail: str | None) -> str:
    """An operation's detail as a reason: without systemctl's pointer to the journal (the item is
    where the reader looks, not journalctl) and the agent's layer prefixes."""
    d = re.sub(r'\s*See "systemctl status.*?for details\.', "", detail or "", flags=re.S)
    d = " ".join(d.replace("apply: host: ", "apply: ").split())
    return (d if d.endswith(".") else d + ".") if d else "No reason was recorded."


def fact(label: str, value) -> dict:
    return {"label": label, "value": str(value)}


def _versions(available: str, running: str) -> list[dict]:
    return [fact("Running", running), fact("Available", available)]


def _backup_item(now: float) -> dict | None:
    if backup.LAST_ERROR is not None:
        why = f"{backup.LAST_REASON}." if backup.LAST_REASON else "No reason was recorded."
        return _item("backup:hmc", "red", f"HMC's own snapshot failed: {why}",
                     "/_hmc/audit", "HMC", "Snapshot failed", why)
    snaps = sorted((config.DATA / "backups").glob(backup.DAILY))
    if not snaps:
        return None     # the loop has not run yet; a failure would have set LAST_ERROR
    age = now - snaps[-1].stat().st_mtime
    if age > BACKUP_MAX_AGE:
        hours = int(age // 3600)
        return _item("backup:hmc", "red", f"HMC's newest own snapshot is {hours} hours old.",
                     "/_hmc/audit", "HMC", "Snapshot too old", f"Its newest own snapshot is {hours} hours old.",
                     [fact("Newest snapshot", snaps[-1].name)])
    return None


def _unread(key: str) -> bool:
    """True while the source of `key` has not answered once in this process, so the item's absence
    says nothing about its condition. HMC#396 ("got reset after HMC
    update"): a fresh process starts with empty caches, and a read before the first look deleted
    every acknowledgement of a release, agent or off-host item, so the same item came
    back unacknowledged once the look filled the cache."""
    from . import offsite
    if key.startswith("newer:hmc@"):
        return not UPDATES.get("hmc_read")
    if key.startswith("newer:"):
        return not UPDATES["at"]
    if key.startswith("bootstrap:"):
        return BOOTSTRAP["state"] == "unchecked"
    if key.startswith("offsite:"):
        return offsite.WATCH["copies"] is None
    # Operator, 2026-11-19 ("dismissed items continue to come back after HMC restart"):
    # the OOM kills, the space report and the origin state are caches too, and #396 left them out.
    # `oom:hmc-hmc` was dismissed four times in three days: every restart read an empty kill list,
    # deleted the dismissal, and the tick's first look brought the same kill back undismissed.
    if key.startswith("oom:"):
        return not OOM["at"]
    if key.startswith("waiting:"):
        return not WAITING["at"]
    if key.startswith("space:"):
        from . import space
        return space.REPORT["data"] is None
    if key.startswith("origin:"):
        from . import origin
        return origin.STATE["data"] is None
    return False


# The money items add up the month's AI calls, the one part of the count that grows with use
# (HMC#733). They are kept a minute, for the limits they were read with; all else is read live.
SPEND_KEEP = 60
SPEND: dict = {"key": None, "at": 0.0, "items": []}


def _spend_items(con, now: float) -> list[dict]:
    global SPEND
    from . import aiprofile, ladder
    key = (str(db.path()), ladder.limits(con))
    kept = SPEND
    if kept["key"] != key or not 0 <= now - kept["at"] < SPEND_KEEP:
        kept = {"key": key, "at": now, "items": aiprofile.attention_items(con, now) + ladder.attention_items(con, now)}
        SPEND = kept
    return [dict(i) for i in kept["items"]]      # items() writes the ack into each


def items(con, now: float | None = None) -> list[dict]:
    """Every open item, worst first, each with its ack (or None). Also clears the acks whose
    item cleared or rose in severity, so a returning item colours the light again."""
    now = time.time() if now is None else now
    out: list[dict] = []
    if BOOTSTRAP['state'] in ('drift', 'unreachable'):
        # The header's reason and the facts say different things: the reason once repeated `text`,
        # so the item showed one sentence twice and never said which file.
        repair = fact('Repair', 'Run hmc-install as root on the host; a repair run reinstalls the agent '
                                'from this image. Installing it stays outside HMC.')
        if BOOTSTRAP['state'] == 'drift':
            files = BOOTSTRAP['files']
            out.append(_item('bootstrap:agent', 'red', 'Installed agent files differ from this HMC image.',
                             '/_hmc/system', 'Host agent', 'Installation differs',
                             f"{len(files)} of its files differ from this image.",
                             [fact('Files', ', '.join(files)), repair]))
        else:
            out.append(_item('bootstrap:agent', 'red', 'The host agent did not answer its installation check.',
                             '/_hmc/system', 'Host agent', 'Check unavailable',
                             'It did not answer twice in a row, or it is too old to know the check.', [repair]))
    names = {}
    for r in registry.all_apps(con):
        names[r["app"]] = r["label"] or r["name"] or r["app"]
        try:
            gate = json.loads(r["gate"] or "{}")
        except ValueError:
            gate = {}
        if isinstance(gate, dict) and gate.get("error"):
            out.append(_item(f"gate:{r['app']}", "red",
                             f"{names[r['app']]} failed its contract check: {gate['error']}.",
                             f"/_hmc/registry/{r['app']}", names[r["app"]], "Contract check failed",
                             f"{gate['error']}."))
    last_ok = {}
    for r in con.execute("SELECT o.app, o.kind, o.state, o.to_image, o.detail FROM ops o JOIN "
                         "(SELECT app, MAX(id) id FROM ops GROUP BY app) m ON o.id = m.id"):
        name = names.get(r["app"], r["app"])
        if r["state"] == "ok" and ops.repo_tag(r["to_image"]):
            last_ok[r["app"]] = ops.repo_tag(r["to_image"])
        # The status names the operation once; the reason is the operation's own detail. It read
        # "Retire failed / The last retire failed. / bckp: the last retire failed. / Operation
        # retire": four sayings of the kind, none of why.
        if r["state"] == "unhealthy":
            status, reason = f"Health check failing after {r['kind']}", "It is running, but its health check fails."
        elif r["state"] == "failed":
            status, reason = f"{r['kind'].capitalize()} failed", op_reason(r["detail"])
        else:
            continue
        out.append(_item(f"health:{r['app']}", "red", f"{name}: {status.lower()}: {reason}",
                         f"/_hmc/ops/{r['app']}", name, status, reason))
    from . import appstate
    for app, key, ref, err in appstate.refused(con):
        name = names.get(app, app)
        out.append(_item(f"holding:{app}/{key}", "red",
                         f"{name} cannot take {ref} for {key}; it uses its own value.", f"/_hmc/admin/apps/{app}",
                         name, "Value refused", f"{err}.",
                         [fact("Household value", ref), fact("Setting", key)]))
    out.extend(_oom_items(names, now, _household_tz(con)))
    out.extend(_waiting_items(names))
    b = _backup_item(now)
    if b:
        out.append(b)
    up = con.execute("SELECT value FROM settings WHERE key='hmc.update.last'").fetchone()
    try:
        up = json.loads(up["value"]) if up else None
    except ValueError:
        up = None
    if up and up.get("state") in ("rolled_back", "failed"):
        # selfupdate.py: kept until a later update succeeds.
        state = up["state"].replace("_", " ")
        out.append(_item("update:hmc", "red", f"HMC's update to {up.get('to')} {state}: {up.get('detail')}",
                         "/_hmc/system", "HMC", f"Update {state}", f"{up.get('detail')}",
                         [fact("Update to", up.get("to"))]))
    if not con.execute("SELECT 1 FROM settings WHERE key='recovery.hash'").fetchone():
        # G15: an instance set up before 1.22.0 (or whose admin never made one) has no way back
        # if every admin is locked out. Clears itself when a code is made.
        out.append(_item("recovery:hmc", "yellow", "No recovery code exists: make one and keep it "
                         "in the offline kit.", "/_hmc/system", "HMC", "No recovery code",
                         "Make one and keep it in the offline kit."))
    out += _update_items(con, names, last_ok)
    from . import away, hostaudit, instreq, modelreview, models, offsite, origin, persons, retire, routing, sendto, space
    out += routing.attention_items(con)
    out += persons.attention_items(con)
    out += models.attention_items(con)
    out += _spend_items(con, now)
    out += modelreview.attention_items(con)
    out += retire.attention_items(con)
    out += hostaudit.attention_items(con, now)
    out += offsite.attention_items(now)
    out += space.attention_items(con, now)
    out += origin.attention_items(con, now)
    out += instreq.attention_items(con)
    out += away.attention_items(con)
    out += sendto.attention_items(con)

    for i in out:
        # 1.51: the app an item is about, for its Home tile (badges.py). Only the kinds whose key
        # names an installed app by construction; an offsite copy or a mount named like an app is
        # not about it. `badge` names an app's own badge item; none of HMC's items is one yet.
        kind, _, rest = i["key"].partition(":")
        app = rest.split("/")[0].split("@")[0] if kind in APP_KINDS else ""
        i.setdefault("app", app if app in names else None)
        i.setdefault("badge", None)
    current = {i["key"]: i["severity"] for i in out}
    acks = {a["key"]: a for a in con.execute("SELECT * FROM attention_ack")}
    stale = [k for k, a in acks.items() if not _unread(k)
             and (k not in current or RANK[current[k]] > RANK[a["severity"]])]
    for k in stale:
        con.execute("DELETE FROM attention_ack WHERE key=?", (k,))
        acks.pop(k)
    for i in out:
        a = acks.get(i["key"])
        i["ack"] = dict(a) if a else None
    out.sort(key=lambda i: (i["ack"] is not None, -RANK[i["severity"]], i["key"]))
    return out


def dismissed(i: dict) -> bool:
    return bool(i["ack"] and i["ack"].get("dismissed"))


def for_user(found: list[dict], handle: str | None) -> list[dict]:
    """Household items plus this person's uploads; None is the household monitoring view."""
    return [i for i in found if handle is None or i.get("handle", handle) == handle]


def listed(found: list[dict]) -> list[dict]:
    """The items a list shows: a dismissed one is left out until its ack is cleared."""
    return [i for i in found if not dismissed(i)]


def summary(found: list[dict]) -> dict:
    """The light: worst unacknowledged severity ('green' when none) and the counts."""
    open_ = [i for i in found if not i["ack"]]
    red = sum(1 for i in open_ if i["severity"] == "red")
    yellow = len(open_) - red
    # the contract's four keys (spec §4); a dismissed item is in none of them
    gone = sum(1 for i in found if dismissed(i))
    return {"level": "red" if red else "yellow" if yellow else "green", "red": red, "yellow": yellow,
            "acked": len(found) - len(open_) - gone}


def light(handle: str | None = None) -> dict | None:
    """The bar's light, with its own connection (the bar is drawn by layout, which has none).
    None when it cannot be read: the bar then shows no light rather than a wrong green."""
    try:
        con = db.connect()
        try:
            return summary(for_user(items(con), handle))
        finally:
            con.close()
    except Exception as e:      # the bar must render whatever happens here
        print(f"hmc: attention light unreadable: {e}", flush=True)
        return None


def acknowledge(con, actor: str, key: str, reason: str = "", dismiss: bool = False) -> str | None:
    """None on success, else why not. A red item needs a reason; it goes into the audit.
    `dismiss` also takes the item off the list; an already acknowledged one keeps its reason."""
    item = next((i for i in for_user(items(con), actor) if i["key"] == key), None)
    if item is None:
        return "That item is no longer open."
    reason = " ".join(reason.split())[:REASON_MAX] or (item["ack"] or {}).get("reason") or ""
    if item["severity"] == "red" and not reason:
        return f"A red item needs a reason to be {'dismissed' if dismiss else 'acknowledged'}."
    con.execute("INSERT INTO attention_ack(key, severity, by, at, reason, dismissed) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET severity=excluded.severity, by=excluded.by, "
                "at=excluded.at, reason=excluded.reason, dismissed=excluded.dismissed",
                (key, item["severity"], actor, int(time.time()), reason, int(dismiss)))
    db.audit(con, actor, "attention-dismiss" if dismiss else "attention-ack", key,
             f"severity={item['severity']}" + (f" reason={reason}" if reason else ""))
    return None


# --- notifications ----------------------------------------------------------------

def _sender():
    token, _ = hmcset.alarm_token()
    chat, _ = hmcset.alarm_chat()
    if not (token and chat):
        return None
    return lambda text: hmcset.tg_send(token, chat, text)[0] == 200


def notify(con, now: float | None = None, send=None) -> list[str]:
    """Send what the limits allow; returns the keys sent (and '*digest'). `send(text) -> bool` is
    the Alarm chat sender by default; nothing is marked sent unless it says True."""
    now = int(time.time() if now is None else now)
    found = items(con, now)
    # Occurrence bookkeeping first: it must run in quiet hours and with no Telegram too, or an
    # item that cleared and returned meanwhile would look like the same occurrence.
    rows = {r["key"]: r for r in con.execute("SELECT * FROM attention_notify")}
    current = {i["key"]: i for i in found}
    for k, r in rows.items():
        if k not in current and r["opened_at"] is not None:
            con.execute("UPDATE attention_notify SET opened_at=NULL WHERE key=?", (k,))
    for k, i in current.items():
        r = rows.get(k)
        if r is None:
            con.execute("INSERT OR IGNORE INTO attention_notify(key, severity, opened_at) VALUES (?,?,?)",
                        (k, i["severity"], now))
        elif r["opened_at"] is None or r["severity"] != i["severity"]:
            con.execute("UPDATE attention_notify SET severity=?, opened_at=? WHERE key=?",
                        (i["severity"], now if r["opened_at"] is None or RANK[i["severity"]] > RANK[r["severity"]]
                         else r["opened_at"], k))
    con.execute("DELETE FROM attention_sent WHERE ts < ?", (now - 86400,))
    send = send or _sender()
    if send is None or hmcset.quiet_now(now):
        return []
    window = int(hmcset.get("attention.key_hours", con)) * 3600
    cap = int(hmcset.get("attention.hour_max", con))
    rows = {r["key"]: r for r in con.execute("SELECT * FROM attention_notify")}
    due = []
    for i in found:
        if i["ack"]:
            continue
        r = rows[i["key"]]
        if r["sent_at"] is not None and now - r["sent_at"] < window:
            continue
        if i["severity"] == "yellow" and r["sent_for"] == r["opened_at"]:
            continue        # a yellow item is sent once per occurrence and never repeats
        due.append(i)
    sent_hour = con.execute("SELECT COUNT(*) FROM attention_sent WHERE ts >= ? AND key != '*digest'",
                            (now - 3600,)).fetchone()[0]
    out = []

    def mark(i):
        con.execute("UPDATE attention_notify SET sent_at=?, sent_for=opened_at WHERE key=?", (now, i["key"]))

    room = max(0, cap - sent_hour)
    for i in due[:room]:
        word = "Broken" if i["severity"] == "red" else "New"
        if send(f"HMC attention, {word}: {i['text']} {config.ORIGIN}{i['href']}"):
            mark(i)
            con.execute("INSERT INTO attention_sent(ts, key) VALUES (?,?)", (now, i["key"]))
            out.append(i["key"])
    rest = due[room:]
    digest_hour = con.execute("SELECT COUNT(*) FROM attention_sent WHERE ts >= ? AND key = '*digest'",
                              (now - 3600,)).fetchone()[0]
    if rest and not digest_hour:
        red = sum(1 for i in rest if i["severity"] == "red")
        text = (f"HMC attention: {len(rest)} more open item(s) ({red} broken) past this hour's limit. "
                f"{config.ORIGIN}/_hmc/attention")
        if send(text):
            for i in rest:
                mark(i)
            con.execute("INSERT INTO attention_sent(ts, key) VALUES (?,?)", (now, "*digest"))
            out.append("*digest")
    return out


def tick(now: float | None = None) -> None:
    """One pass of the periodic loop: HMC's newer tags every pass, the
    apps' every UPDATES_EVERY and the off-host copies every offsite.WATCH_EVERY, then notify."""
    now = time.time() if now is None else now
    try:
        con = db.connect(create=False)
    except sqlite3.OperationalError:
        return          # no database yet (first start, or a test that removed it)
    try:
        refresh_bootstrap()
        if now - UPDATES["at"] >= UPDATES_EVERY:
            refresh_updates(con, now)
        else:
            refresh_hmc()
        refresh_oom(now)
        refresh_waiting(con, now)
        from . import images, offsite     # imported here: offsite -> services -> metrics -> attention
        images.refresh(con, now)
        if now - offsite.WATCH["at"] >= offsite.WATCH_EVERY:
            offsite.watch(con, now)
        notify(con, now)
    finally:
        con.close()
