"""Browser acceptance: an app menu row's action and a list's filter links answer in place, on the
node's own page and in its fold, and the reader's scroll stays where it was.

HMC_FIXTURE_MENU=1 python3 tests/browser/menu_fixture.py /tmp/hmc-menu-run
python3 tests/browser/menu_inplace_acceptance.py /tmp/hmc-menu-run
"""
import json,sys
from pathlib import Path
from playwright.sync_api import sync_playwright

state_dir=Path(sys.argv[1])
origin=(state_dir/'origin').read_text()
with sync_playwright() as pw:
 for engine in ['chromium','webkit']:
  browser=getattr(pw,engine).launch()
  ctx=browser.new_context(viewport={'width':402,'height':600})
  r=ctx.request.post(origin+'/_hmc/api/login',data={'user':'synthetic','passphrase':'synthetic amber river stone'},headers={'Origin':origin})
  assert r.ok,r.status
  ctx.add_cookies([{'name':'hm_access','value':r.json()['access_token'],'url':origin}])
  assert ctx.request.post(origin+'/_hmc/demo/reset',headers={'Origin':origin}).ok
  page=ctx.new_page();errors=[];page.on('pageerror',lambda err:errors.append(str(err)))
  page.set_default_timeout(8000)
  loads=[];page.on('load',lambda: loads.append(page.url))
  def act(where):
   row=page.locator('tr').filter(has_text='Room 20').first
   # where the row sits on screen is what the reader keeps; a drill page scrolls its own box, not the window
   top=lambda: page.locator('tr').filter(has_text='Room 20').first.evaluate('e=>e.getBoundingClientRect().top')
   row.scroll_into_view_if_needed();page.mouse.wheel(0,40);page.wait_for_timeout(200);y=top()
   assert y<page.locator('tr').filter(has_text='Family').first.evaluate('e=>e.getBoundingClientRect().top')+2000
   loads.clear();row.get_by_role('button',name='Approve',exact=True).click()
   page.locator('[data-menu-node] [role=status], [data-panel-src] [role=status]').first.wait_for(state='attached')
   page.wait_for_timeout(300)
   assert not loads,(engine,where,'reloaded',loads)
   assert abs(top()-y)<2,(engine,where,'row moved on screen',y,top())
   loads.clear();url=page.url
   page.locator('.hmc-filterlinks a').filter(has_text='All').click();page.wait_for_timeout(500)
   assert not loads,(engine,where,'filter reloaded',loads)
   assert page.locator('.hmc-filterlinks a[aria-current]').inner_text()=='All',(engine,where)
   return url
  # the node's own page
  page.goto(origin+'/_hmc/registry/hmdemo/menu/chats');page.wait_for_load_state('networkidle')
  act('page');assert page.url.endswith('filter=all'),page.url
  # the node in its fold on the app's page
  page.goto(origin+'/_hmc/registry');page.wait_for_load_state('networkidle')
  page.locator('summary').filter(has_text='HMDemo').first.click()
  page.locator('summary').filter(has_text='Chats').first.click()
  page.locator('tr').filter(has_text='Room 20').first.wait_for()
  url=act('fold');assert page.url==url,(page.url,url)
  assert not errors,errors
  print(json.dumps({'engine':engine,'action_in_place':True,'filter_in_place':True,'scroll_kept':True}),flush=True)
  browser.close()
