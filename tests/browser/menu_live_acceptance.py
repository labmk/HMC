"""Browser acceptance: a menu page survives F5 on its open page and keeps itself current.

F5 on an app's page dropped the person to its top: the folds there carry no id, so the URL could
not name the page. And a menu page never read itself again, so a chat that wrote while it was open
stayed unseen until a reload.

HMC_FIXTURE_MENU=1 python3 tests/browser/menu_fixture.py /tmp/hmc-menu-run
python3 tests/browser/menu_live_acceptance.py /tmp/hmc-menu-run
"""
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

state_dir = Path(sys.argv[1])
origin = (state_dir / 'origin').read_text()
SHOWN = """() => window.hmDrill.stack().map(d => [...d.querySelector(':scope > summary').childNodes]
  .filter(n => n.nodeType === 3).map(n => n.textContent).join('').trim())"""
# hmc.js reads the page again when it comes back into view, as it does every 30 s.
LOOK = "() => document.dispatchEvent(new Event('visibilitychange'))"
failures = []
with sync_playwright() as pw:
    for engine in ['chromium', 'webkit']:
        browser = getattr(pw, engine).launch()
        ctx = browser.new_context(viewport={'width': 402, 'height': 700})
        r = ctx.request.post(origin + '/_hmc/api/login', headers={'Origin': origin},
                             data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'})
        assert r.ok, r.status
        ctx.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
        page = ctx.new_page()
        page.set_default_timeout(8000)
        errors = []
        page.on('pageerror', lambda err: errors.append(str(err)))
        page.goto(origin + '/_hmc/registry/hmdemo')
        # two folds with no id, one inside the other
        page.locator('details:not([open]) > summary').filter(has_text='Status and deployment').first.click()
        page.locator('details.drill-on summary').filter(has_text='Status and update').first.click()
        page.wait_for_function(f"({SHOWN})().length === 2")
        want = page.evaluate(SHOWN)
        page.reload()
        page.wait_for_timeout(1500)
        if page.evaluate(SHOWN) != want:
            failures.append(f'{engine}: F5 on {want} showed {page.evaluate(SHOWN)}')

        page.keyboard.press('Escape')
        page.keyboard.press('Escape')
        page.wait_for_function(f"({SHOWN})().length === 0")
        page.locator('details:not([open]) > summary').filter(has_text='Chats').first.click()
        page.get_by_text('Room 30').wait_for()
        assert ctx.request.post(origin + '/_hmc/demo/newchat', headers={'Origin': origin}).ok
        page.evaluate(LOOK)
        try:
            page.get_by_text('Garden 0').wait_for(timeout=4000)
        except Exception:
            failures.append(f'{engine}: a chat that wrote did not appear')
        if page.evaluate(SHOWN) != ['Chats']:
            failures.append(f'{engine}: the refresh moved the page to {page.evaluate(SHOWN)}')
        page.locator('details.drill-on > summary').last.click()
        page.wait_for_timeout(600)
        if page.evaluate(SHOWN):
            failures.append(f'{engine}: Back after a refresh left {page.evaluate(SHOWN)}')
        # a field being typed in holds the page as it is
        page.goto(origin + '/_hmc/settings')
        field = page.locator('main input[type=text]:not([disabled]), main textarea:not([disabled])').first
        field.evaluate("e => window.hmDrill.show(e.closest('details'))")
        field.fill('typed')
        page.evaluate("() => { window.__field = document.activeElement }")
        page.evaluate(LOOK)
        page.wait_for_timeout(1500)
        if not page.evaluate("() => window.__field.isConnected") or field.input_value() != 'typed':
            failures.append(f'{engine}: the refresh replaced a field being typed in')
        if errors:
            failures.append(f'{engine}: {errors}')
        browser.close()

print('\n'.join(failures) or 'menu live: reload, refresh, typing held, back: pass in 2 engines')
raise SystemExit(1 if failures else 0)
