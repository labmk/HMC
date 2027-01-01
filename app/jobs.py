"""Durable in-process work. One worker, and a second one for the inflow run alone (HMC#507): it
waits for its hour and then runs for hours, and no other job is held up by either. No shell
commands or credentials in jobs.

Each request and result boundary checks cancellation and the deadline. The handler
publishes domain state in the same transaction as job success, never in a callback
after success. A killed process leaves a failed job on the next service start.
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
import sqlite3
import threading
import time

from . import db

ACTIVE = ("queued", "running")
DEADLINE = 15 * 60
# The actor of a job the schedule enqueues (modelreview.tick): not a handle (accounts.HANDLE has
# no colon), so no person can be it, and the admin check below does not apply to it.
SCHEDULED = "hmc:schedule"
SCHEDULABLE = ("modelreview",)
OWN_LANE = "inflow"
TIMED = (OWN_LANE, "loadrun")          # payload["when"]: now, or a HH:MM to start at
LATE = 30 * 60               # a start time missed by more than this is not made up by day
MEASURES = ("benchmark", "loadrun")    # jobs that measure the host: never beside an inflow run


def _scheduled(job) -> bool:
    return job["actor"] == SCHEDULED and job["kind"] in SCHEDULABLE


class Failure(Exception):
    """A short, operator-safe reason chosen by the service, never upstream bodies."""


class Cancelled(Failure):
    pass


def init(con):
    con.execute("""CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, subject TEXT NOT NULL,
        actor TEXT NOT NULL, state TEXT NOT NULL, progress TEXT NOT NULL,
        payload TEXT NOT NULL, result TEXT, error TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        created INTEGER NOT NULL, updated INTEGER NOT NULL)""")
    if "not_before" not in {r[1] for r in con.execute("PRAGMA table_info(jobs)")}:
        con.execute("ALTER TABLE jobs ADD COLUMN not_before INTEGER")
    con.execute("CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(state, created)")
    con.execute("CREATE INDEX IF NOT EXISTS jobs_subject ON jobs(kind, subject, created)")
    con.execute("CREATE TABLE IF NOT EXISTS job_secrets (name TEXT PRIMARY KEY, sealed TEXT NOT NULL)")


def view(row):
    if row is None:
        return None
    out = dict(row)
    for key in ("progress", "payload", "result"):
        out[key] = json.loads(out[key]) if out[key] else None
    return out


def get(con, jid):
    return view(con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())


def latest(con, kind, subject):
    return view(con.execute("SELECT * FROM jobs WHERE kind=? AND subject=? "
                            "ORDER BY created DESC, rowid DESC LIMIT 1", (kind, subject)).fetchone())


def busy(con, kind) -> bool:
    return con.execute("SELECT 1 FROM jobs WHERE kind=? AND state IN ('queued','running')", (kind,)).fetchone() is not None


def enqueue(con, kind, subject, actor, payload):
    # Explicit payload schema prevents accidentally persisting a bearer/password.
    validate(kind, subject, payload)
    # A rule's backfill is one at a time per rule (routing.request_backfill), not one in all.
    if kind not in ('measure', 'backfill') and busy(con, kind):
        raise ValueError('This operation is already queued or running.')
    con.execute("UPDATE jobs SET cancel_requested=1, state=CASE WHEN state='queued' "
                "THEN 'cancelled' ELSE state END, updated=? WHERE kind=? AND subject=? "
                "AND state IN ('queued','running')", (int(time.time()), kind, subject))
    jid, now = secrets.token_hex(12), int(time.time())
    start, phase = None, "Waiting for its turn"
    if kind in TIMED and payload["when"] != "now":
        from . import inflow
        start = inflow.start_at(con, payload["when"], now)
        phase = "Planned at " + inflow.clock(con, start)
    con.execute("INSERT INTO jobs(id,kind,subject,actor,state,progress,payload,created,updated,not_before) "
                "VALUES (?,?,?,?,'queued',?,?,?,?,?)",
                (jid, kind, subject, actor, json.dumps({"phase": phase, "completed": 0, "total": None}),
                 json.dumps(payload), now, now, start))
    db.audit(con, actor, "job.queued", jid, json.dumps({"kind": kind, "subject": subject}))
    return jid


def cancel(con, actor, jid):
    row = get(con, jid)
    if not row:
        return False
    con.execute("UPDATE jobs SET cancel_requested=1, state=CASE WHEN state='queued' "
                "THEN 'cancelled' ELSE state END, updated=? WHERE id=? AND state IN ('queued','running')",
                (int(time.time()), jid))
    db.audit(con, actor, "job.cancel", jid)
    return True


def sweep_interrupted(con):
    con.execute("UPDATE jobs SET state=CASE WHEN cancel_requested=1 THEN 'cancelled' ELSE 'failed' END, "
                "error='Service restarted during this job. Review cleanup and retry.', updated=? "
                "WHERE state='running'", (int(time.time()),))
    # APK publication was removed (the Android link is a setting); a job it left queued has no handler
    con.execute("UPDATE jobs SET state='failed', error='APK publication was removed from HMC.', updated=? "
                "WHERE kind='publish' AND state='queued'", (int(time.time()),))


class Context:
    def __init__(self, con, job, issue, stopping=None):
        self.con, self.job, self.issue = con, job, issue
        self.stopping = stopping or threading.Event()
        self.ends = time.monotonic() + DEADLINE
        self.owner_thread = threading.get_ident()

    def check(self):
        if self.stopping.is_set():
            raise Failure("Service stopped during this job. Review cleanup and retry.")
        if time.monotonic() >= self.ends:
            raise Failure("Job exceeded its time limit.")
        con = self.con if threading.get_ident() == self.owner_thread else db.connect(create=False)
        try:
            self._check(con)
        finally:
            if con is not self.con:
                con.close()

    def _check(self, con):
        current = get(con, self.job["id"])
        if not current or current["cancel_requested"] or current["state"] != "running":
            raise Cancelled("Cancelled.")
        if self.job["kind"] == "backfill":
            # A rule that leaves Live, or is measured again, ends its backfill: the threshold it
            # copies by is no longer the one decided on.
            row = con.execute("SELECT state, revision FROM rulesets WHERE id=?", (self.job["subject"],)).fetchone()
            if not row or row["state"] != "Live" or row["revision"] != self.job["payload"]["revision"]:
                raise Cancelled("The rule is no longer Live. Copy existing stopped.")
        if self.job["kind"] == "measure":
            row = con.execute("SELECT state, revision FROM rulesets WHERE id=?",
                                   (self.job["subject"],)).fetchone()
            if not row or row["state"] == "Stopped" or row["revision"] != self.job["payload"]["revision"]:
                raise Cancelled("Rule changed. This measurement was discarded.")
        elif not _scheduled(self.job):
            from . import accounts
            actor = accounts.active(con, self.job['actor'])
            if not actor or not actor['is_admin']:
                raise Cancelled('The administrator account is no longer active.')
            if self.job['kind'] == 'loadrun':
                person = accounts.active(con, self.job['subject'])
                if not person or person['is_admin']:
                    raise Cancelled('The test account is no longer eligible.')

    def progress(self, phase, completed=0, total=None):
        self.check()
        self.con.execute("UPDATE jobs SET progress=?, updated=? WHERE id=?",
                         (json.dumps({"phase": phase, "completed": completed, "total": total}),
                          int(time.time()), self.job["id"]))

    def timeout(self):
        self.check()
        return max(.1, min(30, self.ends - time.monotonic()))


def _pick(con, lane, now):
    """The queued row this lane starts next, or None. Called inside the lane's transaction."""
    running = {r[0] for r in con.execute("SELECT kind FROM jobs WHERE state='running'")}
    con.execute("UPDATE jobs SET state='failed', error='HMC was stopped or busy at the start time. Start it again.', "
                "updated=? WHERE kind IN (" + ",".join("?" * len(TIMED)) + ") AND state='queued' AND not_before<?",
                (now, *TIMED, now - LATE))
    if lane == OWN_LANE:
        if running & {OWN_LANE, *MEASURES}:
            return None
        return con.execute("SELECT * FROM jobs WHERE state='queued' AND cancel_requested=0 AND kind=? "
                           "AND COALESCE(not_before,0)<=? ORDER BY created, rowid LIMIT 1", (OWN_LANE, now)).fetchone()
    # Also serializes two accidentally started workers in one service database.
    if running - {OWN_LANE}:
        return None
    waits = (OWN_LANE, *MEASURES) if OWN_LANE in running else (OWN_LANE,)
    return con.execute("SELECT * FROM jobs WHERE state='queued' AND cancel_requested=0 AND kind NOT IN ("
                       + ",".join("?" * len(waits)) + ") AND COALESCE(not_before,0)<=? "
                       "ORDER BY created, rowid LIMIT 1", (*waits, now)).fetchone()


