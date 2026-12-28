"""Synthetic operational-button acceptance for Claude; no live forge, host or apps.

python3 tests/browser/buttons_fixture.py /tmp/hmc-buttons-browser
The directory receives origin and synthetic credentials. Touch done to stop.
POST /_hmc/demo/buttons {"fail":true} toggles check/adoption failures.
Load runs use this local HMC and stub app pages; authentication and jobs are real.
Copies and host health are synthetic.
"""
import asyncio
import fcntl
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


root=Path(__file__).resolve().parents[2]
state=Path(sys.argv[1]);state.mkdir(parents=True,exist_ok=True)
lock=(state/'fixture.lock').open('w')
try:
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit('This fixture directory already has a running server; use another directory.')
(state/'done').unlink(missing_ok=True)
temporary=Path(tempfile.mkdtemp(prefix='hmc-buttons-'))
sock=socket.socket();sock.bind(('127.0.0.1',0));port=sock.getsockname()[1];sock.close()
origin='http://127.0.0.1:'+str(port)
os.environ.update(HMC_DATA=str(temporary/'data'),HMC_ORIGIN=origin,HMC_INSECURE_COOKIE='1')
sys.path.insert(0,str(root))
sys.path.insert(0,str(root/'agent'))
import uvicorn
from fastapi import Request
from fastapi.responses import HTMLResponse
from app import accounts,agent,backup,config,db,jobs,onboard,routing,selfupdate,web
import hmc_agent as A
from driver.fake import FakeDriver

config.SECRETS_KEY=b's'*32
failures={'fail':False}
items={}


async def idle(also=()):
    await asyncio.Event().wait()
backup.loop=idle
selfupdate.start_check=lambda:None
web.attention.tick=lambda now=None:None


def call(method,url,token,body=None,ctype=None,**kw):
    if method=='POST':
        if failures['fail']:
            return 503,None
        app=urlsplit(url).hostname.split('.')[0]
        uri='hm://'+app+'/synthetic/'+str(len(items)+1)
        items[uri]=True
        return 201,{'from':{'app':app,'uri':uri,'label':'Synthetic item'}}
    uri=parse_qs(urlsplit(url).query)['uri'][0]
    if method=='DELETE':
        items.pop(uri,None)
        return 204,None
    return (200,{'from':{'uri':uri}}) if uri in items else (404,None)
routing._call=call


def automatic(con,issue,rid):
    receipt=con.execute('SELECT * FROM receipts WHERE id=?',(rid,)).fetchone()
    if receipt['app']=='photos':
        return routing.send(con,issue,'hmobile-test',receipt['spool'],[{'app':'art'}],via='auto',parent=rid)
    return []
routing.auto_route=automatic


def search(con,issue,person,tag,**kw):
    return [{'app':app,'rows':[{'from':{'uri':r[0]}} for r in con.execute(
        'SELECT uri FROM receipts WHERE app=? AND job_id IS NOT NULL AND filename LIKE ?',(app,tag+'%'))]} for app in ('photos','art','docs')]
routing.search=search

host=temporary/'host';dynamic=host/'dynamic';dynamic.mkdir(parents=True)
cfg={**A.DEFAULT_CONFIG,'root':str(host),'traefik_dir':str(dynamic)}
driver=FakeDriver(host/'units')
(dynamic/'existing.json').write_text(json.dumps({'http':{
    'middlewares':{'intranet':{'ipAllowList':{'sourceRange':['192.0.2.0/24']}},'auth':{'basicAuth':{'users':['synthetic:hash']}}},
    'routers':{'synthetic':{'rule':'Host(`synthetic.example`)','middlewares':['intranet','auth'],'service':'synthetic'}}}}))
def transport(request,timeout):
    if request['verb']=='hmc_status':
        return {'ok':True,'out':{'tags':[],'image':'localhost/hmc:v0000','tags_error':None,'agent_version':config.VERSION}}
    if request['verb']=='status':
        return {'ok':True,'out':{'unit':'active','containers':[{'name':'synthetic','restarts':0,'oom':False,'memory':1000000}]}}
    if request['verb']=='web_access.adopt' and failures['fail']:
        return {'ok':False,'error':'Synthetic adoption failure.'}
    return A.handle(cfg,A.DEFAULT_ALLOW,driver,request)
agent.transport=transport


@web.app.post('/_hmc/demo/buttons')
async def fail(request:Request):
    con=db.connect()
    try:
        _,early=web._page_user(request,con,admin=True)
        if early:return early
        failures['fail']=bool((await request.json()).get('fail'))
        return failures
    finally:con.close()


@web.app.get('/{app}/')
def app_page(app:str,request:Request):
    con=db.connect()
    try:
        user,early=web._page_user(request,con)
        if early:return early
        return HTMLResponse('<p>Synthetic app page</p>')
    finally:con.close()


db.init();con=db.connect()
accounts.create_first_admin(con,'synthetic','Synthetic','synthetic amber river stone')
accounts.create(con,'synthetic','hmobile-test','Synthetic test','synthetic amber river stone')
onboard.finish(con,'synthetic')
jobs.secret_save(con,'synthetic','hmobile-test','synthetic amber river stone')
for app in ('photos','art','docs'):
    contract={'ingest':{'url':'ingest','accepts':['image/*','application/pdf']},'resolve':'resolve','search':'search'}
    con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) VALUES (?,?,?,?,?,'enrolled','{}',0)",
                (app,app,'http://'+app+'.invalid/','/'+app,json.dumps(contract)))
    for person,level in [('synthetic','admin'),('hmobile-test','user')]:
        # The synthetic app accepts this grant. The normal app-list API only
        # exposes applied grants, which Load run discovers before sending reads.
        con.execute('INSERT INTO access(app,handle,level,applied,at) VALUES (?,?,?,1,0)',(app,person,level))
con.close()
server=uvicorn.Server(uvicorn.Config(web.app,host='127.0.0.1',port=port,log_level='error'))
thread=threading.Thread(target=server.run,daemon=True);thread.start()
while not server.started:time.sleep(.05)
(state/'credentials.json').write_text(json.dumps({'user':'synthetic','passphrase':'synthetic amber river stone'}))
(state/'origin').write_text(origin)
print(origin,flush=True)
try:
    while not (state/'done').exists():time.sleep(.5)
finally:
    server.should_exit=True;thread.join(40)
