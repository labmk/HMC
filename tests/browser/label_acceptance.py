"""Routing's Label page against routing_fixture.py, synthetic pictures, both engines and themes.

Run: python3 tests/browser/routing_fixture.py <dir> & then
     python3 tests/browser/label_acceptance.py <dir>
docs/architecture.md: after a Measure the rule card links Label a sample
with its count; the page shows one item's picture and both answers on screen at 390 px; an
answer moves to the next item and counts; Change flips one. Visibility is asked of
elementFromPoint, the one oracle both engines agree on.
"""
import json
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

state_dir = Path(sys.argv[1])
origin = (state_dir / 'origin').read_text()
creds = json.loads((state_dir / 'credentials.json').read_text())
out = state_dir / 'screenshots'
out.mkdir(exist_ok=True)
HIT = '''el => { const r = el.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
  const hit = document.elementFromPoint(x, y); return !!hit && (hit === el || el.contains(hit)); }'''
checks = []


def check(ok, what):
    checks.append((bool(ok), what))
    print(('ok   ' if ok else 'FAIL ') + what, flush=True)


with sync_playwright() as pw:
    first = True
    for engine in ['chromium', 'webkit']:
        browser = getattr(pw, engine).launch()
        for theme in ['light', 'dark']:
            ctx = browser.new_context(viewport={'width': 390, 'height': 844}, device_scale_factor=2, is_mobile=True,
                                      has_touch=True, color_scheme=theme)
            ctx.request.post(origin + '/_hmc/api/login', data={'user': creds['user'], 'passphrase': creds['passphrase']})
            page = ctx.new_page()
            tag = f'{engine} {theme}'
            if first:
                # One measurement draws the sample; later passes find it there.
                page.goto(origin + '/_hmc/routing')
                page.locator('#routing-rule-art button', has_text=re.compile('^Measure')).first.click()
                for _ in range(100):
                    page.goto(origin + '/_hmc/routing')
                    if 'Label a sample' in page.content():
                        break
                    time.sleep(.2)
                first = False
            page.goto(origin + '/_hmc/routing')
            link = page.locator('#routing-rule-art a', has_text='Label a sample')
            check(link.count() == 1, f'{tag}: rule card links Label a sample')
            link.click()
            page.wait_for_load_state()
            page.wait_for_timeout(1000)     # hit-testing during the View Transition finds <html>
            img = page.locator('img.hmc-label__img')
            check(img.count() == 1 and img.evaluate('i => i.complete && i.naturalWidth > 0'), f'{tag}: picture loads')
            yes = page.locator('button', has_text='Belongs in target')
            no = page.locator('button', has_text='Does not')
            check(yes.evaluate(HIT) and no.evaluate(HIT), f'{tag}: both answers on screen')
            check(page.evaluate('document.documentElement.scrollWidth <= innerWidth'), f'{tag}: no sideways scroll')
            page.screenshot(path=str(out / f'label-{engine}-{theme}.png'))
            before = int(re.search(r'(\d+) / \d+', page.inner_text('main')).group(1))
            src = img.get_attribute('src')
            yes.click()
            page.wait_for_load_state()
            page.wait_for_timeout(1000)
            after = int(re.search(r'(\d+) / \d+', page.inner_text('main')).group(1))
            check(after == before + 1 and page.locator('img.hmc-label__img').get_attribute('src') != src,
                  f'{tag}: an answer counts and moves on')
            page.locator('summary', has_text='Answered').click()
            change = page.locator('details button', has_text='Change').first
            check(change.evaluate(HIT), f'{tag}: Change is reachable')
            ctx.close()
        browser.close()

failed = [w for ok, w in checks if not ok]
print(f'{len(checks) - len(failed)} passed, {len(failed)} failed')
sys.exit(1 if failed else 0)