def run_one(issue, stopping=None, lane="main"):
    con = db.connect(create=False)
    job = None
    try:
        con.execute("BEGIN IMMEDIATE")
        row = _pick(con, lane, int(time.time()))
        if not row:
            con.commit()
            return False
        job = view(row)
        con.execute("UPDATE jobs SET state='running', updated=? WHERE id=?", (int(time.time()), job["id"]))
        con.commit()
        ctx = Context(con, job, issue, stopping)
        from . import accounts
        if job['kind'] != 'measure' and not _scheduled(job):
            actor = accounts.active(con, job['actor'])
            if not actor or not actor['is_admin']:
                raise Failure('The administrator account is no longer active.')
        service = handler(job['kind'])
        if job['kind'] == 'loadrun':
            ctx.ends = time.monotonic() + job['payload']['minutes'] * 60 + 120
        if job['kind'] == 'backfill':
            from . import backfill
            ctx.ends = time.monotonic() + backfill.DEADLINE
        if job['kind'] in (OWN_LANE, 'modelreview'):
            ctx.ends = time.monotonic() + service.DEADLINE
        result = service.run(ctx)
        con.execute("BEGIN IMMEDIATE")
        ctx.check()
        service.publish(ctx, result)
        con.execute("UPDATE jobs SET state='succeeded', result=?, error=NULL, progress=?, updated=? WHERE id=?",
                    (json.dumps(result, allow_nan=False), json.dumps({"phase": "Complete", "completed": 1, "total": 1}),
                     int(time.time()), job["id"]))
        db.audit(con, job["actor"], "job.succeeded", job["id"])
        con.commit()
        if job['kind'] == 'benchmark':    # a measured s/job and watts move the costs apps hold (1.42)
            try:
                from . import modelcat
                modelcat.push_costs(con, job['actor'])
                con.commit()
            except Exception:
                con.rollback()            # a hold that failed is retried by the next change, not the job's failure
    except Exception as exc:
        con.rollback()
        if job:
            reason = str(exc) if isinstance(exc, Failure) else "Job failed internally. Retry or use the fallback."
            state = "cancelled" if isinstance(exc, Cancelled) else "failed"
            con.execute("UPDATE jobs SET state=?, error=?, updated=? WHERE id=?",
                        (state, reason, int(time.time()), job["id"]))
            db.audit(con, job["actor"], "job." + state, job["id"], reason)
    finally:
        if job and job['kind'] in ('loadrun', OWN_LANE) and 'ctx' in locals():
            from . import accounts
            for client in getattr(ctx, 'load_clients', []):
                if client.refresh:
                    accounts.revoke(con, client.refresh)
        if job and job['kind'] == 'measure':
            from . import measure
            measure.cleanup(job["id"])
        con.close()
    return job is not None


