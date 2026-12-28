"""Synthetic routing check, normally started in Routing > Advanced > Run check.

Failed-job fallback only: python3 -m app.s5verify --failed-job <id>.
Uses the bundled public-domain painting and a generated PDF. Every new receipt
is tracked for undo; no rule is forced Live and duplicate items are preserved.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import registry, routing

PAINTING = Path(__file__).parent / "fixtures" / "s5-painting.jpg"


def pdf(tag: str) -> bytes:
    text = f"S5 verify {tag}".encode()
    stream = b"BT /F1 18 Tf 20 50 Td (" + text + b") Tj ET"
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 100]/Contents 4 0 R"
            b"/Resources<</Font<</F1 5 0 R>>>>>>",
            b"<</Length " + str(len(stream)).encode() + b">>stream\n" + stream + b"\nendstream",
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{i} 0 obj".encode() + o + b"endobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offs)
    out += f"trailer<</Size {len(objs) + 1}/Root 1 0 R>>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def eligible(con, payload):
    from . import accounts, jobs
    person = accounts.active(con, payload['person'])
    if not person or person['is_admin']:
        raise jobs.Failure('Run check requires an active non-administrator test person.')
    for app in (payload['photos'], payload['art'], payload['docs']):
        row = registry.get(con, app)
        if not row or not routing.reachable(con, row, payload['person']):
            raise jobs.Failure('The test person needs access to every selected app.')
        if not routing.route(row, 'resolve') or not routing.route(row, 'ingest'):
            raise jobs.Failure('Selected apps must support uploads and normal undo.')


def cleanup_job(con, issue, jid, recover=False):
    """Only newly created job receipts; duplicate destinations are never removed.

    An interrupted upload without its response is deliberately left visible. A retry
    may recover a newly created item, but a duplicate response cannot prove ownership.
    """
    from . import jobs
    job = jobs.get(con, jid)
    if not job or job['kind'] != 'check':
        raise ValueError('No routing check job.')
    report = []
    for row in con.execute('SELECT * FROM receipts WHERE job_id=? ORDER BY id DESC', (jid,)).fetchall():
        try:
            report.append(cleanup_receipt(con,issue,job,row,recover))
        except Exception:
            # Continue with siblings, while the durable receipt retains unresolved ownership.
            con.execute("UPDATE receipts SET detail='Check cleanup unavailable; retry cleanup.' WHERE id=?", (row['id'],))
            report.append({'receipt':row['id'],'state':'cleanup unavailable','status':0})
    return report


def cleanup_receipt(con,issue,job,row,recover):
    rid = row['id']
    if recover and row['result'] == 'pending':
        routing.attempt(con, issue, rid, allow_auto=False)
        row = con.execute('SELECT * FROM receipts WHERE id=?', (rid,)).fetchone()
        if row['result'] == 'duplicate':
            con.execute("UPDATE receipts SET detail='Interrupted check upload: duplicate ownership unknown.' WHERE id=?", (rid,))
            row = con.execute('SELECT * FROM receipts WHERE id=?', (rid,)).fetchone()
        elif row['result'] != 'delivered':
            con.execute("UPDATE receipts SET detail='Check delivery outcome unknown; retry cleanup.' WHERE id=?", (rid,))
            row = con.execute('SELECT * FROM receipts WHERE id=?', (rid,)).fetchone()
    unknown = row['result'] == 'pending' or 'unknown' in row['detail']
    if recover and row['uri'] and (unknown or row['result']=='undone' and row['detail']):
        status,_ = routing.resolve(con,issue,job['payload']['person'],row['uri'])
        app = registry.get(con,row['app'])
        if status == 404 and app and routing.reachable(con,app,job['payload']['person']):
            con.execute("UPDATE receipts SET result='undone',detail='' WHERE id=?",(rid,))
            row = con.execute('SELECT * FROM receipts WHERE id=?',(rid,)).fetchone()
            unknown = False
    if row['result'] in ('delivered', 'added'):
        status, _ = routing.undo(con, issue, job['payload']['person'], rid)
        if status == 200:
            status, _ = routing.resolve(con, issue, job['payload']['person'], row['uri'])
            app = registry.get(con,row['app'])
            confirmed = status==404 and app and routing.reachable(con,app,job['payload']['person'])
            state = 'removed' if confirmed else 'removal unconfirmed'
            if not confirmed:
                con.execute("UPDATE receipts SET detail='Check removal unconfirmed; retry cleanup.' WHERE id=?",(rid,))
        else:
            state = 'undo refused'
    else:
        status, state = 0, ('outcome unknown' if unknown else 'removal unconfirmed' if row['result']=='undone' and row['detail'] else 'removed' if row['result'] == 'undone' else 'preserved duplicate' if row['result'] == 'duplicate' else 'not delivered')
    if row['spool'] and row['result'] != 'pending':
        routing.finish_spool(con, row['spool'])
    return {'receipt': rid, 'state': state, 'status': status}

def cleanup_pending(con):
    return [dict(row) for row in con.execute("SELECT id,job_id,app,result FROM receipts WHERE job_id IS NOT NULL "
                "AND (result IN ('pending','delivered','added') OR detail LIKE '%unknown%' "
                "OR detail LIKE 'Check removal unconfirmed%' OR detail LIKE 'Check cleanup unavailable%') ORDER BY id DESC LIMIT 100")]


def run(ctx):
    from . import jobs
    payload, jid = ctx.job['payload'], ctx.job['id']
    eligible(ctx.con, payload)
    tag = 'hmc-check-' + jid
    checks = []
    def issue(person):
        ctx.check()
        eligible(ctx.con, payload)
        return ctx.issue(person)
    def send(name, mime, data, app):
        sp = routing.spool(ctx.con, payload['person'], name, mime, data)
        return routing.send(ctx.con, issue, payload['person'], sp['id'], [{'app': app}], job_id=jid)
    def check(ok, label):
        checks.append({'stage': label, 'pass': bool(ok)})
        if not ok:
            raise jobs.Failure(label + ' failed. Review cleanup, then retry or use the fallback.')
    try:
        ctx.progress('Upload painting', 0, 4)
        # A bounded JPEG comment makes each synthetic upload byte-distinct while retaining its image.
        image = PAINTING.read_bytes()
        comment = tag.encode()
        import struct
        image = image[:2] + b'\xff\xfe' + struct.pack('>H', len(comment)+2) + comment + image[2:]
        send(tag+'.jpg', 'image/jpeg', image, payload['photos'])
        source = ctx.con.execute("SELECT * FROM receipts WHERE job_id=? AND app=? AND parent IS NULL", (jid, payload['photos'])).fetchone()
        check(source and source['result'] == 'delivered', 'Painting upload')
        ctx.progress('Check automatic copy', 1, 4)
        copy = ctx.con.execute("SELECT * FROM receipts WHERE job_id=? AND parent=? AND app=? AND via='auto'", (jid, source['id'], payload['art'])).fetchone()
        check(copy and copy['result'] == 'delivered', 'Automatic copy under an existing Live rule')
        ctx.progress('Upload PDF', 2, 4)
        ids = send(tag+'.pdf', 'application/pdf', pdf(tag), payload['docs'])
        doc = ctx.con.execute('SELECT result FROM receipts WHERE id=?', (ids[0],)).fetchone()
        check(doc and doc['result'] == 'delivered', 'PDF upload')
        ctx.progress('Search', 3, 4)
        mine = {r[0] for r in ctx.con.execute('SELECT uri FROM receipts WHERE job_id=? AND uri IS NOT NULL', (jid,))}
        groups = list(routing.search(ctx.con, issue, payload['person'], tag))
        found = {g['app'] for g in groups if any(r['from'].get('uri') in mine for r in g['rows'])}
        check({payload[k] for k in ('photos','art','docs')} <= found, 'Search for this run')
    finally:
        ctx.con.execute('UPDATE jobs SET progress=? WHERE id=?',
                        (json.dumps({'phase':'Undo synthetic items','completed':3,'total':4}),jid))
        report = cleanup_job(ctx.con, ctx.issue, jid)
        result = {'checks': checks, 'cleanup': report}
        ctx.con.execute('UPDATE jobs SET result=? WHERE id=?', (json.dumps(result), jid))
    ctx.progress('Undo and confirm removal', 4, 4)
    check(all(r['state'] in ('removed','not delivered','preserved duplicate') for r in report), 'Undo and removal')
    return result


def publish(ctx, result):
    pass


if __name__ == '__main__':
    from . import jobs
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--failed-job', required=True)
    args = ap.parse_args()
    try:
        jid = jobs.recovery(args.failed_job, 'check')
        print('/_hmc/admin/tasks/check (job '+jid+')')
    except Exception:
        raise SystemExit('Fallback failed; inspect the operation and cleanup in HMC.')
