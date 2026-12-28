"""Synthetic routing journey for Claude's browser acceptance, never deployed apps.

python3 tests/browser/routing_fixture.py /tmp/hmc-routing-browser
The directory receives origin and synthetic credentials. Touch its done file to
stop. Upload distinct small image files through HMC to exercise real copying,
then mark their target receipts Wrong. HMC_FIXTURE_MEASURE_FAILURE=1 starts with
missing vectors; /_hmc/demo/measurement toggles failure through an admin POST.
"""
import asyncio
import hashlib
import json
import os
import socket
import sys
import tempfile
import threading
import time
from email import policy
from email.parser import BytesParser
from pathlib import Path

root = Path(__file__).resolve().parents[2]
state = Path(sys.argv[1])
state.mkdir(parents=True, exist_ok=True)
temporary = Path(tempfile.mkdtemp(prefix='hmc-routing-fixture-'))
sock = socket.socket()
sock.bind(('127.0.0.1', 0))
port = sock.getsockname()[1]
sock.close()
origin = f'http://127.0.0.1:{port}'
os.environ.update(HMC_DATA=str(temporary / 'data'), HMC_ORIGIN=origin, HMC_INSECURE_COOKIE='1')
sys.path.insert(0, str(root))
import uvicorn
from fastapi import Request
from fastapi.responses import HTMLResponse
from app import accounts, agent, backup, db, onboard, routing, selfupdate, web

MODEL = 'synthetic-model'
failures = {'enabled': os.environ.get('HMC_FIXTURE_MEASURE_FAILURE') == '1'}
def item(app, i, score, digest=None):
    return {'from': {'app': app, 'uri': f'hm://{app}/photo/{i}', 'label': f'Synthetic picture {i}'},
            'sha256': digest or f'{i:064x}', 'scores': {'art': score}}
pools = {
    'source': [item('source', i, .8 if i % 2 else .9) for i in range(1, 21)]
              + [item('source', i, .85 if i == 21 else .1) for i in range(21, 41)],
    'target': [item('target', i, .8 if i % 2 else .9) for i in range(1, 21)],
    'stress': [item('stress', i, .2, f'{1000+i:064x}') for i in range(1, 7)]}


def synthetic_call(method, url, token, body=None, ctype=None, **kw):
    app = url.split('//', 1)[1].split('.', 1)[0]
    if method in ('GET', 'DELETE'):
        from urllib.parse import parse_qs, urlsplit
        uri = parse_qs(urlsplit(url).query)['uri'][0]
        row = next((r for r in pools[app] if r['from']['uri'] == uri), None)
        if row is None:
            return 404, None
        if method == 'GET':
            return 200, {'uri': uri, 'kind': 'photo', 'label': row['from']['label'],
                         'url': 'photos/' + uri.rsplit('/', 1)[1],
                         'thumb': 'photos/' + uri.rsplit('/', 1)[1] + '/thumb'}
        pools[app][:] = [row for row in pools[app] if row['from']['uri'] != uri]
        return 204, None
    if url.endswith('/ingest'):
        data = body if isinstance(body, bytes) else b''.join(body)
        message = BytesParser(policy=policy.default).parsebytes(
            b'MIME-Version: 1.0\r\nContent-Type: ' + ctype.encode() + b'\r\n\r\n' + data)
        fields = {p.get_param('name', header='content-disposition'): p.get_payload(decode=True)
                  for p in message.iter_parts()}
        digest = fields.get('sha256', hashlib.sha256(fields['file']).hexdigest().encode()).decode()
        existing = next((i for i in pools[app] if i['sha256'] == digest), None)
        if existing:
            return 200, {'from': existing['from'], 'duplicate': True}
        iid = max(int(i['from']['uri'].rsplit('/', 1)[1]) for i in pools[app]) + 1
        row = item(app, iid, .99, digest)
        pools[app].append(row)
        return 201, {'from': row['from'], 'duplicate': False}
    request = json.loads(body)
    basis = request.get('basis', {'art': {'model': MODEL, 'method': 'zero-shot', 'scales': {}}})
    if not request.get('all'):
        return 200, {'model': MODEL, 'basis': basis, 'scores': {'art': .99}}
    after = int(request.get('after') or 0)
    remaining = [i for i in pools[app] if int(i['from']['uri'].rsplit('/', 1)[1]) > after]
    page = remaining[:7]
    # Give the browser a visible, real item-count progression.
    time.sleep(.15)
    missing = 1 if failures['enabled'] else 0
    return 200, {'items': page, 'model': MODEL, 'basis': basis,
                 'next': page[-1]['from']['uri'].rsplit('/', 1)[1] if len(remaining) > 7 else None,
                 'total': len(pools[app]) + missing, 'scored': len(pools[app]), 'missing': missing}


