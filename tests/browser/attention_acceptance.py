"""HMC#332 against menu_fixture.py (HMC_FIXTURE_ATTENTION=1), synthetic data, both engines.

Every item: one header (subject, status, then the reason or the two tags), then one row of four
equal buttons, `<Action> Details Acknowledge Dismiss` (an acknowledged one without Acknowledge),
two by two at phone width, each one a finger can land on, no sideways scroll,
at phone and desktop width and with doubled text. Details opens and changes nothing.
Run: HMC_FIXTURE_ATTENTION=1 python3 tests/browser/menu_fixture.py <dir> & then
     python3 tests/browser/attention_acceptance.py <dir> [<screenshot dir>]
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

state = Path(sys.argv[1])
shots = Path(sys.argv[2]) if len(sys.argv) > 2 else None
origin = (state / 'origin').read_text()
ROW = '''els => els.map(row => { row.scrollIntoView({block: 'center'}); return [...row.children].map(el => {
  const b = (el.matches('a,button') ? el : el.querySelector('button')).getBoundingClientRect();
  const hit = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
  return {text: el.textContent.trim(), top: Math.round(b.top), h: Math.round(b.height), w: Math.round(b.width),
          hit: !!hit && (el === hit || el.contains(hit))};
}); })'''
failures = []

with sync_playwright() as playwright:
    for engine in ('chromium', 'webkit'):
        browser = getattr(playwright, engine).launch()
        for width, height, big in ((375, 812, False), (375, 812, True), (1440, 900, False)):
            context = browser.new_context(viewport={'width': width, 'height': height},
                                          is_mobile=width < 500 and engine == 'chromium', service_workers='block',
                                          bypass_csp=big)
            r = context.request.post(origin + '/_hmc/api/login', headers={'Origin': origin},
                                     data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'})
            assert r.ok
            context.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
            page = context.new_page()
            page.goto(origin + '/_hmc/attention')
            if big:
                # largest text: every font doubled (zoom would also scale WebKit's hit-test space)
                page.add_style_tag(content='body { font-size: 32px !important } body * { font-size: inherit !important }')
            tag = f'{engine}-{width}{"-big" if big else ""}'
            rows = page.locator('.hmc-attn-acts').evaluate_all(ROW)
            heads = page.locator('.hmc-attn-item__head strong').all_text_contents()
            if len(rows) < 4:
                failures.append(f'{tag}: {len(rows)} items')
            for head, row in zip(heads, rows):
                names = [b['text'] for b in row]
                if (names[1:] not in (['Details', 'Acknowledge', 'Dismiss'], ['Details', 'Dismiss'])
                        or names[0] not in ('Update', 'Open')):
                    failures.append(f'{tag} {head}: buttons {names}')
                tops = {b['top'] for b in row}
                if len(tops) != (1 if width > 600 else (len(row) + 1) // 2):
                    failures.append(f'{tag} {head}: rows {len(tops)}, want one (two by two on a phone) {row}')
                for t in tops:
                    if len({b['h'] for b in row if b['top'] == t}) != 1:
                        failures.append(f'{tag} {head}: unequal heights in a row {row}')
                if max(b['w'] for b in row) - min(b['w'] for b in row) > 2:
                    failures.append(f'{tag} {head}: unequal widths {[b["w"] for b in row]}')
                if not all(b['hit'] for b in row) or min(b['h'] for b in row) < 44:
                    failures.append(f'{tag} {head}: not hittable or under 44px {row}')
            text = page.inner_text('main')
            for want in ('→ v9990', 'v0100 → v0101', 'Health check failing'):
                if want not in text:
                    failures.append(f'{tag}: missing {want!r}')
            if 'this is' in text or 'Yellow' in text:
                failures.append(f'{tag}: old caption text')
            if page.evaluate('document.documentElement.scrollWidth > innerWidth + 1'):
                failures.append(f'{tag}: sideways scroll')
            if shots:
                page.screenshot(path=str(shots / f'attention-{tag}.png'), full_page=True)
            page.get_by_role('link', name='Details').first.click()
            page.wait_for_url('**/_hmc/attention/item?key=*')
            if page.locator('main form').count() or 'Back to Attention' not in page.inner_text('main'):
                failures.append(f'{tag}: Details has a form or no way back')
            context.close()
        browser.close()

print('\n'.join(failures) or 'attention acceptance: PASS (chromium, webkit; 375, 375 doubled, 1440)')
sys.exit(1 if failures else 0)
