"""HMC#300 against menu_fixture.py with an invented passphrase and both Playwright engines.

The sign-in form says Username; the passphrase shows only while the eye is held (pointer or
keyboard) and is masked again on release, cancel, focus loss, a hidden tab and submit; the
typed value survives every switch; a wrong passphrase and then the right one still sign in.
Run: python3 tests/browser/sign_in_acceptance.py <fixture state dir>
"""
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

state = Path(sys.argv[1])
origin = (state / 'origin').read_text()
SECRET = 'synthetic amber river stone'


def kind(page):
    return page.locator('#f-passphrase').get_attribute('type')


with sync_playwright() as playwright:
    for engine in ('chromium', 'webkit'):
        browser = getattr(playwright, engine).launch()
        for width, height in ((375, 812), (1440, 900)):
            context = browser.new_context(viewport={'width': width, 'height': height},
                                          is_mobile=width < 500, has_touch=width < 500, service_workers='block')
            page = context.new_page()
            page.set_default_timeout(15000)
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(origin + '/_hmc/login')
            expect(page.get_by_label('Username', exact=True)).to_have_attribute('autocomplete', 'username')
            field = page.locator('#f-passphrase')
            eye = page.locator('.hmc-reveal')
            expect(eye).to_be_visible()
            box = eye.bounding_box()
            assert box['width'] >= 44 and box['height'] >= 44, (engine, box)
            fbox = field.bounding_box()
            assert box['x'] + box['width'] <= fbox['x'] + fbox['width'] + 0.5, (box, fbox)
            # elementFromPoint at the eye's centre: the eye, not the field, takes the press
            hit = page.evaluate('([x, y]) => document.elementFromPoint(x, y)?.closest(".hmc-reveal") !== null',
                                [box['x'] + box['width'] / 2, box['y'] + box['height'] / 2])
            assert hit, engine

            field.fill(SECRET)
            field.focus()
            assert kind(page) == 'password'
            # Pointer hold: shown while down, masked on release, focus stays in the field.
            page.mouse.move(box['x'] + 22, box['y'] + 22)
            page.mouse.down()
            assert kind(page) == 'text' and eye.get_attribute('aria-pressed') == 'true', engine
            assert page.evaluate('document.activeElement.id') == 'f-passphrase', engine
            page.mouse.up()
            assert kind(page) == 'password' and eye.get_attribute('aria-pressed') == 'false'
            assert field.input_value() == SECRET
            # Cancel: a pointercancel masks it.
            page.mouse.down()
            assert kind(page) == 'text'
            eye.dispatch_event('pointercancel')
            assert kind(page) == 'password'
            page.mouse.up()
            # Focus loss of the field while shown.
            page.mouse.down()
            field.evaluate('el => el.blur()')
            assert kind(page) == 'password'
            page.mouse.up()
            # Hidden tab while shown.
            page.mouse.down()
            page.evaluate('''() => { Object.defineProperty(document, 'hidden', {value: true, configurable: true});
                                     document.dispatchEvent(new Event('visibilitychange')); }''')
            assert kind(page) == 'password'
            page.mouse.up()
            page.evaluate("() => { delete document.hidden; }")
            # Keyboard: Space held shows, released masks; Enter does not submit.
            eye.focus()
            page.keyboard.down(' ')
            assert kind(page) == 'text'
            page.keyboard.up(' ')
            assert kind(page) == 'password'
            page.keyboard.down('Enter')
            assert kind(page) == 'text'
            page.keyboard.up('Enter')
            assert kind(page) == 'password' and page.url.endswith('/_hmc/login'), page.url
            assert field.input_value() == SECRET

            # Wrong passphrase, shown at submit: the page answers masked, then the right one signs in.
            page.get_by_label('Username', exact=True).fill('synthetic')
            field.fill('wrong synthetic words')
            page.mouse.move(box['x'] + 22, box['y'] + 22)
            page.mouse.down()
            field.press('Enter')
            page.mouse.up()
            expect(page.locator('.hmc-error')).to_be_visible()
            assert kind(page) == 'password'
            page.locator('#f-passphrase').fill(SECRET)
            page.get_by_role('button', name='Sign in').click()
            page.wait_for_url(origin + '/_hmc/')
            assert not errors, errors
            print('ok', engine, width)
            context.close()

        # JavaScript off: no eye, the field still signs in.
        context = browser.new_context(java_script_enabled=False, service_workers='block')
        page = context.new_page()
        page.goto(origin + '/_hmc/login')
        assert not page.locator('.hmc-reveal').is_visible()
        page.get_by_label('Username', exact=True).fill('synthetic')
        page.locator('#f-passphrase').fill(SECRET)
        page.get_by_role('button', name='Sign in').click()
        page.wait_for_url(origin + '/_hmc/')
        print('ok', engine, 'no-js')
        context.close()
        browser.close()
