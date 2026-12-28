"""docs/architecture.md against menu_fixture.py, synthetic data, both engines.

Settings, Location: city, postcode and address are off until the level above is set; a country
loads its cities and a city fills the timezone; Ask AI sits on the price line and a finger can
land on it; no sideways scroll at phone and desktop width. The home map (docs/architecture.md):
a city puts a circle on the map, a tap with a postcode pins the house and the circle shrinks; a drag pans without pinning, a pinch
and a ctrl-wheel (trackpad pinch) zoom in, Recentre recentres.
Run: python3 tests/browser/menu_fixture.py <dir> & then
     python3 tests/browser/location_acceptance.py <dir> [<screenshot dir>]
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

state = Path(sys.argv[1])
shots = Path(sys.argv[2]) if len(sys.argv) > 2 else None
origin = (state / 'origin').read_text()
HIT = '''el => { el.scrollIntoView({block: 'center'}); const b = el.getBoundingClientRect();
  const hit = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
  return {top: Math.round(b.top), bottom: Math.round(b.bottom), w: Math.round(b.width), hit: !!hit && (el === hit || el.contains(hit))}; }'''
GEST = '''kind => { const box = document.querySelector('.hmc-map-box'), b = box.getBoundingClientRect();
  const x = b.left + b.width / 2, y = b.top + b.height / 2;
  const ev = (t, id, px) => box.dispatchEvent(new PointerEvent(t, {pointerId: id, clientX: px, clientY: y,
    bubbles: true, isPrimary: id === 1, pointerType: 'touch'}));
  const click = () => box.dispatchEvent(new MouseEvent('click', {bubbles: true, clientX: x, clientY: y}));
  if (kind === 'drag') { ev('pointerdown', 1, x); ev('pointermove', 1, x + 40); ev('pointermove', 1, x + 80);
                         ev('pointerup', 1, x + 80); click(); }
  if (kind === 'pinch') { ev('pointerdown', 1, x - 20); ev('pointerdown', 2, x + 20); ev('pointermove', 1, x - 50);
                          ev('pointermove', 2, x + 50); ev('pointerup', 1, x - 50); ev('pointerup', 2, x + 50); click(); }
  if (kind === 'wheel') box.querySelector('svg').dispatchEvent(new WheelEvent('wheel', {deltaY: -100, ctrlKey: true,
    clientX: x, clientY: y, bubbles: true, cancelable: true})); }'''
# The tile zoom on screen, and how far the view's centre is from the circle's, in world pixels.
VIEW = '''() => { const s = document.querySelector('.hmc-map-svg'), a = s.querySelector('.hmc-map-area'), v = s.viewBox.baseVal;
  return {z: +/tiles\\/(\\d+)\\//.exec(s.querySelector('image').getAttribute('href'))[1],
          off: Math.round(v.x + v.width / 2 - a.cx.baseVal.value)}; }'''
failures = []

with sync_playwright() as playwright:
    for engine in ('chromium', 'webkit'):
        browser = getattr(playwright, engine).launch()
        for width, height in ((375, 812), (1440, 900)):
            tag = f'{engine} {width}'
            context = browser.new_context(viewport={'width': width, 'height': height},
                                          is_mobile=width < 500 and engine == 'chromium', service_workers='block')
            r = context.request.post(origin + '/_hmc/api/login', headers={'Origin': origin},
                                     data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'})
            assert r.ok
            context.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
            page = context.new_page()
            page.goto(origin + '/_hmc/settings')
            page.locator('summary', has_text='Location').click()
            if page.evaluate('document.documentElement.scrollWidth > innerWidth'):
                failures.append(f'{tag}: sideways scroll')
            if not page.locator('#loc-city').is_disabled():
                failures.append(f'{tag}: city enabled with no country')
            page.select_option('#loc-country', 'DE')
            page.locator('#loc-cities option').nth(100).wait_for(state='attached')   # CSP: no string eval
            page.fill('#loc-city', 'Berlin')
            if page.input_value('#loc-tz') != 'Europe/Berlin':
                failures.append(f'{tag}: city did not fill the timezone ({page.input_value("#loc-tz")})')
            if page.locator('#loc-zip').is_disabled() or not page.locator('#loc-address').is_disabled():
                failures.append(f'{tag}: postcode/address not top down after a city')
            page.select_option('#loc-tz', 'Europe/Vienna')        # still editable after
            if page.input_value('#loc-tz') != 'Europe/Vienna':
                failures.append(f'{tag}: timezone not editable')
            area = page.locator('.hmc-map-area')
            if area.count() != 1:
                failures.append(f'{tag}: no circle on the map after a city')
            else:
                box = page.locator('.hmc-map-box').evaluate(HIT)
                if box['bottom'] - box['top'] < 150 or not box['hit']:
                    failures.append(f'{tag}: map box not visible {box}')
                r_city = float(area.get_attribute('r'))
                page.fill('#loc-zip', '10115')
                mb = page.locator('.hmc-map-box').bounding_box()
                page.mouse.click(mb['x'] + mb['width'] / 2 + 20, mb['y'] + mb['height'] / 2 + 10)
                lat = page.locator('input[name="lat"]').input_value()
                cap = page.locator('[data-map-caption]').inner_text()
                if not lat or 'pinned postcode' not in cap or page.locator('.hmc-map-pin').count() != 1:
                    failures.append(f'{tag}: a tap did not pin ({lat!r}, {cap!r})')
                elif float(page.locator('.hmc-map-area').get_attribute('r')) >= r_city:
                    failures.append(f'{tag}: the circle did not shrink with the pin')
                page.get_by_role('button', name='Zoom in').click()
                if page.locator('.hmc-map-pin').count() != 1:
                    failures.append(f'{tag}: zoom lost the pin')
                pinned, v0 = page.locator('input[name="lat"]').input_value(), page.evaluate(VIEW)
                page.evaluate(GEST, 'drag')
                v1 = page.evaluate(VIEW)
                if page.locator('input[name="lat"]').input_value() != pinned:
                    failures.append(f'{tag}: a drag moved the pin')
                if v1['z'] != v0['z'] or abs(v1['off'] - v0['off']) < 40:
                    failures.append(f'{tag}: a drag did not pan {v0} -> {v1}')
                page.evaluate(GEST, 'pinch')
                v2 = page.evaluate(VIEW)
                if v2['z'] <= v1['z'] or page.locator('input[name="lat"]').input_value() != pinned:
                    failures.append(f'{tag}: a pinch did not zoom in {v1} -> {v2}')
                page.evaluate(GEST, 'wheel')
                page.wait_for_timeout(500)
                v3 = page.evaluate(VIEW)
                if v3['z'] != min(17, v2['z'] + 1):
                    failures.append(f'{tag}: ctrl-wheel did not zoom in {v2} -> {v3}')
                page.get_by_role('button', name='Recentre').click()
                if abs(page.evaluate(VIEW)['off']) > 1:
                    failures.append(f'{tag}: Recentre did not recentre')
                if shots:
                    shots.mkdir(parents=True, exist_ok=True)
                    page.locator('.hmc-map-box').scroll_into_view_if_needed()
                    page.wait_for_timeout(1500)                  # tiles through HMC's cache
                    page.screenshot(path=str(shots / f'map-{engine}-{width}.png'), full_page=False)
                page.fill('#loc-zip', '')
            page.fill('#loc-city', '')
            if not page.locator('#loc-zip').is_disabled():
                failures.append(f'{tag}: clearing the city left the postcode on')
            price = page.locator('#loc-price').evaluate(HIT)
            ask = page.get_by_role('button', name='Ask AI').evaluate(HIT)
            if not (ask['top'] < price['bottom'] and price['top'] < ask['bottom']):
                failures.append(f'{tag}: Ask AI is not on the price line {price} {ask}')
            if ask['w'] < 44 and not ask['hit']:
                failures.append(f'{tag}: Ask AI cannot be hit {ask}')
            if shots:
                shots.mkdir(parents=True, exist_ok=True)
                page.locator('summary', has_text='Location').scroll_into_view_if_needed()
                page.screenshot(path=str(shots / f'location-{engine}-{width}.png'), full_page=False)
            context.close()
        browser.close()

print('\n'.join(failures) or 'location acceptance: PASS (chromium, webkit; 375, 1440)')
sys.exit(1 if failures else 0)
