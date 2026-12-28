"""Copy existing: what a Live rule would have copied, from items its source held before it.

A kind rule (contract 2.4) pages the source's `kinds?kind=` instead: the source already decided
which items are of the kind, so nothing is scored and no basis is needed.

The source's `classify all` is paged with the rule's measured basis, as a measurement pages it,
and each item at or above the threshold is copied the way `routing.auto_route` copies a new one:
one at a time, as the person who pressed it, under a receipt for the source item so that Wrong
and Undo copies apply to these copies too. An item the source has not read has no score yet and
is left for the next run.
"""
from __future__ import annotations

import json
import time
from urllib.parse import quote

from . import db, instances, jobs, measure, registry, routing

# One item at a time (fetch, upload, answer) is slow on a large archive, and an item with a copy
# is skipped, so a run that ends on its limit is started again where it stopped.
DEADLINE = 6 * 3600
# A target that refuses or drops this many copies in a row is not taking them: stop, rather than
# leave one failed receipt per item of the archive.
FAIL_RUN = 5
# A refusal of this one file (its type, its size) says nothing about the target taking copies:
# hmfin refuses a zip or a tax-program file and takes the next PDF, so it is skipped, not failed.
ITEM_REFUSALS = ("HTTP 413", "HTTP 415")


def _had_copy(con, rs, uri, sha):
    """A live copy by this rule, found by the source item's address or by its bytes."""
    return con.execute(
        "SELECT 1 FROM receipts c WHERE c.rule_id=? AND c.via='auto' AND c.result IN ('pending','delivered','duplicate') "
        "AND (c.sha256=? OR c.parent IN (SELECT id FROM receipts WHERE app=? AND uri=?)) LIMIT 1",
        (rs["id"], sha, rs["source"], uri)).fetchone() is not None


def _was_wrong(con, rs, uri, sha):
    return con.execute("SELECT 1 FROM rule_corrections WHERE rule_id=? AND (sha256=? OR source_uri=?)",
                       (rs["id"], sha, uri)).fetchone() is not None


def _source_receipt(con, rs, handle, item):
    """The receipt a copy hangs from, as an app's own event writes one (`added`). An item that has
    one already (an upload, an event) keeps it."""
    uri = item["from"]["uri"]
    row = con.execute("SELECT id FROM receipts WHERE app=? AND uri=? AND result='added' ORDER BY id DESC",
                      (rs["source"], uri)).fetchone()
    if row:
        return row["id"]
    return con.execute("INSERT INTO receipts(at, handle, sha256, app, uri, label, via, result, detail) "
                       "VALUES (?,?,?,?,?,?,'ui','added','Copy existing')",
                       (int(time.time()), handle, item["sha256"], rs["source"], uri, item["from"]["label"])).lastrowid


def _copy(ctx, rs, source, item):
    """One item's outcome: copied, had (a copy exists or the target held it), wrong, skipped (its
    bytes could not be fetched, or the target does not take this file), failed, or None below
    the threshold."""
    con, actor = ctx.con, ctx.job["actor"]
    uri, sha = item["from"]["uri"], item["sha256"]
    if not routing.is_kind_rule(rs) and item["scores"][rs["id"]] < rs["threshold"]:
        return None
    if _had_copy(con, rs, uri, sha):
        return "had"
    if _was_wrong(con, rs, uri, sha):
        return "wrong"
    return _deliver(con, ctx.issue, actor, rs, source, uri, sha, lambda: _source_receipt(con, rs, actor, item))


def _deliver(con, issue, actor, rs, source, uri, sha, parent):
    """Fetch the source item and send it to the rule's target: copied, had, skipped or failed.
    `parent` gives the source receipt once the bytes are in hand."""
    target = routing.person_target(con, rs["target"], actor, rs["source"])     # HMC#670: theirs
    if not target:
        return "failed"
    picks = [{"app": target["app"], "hint": rs["hint"], "rule_id": rs["id"],
              "measurement_id": None if routing.is_kind_rule(rs) else (rs["readiness"] or {}).get("job_id")}]
    # The bytes come from the source's `file` route and stay only for this delivery (send ends them).
    sid = routing._fetch_item(con, issue, {"uri": uri, "handle": actor, "sha256": sha}, source, picks)
    if not sid:
        return "skipped"
    try:
        [rid] = routing.send(con, issue, actor, sid, picks, via="auto", parent=parent())
    except Exception as exc:
        routing.finish_spool(con, sid)      # a spool that no receipt holds would sit until retention
        db.audit(con, routing.GOVERNOR, "route.backfill", uri, type(exc).__name__)
        return "failed"
    row = con.execute("SELECT result, detail FROM receipts WHERE id=?", (rid,)).fetchone()
    if row["result"] == "refused" and ((row["detail"] or "").startswith(ITEM_REFUSALS)
                                       or " limit of " in (row["detail"] or "")):
        return "skipped"
    return {"delivered": "copied", "duplicate": "had"}.get(row["result"], "failed")


