"""System › Declarations and the setup flow's declarations page
(docs/architecture.md): paste, Plan, Apply, both engines, against menu_fixture.py.

The plan's table and the Apply button must be on screen after Plan (elementFromPoint, the one
visibility answer both engines agree on, a second after the
View Transition), Apply must land and plan to no changes, and the
pasted JSON must not push the page sideways on a phone.
Run: python3 tests/browser/menu_fixture.py <dir> & then python3 tests/browser/declarations_acceptance.py <dir>
"""
import json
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
        for i, (width, height) in enumerate(((1470, 832), (375, 667))):
            context = browser.new_context(viewport={'width': width, 'height': height}, service_workers='block')
            r = context.request.post(origin + '/_hmc/api/login', headers={'Origin': origin},
                                     data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'})
            assert r.ok
            context.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
            page = context.new_page()
            tag = f'{engine}-{width}x{height}'
            page.goto(origin + '/_hmc/system')
            page.locator('summary', has_text='Operations').first.click()
            page.locator('#declarations summary').click()
            mb = 100 + 10 * i + (0 if engine == 'chromium' else 5)
            page.fill('#f-declarations', json.dumps({'declarations': 1, 'settings': {'routing_max_mb': mb}}, indent=1))
            page.locator('#declarations button[value="plan"]').click()
            page.wait_for_load_state()
            page.wait_for_timeout(1000)     # WebKit hit-tests <html> during the View Transition
            for sel in ('#declarations table', '#declarations button[value="apply"]'):
                if not page.evaluate(SEEN, sel):
                    failures.append(f'{tag}: {sel} not on screen after Plan')
            if 'routing_max_mb' not in page.locator('#declarations table').inner_text():
                failures.append(f'{tag}: the plan does not list routing_max_mb')
            page.locator('#declarations button[value="apply"]').click()
            page.wait_for_load_state()
            text = page.locator('#declarations').inner_text()
            if 'Applied 1' not in text or 'No changes' not in text:
                failures.append(f'{tag}: apply did not land: {text[:120]!r}')
            wide = page.evaluate('document.documentElement.scrollWidth')
            if wide > width:
                failures.append(f'{tag}: page scrolls sideways ({wide} > {width})')
            page.screenshot(path=str(Path(sys.argv[1]) / f'declarations-{tag}.png'), full_page=False)
            # the setup page: the same body, Apply moves the flow on
            page.goto(origin + '/_hmc/setup/declarations')
            page.fill('#f-declarations', json.dumps({'declarations': 1, 'settings': {'routing_max_mb': mb + 1}}, indent=1))
            page.locator('button[value="plan"]').click()
            page.wait_for_load_state()
            page.wait_for_timeout(1000)
            for sel in ('main table', 'button[value="apply"]'):
                if not page.evaluate(SEEN, sel):
                    failures.append(f'{tag}: setup {sel} not on screen after Plan')
            wide = page.evaluate('document.documentElement.scrollWidth')
            if wide > width:
                failures.append(f'{tag}: setup page scrolls sideways ({wide} > {width})')
            page.locator('main .hmc-scroll').screenshot(path=str(Path(sys.argv[1]) / f'setup-plan-{tag}.png'))
            page.screenshot(path=str(Path(sys.argv[1]) / f'setup-declarations-{tag}.png'), full_page=False)
            with page.expect_navigation():
                page.locator('button[value="apply"]').click()
            plan = context.request.post(origin + '/_hmc/api/declarations/plan',
                                        headers={'Origin': origin, 'Authorization': 'Bearer ' + r.json()['access_token']},
                                        data={'declarations': 1, 'settings': {'routing_max_mb': mb + 1}})
            if '/_hmc/setup/declarations' in page.url or plan.json().get('changes') != []:
                failures.append(f'{tag}: setup apply did not land: {page.url} {plan.text()[:120]!r}')
            context.close()
        browser.close()

print('\n'.join(failures) or 'declarations: ok')
sys.exit(1 if failures else 0)
