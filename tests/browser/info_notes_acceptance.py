"""Info notes (HMC#471, reworked 2026-11-19): both engines, desktop and phone, against menu_fixture.py.

On every menu (Home, People, Apps, Settings, System, Receipts, Account): no explanatory note is
left in view (a state note, data-status, is), no "?" help remains, a name owns at most one ℹ, each
ℹ sits right of its name and on screen (elementFromPoint, the one visibility answer both engines
agree on), a press opens its notes under the name and a second closes them, a closed fold's row
shows no ℹ, and no page scrolls sideways on a phone.
Run: python3 tests/browser/menu_fixture.py <dir> & then python3 tests/browser/info_notes_acceptance.py <dir>
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

origin = (Path(sys.argv[1]) / 'origin').read_text()
PATHS = ('/_hmc/', '/_hmc/people', '/_hmc/registry', '/_hmc/settings', '/_hmc/system', '/_hmc/routing/activity',
         '/_hmc/account')
failures = []
SEEN = "(el) => { el.scrollIntoView({block: 'center'}); const b = el.getBoundingClientRect();" \
       " const hit = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);" \
       " return !!hit && (hit === el || el.contains(hit)); }"
LEFT_OPEN = """() => [...document.querySelectorAll('main p.hmc-hint, main [aria-describedby]')]
  .flatMap(x => x.matches('p') ? [x] : x.getAttribute('aria-describedby').split(/\\s+/).map(i => document.getElementById(i)))
  .filter(n => n && n.classList.contains('hmc-hint') && !n.closest('.hmc-info-panel')
               && !n.matches('[data-status], [role], [aria-live]') && !n.closest('.hmc-settings-search'))
  .map(n => n.textContent.trim().slice(0, 60))"""
OPEN_ALL = "() => { for (const d of document.querySelectorAll('main details:not(.hmc-menu)')) d.open = true; }"
# Open the chain of folds holding the button, outermost first, as a tap through the rows would.
OPEN_CHAIN = """(b) => { const c = []; for (let d = b.closest('details'); d; d = d.parentElement.closest('details')) c.unshift(d);
  for (const d of c) d.open = true; }"""
RIGHT_OF_NAME = """(b) => { const o = b.parentElement; const r = b.getBoundingClientRect();
  const t = document.createRange(); t.selectNodeContents(o); const rects = [...t.getClientRects()]
    .filter(x => x.width && !(x.left >= r.left - 1 && x.right <= r.right + 1));
  return rects.length > 0 && rects.some(x => x.right <= r.left + 1 && Math.abs((x.top + x.bottom) / 2 - (r.top + r.bottom) / 2) < 24); }"""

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
            for path in PATHS:
                tag = f'{engine}-{width}x{height}{path}'
                page.goto(origin + path)
                for _ in range(3):                    # lazy folds fill on open, and may hold folds
                    page.evaluate(OPEN_ALL)
                    page.wait_for_load_state('networkidle')
                    page.wait_for_timeout(300)
                for text in page.evaluate(LEFT_OPEN):
                    failures.append(f'{tag}: note left in view: {text}')
                if page.locator('main .hmc-help, main summary[aria-label="Help"]').count():
                    failures.append(f'{tag}: a "?" help remains')
                twice = page.evaluate("() => [...document.querySelectorAll('.hmc-info')].map(b => b.parentElement)"
                                      ".filter((o, i, a) => a.indexOf(o) !== i).length")
                if twice:
                    failures.append(f'{tag}: {twice} name(s) with two info buttons')
                page.goto(origin + path)
                page.wait_for_timeout(300)
                if page.evaluate("() => [...document.querySelectorAll('details:not([open]) > summary > .hmc-info')]"
                                 ".some(b => getComputedStyle(b).display !== 'none')"):
                    failures.append(f'{tag}: a closed row shows its info button')
                for _ in range(3):
                    page.evaluate(OPEN_ALL)
                    page.wait_for_load_state('networkidle')
                    page.wait_for_timeout(300)
                n, checked = page.locator('.hmc-info').count(), 0
                for i in range(n):
                    b = page.locator('.hmc-info').nth(i)
                    label = b.get_attribute('aria-label')
                    b.evaluate(OPEN_CHAIN)
                    page.wait_for_timeout(450)
                    panel = page.locator('#' + b.get_attribute('aria-controls'))
                    if panel.is_visible():
                        failures.append(f'{tag}: {label} starts open')
                    if not b.is_visible():          # its field is in a part the page hides (Location's Change)
                        continue
                    if not b.evaluate(SEEN):
                        failures.append(f'{tag}: {label} not on screen')
                        continue
                    if not b.evaluate(RIGHT_OF_NAME):
                        failures.append(f'{tag}: {label} not right of its name')
                    checked += 1
                    b.click()
                    if not panel.is_visible() or b.get_attribute('aria-expanded') != 'true':
                        failures.append(f'{tag}: {label} does not open')
                    b.click()
                    if panel.is_visible():
                        failures.append(f'{tag}: {label} does not close')
                if page.locator('.hmc-hint[data-status]:not([hidden])').count() != page.locator('.hmc-hint[data-status]').count():
                    failures.append(f'{tag}: a status hint was folded')
                if width < 500 and page.evaluate('document.documentElement.scrollWidth > innerWidth + 1'):
                    failures.append(f'{tag}: scrolls sideways')
                if n and not checked:
                    failures.append(f'{tag}: no info button could be pressed')
                print(tag, n, 'info buttons,', checked, 'pressed')
            context.close()
        browser.close()

print('\n'.join(failures) or 'ok')
sys.exit(1 if failures else 0)
