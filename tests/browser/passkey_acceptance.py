"""HMC#337 (docs/architecture.md) against menu_fixture.py with a Chromium virtual authenticator.

Enrol from Account, sign in with it in a fresh context that holds only the credential, an admin
turns passkeys off for that account, the sign-in no longer accepts it, the passphrase still does.
WebKit has no virtual authenticator (no CDP, no WebAuthn test API in Playwright's build), so this
is Chromium only: a passkey on iOS is checked on a phone by the operator.
Run: HMC_FIXTURE_HOST=localhost HMC_PASSKEY_RP_ID=localhost python3 tests/browser/menu_fixture.py <dir> &
     python3 tests/browser/passkey_acceptance.py <dir>
"""
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

state = Path(sys.argv[1])
origin = (state / 'origin').read_text()
assert '//localhost:' in origin, 'start the fixture with HMC_FIXTURE_HOST=localhost'
ADMIN, ADMIN_PW = 'synthetic', 'synthetic amber river stone'
PERSON, PERSON_PW = 'pkperson', 'synthetic cedar field window'
OPTIONS = {'protocol': 'ctap2', 'transport': 'internal', 'hasResidentKey': True,
           'hasUserVerification': True, 'isUserVerified': True, 'automaticPresenceSimulation': True}


def authenticator(context, page):
    cdp = context.new_cdp_session(page)
    cdp.send('WebAuthn.enable')
    return cdp, cdp.send('WebAuthn.addVirtualAuthenticator', {'options': OPTIONS})['authenticatorId']


def sign_in_form(page, user, pw):
    page.goto(origin + '/_hmc/login')
    page.get_by_label('Username', exact=True).fill(user)
    page.locator('#f-passphrase').fill(pw)
    page.get_by_role('button', name='Sign in', exact=True).click()
    page.wait_for_url(origin + '/_hmc/')


with sync_playwright() as playwright:
    browser = playwright.chromium.launch()
    errors = []

    def fresh(creds=None):
        context = browser.new_context(service_workers='block')
        page = context.new_page()
        page.set_default_timeout(15000)
        page.on('pageerror', lambda e: errors.append(str(e)))
        cdp = auth = None
        if creds is not None:
            cdp, auth = authenticator(context, page)
            for c in creds:
                cdp.send('WebAuthn.addCredential', {'authenticatorId': auth, 'credential': c})
        return context, page, cdp, auth

    # an administrator adds the person (the page's own form, as the admin would)
    admin_ctx, *_ = fresh()
    r = admin_ctx.request.post(origin + '/_hmc/api/login', headers={'Origin': origin},
                               data={'user': ADMIN, 'passphrase': ADMIN_PW})
    assert r.ok
    admin_ctx.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
    r = admin_ctx.request.post(origin + '/_hmc/people/new', headers={'Origin': origin}, max_redirects=0,
                               form={'handle': PERSON, 'display': 'Passkey Person', 'passphrase': PERSON_PW})
    assert r.status == 303, r.status

    # 1. enrol from Account
    ctx, page, *_ = fresh()
    cdp, auth = authenticator(ctx, page)
    sign_in_form(page, PERSON, PERSON_PW)
    page.goto(origin + '/_hmc/account')
    page.locator('summary', has_text='Passkeys').click()
    page.get_by_label('Name for this device').fill('Test phone')
    page.get_by_role('button', name='Add a passkey').click()
    page.wait_for_url(origin + '/_hmc/account?m=pk-added')
    page.locator('summary', has_text='Passkeys').click()
    expect(page.locator('.hmc-passkey-row input[name="nickname"]')).to_have_value('Test phone')
    creds = cdp.send('WebAuthn.getCredentials', {'authenticatorId': auth})['credentials']
    assert len(creds) == 1 and creds[0]['isResidentCredential'] and creds[0]['rpId'] == 'localhost', creds
    print('ok enrol')

    # 2. a fresh context that holds only the credential signs in, nothing typed
    ctx2, page2, cdp2, auth2 = fresh(creds)
    page2.goto(origin + '/_hmc/login')
    button = page2.get_by_role('button', name='Sign in with a passkey')
    expect(button).to_be_visible()
    button.click()
    page2.wait_for_url(origin + '/_hmc/')
    page2.goto(origin + '/_hmc/account')
    expect(page2.locator('main code', has_text=PERSON)).to_be_visible()
    # the device's counter moved with that sign-in; a copy of the credential must carry it, as
    # a real device would, or the server rightly reads the older count as a clone
    creds = cdp2.send('WebAuthn.getCredentials', {'authenticatorId': auth2})['credentials']
    assert creds[0]['signCount'] >= 1, creds
    print('ok passkey sign-in')

    # 3. the admin turns passkeys off for that account
    r = admin_ctx.request.post(origin + f'/_hmc/people/{PERSON}/passkeys', headers={'Origin': origin},
                               max_redirects=0, form={'allow': 'off'})
    assert r.status == 303, r.status

    # 4. the same credential no longer signs in; the page says why; the passphrase still does
    ctx3, page3, *_ = fresh(creds)
    page3.goto(origin + '/_hmc/login')
    page3.get_by_role('button', name='Sign in with a passkey').click()
    expect(page3.locator('[data-passkey-error]')).to_contain_text('turned off')
    assert page3.url.endswith('/_hmc/login'), page3.url
    sign_in_form(page3, PERSON, PERSON_PW)
    page3.goto(origin + '/_hmc/account')
    page3.locator('summary', has_text='Passkeys').click()
    expect(page3.get_by_text('turned passkeys off')).to_be_visible()
    expect(page3.get_by_role('button', name='Add a passkey')).to_have_count(0)
    expect(page3.locator('.hmc-passkey-row input[name="nickname"]')).to_have_value('Test phone')   # rows kept
    print('ok switched off')

    # 5. back on restores the device with no new enrolment
    r = admin_ctx.request.post(origin + f'/_hmc/people/{PERSON}/passkeys', headers={'Origin': origin},
                               max_redirects=0, form={'allow': 'on'})
    assert r.status == 303
    ctx4, page4, *_ = fresh(creds)
    page4.goto(origin + '/_hmc/login')
    page4.get_by_role('button', name='Sign in with a passkey').click()
    page4.wait_for_url(origin + '/_hmc/')
    print('ok switched back on')

    assert not errors, errors
    browser.close()
print('WebKit: not run, it has no virtual authenticator; a passkey on iOS is checked on a phone.')
