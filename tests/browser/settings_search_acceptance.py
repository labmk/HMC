"""Run against menu_fixture.py with synthetic data and both Playwright engines."""
import json
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

state = Path(sys.argv[1])
origin = (state / 'origin').read_text()
artifacts = state / 'search-screenshots'
artifacts.mkdir(exist_ok=True)
with sync_playwright() as playwright:
    for engine in ('chromium', 'webkit'):
        browser = getattr(playwright, engine).launch()
        for width, height in ((375, 812), (402, 874), (1440, 900)):
            for theme in ('light', 'dark'):
                context = browser.new_context(viewport={'width': width, 'height': height},
                                              color_scheme=theme, is_mobile=width < 500,
                                              has_touch=width < 500, service_workers='block')
                response = context.request.post(origin + '/_hmc/api/login',
                    data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'},
                    headers={'Origin': origin})
                assert response.ok
                context.add_cookies([{'name': 'hm_access', 'value': response.json()['access_token'], 'url': origin}])
                page = context.new_page()
                page.set_default_timeout(15000)
                errors = []
                transition_warnings = []
                def page_error(error):
                    message = str(error)
                    # Chromium can cancel the existing cross-document animation when
                    # this harness immediately navigates again. Report it separately.
                    if message == 'Transition was aborted because of invalid state. ViewTransition opt-in disabled':
                        transition_warnings.append(message)
                    else:
                        errors.append(message)
                page.on('pageerror', page_error)
                page.goto(origin + '/_hmc/people')
                # the cog opens the search itself, cursor in the field, the
                # four views below it; no dialog and no second click.
                gear = page.locator('.hmc-nav > summary')
                panel = page.locator('[data-settings-search]')
                def open_search():
                    gear.click()
                    expect(page.get_by_role('searchbox', name='Search settings')).to_be_focused()
                gear.click()
                expect(panel).to_be_visible()
                expect(page.get_by_role('searchbox', name='Search settings')).to_be_focused()
                geometry = page.locator('.hmc-bar > *, .hmc-bar__tools > *, .hmc-nav input, .hmc-menu__views a').evaluate_all('''els => els.map(el => {
                  const r=el.getBoundingClientRect(); return {left:r.left,right:r.right,width:r.width,height:r.height};
                })''')
                assert all(r['left'] >= 0 and r['right'] <= width and r['width'] >= 8 and r['height'] >= 8 for r in geometry), geometry
                assert all(r['height'] >= 44 for r in geometry[-5:]), geometry
                assert [t.strip() for t in page.locator('.hmc-menu__views a').all_inner_texts()] == ['People', 'Apps', 'Settings', 'System']
                # the field sits above the four views
                assert page.locator('.hmc-nav input').bounding_box()['y'] < page.locator('.hmc-menu__views a').first.bounding_box()['y']
                for _ in range(2):
                    page.keyboard.press('Escape')
                    expect(panel).not_to_be_visible()
                    expect(gear).to_be_focused()
                    open_search()
                dialog = panel
                query = dialog.get_by_role('searchbox')
                expect(query).to_be_focused()
                query.fill('timezone')
                status = dialog.locator('[role=status]')
                expect(status).not_to_contain_text('Loading settings')
                result = dialog.get_by_role('link').filter(has_text='Timezone').first
                expect(result).to_be_visible()
                expect(dialog.get_by_role('button', name='Retry unavailable settings')).not_to_be_visible()
                result.click()
                target = page.locator('.hmc-setting-target')
                expect(target).to_be_visible()
                expect(target).to_be_focused()
                assert target.evaluate("el => {for(let p=el.parentElement;p;p=p.parentElement)if(p.matches('details')&&!p.open)return false;return true;}")

                # A section must be discoverable by its own name, not just its fields.
                for term, title in (('cloudflare', 'Cloudflare'), ('zone', 'Zone')):
                    open_search()
                    query = page.get_by_role('searchbox', name='Search settings')
                    query.fill(term)
                    result = page.locator('[data-settings-search-results] a[href*="/system/cloudflare#hmc-find="]').filter(
                        has=page.locator('strong', has_text=title))
                    # Exact labels avoid counting a child whose breadcrumb contains the title.
                    result = result.filter(has=page.get_by_text(title, exact=True))
                    expect(result).to_have_count(1)
                    expect(result).to_contain_text('System')
                    result.click()
                    target = page.locator('.hmc-setting-target')
                    expect(target).to_be_focused()
                    assert target.evaluate("el => {for(let p=el.parentElement;p;p=p.parentElement)if(p.matches('details')&&!p.open)return false;return true;}")

                open_search()
                query = page.get_by_role('searchbox', name='Search settings')
                query.fill('import archive')  # A field in the app's own menu, by its page's name too.
                result = page.locator('[data-settings-search-results] a[href*="/hmdemo/menu/import#"]')
                expect(result).to_be_visible()
                expect(result).to_contain_text('Import an archive')
                expect(result).to_contain_text('HMDemo')
                expect(page.locator('[data-settings-search-status]')).not_to_contain_text('Loading settings')
                page.screenshot(path=str(artifacts / f'{engine}-{width}-{theme}.png'))
                result.click()
                expect(page.locator('main input[type="file"]')).to_be_focused()
                expect(page.locator('.hmc-setting-target')).to_be_visible()

                open_search()
                query = page.get_by_role('searchbox', name='Search settings')
                query.fill('chats waiting')     # nothing an app shows, only what can be set
                expect(page.locator('[data-settings-search-results] li')).to_have_count(0)
                query.fill('bot token')         # an app's own menu, read before anyone opened its page
                page.locator('[data-settings-search-results] a[href*="/hmdemo/menu/"]').first.click()
                expect(page.locator('main h1')).to_have_text('Bot token')

                open_search()
                query = page.get_by_role('searchbox', name='Search settings')
                for value in ('Example archive', 'synthetic-key', 'synthetic-password', 'missing-setting-qjx'):
                    query.fill(value)
                    expect(page.locator('[data-settings-search-status]')).to_contain_text('No matching settings.')
                    expect(page.locator('[data-settings-search-results] li')).to_have_count(0)
                page.keyboard.press('Escape')
                expect(panel).not_to_be_visible()
                expect(gear).to_be_focused()
                expect(page.get_by_role('link', name='Search every app')).to_be_visible()

                # An index that did not come is said, and Retry asks again.
                page.goto(origin + '/_hmc/settings')
                page.route('**/_hmc/search/index', lambda route: route.abort())
                open_search()
                page.get_by_role('searchbox', name='Search settings').fill('timeout')
                expect(page.locator('[data-settings-search-status]')).to_contain_text('Some settings are unavailable.')
                page.unroute('**/_hmc/search/index')
                page.get_by_role('button', name='Retry unavailable settings').click()
                expect(page.locator('[data-settings-search-status]')).not_to_contain_text('Some settings are unavailable.')
                expect(page.locator('[data-settings-search-status]')).not_to_contain_text('Loading settings')
                assert not errors, errors
                print(json.dumps({'engine': engine, 'width': width, 'theme': theme, 'passed': True,
                                  'application_errors': errors, 'transition_warnings': transition_warnings}), flush=True)
                context.close()
        browser.close()
