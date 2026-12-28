"""Browser acceptance against menu_fixture.py; requires Playwright with both engines.

python3 tests/browser/menu_acceptance.py /tmp/hmc-menu-run
The fixture and this process share the state directory.
"""
import json,re,sys
from pathlib import Path
from playwright.sync_api import sync_playwright

state_dir=Path(sys.argv[1])
origin=(state_dir/'origin').read_text()
out=state_dir/'screenshots';out.mkdir(exist_ok=True)
with sync_playwright() as pw:
 for engine in ['chromium','webkit']:
  browser=getattr(pw,engine).launch()
  for width,height in [(402,874),(1440,900)]:
   for theme in ['light','dark']:
    ctx=browser.new_context(viewport={'width':width,'height':height},device_scale_factor=3 if width==402 else 1,
      is_mobile=width==402,has_touch=width==402,color_scheme=theme)
    r=ctx.request.post(origin+'/_hmc/api/login',data={'user':'synthetic','passphrase':'synthetic amber river stone'},headers={'Origin':origin})
    assert r.ok,r.status
    ctx.add_cookies([{'name':'hm_access','value':r.json()['access_token'],'url':origin}])
    assert ctx.request.post(origin+'/_hmc/demo/reset',headers={'Origin':origin}).ok
    page=ctx.new_page();errors=[];page.on('pageerror',lambda err:errors.append(str(err)))
    page.set_default_timeout(8000)
    def fold(name,scope=None):
     return (scope or page).locator('summary').filter(has_text=re.compile('^'+re.escape(name))).first
    def back(n=1):
     # HMC#314: a page's header is its Back button; the innermost open page is the last in the DOM.
     for _ in range(n):
      page.locator('details.drill-on > summary').last.click();page.wait_for_timeout(350)
    def stack():
     return page.evaluate('window.hmDrill.stack().map(d => d.querySelector(":scope > summary").firstChild.textContent.trim())')
    def open_app():
     page.goto(origin+'/_hmc/registry');fold('HMDemo').click()
     panel=page.locator('#app-hmdemo [data-panel-src]').first
     fold('Secrets',panel).wait_for()
     return panel
    def state():
     r=ctx.request.get(origin+'/_hmc/demo/state');assert r.ok
     return r.json()
    def settled(expected='ok'):
     for _ in range(80):
      s=state()
      if not s['busy'] and s['operations']:
       assert s['operations'][0]['state']==expected,s
       return s
      page.wait_for_timeout(75)
     raise AssertionError('operation did not settle')
    def geometry():
     assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'),(engine,width,theme,'page overflow')
     bad=page.locator('main input:not([type=hidden]), main select, main textarea').evaluate_all('''els => els.filter(e => e.getClientRects().length && e.getBoundingClientRect().height).flatMap(e => {
      const box=e.closest('.fold-body') || e.closest('main'); const r=e.getBoundingClientRect(), b=box.getBoundingClientRect();
      return r.left < b.left-1 || r.right > b.right+1 ? [{name:e.name, width:r.width, panel:b.width}] : [];
     })''')
     assert not bad,(engine,width,theme,bad)
    for route in ['registry','settings','system']:
     response=page.goto(origin+'/_hmc/'+route);assert response.status==200
     page.wait_for_load_state('networkidle')
     geometry()
     page.screenshot(path=str(out/f'{engine}-{width}-{theme}-{route}.png'),full_page=True)
    panel=open_app()
    fold('Web access',panel).click()
    form=panel.locator('form').filter(has=page.locator('textarea[name=source_ranges]'))
    form.locator('textarea').fill('not-a-subnet')
    with page.expect_response(lambda r:'/system/web-access/hmdemo' in r.url and r.request.method=='POST') as response:
     form.get_by_role('button',name='Save',exact=True).click()
    assert response.value.status==400
    panel.get_by_role('alert').wait_for()
    assert form.locator('textarea').input_value()=='not-a-subnet'
    assert fold('Observability',panel).count()==1
    form.locator('textarea').fill('10.0.0.0/24\nfd00::/64')
    form.get_by_role('button',name='Save',exact=True).click()
    panel.locator('.hmc-flash').wait_for()
    assert page.url.endswith('/registry')
    assert form.locator('textarea').is_visible()
    assert stack()==['HMDemo','Web access'],stack()
    assert page.evaluate("(()=>{const d=[...document.querySelectorAll('details.drill-on')].pop(),r=d.getBoundingClientRect();"
      "return document.elementFromPoint(r.left+r.width/2,r.top+r.height/2)?.closest('details.drill-on')===d})()")
    back(1);assert stack()==['HMDemo'],stack()
    fold('Secrets',panel).click();fold('Create secret',panel).click()
    create=panel.locator('form').filter(has=page.locator('input[name=name]:not([type=hidden])'))
    create.locator('input[name=name]').fill('EXTRA_KEY')
    create.locator('input[name=value]').fill('synthetic-created-287')
    create.get_by_role('button',name='Set',exact=True).click();settled()
    assert page.url.endswith('/registry')
    panel=open_app();fold('Secrets',panel).click();fold('EXTRA_KEY',panel).click()
    assert panel.locator('input[name=value]').first.input_value()==''
    panel.get_by_role('button',name='Delete EXTRA_KEY',exact=True).click()
    s=settled();assert 'EXTRA_KEY' not in s['names']
    assert page.url.endswith('/registry')
    panel=open_app();fold('Secrets',panel).click();fold('API_KEY',panel).click()
    secret=panel.locator('form').filter(has=page.locator('input[name=name][value=API_KEY]'))
    secret.locator('input[name=value]').fill('breaks')
    secret.get_by_role('button',name='Set',exact=True).click();settled('rolled_back')
    panel=open_app();fold('Configuration',panel).click()
    title=panel.locator('input[name="value:title"]');title.wait_for()
    title.fill('');title.press_sequentially('Example archive edited')
    assert title.input_value()=='Example archive edited' and title.evaluate('(e)=>e===document.activeElement')
    config=title.locator('xpath=ancestor::form');config.get_by_role('button',name='Save',exact=True).click()
    panel.locator('.hmc-flash').wait_for();assert state()['title']=='Example archive edited'
    panel=open_app();fold('Observability',panel).click();fold('Logs',panel).click()
    panel.locator('[data-logs-src] [data-log]').wait_for()
    page.go_back();page.wait_for_timeout(350);assert stack()==['HMDemo','Observability'],stack()
    page.keyboard.press('Escape');page.wait_for_timeout(350);assert stack()==['HMDemo'],stack()
    back();assert stack()==[],stack()
    fold('HMNotes').click();fold('Secrets',page.locator('#app-hmnotes')).wait_for()
    ids=page.locator('[id]').evaluate_all('(els)=>els.map(e=>e.id)');assert len(ids)==len(set(ids)),'duplicate ids'
    missing=page.locator('label[for]').evaluate_all('(els)=>els.filter(e=>!document.getElementById(e.htmlFor)).map(e=>e.htmlFor)')
    assert not missing,missing
    page.locator('main details').evaluate_all('(els)=>els.forEach(e=>e.open=true)')
    page.wait_for_timeout(250);geometry()
    page.screenshot(path=str(out/f'{engine}-{width}-{theme}-app-controls.png'),full_page=True)
    assert not errors,errors
    print(json.dumps({'engine':engine,'viewport':[width,height],'theme':theme,'inline_valid_invalid':True,
      'secret_create_delete_rollback':True,'drill_back_escape_history':True,'configuration_save_focus':True,'unique_ids':True,'geometry':True,'page_errors':errors}),flush=True)
    ctx.close()
  browser.close()