def handler(kind):
    from . import measure, loadrun, s5verify
    from . import backfill, benchmark, inflow, modelreview
    return {'inflow': inflow, 'measure': measure, 'loadrun': loadrun, 'check': s5verify, 'backfill': backfill,
            'benchmark': benchmark, 'modelreview': modelreview}[kind]


def _when(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r'now|([01]\d|2[0-3]):[0-5]\d', value))


def validate(kind, subject, payload):
    from . import registry
    if not isinstance(payload, dict) or not isinstance(subject, str):
        raise ValueError('Unsupported job payload.')
    if kind in ('measure', 'backfill'):
        # A backfill may name the receipts to copy again (backfill.again_ids) instead of the source.
        again = kind == 'backfill' and set(payload) == {'revision', 'receipts'}
        ok = ((set(payload) == {'revision'} or again) and type(payload['revision']) is int
              and (not again or (isinstance(payload['receipts'], list) and 0 < len(payload['receipts']) <= 2000
                                 and all(type(x) is int for x in payload['receipts']))))
    elif kind == 'loadrun':
        from . import accounts
        ok = (bool(accounts.HANDLE.fullmatch(subject)) and set(payload) == {'when', 'minutes', 'clients'} and _when(payload['when'])
              and type(payload['minutes']) is int and 1 <= payload['minutes'] <= 30
              and type(payload['clients']) is int and 1 <= payload['clients'] <= 4)
    elif kind == 'check':
        from . import accounts
        ok = (set(payload) == {'person', 'photos', 'art', 'docs'} and subject == payload['person']
              and isinstance(payload['person'], str) and bool(accounts.HANDLE.fullmatch(payload['person']))
              and all(isinstance(payload[k], str) and registry.APP_NAME.fullmatch(payload[k]) for k in ('photos','art','docs'))
              and len({payload[k] for k in ('photos','art','docs')}) == 3)
    elif kind == 'inflow':
        from . import inflow
        ok = (subject == 'household' and set(payload) == {'when', 'scale'} and payload['scale'] in inflow.SCALES
              and _when(payload['when']))
    elif kind == 'benchmark':
        ok = subject == 'ollama' and payload == {}
    elif kind == 'modelreview':
        ok = subject == 'catalogue' and payload == {}
    else:
        ok = False
    if not ok:
        raise ValueError('Unsupported job payload.')