# Copy again: a rule's copy that is not in the target (undone, refused, failed) is sent once more
# from its source item, one at a time from the receipt (its ↻) or for a filtered list (a job).
AGAIN = ("undone", "refused", "failed")
AGAIN_MAX = 2000


def _again_row(con, rid):
    return con.execute("SELECT c.*, p.app AS source_app, p.uri AS source_uri FROM receipts c "
                       "JOIN receipts p ON p.id=c.parent WHERE c.id=?", (rid,)).fetchone()


def _again(con, issue, rs, source, r):
    """One receipt copied again, as the person the copy was made for: had when a live copy
    exists, skipped when the receipt is not a copy that can be sent again."""
    if r["result"] not in AGAIN or not r["source_uri"]:
        return "skipped"
    if _had_copy(con, rs, r["source_uri"], r["sha256"]):
        return "had"
    return _deliver(con, issue, r["handle"], rs, source, r["source_uri"], r["sha256"], lambda: r["parent"])


def _no_target(con, rs, handle):
    """Why the person has no instance of the rule's target to copy into, else None (HMC#670)."""
    if routing.person_target(con, rs["target"], handle, rs["source"]):
        return None
    if not any(routing.route(r, "ingest") for r in instances.of_product(con, instances.product_of(con, rs["target"]))):
        return f"{rs['target']} is unavailable or does not take uploads."
    return f"You have no access to {rs['target']}."


def _endpoints(con, rs, handle):
    """(source, None) when the rule's apps can serve and take a copy for this person, else (None, why)."""
    source = registry.get(con, rs["source"])
    if not source or source["state"] != "enrolled" or not routing.route(source, "file"):
        return None, f"{rs['source']} cannot serve its files."
    if not routing.reachable(con, source, handle):
        return None, f"No access to {source['app']}."
    why = _no_target(con, rs, handle)
    if why:
        return None, why.replace("You have no", "No")
    return source, None


def copy_again(con, issue, actor, rid, admin=False):
    """The receipt's ↻: (status, words)."""
    r = _again_row(con, rid)
    if not r or (r["handle"] != actor and not admin) or r["via"] != "auto" or not r["rule_id"]:
        return 404, "No rule copy to send again."
    if r["result"] not in AGAIN:
        return 409, f"Nothing to copy again ({r['result']})."
    rs = routing.get_ruleset(con, r["rule_id"])
    if not rs:
        return 409, "The rule that made this copy is gone."
    if rs["state"] != "Live":
        return 409, "Copy again needs a Live rule. Start copying first."
    source, why = _endpoints(con, rs, r["handle"])
    if why:
        return 409, why
    outcome = _again(con, issue, rs, source, r)
    db.audit(con, actor, "receipt.again", r["source_uri"], json.dumps({"receipt": rid, "outcome": outcome}))
    return {"copied": (200, "copied"), "had": (200, "already there")}.get(
        outcome, (502, f"Not copied to {rs['target']}. The new receipt says why."))


def again_ids(con, rid, results, pattern="", window=(None, None), app=None, via=None, sources=None, by_rule=False):
    """The rule copies a filtered list shows that can be sent again: the newest per source item,
    none whose item has a live copy, oldest first, at most AGAIN_MAX. `rid` None is every rule's
    (Activity's Copy all); `by_rule` groups the ids by the rule that made them."""
    if via not in (None, "auto"):
        return {} if by_rule else []
    rows = routing.receipts(con, None, app, "auto", AGAIN_MAX * 2, None,
                            [x for x in (results or AGAIN) if x in AGAIN], pattern, rule=rid, window=window,
                            sources=sources)
    seen, out = set(), []
    for r in rows:                      # newest first: the first per parent and rule is the one sent
        if (r["parent"], r["rule_id"]) in seen or not r["rule_id"]:
            continue
        seen.add((r["parent"], r["rule_id"]))
        out.append((r["id"], r["rule_id"]))
    out = sorted(out)[:AGAIN_MAX]
    if not by_rule:
        return [i for i, _ in out]
    grouped: dict[str, list[int]] = {}
    for i, rule in out:
        grouped.setdefault(rule, []).append(i)
    return grouped


def _pages(ctx, rs, url):
    """A kind rule's items: `GET <kinds>?kind=&after=&limit=` pages, each checked against the pinned
    contract, and yields each item. The source gives no total, so progress counts what was examined."""
    after = None
    while True:
        q = f"?kind={quote(rs['kind'])}&limit={measure.PAGE}" + (f"&after={quote(after)}" if after else "")
        st, reply = routing._call("GET", url + q, ctx.issue(routing.GOVERNOR), timeout=ctx.timeout(),
                                  max_reply=4 * 1024 * 1024)
        ctx.check()
        if st != 200:
            raise jobs.Failure(f"The kinds request failed (HTTP {st}). Retry later.")
        if measure._contract.kind_items_errors(reply, rs["source"], measure.PAGE):
            raise jobs.Failure("A kinds page failed the pinned contract checks.")
        for item in reply["items"]:
            yield item
        if reply["next"] is None:
            return
        after = reply["next"]


