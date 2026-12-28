"""System › Host (docs/architecture.md Part A): both engines, desktop and
phone, against menu_fixture.py (the real agent on the fake driver).

The state and every button must be on screen in the opened fold (elementFromPoint), a reboot
without its word must be refused, Restart HMC must swap the buttons for Cancel, and the page may
not scroll sideways on a phone.
Run: python3 tests/browser/menu_fixture.py <dir> & then python3 tests/browser/host_acceptance.py <dir>
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

origin = (Path(sys.argv[1]) / 'origin').read_text()
failures = []
SEEN = "(sel) => { const el = document.querySelector(sel); if (!el) return false; el.scrollIntoView({block: 'center'});" \
       " const b = el.getBoundingClientRect(); const hit = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);" \
       " return !!hit && (hit === el || el.contains(hit)); }"


def open_host(page):
    page.goto(origin + '/_hmc/system')
    page.locator('summary', has_text='Operations').first.click()
    if page.locator('#host details').get_attribute('open') is None:
        page.locator('#host summary').click()
    page.wait_for_timeout(500)


with sync_playwright() as playwright:
    for engine in ('chromium', 'webkit'):
        browser = getattr(playwright, engine).launch()
        for width, height in ((1470, 832), (375, 667)):
            context = browser.new_context(viewport={'width': width, 'height': height}, service_workers='block')
            r = context.request.post(origin + '/_hmc/api/login', headers={'Origin': origin},
                                     data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'})
            assert r.ok
            context.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
            page = context.new_page()
            tag = f'{engine}-{width}x{height}'
            open_host(page)
            for sel in ('#host dl', '#host form[action$="/reboot"] input', '#host form[action$="/reboot"] button',
                        '#host form[action$="/shutdown"] button', '#host form[action$="/restart_hmc"] button'):
                if not page.evaluate(SEEN, sel):
                    failures.append(f'{tag}: {sel} not on screen in the opened fold')
            if 'Up' not in page.locator('#host dl').inner_text():
                failures.append(f'{tag}: no uptime row')
            page.screenshot(path=str(Path(sys.argv[1]) / f'host-{tag}.png'), full_page=False)
            page.locator('#host form[action$="/reboot"] input').fill('nope')
            with page.expect_navigation():
                page.locator('#host form[action$="/reboot"] button').click()
            if 'Type reboot to confirm.' not in page.locator('main').inner_text():
                failures.append(f'{tag}: a wrong word was not refused')
            open_host(page)
            with page.expect_navigation():
                page.locator('#host form[action$="/restart_hmc"] button').click()
            if 'HMC restart at' not in page.locator('main').inner_text():
                failures.append(f'{tag}: no "HMC restart at" after Restart HMC')
            open_host(page)
            if not page.evaluate(SEEN, '#host form[action$="/cancel"] button'):
                failures.append(f'{tag}: Cancel not on screen while scheduled')
            if page.locator('#host form[action$="/reboot"]').count():
                failures.append(f'{tag}: buttons still shown while an action is scheduled')
            page.screenshot(path=str(Path(sys.argv[1]) / f'host-scheduled-{tag}.png'), full_page=False)
            wide = page.evaluate('document.documentElement.scrollWidth')
            if wide > width:
                failures.append(f'{tag}: System scrolls sideways ({wide} > {width})')
            with page.expect_navigation():
                page.locator('#host form[action$="/cancel"] button').click()
            if 'HMC restart cancelled.' not in page.locator('main').inner_text():
                failures.append(f'{tag}: no "HMC restart cancelled."')
            context.close()
        browser.close()

print('\n'.join(failures) or 'host: ok')
sys.exit(1 if failures else 0)