def secret_save(con, actor, person, value):
    """The load run's sign-in: one person's, sealed under their name, kept only if it signs them in."""
    from . import accounts, vault
    if accounts.throttled(con, person, 'loadrun'):
        raise ValueError('Too many wrong passphrases for this person. Wait a moment and try again.')
    if not isinstance(value, str) or len(value) > 1024 or not accounts.authenticate(con, person, value, 'loadrun'):
        raise ValueError('The username and passphrase do not match.')
    name = 'loadrun:' + person
    sealed = vault.seal(name, value)
    if not sealed:
        raise ValueError('Secret storage is unavailable on this HMC.')
    con.execute("DELETE FROM job_secrets WHERE name LIKE 'loadrun%'")
    con.execute("INSERT INTO job_secrets VALUES (?,?)", (name, sealed))
    db.audit(con, actor, 'setting-set', name, 'secret replaced')


def secret_get(con, person):
    from . import vault
    name = 'loadrun:' + person
    row = con.execute("SELECT sealed FROM job_secrets WHERE name=?", (name,)).fetchone()
    return vault.open_(name, row[0]) if row else None


def secret_person(con) -> str:
    """Whose passphrase is kept, or ''."""
    row = con.execute("SELECT name FROM job_secrets WHERE name LIKE 'loadrun:%'").fetchone()
    return row[0].partition(':')[2] if row else ''


def recovery(jid, kind, runner=None):
    """Thin CLI fallback: same account, bounds and job journal as the integrated button.

    Claim under the worker's SQLite lock. A fallback never races another running
    job, bypasses cleanup, or introduces another credential/host-execution path.
    """
    from . import tasks, tokens
    con, created, ctx = db.connect(create=False), None, None
    try:
        con.execute('BEGIN IMMEDIATE')
        previous = get(con, jid)
        if not previous or previous['kind'] != kind or previous['state'] != 'failed':
            raise Failure('Recovery requires a matching failed integrated job.')
        if con.execute("SELECT 1 FROM jobs WHERE state='running'").fetchone():
            raise Failure('Wait for the active service job before recovery.')
        created = tasks.again(con, previous['actor'], previous)
        con.execute("UPDATE jobs SET state='running' WHERE id=?", (created,))
        con.commit()
        ctx = Context(con, get(con, created), tokens.load_signer().issue)
        if kind == 'loadrun':
            ctx.ends = time.monotonic()+ctx.job['payload']['minutes']*60+120
        service = handler(kind)
        result = runner(ctx) if runner else service.run(ctx)
        con.execute('BEGIN IMMEDIATE')
        ctx.check()
        service.publish(ctx, result)
        con.execute("UPDATE jobs SET state='succeeded',result=?,error=NULL,progress=? WHERE id=?",
                    (json.dumps(result,allow_nan=False),json.dumps({'phase':'Complete','completed':1,'total':1}),created))
        db.audit(con,previous['actor'],'job.recovery',created)
        con.commit()
        return created
    except Exception as exc:
        con.rollback()
        if created:
            reason = str(exc) if isinstance(exc,Failure) else 'Recovery failed internally; inspect the job in HMC.'
            con.execute("UPDATE jobs SET state=?,error=? WHERE id=?",('cancelled' if isinstance(exc,Cancelled) else 'failed',reason,created))
        raise
    finally:
        if ctx:
            from . import accounts
            for client in getattr(ctx,'load_clients',[]):
                if client.refresh:
                    accounts.revoke(con,client.refresh)
        con.close()


async def loop(issue, lane="main", first=None):
    """One lane's worker; `first` runs once before it (what an interrupted run left behind)."""
    if first:
        try:
            await asyncio.to_thread(first)
        except Exception as e:
            print(f"hmc: {lane} jobs: start-up step failed: {type(e).__name__}", flush=True)
    stop = threading.Event()
    pending = None
    try:
        while True:
            pending = asyncio.create_task(asyncio.to_thread(run_one, issue, stop, lane))
            try:
                worked = await asyncio.shield(pending)
            except sqlite3.Error:
                worked = False
            if not worked:
                await asyncio.sleep(1 if lane == "main" else 5)
    finally:
        stop.set()
        if pending and not pending.done():
            await asyncio.shield(pending)
