"""Synthetic HMC and app for menu acceptance; never connects to deployed services.

Run from the checkout: python3 tests/browser/menu_fixture.py /tmp/hmc-menu-run
Touch /tmp/hmc-menu-run/done to stop this fixture. Use a fresh state directory.
HMC_FIXTURE_MENU=1 gives hmdemo an own menu (contract 2.7): a facts node and a resource, each with a
command, to look at how the buttons draw.
HMC_FIXTURE_HOST=localhost names the origin localhost (passkey_acceptance.py: an RP ID needs a name,
and http://localhost is the one plain origin a browser treats as a secure context).
"""
import os,sys,tempfile,socket,time,threading,json,asyncio
from pathlib import Path
root=Path(__file__).resolve().parents[2]
state_dir=Path(sys.argv[1]);state_dir.mkdir(parents=True,exist_ok=True)
tmp=Path(tempfile.mkdtemp(prefix='hmc-menu-fixture-'))
sock=socket.socket();sock.bind(('127.0.0.1',0));port=sock.getsockname()[1];sock.close();origin=f'http://{os.environ.get("HMC_FIXTURE_HOST","127.0.0.1")}:{port}'
os.environ.update(HMC_DATA=str(tmp/'data'),HMC_ORIGIN=origin,HMC_INSECURE_COOKIE='1')
sys.path[:0]=[str(root),str(root/'agent')]
import uvicorn,hmc_agent as A
from driver.fake import FakeDriver
from app import web,db,accounts,onboard,backup,selfupdate,agent,ops,registry
from fastapi import Request
cfg={**A.DEFAULT_CONFIG,'root':str(tmp/'host'),'traefik_dir':str(tmp/'dynamic')};Path(cfg['traefik_dir']).mkdir()
drv=FakeDriver(tmp/'units');drv.tags={'localhost/hmdemo':['v1000','v1010']}
allow={**A.DEFAULT_ALLOW,'rootful':['hmdemo','hmnotes']}
def transport(req,timeout):
 result=A.handle(cfg,allow,drv,req)
 if req['verb']=='status' and result['ok']:
  result['out']['containers']=[{'name':'app','image':result['out']['image'],'state':'exited' if drv.secrets.get('hmdemo-secret',{}).get('API_KEY')=='breaks' else 'running','restarts':0}]
 return result
agent.transport=transport
@web.app.post('/_hmc/demo/reset')
def reset():
 values['title']['owner']='app'
 return {'ok':True}
@web.app.get('/_hmc/demo/state')
def teststate():
 con=db.connect();rows=[dict(r) for r in con.execute('SELECT app, state, detail FROM ops ORDER BY id DESC LIMIT 4')];con.close()
 return {'busy':ops.busy('hmdemo'), 'operations':rows, 'names':sorted(drv.secrets.get('hmdemo-secret',{})), 'title':values['title']['value']}

