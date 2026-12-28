"""HMC#488 against routing_fixture.py with synthetic files and both Playwright engines.

Settings > Upload's part size set to 5 MB; a 12 MB file goes up from the upload page as three
parts and one complete whose sha256 is the file's, and a 1 MB file as one POST ingest. Both
lines reach Ready.
Run: python3 tests/browser/upload_parts_acceptance.py <fixture state dir> [engine ...]
"""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

state = Path(sys.argv[1])
origin = (state / 'origin').read_text()
cred = json.loads((state / 'credentials.json').read_text())
big, small = os.urandom(12 * 1024 * 1024), os.urandom(1024 * 1024)

with sync_playwright() as playwright:
    for engine in sys.argv[2:] or ('chromium', 'webkit'):
        browser = getattr(playwright, engine).launch()
        context = browser.new_context(service_workers='block')
        r = context.request.post(origin + '/_hmc/api/login', data={'user': cred['user'], 'passphrase': cred['passphrase']},
                                 headers={'Origin': origin})
        assert r.ok
        context.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
        page = context.new_page()
        page.set_default_timeout(30000)
        errors, seen = [], []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.on('response', lambda resp: seen.append(resp) if '/_hmc/api/ingest' in resp.url else None)

        page.goto(origin + '/_hmc/routing')
        page.locator('#set-upload-part_mb').fill('5')
        page.locator('form[action="/_hmc/routing/settings"] button[type="submit"]').click()
        expect(page.get_by_text(re.compile(r'Saved\.|Nothing changed\.'))).to_be_visible()

        page.goto(origin + '/_hmc/upload')
        assert page.locator('form.hmc-up').get_attribute('data-parts-above') == str(5 << 20)
        page.locator('#up-file').set_input_files([
            {'name': 'big.png', 'mimeType': 'image/png', 'buffer': big},
            {'name': 'small.png', 'mimeType': 'image/png', 'buffer': small}])
        expect(page.locator('.hmc-mx__state', has_text='Ready')).to_have_count(2)
        puts = [x for x in seen if x.request.method == 'PUT']
        assert [x.status for x in puts] == [204, 204, 204], [(x.url, x.status) for x in puts]
        [done] = [x for x in seen if x.url.endswith('/complete')]
        assert done.status == 201 and done.json()['sha256'] == hashlib.sha256(big).hexdigest(), done.json()
        [single] = [x for x in seen if x.request.method == 'POST' and x.url.endswith('/_hmc/api/ingest')]
        assert single.status == 201 and single.json()['sha256'] == hashlib.sha256(small).hexdigest()
        assert not errors, errors
        print(engine, 'ok: 3 parts + complete, 1 single ingest')
        browser.close()