routing._call = synthetic_call
def no_agent(*args, **kwargs):
    raise agent.Unreachable('Synthetic fixture has no host agent')
agent.transport = no_agent
async def idle(also=()):
    await asyncio.Event().wait()
backup.loop = idle
selfupdate.start_check = lambda: None
web.attention.tick = lambda now=None: None


@web.app.post('/_hmc/demo/measurement')
async def set_failure(request: Request):
    con = db.connect()
    try:
        _, early = web._page_user(request, con, admin=True)
        if early:
            return early
        failures['enabled'] = bool((await request.json()).get('fail'))
        return failures
    finally:
        con.close()


def synthetic_png(iid: str) -> bytes:
    """A 64x48 flat colour per item, made here: no person's photo, no image library."""
    import struct, zlib
    n = int(iid) if iid.isdigit() else 0
    rgb = bytes(((n * 53) % 256, (n * 97) % 256, (n * 151) % 256))
    raw = b''.join(b'\x00' + rgb * 64 for _ in range(48))
    chunk = lambda kind, data: (struct.pack('>I', len(data)) + kind + data
                                + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 64, 48, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


@web.app.get('/{app}/photos/{iid}/thumb')
def synthetic_thumb(app: str, iid: str):
    from fastapi.responses import Response
    return Response(synthetic_png(iid), media_type='image/png')


@web.app.get('/{app}/photos/{iid}')
def synthetic_picture(request: Request, app: str, iid: str):
    from app import pages
    con = db.connect()
    try:
        user, early = web._page_user(request, con)
        if early:
            return early
        row = next((r for r in pools.get(app, []) if r['from']['uri'].rsplit('/', 1)[1] == iid), None)
        if row is None:
            return HTMLResponse('No synthetic picture', status_code=404)
        return HTMLResponse(pages.layout('Synthetic picture', '<p>' + pages.e(row['from']['label']) + '</p>', user,
                                         back='/_hmc/routing'))
    finally:
        con.close()


db.init()
con = db.connect()
accounts.create_first_admin(con, 'synthetic', 'Synthetic', 'synthetic amber river stone')
onboard.finish(con, 'synthetic')
for app in pools:
    doc = {'classify': 'classify', 'resolve': 'resolve', 'ingest': {'url': 'ingest', 'accepts': ['image/*']}}
    con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                "VALUES (?,?,?,?,?,'enrolled','{}',0)", (app, app.title(), f'http://{app}.invalid/', '/' + app, json.dumps(doc)))
    con.execute("INSERT INTO access(app,handle,level,at) VALUES (?,'synthetic','admin',0)", (app,))
routing.save_ruleset(con, 'synthetic', {'id': 'art', 'label': 'Paintings', 'source': 'source',
                                     'target': 'target', 'prompts': ['synthetic painting']})
con.close()
server = uvicorn.Server(uvicorn.Config(web.app, host='127.0.0.1', port=port, log_level='error'))
thread = threading.Thread(target=server.run, daemon=True)
thread.start()
while not server.started:
    time.sleep(.05)
(state / 'origin').write_text(origin)
(state / 'credentials.json').write_text(json.dumps({'user': 'synthetic', 'passphrase': 'synthetic amber river stone'}))
print(origin, flush=True)
try:
    while not (state / 'done').exists():
        time.sleep(.5)
finally:
    server.should_exit = True
    thread.join(35)
