"""Models as a full page, the catalogue's filters, Remove and Add (docs/architecture.md),
against menu_fixture.py (HMC_FIXTURE_MODELS=1), synthetic data, both engines, phone and desktop.

Run: HMC_FIXTURE_MODELS=1 python3 tests/browser/menu_fixture.py <dir> & then
     python3 tests/browser/models_page_acceptance.py <dir>
Visibility is asked of elementFromPoint, the one oracle both engines agree on.
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

state_dir = Path(sys.argv[1])
origin = (state_dir / 'origin').read_text()
out = state_dir / 'screenshots'
out.mkdir(exist_ok=True)
HIT = '''el => { el.scrollIntoView({block: 'center'}); const r = el.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
  const hit = document.elementFromPoint(x, y); return !!hit && (hit === el || el.contains(hit)); }'''
fails = []


def check(ok, what):
    print(('ok   ' if ok else 'FAIL ') + what)
    if not ok:
        fails.append(what)


with sync_playwright() as pw:
    for engine in ['chromium', 'webkit']:
        browser = getattr(pw, engine).launch()
        for w, h in [(1440, 900), (390, 844)]:
            ctx = browser.new_context(viewport={'width': w, 'height': h}, is_mobile=w < 500, has_touch=w < 500)
            r = ctx.request.post(origin + '/_hmc/api/login', data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'},
                                 headers={'Origin': origin})
            ctx.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
            p = ctx.new_page()
            tag = f'{engine} {w}'
            p.goto(origin + '/_hmc/settings/models?where=cloud&sort=price#mc-filter')
            p.wait_for_load_state('networkidle')      # the hash opens Catalogue, whose body loads after
            p.wait_for_timeout(300)
            check(p.evaluate('document.documentElement.scrollWidth <= innerWidth'), f'{tag}: no sideways scroll')
            check('of' in p.locator('.hmc-mc-filter .hmc-muted').inner_text(), f'{tag}: the filter says how many it shows')
            rows = p.locator('#mc-filter ~ .hmc-mx__wrap tbody tr')
            check(rows.count() >= 1, f'{tag}: filtered rows shown ({rows.count()})')
            for sel, what in [('#mc-sort', 'Sort select'), ('.hmc-mc-filter button[type=submit]', 'Show button'),
                              ('#mc-add-model', 'Add model field'), ('#mc-add button[type=submit]', 'Add button')]:
                p.locator(sel).first.scroll_into_view_if_needed()
                check(p.locator(sel).first.evaluate(HIT), f'{tag}: {what} reachable')
            rm = p.locator('button[aria-label^="Remove "]')
            rm.first.scroll_into_view_if_needed() if rm.count() else None
            check(rm.count() >= 1 and rm.first.evaluate(HIT), f'{tag}: a Remove button reachable')
            p.screenshot(path=str(out / f'models-page-{engine}-{w}.png'))
            ctx.close()
        browser.close()
print(f'{len(fails)} failed')
sys.exit(1 if fails else 0)
