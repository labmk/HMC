"""Browser acceptance: an app's menu is rows, each opening a page of its own at a fixed path
(hmkit blocks/settings.md "A menu node is a page"). The Plugins card draws the state; a plugin is a
row whose page shows its state, its form and its list at once; Back and a reload land on the same page.

HMC_FIXTURE_MENU=1 HMC_FIXTURE_PLUGINS=1 python3 tests/browser/menu_fixture.py /tmp/hmc-plugins-run
python3 tests/browser/plugins_acceptance.py /tmp/hmc-plugins-run
"""
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

state_dir=Path(sys.argv[1])
origin=(state_dir/'origin').read_text()
# elementFromPoint is the one visibility oracle both engines agree on
SEEN='e=>{e.scrollIntoView({block:"center"});const r=e.getBoundingClientRect();const h=document.elementFromPoint(r.left+Math.min(8,r.width/2),r.top+r.height/2);return !!h&&(e===h||e.contains(h))}'
GROUP='/_hmc/apps/hmdemo/menu/plugins/telegram'
with sync_playwright() as pw:
 for engine in ['chromium','webkit']:
  for name,size in [('phone',{'width':390,'height':800}),('desk',{'width':1280,'height':900})]:
   browser=getattr(pw,engine).launch()
   ctx=browser.new_context(viewport=size)
   r=ctx.request.post(origin+'/_hmc/api/login',data={'user':'synthetic','passphrase':'synthetic amber river stone'},headers={'Origin':origin})
   assert r.ok,r.status
   ctx.add_cookies([{'name':'hm_access','value':r.json()['access_token'],'url':origin}])
   page=ctx.new_page();errors=[];page.on('pageerror',lambda err:'ViewTransition' in str(err) or errors.append(str(err)))   # a navigation made while another cross-fades
   page.set_default_timeout(8000)
   page.goto(origin+'/_hmc/registry/hmdemo');page.wait_for_load_state('networkidle')
   # the card: the state is drawn once Plugins is open, and the plugin is a row, not a fold
   page.locator('#menu-plugins > summary').click()
   state=page.locator('#menu-plugins-state')
   assert state.get_by_text('Chats waiting').evaluate(SEEN),(engine,name,'state not on the card')
   row=page.locator('#menu-plugins-telegram')
   assert row.evaluate('e=>e.tagName')=='A' and row.get_attribute('href')==GROUP,(engine,name,'plugin is not a row')
   assert page.locator('[data-panel-src*="/menu/"]').count()==0,(engine,name,'a menu node is fetched after load')
   page.screenshot(path=str(state_dir/f'{engine}-{name}-card.png'),full_page=True)
   row.click();page.wait_for_url('**'+GROUP);page.wait_for_load_state('networkidle')
   assert page.locator('main h1').inner_text().strip()=='Telegram',(engine,name,'title')
   for part,probe in [('state',page.locator('#menu-plugins-telegram-state').get_by_text('Chats waiting')),
                      ('token',page.locator('#menu-plugins-telegram-token input[name=token]')),
                      ('chats',page.locator('#menu-plugins-telegram-chats').get_by_text('Family').first)]:
    assert probe.evaluate(SEEN),(engine,name,part,'not shown on the plugin page')
   assert page.locator('[data-menu-node]').count()==3 and page.locator('[data-panel-src]').count()==0,(engine,name,'parts')
   assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'),(engine,name,'sideways scroll')
   page.screenshot(path=str(state_dir/f'{engine}-{name}-telegram.png'),full_page=True)
   # a reload and a link straight to the page land on the same page
   page.reload();page.wait_for_load_state('networkidle')
   assert page.locator('#menu-plugins-telegram-chats').get_by_text('Family').first.evaluate(SEEN),(engine,name,'reload')
   # Back to the app's page, then the browser's back button
   page.locator('.hmc-back a').first.click();page.wait_for_url('**/_hmc/registry/hmdemo')
   page.go_back();page.wait_for_url('**'+GROUP);page.wait_for_load_state('networkidle')
   assert page.locator('.hmc-back a').first.get_attribute('href')=='/_hmc/registry/hmdemo',(engine,name,'group Back')
   # a part's own page (Attention's link) answers its own path
   page.goto(origin+'/_hmc/registry/hmdemo/menu/plugins/telegram/chats');page.wait_for_load_state('networkidle')
   assert page.locator('.hmc-back a').first.get_attribute('href')==GROUP,(engine,name,'leaf Back')
   assert not errors,(engine,name,errors)
   browser.close()
   print(engine,name,'ok')
