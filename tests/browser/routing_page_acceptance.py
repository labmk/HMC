"""Browser acceptance: a Routing rule opens as a page of its own, not a sheet over the board.
The board keeps its picture; Add upload rule goes to /_hmc/routing/upload/new, Back returns to the
board; a refused save shows the same page with the error and what was typed; a reload stays on it.

HMC_FIXTURE_MENU=1 python3 tests/browser/menu_fixture.py /tmp/hmc-routing-page-run
python3 tests/browser/routing_page_acceptance.py /tmp/hmc-routing-page-run
"""
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

state_dir=Path(sys.argv[1])
origin=(state_dir/'origin').read_text()
with sync_playwright() as pw:
 for engine in ['chromium','webkit']:
  browser=getattr(pw,engine).launch()
  ctx=browser.new_context(viewport={'width':390,'height':800})
  r=ctx.request.post(origin+'/_hmc/api/login',data={'user':'synthetic','passphrase':'synthetic amber river stone'},headers={'Origin':origin})
  assert r.ok,r.status
  ctx.add_cookies([{'name':'hm_access','value':r.json()['access_token'],'url':origin}])
  page=ctx.new_page();errors=[];page.on('pageerror',lambda err:'ViewTransition' in str(err) or errors.append(str(err)))
  page.set_default_timeout(8000)
  page.goto(origin+'/_hmc/routing');page.wait_for_load_state('networkidle')
  assert page.locator('#board .rb-wires').count()==1 and page.locator('.rb-sheet, .rb-panel').count()==0,(engine,'board')
  page.locator('a.btn[href="/_hmc/routing/upload/new"]').click();page.wait_for_url('**/_hmc/routing/upload/new');page.wait_for_load_state('networkidle')
  assert page.locator('#board').count()==0 and page.locator('form[action="/_hmc/routing/workflows"]').count()==1,(engine,'page')
  assert page.evaluate('getComputedStyle(document.querySelector("main")).position')!='fixed',(engine,'covering')
  page.locator('input[name=w0_label]').fill('Kept name');page.locator('input[name=w0_filename]').fill('(');page.locator('input[name=w0_targets]').fill('demo')
  page.locator('form[action="/_hmc/routing/workflows"] button[type=submit]').click();page.wait_for_load_state('networkidle')
  assert page.locator('[role=alert]').count()>=1 and page.locator('input[name=w0_label]').input_value()=='Kept name',(engine,'refused')
  page.screenshot(path=str(state_dir/f'{engine}-routing-page.png'),full_page=True)
  page.locator('.hmc-back a').first.click();page.wait_for_url('**/_hmc/routing');page.wait_for_load_state('networkidle')
  assert page.locator('#board .rb-wires').count()==1,(engine,'back to board')
  page.go_back();page.wait_for_load_state('networkidle')
  page.reload();page.wait_for_load_state('networkidle')
  assert page.locator('form[action="/_hmc/routing/workflows"]').count()==1 and '/_hmc/routing/upload/new' in page.url,(engine,'reload')
  assert not errors,(engine,errors)
  browser.close();print(engine,'ok')