def run(ctx):
    con, actor = ctx.con, ctx.job["actor"]
    ctx.check()
    rs = routing.get_ruleset(con, ctx.job["subject"])
    if "receipts" in ctx.job["payload"]:
        return _again_run(ctx, rs)
    kind = routing.is_kind_rule(rs)
    basis = (rs["readiness"] or {}).get("basis")
    source = registry.get(con, rs["source"])
    target = routing.person_target(con, rs["target"], actor, rs["source"]) if source else None
    enrolled = bool(source and source["state"] == "enrolled")
    url = routing.route(source, "kinds" if kind else "classify") if enrolled else None
    if kind and not url:
        raise jobs.Failure("The source does not declare kinds.")
    if not kind and (not basis or not url):
        raise jobs.Failure("The source does not declare classify, or the rule has no measured basis.")
    if not routing.route(source, "file"):
        raise jobs.Failure(f"{rs['source']} cannot serve its files, so existing items cannot be copied.")
    if not routing.reachable(con, source, actor):
        raise jobs.Failure(f"You have no access to {source['app']}.")
    if not target:
        raise jobs.Failure(_no_target(con, rs, actor))
    tally = {"examined": 0, "copied": 0, "had": 0, "wrong": 0, "skipped": 0, "failed": 0}
    after, failing = None, 0
    if kind:
        for item in _pages(ctx, rs, url):
            ctx.progress(f"Copying to {rs['target']}: {tally['copied']} copied", tally["examined"], None)
            tally["examined"] += 1
            outcome = _copy(ctx, rs, source, item)
            if outcome:
                tally[outcome] += 1
            failing = failing + 1 if outcome == "failed" else 0
            if failing >= FAIL_RUN:
                raise jobs.Failure(f"{rs['target']} is not taking the copies. Check it and run Copy existing again.")
        return {**tally, "unread": 0, "ruleset": rs["id"], "revision": rs["revision"]}
    while True:
        body = {"all": True, "rulesets": [{k: rs[k] for k in ("id", "prompts", "examples")}],
                "limit": measure.PAGE, "after": after, "basis": basis}
        st, reply = routing._call("POST", url, ctx.issue(routing.GOVERNOR), json.dumps(body).encode(),
                                  "application/json", timeout=ctx.timeout(), max_reply=4 * 1024 * 1024)
        ctx.check()
        if st != 200:
            code = reply.get("code") if isinstance(reply, dict) else None
            if st == 409 and code == "no_vectors":
                raise jobs.Failure(f"{rs['source']} has read none of its items yet.")
            if st == 409 and code == "basis_model_mismatch":
                raise jobs.Failure("The source's model changed. Measure the rule again.")
            raise jobs.Failure(f"The classify request failed (HTTP {st}). Retry later.")
        if measure._contract.classify_all_errors(reply, [rs["id"]], rs["source"], measure.PAGE, after):
            raise jobs.Failure("A classify page failed the pinned contract checks.")
        if reply["basis"] != basis or reply["model"] != basis[rs["id"]]["model"]:
            raise jobs.Failure("The model or scoring basis changed during copying.")
        for item in reply["items"]:
            ctx.progress(f"Copying to {rs['target']}: {tally['copied']} copied", tally["examined"], reply["scored"])
            tally["examined"] += 1
            outcome = _copy(ctx, rs, source, item)
            if outcome:
                tally[outcome] += 1
            failing = failing + 1 if outcome == "failed" else 0
            if failing >= FAIL_RUN:
                raise jobs.Failure(f"{rs['target']} is not taking the copies. Check it and run Copy existing again.")
        if reply["next"] is None:
            return {**tally, "unread": reply["missing"], "ruleset": rs["id"], "revision": rs["revision"]}
        after = reply["next"]


def _again_run(ctx, rs):
    """Copy all again: the receipts the list named, each as its ↻ would send it."""
    source, why = _endpoints(ctx.con, rs, ctx.job["actor"])
    if why:
        raise jobs.Failure(why)
    ids = ctx.job["payload"]["receipts"]
    tally = {"examined": 0, "copied": 0, "had": 0, "wrong": 0, "skipped": 0, "failed": 0}
    failing = 0
    for rid in ids:
        ctx.progress(f"Copying again to {rs['target']}: {tally['copied']} copied", tally["examined"], len(ids))
        tally["examined"] += 1
        r = _again_row(ctx.con, rid)
        outcome = _again(ctx.con, ctx.issue, rs, source, r) if r and r["rule_id"] == rs["id"] else "skipped"
        tally[outcome] += 1
        failing = failing + 1 if outcome == "failed" else 0
        if failing >= FAIL_RUN:
            raise jobs.Failure(f"{rs['target']} is not taking the copies. Check it and copy again.")
    return {**tally, "unread": 0, "again": len(ids), "ruleset": rs["id"], "revision": rs["revision"]}


def publish(ctx, result):
    ctx.check()
    db.audit(ctx.con, ctx.job["actor"], "ruleset.backfilled", result["ruleset"], json.dumps(result))
