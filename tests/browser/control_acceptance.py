"""Apps control (HMC#391) against menu_fixture.py (HMC_FIXTURE_CONTROL=1), synthetic data, both engines.

Run: HMC_FIXTURE_CONTROL=1 python3 tests/browser/menu_fixture.py <dir> & then
     python3 tests/browser/control_acceptance.py <dir>
At 390 px and 1440 px: the Status fold shows Stop and Restart with their typed word on screen;
Last 2 hours loads when opened and draws a line per measured series, says "no data" for the one
without samples and "stale" for the one that stopped; Logs loads masked; a refused limit comes
back with what was typed. With JavaScript off, the Last 2 hours link opens the same as a page.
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


def signed_in(browser, width, js=True):
    ctx = browser.new_context(viewport={'width': width, 'height': 844 if width < 800 else 900},
                              java_script_enabled=js, **({'is_mobile': True, 'has_touch': True} if width < 800 else {}))
    r = ctx.request.post(origin + '/_hmc/api/login', data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'},
                         headers={'Origin': origin})
    assert r.ok, r.status
    ctx.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
    return ctx


with sync_playwright() as pw:
    for engine in ['chromium', 'webkit']:
        browser = getattr(pw, engine).launch()
        for width in [390, 1440]:
            ctx = signed_in(browser, width)
            page = ctx.new_page()
            errors = []
            page.on('pageerror', lambda err: None if 'ViewTransition opt-in disabled' in str(err) else errors.append(str(err)))
            page.set_default_timeout(8000)
            tag = f'{engine}-{width}'

            def fold(name):
                return page.locator('summary:visible').filter(has_text=re.compile('^' + re.escape(name))).first

            assert page.goto(origin + '/_hmc/registry/hmdemo').status == 200
            fold('Status and update').click()
            page.wait_for_timeout(400)
            for verb in ['stop', 'restart']:
                box = page.locator(f'form[action="/_hmc/ops/hmdemo/{verb}"] input[name=confirm]')
                box.scroll_into_view_if_needed()
                assert box.is_visible() and box.evaluate(HIT), (tag, verb, 'word box not on screen')
                btn = page.locator(f'form[action="/_hmc/ops/hmdemo/{verb}"] button')
                assert btn.evaluate(HIT), (tag, verb, 'button covered')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (tag, 'page overflow')
            fold('Last 2 hours').click()
            page.locator('.hmc-spark__list').wait_for()
            rows = {r.get_attribute('data-series'): r for r in page.locator('.hmc-spark__row').all()}
            assert set(rows) == {'cpu', 'memory', 'net_rx', 'net_tx', 'probe', 'up'}, (tag, set(rows))
            for key in ['cpu', 'memory', 'probe']:
                svg = rows[key].locator('svg.hmc-spark')
                svg.scroll_into_view_if_needed()
                assert svg.evaluate(HIT), (tag, key, 'line not on screen')
                assert svg.bounding_box()['width'] > 200, (tag, key, svg.bounding_box())
            assert rows['net_tx'].locator('svg').count() == 0 and 'no data' in rows['net_tx'].inner_text(), (tag, 'net_tx')
            assert 'stale since' in rows['net_rx'].inner_text(), (tag, 'net_rx')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (tag, 'overflow with graphs')
            page.screenshot(path=str(out / f'control-metrics-{tag}.png'), full_page=False)
            # Logs: masked, inside the same fold
            page.locator('details.drill-on > summary').last.click()      # Back out of the drill page
            page.wait_for_timeout(450)
            fold('Logs').click()
            page.locator('pre.hmc-copy').first.wait_for()
            text = page.locator('pre.hmc-copy').first.inner_text()
            assert 'synthetic-pass-123' not in text and '<masked>@db' in text, (tag, 'log not masked')
            page.locator('details.drill-on > summary').last.click()      # Back out of the drill page
            page.wait_for_timeout(450)
            # A refused limit keeps what was typed
            fold('Limits').click()
            page.wait_for_timeout(400)
            mem = page.locator('form[action="/_hmc/ops/hmdemo/limits"] input[name=memory]')
            mem.fill('512M')
            with page.expect_navigation():
                page.locator('form[action="/_hmc/ops/hmdemo/limits"] button[type=submit]').click()
            page.wait_for_timeout(700)      # the drill page slides in
            mem = page.locator('form[action="/_hmc/ops/hmdemo/limits"] input[name=memory]')
            assert mem.input_value() == '512M', (tag, 'typed limit lost')
            alert = page.locator('form[action="/_hmc/ops/hmdemo/limits"]').locator('xpath=..').locator('[role=alert]')
            alert.scroll_into_view_if_needed()
            page.screenshot(path=str(out / f'control-limits-{tag}.png'))
            assert alert.evaluate(HIT), (tag, 'refusal not on screen')
            assert not errors, (tag, errors)
            ctx.close()
        # JavaScript off: the fold's link opens the graphs as a page
        ctx = signed_in(browser, 390, js=False)
        page = ctx.new_page()
        page.goto(origin + '/_hmc/registry/hmdemo')
        link = page.locator('a.hmc-lazy__open[href="/_hmc/ops/hmdemo/metrics"]')
        assert link.count() == 1, (engine, 'no-script link')
        page.goto(origin + '/_hmc/ops/hmdemo/metrics')
        assert page.locator('svg.hmc-spark').count() >= 3, (engine, 'no-script page')
        ctx.close()
        browser.close()
        print(engine, 'ok')
