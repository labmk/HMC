"""The bar stays on top while a long page scrolls, both engines, against menu_fixture.py.

2.49.2 lets the document scroll instead of a fixed frame (iOS 26 dimmed the bar under a scrolling
frame; the operator's phone picked this layout). The check: after scrolling, the point in the
middle of the bar's first row is still the bar (elementFromPoint, the one visibility oracle both
engines agree on), and the page, not the frame, is what moved.
Run: python3 tests/browser/menu_fixture.py <dir> & then python3 tests/browser/top_bar_acceptance.py <dir>
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

origin = (Path(sys.argv[1]) / 'origin').read_text()
failures, scrolled = [], []

with sync_playwright() as playwright:
    for engine in ('chromium', 'webkit'):
        browser = getattr(playwright, engine).launch()
        for width, height in ((1470, 832), (402, 760), (375, 667)):
            context = browser.new_context(viewport={'width': width, 'height': height}, service_workers='block')
            r = context.request.post(origin + '/_hmc/api/login', headers={'Origin': origin},
                                     data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'})
            assert r.ok
            context.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
            tag = f'{engine}-{width}x{height}'
            for path in ('/_hmc/settings', '/_hmc/people'):
                # A page of its own: going from one page to the next runs the view transition, and
                # while it runs WebKit's elementFromPoint answers its overlay, not the bar.
                page = context.new_page()
                page.goto(origin + path)
                # The fixture's pages are short: a tall block makes the scroll a real one.
                page.evaluate("(() => { const d = document.createElement('div'); d.style.height = '3000px';"
                              " document.querySelector('main').append(d); })()")
                page.evaluate('window.scrollTo(0, document.scrollingElement.scrollHeight)')
                got = page.evaluate("""(() => {
                    const bar = document.querySelector('.hmc-bar'), b = bar.getBoundingClientRect();
                    const hit = document.elementFromPoint(b.left + b.width / 2, b.top + 22);
                    const f = document.querySelector('.app-frame');
                    return {y: window.scrollY, room: document.scrollingElement.scrollHeight - innerHeight,
                            top: Math.round(b.top), bar: !!hit && bar.contains(hit), frame: f.scrollTop}; })()""")
                if got['room'] > 0 and got['y'] == 0:
                    failures.append(f'{tag} {path}: the page did not scroll')
                if got['frame']:
                    failures.append(f'{tag} {path}: the frame scrolled ({got["frame"]})')
                if got['top'] != 0 or not got['bar']:
                    failures.append(f'{tag} {path}: bar at {got["top"]}, hit {got["bar"]} after scrolling')
                scrolled.append(got['y'])
                page.close()
            context.close()
        browser.close()

if not any(scrolled):
    failures.append('no page scrolled: the check proved nothing')
print('\n'.join(failures) or f'ok: the bar stays on top while the page scrolls, both engines (max {max(scrolled)} px)')
sys.exit(1 if failures else 0)