async def idle(also=()): await asyncio.Event().wait()
backup.loop=idle;selfupdate.start_check=lambda:None
web.attention.tick=lambda now=None:None
ops._status=lambda url:200
ops._recheck=lambda app,who:""
ops.POLL=.02;ops.SETTLE=.05;ops.HEALTH_INTERVAL=0
values={'title':{'value':'Example archive','owner':'app','ref':None},'compact':{'value':False,'owner':'app','ref':None}}
@web.app.get('/_hmc/demo/api/admin/schema')
def schema():return {'schema':'hm-settings/1','settings':[{'key':'title','type':'string','layer':'instance','group':'Display','label':'Archive title','hint':'Caption shown above the collection.'},{'key':'compact','type':'bool','layer':'instance','group':'Display','label':'Compact cards'}]}
@web.app.get('/_hmc/demo/api/admin/config')
def getconfig():return {'values':values}
@web.app.put('/_hmc/demo/api/admin/config')
async def putconfig(request:Request):
 for key,v in (await request.json()).items():values[key]={'value':v['value'],'owner':'hmc','ref':None}
 return {'values':values}
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
T=lambda x:{'en':x}
APP_MENU={'children':[{'id':'status','title':T('Status'),'kind':'facts','read':'api/status','fields':[{'key':'chats','label':T('Chats waiting')},{'key':'notes','label':T('Notes')}],
 'commands':[{'id':'approve-all','label':T('Approve all'),'method':'POST','path':'api/approve','form':[]},{'id':'stop','label':T('Stop all'),'method':'POST','path':'api/stop','form':[],'confirm':{'word':'stop','label':T('Type stop: every chat stops')}}]},
 {'id':'chats','title':T('Chats'),'kind':'resource','list':'api/chats','filters':[{'id':'open','label':T('Open')},{'id':'all','label':T('All')}],'commands':[{'id':'approve-all','label':T('Approve all'),'method':'POST','path':'api/approve','form':[]}],
  'actions':[{'id':'approve','label':T('Approve'),'method':'POST','path':'api/chats/{id}/approve','form':[]}]},
 {'id':'mail','title':T('Mail'),'kind':'form','submit':{'method':'POST','path':'api/mail'},
  'form':[{'key':'address','type':'string','label':'Address'},{'key':'accept','type':'bool','label':'Accept mail','default':True}]},
 {'id':'import','title':T('Import an archive'),'kind':'form','submit':{'method':'POST','path':'api/import'},
  'form':[{'key':'file','type':'file','label':'Archive','accepts':['application/zip'],'max_bytes':10485760}]}]}
LATE=[]   # chats that write after the page was drawn (menu_live_acceptance.py)
# HMC_FIXTURE_TREE=1: Status's command Choose opens a tree of folders (contract 2.16, tree_acceptance.py)
if os.environ.get('HMC_FIXTURE_TREE'):
 FOLDERS=['Alt','Alt/Bank','Alt/Bank/2024','Alt/Bank/2025','Alt/Haus','Neu']
 APP_MENU['children'][0]['commands'].insert(0,{'id':'choose','label':T('Choose folders'),'method':'POST','path':'api/choose',
  'form':[{'key':'folders','type':'set','tree':True,'label':'Folders (files to read)','choices':FOLDERS,
           'choices_labels':{f:f"{f.rsplit('/',1)[-1]} ({len(f)})" for f in FOLDERS}}]})
# HMC_FIXTURE_PLUGINS=1: the same nodes again as a plugin group under one wrapper (plugins_acceptance.py)
if os.environ.get('HMC_FIXTURE_PLUGINS'):
 APP_MENU['children'].insert(0,{'id':'plugins','title':T('Plugins'),'kind':'group','place':'plugins','children':[
  {**APP_MENU['children'][0],'id':'plugins/state','title':T('State')},
  {'id':'plugins/telegram','title':T('Telegram'),'kind':'group','children':[
   {**APP_MENU['children'][0],'id':'plugins/telegram/state','title':T('State')},
   {'id':'plugins/telegram/token','title':T('Bot token'),'kind':'form','submit':{'method':'POST','path':'api/token'},
    'form':[{'key':'token','type':'secret','label':'Bot token'}]},
   {**APP_MENU['children'][1],'id':'plugins/telegram/chats'}]}]})
@web.app.post('/_hmc/demo/newchat')
def newchat():
 LATE.append({'id':f'n{len(LATE)}','title':f'Garden {len(LATE)}','facts':{'state':'waiting'}})
 return {'ok':True}
class AppHandler(BaseHTTPRequestHandler):
 def log_message(self,*args): pass
 def do_POST(self):
  self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(b'{"ok":true}')
 def do_GET(self):
  self.path=self.path.split('?')[0]
  if self.path.endswith('api/menu') or self.path.endswith('api/status') or self.path.endswith('api/chats'):
   body=APP_MENU if self.path.endswith('menu') else {'values':{'chats':'2','notes':'14'}} if self.path.endswith('status') else {'items':[{'id':'c1','title':'Family','facts':{'state':'waiting'}},{'id':'c2','title':'Kitchen','facts':{'state':'approved'}}]+[{'id':f'c{n}','title':f'Room {n}','facts':{'state':'waiting'}} for n in range(3,31)]+LATE}
   self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(json.dumps(body).encode());return
  body=schema() if self.path.endswith('schema') else getconfig()
  self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(json.dumps(body).encode())
 def do_PUT(self):
  payload=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
  for key,v in payload.items():values[key]={'value':v['value'],'owner':'hmc','ref':None}
  self.do_GET()
