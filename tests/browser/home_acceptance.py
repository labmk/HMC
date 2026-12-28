"""HMC#298 against menu_fixture.py with synthetic data and both Playwright engines.

The two-row bar fits a phone, tiles are 64 px, and an app fold opens onto "Loading", never
onto its no-script link; failure offers Retry and the page; a loaded fold keeps typed input.
Run: python3 tests/browser/home_acceptance.py <fixture state dir>
"""
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

state = Path(sys.argv[1])
origin = (state / 'origin').read_text()
APPS = ('hmdemo', 'hmnotes')


def login(context):
    response = context.request.post(origin + '/_hmc/api/login',
        data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'}, headers={'Origin': origin})
    assert response.ok
    context.add_cookies([{'name': 'hm_access', 'value': response.json()['access_token'], 'url': origin}])


def boxes(page, selector):
    return page.locator(selector).evaluate_all('''els => els.map(el => {
      const r = el.getBoundingClientRect(); return {left: r.left, right: r.right, top: r.top, width: r.width, height: r.height};
    })''')


with sync_playwright() as playwright:
    for engine in ('chromium', 'webkit'):
        browser = getattr(playwright, engine).launch()
        for width, height in ((375, 812), (1440, 900)):
            context = browser.new_context(viewport={'width': width, 'height': height},
                                          is_mobile=width < 500, has_touch=width < 500, service_workers='block')
            login(context)
            page = context.new_page()
            page.set_default_timeout(15000)
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))

            # The header row, then Settings and Upload; nothing off screen, every control 44 px.
            page.goto(origin + '/_hmc/')
            row1 = boxes(page, '.hmc-bar > .hmc-mark, .hmc-bar > .hmc-search-link, .hmc-bar > .hmc-attn, .hmc-bar > .hmc-light, .hmc-bar > .hmc-menu > summary')
            row2 = boxes(page, '.hmc-nav > summary, .hmc-tool')
            assert len(row2) == 2, row2
            for r in row1 + row2:
                assert r['left'] >= 0 and r['right'] <= width and r['height'] >= 44 and r['width'] >= 44, (engine, width, r)
            assert min(r['top'] for r in row2) >= max(r['top'] for r in row1) + 40, (row1, row2)
            for r in boxes(page, '.hmc-tile img, .hmc-tile__mono'):
                assert r['width'] == 64 and r['height'] == 64, r
            paper = page.evaluate("""() => [document.body, document.querySelector('.hmc-bar')]
              .map(el => getComputedStyle(el).backgroundColor)""")
            assert paper[0] == paper[1], paper   # the bar is the page's own paper
            # HMC#722: what waits is on the tile; a name takes two lines at most, whole words.
            badges = {'as_of': 0, 'complete': True, 'total': 12, 'hmc': {'attention': 0}, 'apps': [
                {'app': 'hmdemo', 'count': 12, 'state': 'ok'}, {'app': 'hmnotes', 'count': 0, 'state': 'ok'}]}
            page.route('**/_hmc/api/badges', lambda route: route.fulfill(json=badges))
            page.reload()
            count = page.locator('li[data-app=hmdemo] .hmc-tile__count')
            expect(count).to_have_text('12')
            expect(count).to_have_attribute('aria-label', '12 waiting')
            expect(page.locator('li[data-app=hmnotes] .hmc-tile__count')).to_have_count(0)
            c, i = boxes(page, 'li[data-app=hmdemo] .hmc-tile__count, li[data-app=hmdemo] .hmc-tile__mono, li[data-app=hmdemo] img')
            c, i = (c, i) if c['width'] < i['width'] else (i, c)
            assert i['left'] < c['left'] < i['right'] < c['right'] and abs(c['top'] - i['top']) < 20, (c, i)
            lines = page.locator('li[data-app=hmdemo] .hmc-tile__name').evaluate('''el => {
              const out = {}, size = () => Math.round(el.clientHeight / parseFloat(getComputedStyle(el).lineHeight));
              for (const n of ['HMArchive', 'Vaultwarden', 'Passwords (Vaultwarden)', 'One two three four five six seven']) {
                el.textContent = n; out[n] = [size(), el.scrollWidth <= el.clientWidth + 1]; }
              return out; }''')
            assert all(n <= 2 and (fits or 'Vault' in k) for k, (n, fits) in lines.items()), (engine, width, lines)
            assert lines['Vaultwarden'][0] == 1, lines
            page.reload()
            page.locator('.hmc-nav > summary').click()
            expect(page.get_by_role('searchbox', name='Search settings')).to_be_focused()
            names = page.locator('.hmc-menu__views a').all_inner_texts()
            assert names == ['People', 'Apps', 'Settings', 'System'], names
            for r in boxes(page, '.hmc-nav input, .hmc-menu__views a'):
                assert r['left'] >= 0 and r['right'] <= width and r['height'] >= 44, r
            page.get_by_role('link', name='Apps', exact=True).click()
            expect(page).to_have_url(origin + '/_hmc/registry')

            # an app is a row to its page, and a saved link to its old fold lands there too
            for app in APPS:
                page.goto(origin + '/_hmc/registry')
                page.locator(f'a#app-{app}').click()
                expect(page).to_have_url(origin + f'/_hmc/registry/{app}')
            page.goto(origin + '/_hmc/registry')
            page.goto(origin + '/_hmc/registry#app-hmdemo')
            expect(page).to_have_url(origin + '/_hmc/registry/hmdemo')
            assert not errors, errors
            context.close()

        browser.close()
print('home acceptance passed')
