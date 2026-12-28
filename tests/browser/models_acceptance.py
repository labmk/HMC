"""The Models fold against menu_fixture.py (HMC_FIXTURE_MODELS=1), synthetic data, both engines.

Run: HMC_FIXTURE_MODELS=1 python3 tests/browser/menu_fixture.py <dir> & then
     python3 tests/browser/models_acceptance.py <dir>
docs/architecture.md 1 and 2: By purpose is one form with one Save, every column on screen at 390 px
and on a desktop, with no sideways scroll; Catalogue is
one table whose model names open each model's own page with its price form and a Back link; the review's pick is marked
Recommended in By purpose (3).
Visibility is asked of elementFromPoint, the one oracle both engines agree on.
"""
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

state_dir = Path(sys.argv[1])
origin = (state_dir / 'origin').read_text()
out = state_dir / 'screenshots'
out.mkdir(exist_ok=True)
HIT = '''el => { const r = el.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
  const hit = document.elementFromPoint(x, y); return !!hit && (hit === el || el.contains(hit)); }'''

with sync_playwright() as pw:
    for engine in ['chromium', 'webkit']:
        browser = getattr(pw, engine).launch()
        for theme in ['light', 'dark']:
            ctx = browser.new_context(viewport={'width': 390, 'height': 844}, device_scale_factor=3, is_mobile=True,
                                      has_touch=True, color_scheme=theme)
            r = ctx.request.post(origin + '/_hmc/api/login', data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'},
                                 headers={'Origin': origin})
            assert r.ok, r.status
            ctx.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
            page = ctx.new_page()
            errors = []
            # Chromium may cancel a cross-document view transition when the harness navigates at
            # once (settings_search_acceptance.py): not a page error.
            page.on('pageerror', lambda err: None if 'ViewTransition opt-in disabled' in str(err) else errors.append(str(err)))
            page.set_default_timeout(8000)

            def fold(name, scope=None):
                return (scope or page).locator('summary').filter(has_text=re.compile('^' + re.escape(name))).first

            assert page.goto(origin + '/_hmc/settings/models').status == 200
            fold('By purpose').click()
            page.wait_for_timeout(350)
            save = page.locator('#mg button[type=submit]')
            assert save.count() == 1
            save.scroll_into_view_if_needed()
            assert save.is_visible() and save.evaluate(HIT), (engine, theme, 'Save not on screen')
            for width, height in ((1440, 900), (1200, 800), (900, 800), (390, 844)):
                page.set_viewport_size({'width': width, 'height': height})
                page.wait_for_timeout(100)
                wide = page.locator('#mg').evaluate('''f => [...f.querySelectorAll('select, .hmc-mx__state, .hmc-mx__lo')]
                    .filter(x => x.getClientRects().length).map(x => x.getBoundingClientRect())
                    .filter(x => x.left < 0 || x.right > innerWidth).length''')
                assert not wide, (engine, theme, width, wide, 'cells off screen')
                assert page.locator('#mg').evaluate('f => f.scrollWidth <= f.clientWidth'), (engine, theme, width, 'scrolls')
                page.screenshot(path=str(out / f'models-grid-{engine}-{theme}-{width}.png'), full_page=True)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (engine, theme, 'page overflow')
            # docs/architecture.md 3: the review's pick is marked where it is used
            chip = page.locator('div.hmc-mg__cell:has(#mg-household-text-extract) .chip', has_text='Recommended')
            chip.scroll_into_view_if_needed()
            assert chip.is_visible() and chip.evaluate(HIT), (engine, theme, 'no Recommended mark')
            page.screenshot(path=str(out / f'models-grid-{engine}-{theme}.png'))
            # An app cell changed, then Save: the app gets its own model.
            sel = page.locator('select[name="hmnotes:text.label:choice"]')
            options = sel.locator('option:not([disabled])').evaluate_all('os => os.map(o => o.value)')
            pick = next(v for v in options if v and v != 'none|')
            sel.select_option(pick)
            with page.expect_navigation():
                save.click()
            assert 'Saved.' in page.content(), (engine, theme, 'no flash')
            assert sel.input_value() == pick
            # and back to the household default, so the next run starts the same
            assert ctx.request.post(origin + '/_hmc/admin/models', headers={'Origin': origin},
                                    form={'hmnotes:text.label:choice': ''}).ok
            # Catalogue: the table is the one list; a model's name opens its page with the price form.
            page.goto(origin + '/_hmc/settings/models')
            fold('Catalogue').click()
            page.wait_for_timeout(350)
            link = page.locator('a[href^="/_hmc/settings/models/mc-openai-"]').first
            link.scroll_into_view_if_needed()
            with page.expect_navigation():
                link.click()
            page.wait_for_timeout(450)                # the top bar's cross-fade, as on any page change
            price = page.locator('form[action="/_hmc/admin/models/prices"] button[type=submit]')
            price.scroll_into_view_if_needed()
            assert price.is_visible() and price.evaluate(HIT), (engine, theme, 'price Save not on screen')
            back = page.locator('.hmc-back a').first
            page.evaluate('scrollTo(0, 0)')           # where a person finds it: the top of the page
            page.wait_for_timeout(150)
            assert back.evaluate(HIT), (engine, theme, 'Back covered')
            page.screenshot(path=str(out / f'models-price-{engine}-{theme}.png'))
            with page.expect_navigation():
                back.click()
            assert page.url.split('#')[0].endswith('/_hmc/settings/models'), (engine, theme, page.url)
            assert not errors, (engine, theme, errors)
            ctx.close()
        browser.close()
        print(engine, 'ok')