fakeapp=ThreadingHTTPServer(('127.0.0.1',0),AppHandler)
threading.Thread(target=fakeapp.serve_forever,daemon=True).start()
upstream=f'http://127.0.0.1:{fakeapp.server_port}/'
db.init();con=db.connect();accounts.create_first_admin(con,'synthetic','Synthetic','synthetic amber river stone');onboard.finish(con,'synthetic')
for app,title in [('hmdemo','HMDemo'),('hmnotes','HMNotes')]:
 manifest={'image':'localhost/hmdemo:v1000','ports':[{'container':3000,'host':3500 if app=='hmdemo' else 3501}], 'rootful':True,'run_as':1000,'volumes':[{'name':'data','mount':'/data'}],'secrets':['API_KEY','DB_PASS']}
 for verb,kw in [('fs.ensure',{}),('apply',{'secrets':{'API_KEY':'synthetic-key','DB_PASS':'synthetic-password'}})]:
  result=A.handle(cfg,allow,drv,{'verb':verb,'app':app,'manifest':manifest,**kw});assert result['ok'],result
 ops.save_settings(con,app,manifest=A.validate(app,manifest,allow),deadline_s=1)
 contract={'contract':'1.1','app':app,'name':title,'version':'0.01.0','base_path':'/'+app,'health':'healthz','managed_by':'hmc','anonymous':False,'admin':{'schema':'api/admin/schema','config':'api/admin/config'}}
 contract['ingest']={'url':'api/ingest','accepts':['image/*']}
 if os.environ.get('HMC_FIXTURE_MODELS'):   # models_acceptance.py: AI functions declared, synthetic
  contract['ai']={'purposes':['text.extract','text.ask','vision.extract','ocr'] if app=='hmdemo' else ['text.extract','text.label']}
 if os.environ.get('HMC_FIXTURE_MENU') and app=='hmdemo': contract['menu']='api/menu'
 con.execute('INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) VALUES (?,?,?,?,?,?,?,?)',(app,title,upstream,'/'+app,json.dumps(contract),'enrolled','{}',int(time.time())))
 con.execute("INSERT INTO access(app,handle,level,applied,error,at) VALUES (?,'synthetic','admin',1,'',0)",(app,))
 A.web_access_path(cfg,app).write_text(A.web_access_text(app,['10.0.0.0/24','fd00::/64']))
if os.environ.get('HMC_FIXTURE_ATTENTION'):
 # HMC#332: an HMC update, an app update and a red health item, all synthetic (attention_acceptance.py)
 from app import attention
 attention.UPDATES['hmc']=['v9990'];attention.UPDATES['apps']={'hmnotes':{'tag':'v0100','newest':'v0101','local':True}}
 con.execute('INSERT INTO ops(app,kind,who,state,started) VALUES (?,?,?,?,?)',('hmdemo','update','synthetic','unhealthy',int(time.time())))
# Part E: the updates module's rows, synthetic, one per decision and a long stale reason (modules_acceptance.py)
from app import attention as _att
_att.UPDATES['at']=time.time();_att.UPDATES['plan']={
 'hmdemo':{'tag':'v0.43.0','newest':'v0.44.1','decision':'hold','reason':'0.x minor 43 to 44: a 0.x release may break, read its notes','stale':'registry: HTTP 429 from ghcr.io, the anonymous pull limit shared by the whole host','how':'update'},
 'hmnotes':{'tag':'v0100','newest':'v0101','decision':'update','reason':'patch within major 0','stale':None,'how':'update'},
 'forge':{'tag':'11','newest':'13','decision':'floating','reason':'11 follows its own line and never reaches 13: the pin has to move','stale':None,'how':'update'},
 'grafana':{'tag':'13.2.3','newest':None,'decision':'current','reason':'nothing newer listed','stale':None,'how':'update'}}
