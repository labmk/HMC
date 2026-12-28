"""Home's iOS and Android buttons sit inside the first screen, both engines, against menu_fixture.py.

The launcher fills what the bar leaves and the store buttons sit on its bottom edge. They hung
25 px under the fold on a MacBook Air and an iPhone 17 once the bar grew a second row, so Home
scrolled to reach them. Sizes: MacBook Air 13" browser window, iPhone 17 Safari, a 375 px phone.
Run: python3 tests/browser/menu_fixture.py <dir> & then python3 tests/browser/home_fold_acceptance.py <dir>
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

origin = (Path(sys.argv[1]) / 'origin').read_text()
failures = []

with sync_playwright() as playwright:
    for engine in ('chromium', 'webkit'):
        browser = getattr(playwright, engine).launch()
        for width, height in ((1470, 832), (402, 760), (375, 667)):
            context = browser.new_context(viewport={'width': width, 'height': height}, service_workers='block')
            r = context.request.post(origin + '/_hmc/api/login', headers={'Origin': origin},
                                     data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'})
            assert r.ok
            context.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
            page = context.new_page()
            page.goto(origin + '/')
            tag = f'{engine}-{width}x{height}'
            frame = page.evaluate("(() => { const f = document.scrollingElement;"   # the page scrolls (2.49.2)
                                  " return [f.scrollHeight, f.clientHeight]; })()")
            if frame[0] > frame[1]:
                failures.append(f'{tag}: Home scrolls ({frame[0]} > {frame[1]})')
            boxes = page.locator('.hmc-mobile-app').evaluate_all(
                'els => els.map(e => { const b = e.getBoundingClientRect(); return [Math.round(b.top), Math.round(b.bottom)]; })')
            if len(boxes) != 2:
                failures.append(f'{tag}: {len(boxes)} store buttons')
            for top, bottom in boxes:
                if bottom > height:
                    failures.append(f'{tag}: store button ends at {bottom}, below the {height} fold')
                if top < height / 2:
                    failures.append(f'{tag}: store button at {top}, no longer on the bottom edge')
            context.close()
        browser.close()

print('\n'.join(failures) or 'home fold acceptance: ok')
sys.exit(1 if failures else 0)
