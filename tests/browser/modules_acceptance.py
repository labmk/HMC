"""System › Modules and Updates, and the setup flow's modules page (docs/architecture.md
Parts D, E):
both engines, desktop and phone, against menu_fixture.py.

The switches and Save must be on screen in the opened fold (elementFromPoint, the one visibility
answer both engines agree on), a module turned off must take its System fold with it, and
neither page may scroll sideways on a phone.
Run: python3 tests/browser/menu_fixture.py <dir> & then python3 tests/browser/modules_acceptance.py <dir>
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

origin = (Path(sys.argv[1]) / 'origin').read_text()
failures = []
SEEN = "(sel) => { const el = document.querySelector(sel); if (!el) return false; el.scrollIntoView({block: 'center'});" \
       " const b = el.getBoundingClientRect(); const hit = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);" \
       " return !!hit && (hit === el || el.contains(hit)); }"

with sync_playwright() as playwright:
    for engine in ('chromium', 'webkit'):
        browser = getattr(playwright, engine).launch()
        for width, height in ((1470, 832), (375, 667)):
            context = browser.new_context(viewport={'width': width, 'height': height}, service_workers='block')
            r = context.request.post(origin + '/_hmc/api/login', headers={'Origin': origin},
                                     data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'})
            assert r.ok
            auth = {'Origin': origin, 'Authorization': 'Bearer ' + r.json()['access_token']}
            context.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
            context.request.put(origin + '/_hmc/api/system/modules', headers=auth,
                                data={'backup': True, 'monitoring': True, 'updates': True})
            page = context.new_page()
            tag = f'{engine}-{width}x{height}'
            page.goto(origin + '/_hmc/system')
            if page.locator('#monitoring').count() != 1:
                failures.append(f'{tag}: Monitoring fold missing with the module on')
            page.locator('summary', has_text='Operations').first.click()
            page.locator('#modules summary').click()
            page.wait_for_timeout(500)
            for sel in ('#modules input[value="backup"]', '#modules input[value="monitoring"]', '#modules button:not(.hmc-info)'):
                if not page.evaluate(SEEN, sel):
                    failures.append(f'{tag}: {sel} not on screen in the opened fold')
            page.screenshot(path=str(Path(sys.argv[1]) / f'modules-{tag}.png'), full_page=False)
            page.locator('#modules input[value="monitoring"]').uncheck()
            with page.expect_navigation():
                page.locator('#modules button:not(.hmc-info)').click()
            text = page.locator('main').inner_text()
            if 'Modules: Backup, Updates.' not in text:
                failures.append(f'{tag}: no "Modules: Backup, Updates." after Save: {text[:120]!r}')
            if page.locator('#monitoring').count():
                failures.append(f'{tag}: Monitoring fold still shown with the module off')
            values = context.request.get(origin + '/_hmc/api/system/modules', headers=auth).json()['values']
            if values != {'backup': True, 'monitoring': False, 'updates': True}:
                failures.append(f'{tag}: saved {values}')
            wide = page.evaluate('document.documentElement.scrollWidth')
            if wide > width:
                failures.append(f'{tag}: System scrolls sideways ({wide} > {width})')
            # Part E: every row on screen, the longest (a stale hold) wrapped, never sideways
            page.goto(origin + '/_hmc/system')
            page.locator('summary', has_text='Operations').first.click()
            page.locator('#updates summary').click()
            page.wait_for_timeout(500)
            sub = page.locator('#updates summary').text_content()     # the count hides once open
            if '2 newer' not in sub:
                failures.append(f'{tag}: Updates summary: {sub!r}')
            for app in ('hmdemo', 'hmnotes', 'forge', 'grafana'):
                if not page.evaluate(SEEN, f'#updates a[href^="/_hmc/ops/{app}?"]'):
                    failures.append(f'{tag}: Updates row {app} not on screen')
            first = page.locator('#updates li').first
            if 'hmdemo' not in (first.locator('a').get_attribute('href') or '') or 'Stale' not in first.inner_text():
                failures.append(f'{tag}: Updates order or stale note: {first.inner_text()[:80]!r}')
            wide = page.evaluate('document.documentElement.scrollWidth')
            if wide > width:
                failures.append(f'{tag}: Updates scrolls sideways ({wide} > {width})')
            page.evaluate("document.querySelector('#updates summary').scrollIntoView({block: 'start'})")
            page.screenshot(path=str(Path(sys.argv[1]) / f'updates-{tag}.png'), full_page=False)
            page.goto(origin + '/_hmc/setup/modules')
            page.wait_for_timeout(1000)     # WebKit hit-tests the old page during the View Transition
            if not page.locator('input[value="backup"]').is_checked() or page.locator('input[value="monitoring"]').is_checked():
                failures.append(f'{tag}: the setup page does not show the saved modules')
            for sel in ('main input[value="monitoring"]', 'main button.btn-primary'):
                if not page.evaluate(SEEN, sel):
                    failures.append(f'{tag}: setup {sel} not on screen')
            wide = page.evaluate('document.documentElement.scrollWidth')
            if wide > width:
                failures.append(f'{tag}: setup page scrolls sideways ({wide} > {width})')
            page.screenshot(path=str(Path(sys.argv[1]) / f'setup-modules-{tag}.png'), full_page=False)
            context.close()
        browser.close()

print('\n'.join(failures) or 'modules: ok')
sys.exit(1 if failures else 0)