if os.environ.get('HMC_FIXTURE_MODELS'):
 from app import models,settings
 settings.put(con,'synthetic','ai.ollama','http://127.0.0.1:9')
 models.apply_tier(con,'synthetic','light')
 # a finished review recommending the household's text model (docs/architecture.md 3)
 from app import jobs
 jid=jobs.enqueue(con,'modelreview','catalogue','synthetic',{})
 pick={'model':models.QWEN25,'backend':'ollama','score':.98,'jobs':4,'unusable':0,'seconds':61.2,'usd':None,'cost':None,'passed':True,'at':'2026-11-14'}
 weak={**pick,'model':models.CLOUD_TEXT,'backend':'openai','score':.91,'jobs':8,'unusable':1,'seconds':2.4,'usd':.82,'passed':False}
 con.execute("UPDATE jobs SET state='succeeded', result=? WHERE id=?",(json.dumps({'at':'2026-11-14','reviewer':'synthetic','dropped':[],'changes':[],'recommend':{'text.extract':{'pick':pick,'stronger':None,'tested':[pick,weak],'untested':[{'model':models.CLOUD_VISION,'backend':'openai','why':'no price'}]},'text.label':{'pick':None,'stronger':None,'tested':[weak],'untested':[]}}}),jid))
if os.environ.get('HMC_FIXTURE_CONTROL'):
 # HMC#391 control_acceptance.py: Prometheus answers synthetic series; the log carries a
 # synthetic credential the fold must mask
 from app import appcontrol,services
 from urllib.parse import parse_qs,urlsplit
 services.mode=lambda con,fold:('hmc','grafana','')
 def _prom(con,svc,path):
  if path=='api/datasources':return [{'type':'prometheus','uid':'p1','isDefault':True}]
  q=parse_qs(urlsplit(path).query);end=int(q['end'][0]);start=int(q['start'][0]);query=q['query'][0]
  shape={'cpu_seconds':(lambda i:12+8*((i%17)/17),0),'mem_usage':(lambda i:2**27+i*2**19,0),'net_input':(lambda i:4000+(i%9)*300,1200),
         'probe_duration':(lambda i:.04+(i%5)/200,0),'probe_success':(lambda i:1,0)}
  for k,(f,cut) in shape.items():
   if k in query:return {'data':{'result':[{'values':[[t,str(f(i))] for i,t in enumerate(range(start,end-cut+1,60))]}]}}
  return {'data':{'result':[]}}
 appcontrol.fetch=_prom
 drv.log_tail='\nsynthetic: connect postgres://demo:synthetic-pass-123@db/demo'
if os.environ.get('HMC_FIXTURE_CHANGED'):
 # HMC#768: an app with two changed settings, a long image address and a backup on schedule (look_acceptance.py)
 long='registry.example.invalid/household/applications/hmdemo-with-a-very-long-name:v1000'
 mine=ops.settings(con,'hmdemo')['manifest']
 ops.save_settings(con,'hmdemo',manifest={**mine,'env':{'LANGUAGE':'de','EXAMPLE_ADDRESS':long}},baseline={**mine,'image':long,'env':{'LANGUAGE':'en'}},baseline_from=long)
 from app import services as _services
 _backup=_services.backup
 _services.backup=lambda con,row,live=True:_backup(con,row,live) if row['app']!='hmdemo' else {
  'mode':'enroll','deployed_by_hmc':True,'enrolled':True,'snapshot':True,'host_dir':'/example/backup/hmdemo','why':'','storage':{'data':'/example/data'},
  'schedule':{'name':'hmdemo','cron':'30 2 * * *','last_at':time.time()-3600,'last_status':'success','next_at':time.time()+7200,'retention':{'keepDaily':7}}}
con.commit();con.close()
server=uvicorn.Server(uvicorn.Config(web.app,host='127.0.0.1',port=port,log_level='error'));thread=threading.Thread(target=server.run,daemon=True);thread.start()
while not server.started:time.sleep(.05)
web.searchindex.tick()   # backup.loop is idle here; it reads the app menus for the settings search
(state_dir/'origin').write_text(origin)
print(origin,flush=True)
try:
 while not (state_dir/'done').exists():time.sleep(.5)
finally:server.should_exit=True;thread.join(5)
