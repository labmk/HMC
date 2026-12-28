"""Browser acceptance: a `tree` set (contract 2.16) starts folded to its top level; a twist opens a
branch; ticking a folder ticks what is under it, each left editable, so a parent alone can be sent.

HMC_FIXTURE_MENU=1 HMC_FIXTURE_TREE=1 python3 tests/browser/menu_fixture.py /tmp/hmc-tree-run
python3 tests/browser/tree_acceptance.py /tmp/hmc-tree-run
"""
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

state_dir=Path(sys.argv[1])
origin=(state_dir/'origin').read_text()
SEEN='e=>{e.scrollIntoView({block:"center"});const r=e.getBoundingClientRect();const h=document.elementFromPoint(r.left+Math.min(8,r.width/2),r.top+r.height/2);return !!h&&(e===h||e.contains(h))}'
engines=sys.argv[2:] or ['chromium','webkit']
with sync_playwright() as pw:
 for engine in engines:
  for name,size in [('phone',{'width':402,'height':800}),('desk',{'width':1280,'height':900})]:
   browser=getattr(pw,engine).launch()
   ctx=browser.new_context(viewport=size)
   r=ctx.request.post(origin+'/_hmc/api/login',data={'user':'synthetic','passphrase':'synthetic amber river stone'},headers={'Origin':origin})
   assert r.ok,r.status
   ctx.add_cookies([{'name':'hm_access','value':r.json()['access_token'],'url':origin}])
   page=ctx.new_page();errors=[];page.on('pageerror',lambda err:errors.append(str(err)))
   page.set_default_timeout(8000)
   page.goto(origin+'/_hmc/registry/hmdemo/menu/status');page.wait_for_load_state('networkidle')
   page.locator('summary',has_text='Choose folders').first.click()   # a command with a form opens in place
   tree=page.locator('.hmc-tree').first
   tree.wait_for()
   box=lambda v: tree.locator(f'input[value="{v}"]')
   assert box('Alt').evaluate(SEEN) and box('Neu').evaluate(SEEN),(engine,name,'top level')
   assert not box('Alt/Bank').is_visible(),(engine,name,'a branch starts closed')
   tree.get_by_role('button',name='Open Alt').click()
   assert box('Alt/Bank').evaluate(SEEN),(engine,name,'twist opens')
   assert not box('Alt/Bank/2024').is_visible()
   tree.get_by_role('button',name='Open Bank').click()
   box('Alt/Bank').check()
   for v in ('Alt/Bank/2024','Alt/Bank/2025'):
    assert box(v).is_checked() and not box(v).is_disabled(),(engine,name,v,'ticked with its parent, editable')
   page.screenshot(path=str(state_dir/f'{engine}-{name}-tree.png'))
   box('Alt/Bank').uncheck()
   assert not box('Alt/Bank/2024').is_checked() and not box('Alt/Bank/2024').is_disabled()
   # the parent alone: tick it, untick its sub folders
   sent=tree.evaluate('t=>{t.querySelector(\'input[value="Alt/Bank"]\').click();for(const v of ["Alt/Bank/2024","Alt/Bank/2025"])t.querySelector(`input[value="${v}"]`).click();return [...new FormData(t.closest("form")).getAll("folders")]}')
   assert sent==['Alt/Bank'],(engine,name,sent)
   assert not errors,(engine,name,errors)
   browser.close()
   print(engine,name,'ok')
