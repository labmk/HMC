"""Rule measurement, using app scores and stdlib table arithmetic only.

Samples and sorting live in a temporary SQLite file on the data disk, not RAM.
The source issues one model-bound basis; every page and pool reuses it unchanged.
SHA identity plus attributable receipt links defines prevalence, corrected by a labelled
sample of source items when the administrator has labelled enough of it (LABEL_MIN). This is
not the old research benchmark's vector-neighbour labelling.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sqlite3
import time

from . import config, jobs, registry, routing

PAGE = 200
STRESS_SAMPLE = 4000
# The sample an administrator labels by hand, and how many labels it takes before they count.
# Identity alone saw Food in 2 of 1109 hmfoto photos (2026-11-14): copies the person never made
# are invisible to it, so the prevalence was far too low and the threshold caught about 1 %.
LABEL_SAMPLE = 100
LABEL_MIN = 30
_spec = importlib.util.spec_from_file_location("hmc_measure_contract", config.KIT / "tools/hmcontract.py")
_contract = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_contract)


def sample_path(jid):
    return config.DATA / "jobs" / (jid + ".sqlite")


def cleanup(jid):
    path = sample_path(jid)
    for suffix in ('', '-journal', '-wal', '-shm'):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def cleanup_interrupted():
    directory = config.DATA / "jobs"
    if directory.exists():
        for path in directory.glob("*.sqlite"):
            cleanup(path.stem)
        for suffix in ('-journal', '-wal', '-shm'):
            for path in directory.glob('*.sqlite' + suffix):
                path.unlink()


def choose_threshold(rows, counts, prevalence, precision=routing.READY_PRECISION, contamination=0.0):
    """Descending grouped scores: include ties together, keep the lowest passing positive.

    rows: (score, positive_count, source_other_count, stress_count). Grouping and
    ordering happen in SQLite, so memory is independent of corpus size.
    contamination: how many source-other items are expected to belong after all (the labelled
    sample's share applied to the unlabelled rest). They are assumed to score like the
    destination's items, so `contamination * recall` of the source hits are not false ones.
    """
    if not 0 < prevalence < 1 or any(counts.get(k, 0) <= 0 for k in ("positive", "source", "stress")):
        raise jobs.Failure("Positive prevalence and both negative pools must be known and non-empty.")
    tp = fo = fs = 0
    chosen = None
    for score, positive, source, stress in rows:
        tp += positive
        fo += source
        fs += stress
        if not positive:
            continue
        recall = tp / counts["positive"]
        estimates = []
        for name, hits in (("source", fo), ("stress", fs)):
            if name == "source" and contamination:
                fpr = max(0.0, hits - contamination * recall) / max(1.0, counts[name] - contamination)
            else:
                fpr = hits / counts[name]
            true_rate = recall * prevalence
            p = true_rate / (true_rate + fpr * (1 - prevalence))
            estimates.append({"name": name, "precision": p, "recall": recall,
                              "n": counts[name], "fpr": fpr})
        if all(e["precision"] >= precision for e in estimates):
            chosen = {"threshold": score, "recall": recall, "estimates": estimates}
    if chosen is None:
        raise jobs.Failure("No threshold passes both precision estimates. Adjust instructions or examples and measure again.")
    return chosen


class _OtherModel(Exception):
    """A stress app scores with another embedding model, so the relayed basis means nothing to it."""


def _collect(ctx, sample, rs, app, basis):
    row = registry.get(ctx.con, app)
    url = routing.route(row, "classify") if row else None
    if not url or row["state"] != "enrolled":
        raise jobs.Failure("A measurement app is unavailable or does not declare classify.")
    after, done, coverage = None, 0, None
    while True:
        ctx.progress("Scoring " + app, done, (coverage or {}).get("total"))
        body = {"all": True, "rulesets": [{k: rs[k] for k in ("id", "prompts", "examples")}],
                "limit": PAGE, "after": after}
        if basis is not None:
            body["basis"] = basis
        st, reply = routing._call("POST", url, ctx.issue(routing.GOVERNOR), json.dumps(body).encode(),
                                  "application/json", timeout=ctx.timeout(), max_reply=4 * 1024 * 1024)
        ctx.check()
        if st != 200:
            if st == 409 and isinstance(reply, dict) and reply.get("code") == "no_vectors":
                raise jobs.Failure("A measurement pool has no usable vectors. Enable embeddings and retry.")
            if st == 409 and isinstance(reply, dict) and reply.get("code") == "basis_model_mismatch" and basis:
                raise _OtherModel(app)
            raise jobs.Failure(f"{app} refused the classify request (HTTP {st}). Check its embeddings and retry.")
        if _contract.classify_all_errors(reply, [rs["id"]], app, PAGE, after):
            raise jobs.Failure("A classify page failed the pinned contract checks.")
        if basis is None:
            basis = reply["basis"]
        if reply["basis"] != basis or reply["model"] != basis[rs["id"]]["model"]:
            raise jobs.Failure("The model or scoring basis changed during measurement.")
        coverage = {k: reply[k] for k in ("total", "scored", "missing")}
        if coverage["missing"]:
            raise jobs.Failure("A measurement pool has missing or stale vectors. Complete embeddings and retry.")
        try:
            sample.executemany("INSERT INTO items(app,uri,sha,score,label,rank,labelled) VALUES (?,?,?,?,?,?,?)",
                [(app, item["from"]["uri"], item["sha256"], item["scores"][rs["id"]],
                  item["from"]["label"], hashlib.sha256((rs["id"] + app + item["from"]["uri"]).encode()).hexdigest(),
                  int(bool(rs.get("hint")) and rs["hint"] in (item.get("labels") or [])))
                 for item in reply["items"]])
        except sqlite3.IntegrityError:
            raise jobs.Failure("A classify pool repeated an item.") from None
        done += len(reply["items"])
        if reply["next"] is None:
            if not done:
                raise jobs.Failure("A measurement pool is empty.")
            # Live last-id pages permit additions. Deletions/gaps are allowed, but
            # a false early end is not certified as complete coverage.
            if done < coverage["scored"]:
                raise jobs.Failure("A classify pool ended before its reported coverage was complete.")
            return basis, {**coverage, "received": done}
        after = reply["next"]


def run(ctx):
    ctx.check()
    rs = next(r for r in routing.rulesets(ctx.con) if r["id"] == ctx.job["subject"])
    path = sample_path(ctx.job["id"])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # SQLite's own temporary sort files do not use Python's tempfile.tempdir.
    # The service has one measurement worker, and all its samples belong here.
    os.environ['SQLITE_TMPDIR'] = str(path.parent)
    cleanup(ctx.job["id"])
    sample = sqlite3.connect(path)
    path.chmod(0o600)
    sample.row_factory = sqlite3.Row
    sample.execute('PRAGMA temp_store=FILE')
    interrupted = []
    def checkpoint():
        try:
            ctx.check()
            return 0
        except jobs.Failure as exc:
            interrupted.append(exc)
            return 1
    sample.set_progress_handler(checkpoint, 50000)
    try:
        sample.executescript("""
            CREATE TABLE items(app TEXT, uri TEXT PRIMARY KEY, sha TEXT, score REAL, label TEXT, rank TEXT,
                               labelled INTEGER);
            CREATE INDEX items_sha ON items(sha);
            CREATE TABLE training(sha TEXT PRIMARY KEY);
            CREATE TABLE wrong(sha TEXT PRIMARY KEY);
            CREATE TABLE links(source TEXT, target TEXT, PRIMARY KEY(source,target));
            CREATE TABLE evaluation(pool TEXT, score REAL);
        """)
        basis, coverage = None, {}
        # A label rule (HMC#439) labels inside its own source: one pool, and its positives are
        # the items already carrying the label (contract 1.49) rather than copies elsewhere.
        label_rule = routing.is_label_rule(rs)
        pools = [rs["source"]] if label_rule else [rs["source"], rs["target"]]
        stress_apps = sorted(r["app"] for r in routing.apps_with(ctx.con, "classify") if r["app"] not in pools)
        if not stress_apps:
            raise jobs.Failure("No independent classify app is available for the stress pool.")
        for app in pools:
            basis, coverage[app] = _collect(ctx, sample, rs, app, basis)
        # The stress pool is scored with the source's basis, so only an app on the same embedding
        # model counts. One on another model (hmarchivist's text model beside hmfoto's image one)
        # refuses the basis and is left out, not fatal: it says nothing about this rule.
        for app in stress_apps:
            try:
                basis, coverage[app] = _collect(ctx, sample, rs, app, basis)
            except _OtherModel:
                sample.execute("DELETE FROM items WHERE app=?", (app,))
        if not any(app in coverage for app in stress_apps):
            raise jobs.Failure("No independent classify app uses the same embedding model for the stress pool.")
        ctx.progress("Comparing identities")
        for uri in rs["examples"]:
            found = sample.execute("SELECT sha FROM items WHERE uri=?", (uri,)).fetchone()
            if not found:
                raise jobs.Failure("A training example is missing from the scored pools.")
            sample.execute("INSERT OR IGNORE INTO training VALUES (?)", (found[0],))
        for row in ctx.con.execute("SELECT sha256 FROM rule_corrections WHERE rule_id=?", (rs["id"],)):
            if row[0]:
                sample.execute("INSERT OR IGNORE INTO wrong VALUES (?)", (row[0],))
        sample.execute('CREATE TABLE wrong_targets(uri TEXT PRIMARY KEY)')
        sample.executemany('INSERT OR IGNORE INTO wrong_targets VALUES (?)',
                           ((r[0],) for r in ctx.con.execute('SELECT target_uri FROM rule_corrections WHERE rule_id=?',
                                                            (rs['id'],)) if r[0]))
        # A parent link can establish overlap even when an app rewrote the bytes.
        for row in ctx.con.execute("SELECT p.uri,t.uri FROM receipts t JOIN receipts p ON p.id=t.parent "
                                   "WHERE p.app=? AND t.app=? AND t.result IN ('delivered','duplicate','added') "
                                   "AND p.uri IS NOT NULL", (rs["source"], rs["target"])):
            if sample.execute('SELECT 1 FROM items WHERE uri=? AND app=?', (row[1], rs['target'])).fetchone():
                sample.execute("INSERT OR IGNORE INTO links VALUES (?,?)", tuple(row))
        # Exclude an example's receipt-linked identity too, including rewritten bytes.
        sample.execute('''INSERT OR IGNORE INTO training SELECT s.sha FROM items s JOIN links l ON l.source=s.uri
            JOIN items t ON t.uri=l.target WHERE t.sha IN (SELECT sha FROM training)''')
        sample.execute('''INSERT OR IGNORE INTO training SELECT t.sha FROM items t JOIN links l ON l.target=t.uri
            JOIN items s ON s.uri=l.source WHERE s.sha IN (SELECT sha FROM training)''')
        sample.execute(f"""CREATE TABLE positives AS SELECT i.* FROM items i WHERE app=?
            {"AND labelled=1" if label_rule else ""}
            AND sha NOT IN (SELECT sha FROM training) AND sha NOT IN (SELECT sha FROM wrong)
            AND uri NOT IN (SELECT uri FROM wrong_targets)""", (rs["target"],))
        sample.execute("CREATE INDEX positive_sha ON positives(sha)")
        # A source item linked to a corrected copy is a negative even when the
        # destination changed bytes. Corrections persist after undo/retention.
        sample.execute("CREATE TABLE wrong_uris(uri TEXT PRIMARY KEY)")
        sample.executemany("INSERT OR IGNORE INTO wrong_uris VALUES (?)",
                           ((r[0],) for r in ctx.con.execute('SELECT source_uri FROM rule_corrections WHERE rule_id=?',
                                                            (rs['id'],)) if r[0]))
        sample.execute("""CREATE TABLE source AS SELECT i.*,
            (sha NOT IN (SELECT sha FROM wrong) AND uri NOT IN (SELECT uri FROM wrong_uris)
             AND (sha IN (SELECT sha FROM positives) OR uri IN (
                 SELECT l.source FROM links l JOIN positives p ON p.uri=l.target))) AS positive
            FROM items i WHERE app=? AND sha NOT IN (SELECT sha FROM training)""", (rs["source"],))
        total, overlap = sample.execute("SELECT count(*), coalesce(sum(positive),0) FROM source").fetchone()
        labels = _labels(ctx, sample, rs)
        known = overlap + labels["belongs"]
        if not total or not known or known == total:
            raise jobs.Failure("Source prevalence is zero or unknown, or no source-other items remain.")
        if labels["used"]:
            # Labelled Yes items leave the negatives; the rest of the unlinked items are
            # expected to hold the sample's share of positives too.
            sample.execute("UPDATE source SET positive=1 WHERE uri IN (SELECT uri FROM labels WHERE belongs)")
            share = labels["belongs"] / labels["labelled"]
            others = total - overlap
            prevalence = (overlap + share * others) / total
            contamination = share * (others - labels["labelled"])
        else:
            prevalence, contamination = overlap / total, 0.0
        sample.execute("INSERT INTO evaluation SELECT 'positive',score FROM positives")
        sample.execute("INSERT INTO evaluation SELECT 'source',score FROM source WHERE NOT positive")
        sample.execute("""INSERT INTO evaluation SELECT 'stress',score FROM items
            WHERE app NOT IN (?,?) AND sha NOT IN (SELECT sha FROM training)
            ORDER BY rank,uri LIMIT ?""", (rs["source"], rs["target"], STRESS_SAMPLE))
        sample.execute("CREATE INDEX evaluation_score ON evaluation(score)")
        counts = dict(sample.execute("SELECT pool,count(*) FROM evaluation GROUP BY pool"))
        rows = sample.execute("SELECT score, sum(pool='positive'), sum(pool='source'), sum(pool='stress') "
                              "FROM evaluation GROUP BY score ORDER BY score DESC")
        ctx.progress("Choosing threshold")
        def checked_rows():
            for i, row in enumerate(rows):
                if i % 1000 == 0:
                    ctx.check()
                yield row
        result = choose_threshold(checked_rows(), counts, prevalence, contamination=contamination)
        threshold = result["threshold"]
        # Existing destination identities/links do not need another copy. The
        # negative-pool label and the proposed-copy test are deliberately separate.
        # A label rule's destination holds every source item, so "already there" is the label
        # itself; by identity it would always propose nothing (Food, 2026-11-14: would label 0).
        there = ("NOT labelled" if label_rule else
                 "sha NOT IN (SELECT sha FROM items WHERE app=:target) AND uri NOT IN (SELECT source FROM links)")
        pending = f"""score>=:threshold AND {there}
            AND sha NOT IN (SELECT sha FROM wrong) AND uri NOT IN (SELECT uri FROM wrong_uris)"""
        args = {"threshold": threshold, "target": rs["target"]}
        proposed = sample.execute(f"SELECT count(*) FROM source WHERE {pending}", args).fetchone()[0]
        preview = [dict(r) for r in sample.execute(
            f"SELECT uri,label FROM source WHERE {pending} ORDER BY score DESC,uri LIMIT 5", args)]
        return {**result, "ruleset": rs["id"], "revision": rs["revision"], "job_id": ctx.job["id"],
                "model": basis[rs["id"]]["model"], "method": basis[rs["id"]]["method"], "basis": basis,
                "measured_at": int(time.time()), "coverage": coverage, "counts": counts,
                "source_count": total, "source_positive": overlap, "prevalence": prevalence,
                "labels": labels,
                "would_copy": proposed, "preview": preview, "identity": "sha256 and receipt links"}
    except sqlite3.OperationalError:
        if interrupted:
            raise interrupted[0] from None
        raise
    finally:
        sample.close()


def _labels(ctx, sample, rs):
    """Draw this rule's label sample and read the labels given so far.

    The sample is the first LABEL_SAMPLE unlinked source items in the rule's own hash order
    (`rank`), so it is uniform over them and the same from one measurement to the next; it is
    stored before the threshold is chosen, so a failed measurement can still be labelled. A
    label counts only while its item is still unlinked and in the sample: a later copy or
    link makes the identity answer it instead.
    """
    drawn = sample.execute("SELECT uri, sha, label FROM source WHERE NOT positive "
                           "ORDER BY rank, uri LIMIT ?", (LABEL_SAMPLE,)).fetchall()
    ctx.con.execute("DELETE FROM rule_label_sample WHERE rule_id=?", (rs["id"],))
    ctx.con.executemany("INSERT INTO rule_label_sample(rule_id,uri,sha256,label,pos) VALUES (?,?,?,?,?)",
                        [(rs["id"], r[0], r[1], r[2], i) for i, r in enumerate(drawn)])
    sample.execute("CREATE TABLE labels(uri TEXT PRIMARY KEY, belongs INTEGER)")
    sample.executemany("INSERT INTO labels VALUES (?,?)", ctx.con.execute(
        "SELECT l.uri, l.belongs FROM rule_labels l JOIN rule_label_sample s "
        "ON s.rule_id=l.rule_id AND s.uri=l.uri WHERE l.rule_id=?", (rs["id"],)).fetchall())
    labelled, belongs = sample.execute("SELECT count(*), coalesce(sum(belongs),0) FROM labels").fetchone()
    used = labelled >= LABEL_MIN
    if not used:
        sample.execute("DELETE FROM labels")
    return {"sample": len(drawn), "labelled": labelled, "belongs": belongs if used else 0,
            "used": used, "min": LABEL_MIN}


def publish(ctx, result):
    ctx.check()
    if not ctx.con.execute("UPDATE rulesets SET readiness=?, threshold=? WHERE id=? AND revision=? AND state='Trying'",
                           (json.dumps(result, allow_nan=False), result["threshold"], ctx.job["subject"],
                            ctx.job["payload"]["revision"])).rowcount:
        raise jobs.Cancelled("Rule changed. This measurement was discarded.")
