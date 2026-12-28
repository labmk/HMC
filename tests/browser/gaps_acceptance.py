"""Button gaps (HMC#727): both engines, desktop and phone, every page of the menus.

Every button stands at least 16 px under the field, table or text above it and 8 px from the next
button. The pages are found by following the menus' own links from Settings, System and the apps;
every fold is opened, and each lazy one is filled before it is measured. A list's row is one line
of its own (its button sits beside its words, and under them on a phone at the row's own gap), and
so are the bar and a log's tools: those are left out.
Run: python3 tests/browser/gaps_acceptance.py [<dir of a running menu_fixture.py>]
"""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import Error, sync_playwright

ROOTS = ('/_hmc/settings', '/_hmc/system', '/_hmc/registry', '/_hmc/people', '/_hmc/account',
         '/_hmc/ops', '/_hmc/registry/hmdemo', '/_hmc/ops/hmdemo')
FOLLOW = ('/_hmc/settings', '/_hmc/system', '/_hmc/registry', '/_hmc/ops', '/_hmc/people', '/_hmc/account', '/_hmc/admin')
MOST = 140
OPEN_ALL = "() => { for (const d of document.querySelectorAll('main details:not(.hmc-menu)')) d.open = true; }"
LINKS = "() => [...document.querySelectorAll('main a[href]')].map(a => new URL(a.href)).filter(u => u.origin === location.origin).map(u => u.pathname)"
GAPS = r"""() => {
  const main = document.querySelector('main'), out = [];
  const seen = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 1 && r.height > 1 && s.visibility !== 'hidden' && s.opacity !== '0' && !el.closest('.visually-hidden, .sr-only'); };
  const skip = '.hmc-row, .hmc-attn-item, .hmc-tile, .hmc-log__bar, .hmc-bar, .hmc-copywrap, table, summary, nav, .hmc-settings-search, .hmc-info-panel';
  const isButton = 'button, a.btn, input[type=submit], summary.btn';
  const buttons = [...main.querySelectorAll(isButton)].filter(b => seen(b) && !b.matches('.hmc-info, .linklike, .hmc-help')
    && (b.matches('summary.btn') ? !b.parentElement.closest(skip) : !b.closest(skip)));
  const name = b => (b.textContent || b.value || '').trim().replace(/\s+/g, ' ').slice(0, 40);
  const things = [...main.querySelectorAll('input:not([type=hidden]), select, textarea, table, dl, pre, canvas, svg.hmc-chart, .card')].filter(seen)
    .map(e => [e.tagName.toLowerCase(), e.getBoundingClientRect(), e]);
  const walk = document.createTreeWalker(main, NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    const p = n.parentElement;
    if (!n.data.trim() || !seen(p) || p.closest('button, a.btn, summary, select, textarea, table, dl, script, style, h1, h2, h3, h4, legend')) continue;
    // the element's box, not the glyphs': a line of text is as tall as its line-height
    const box = p.closest('p, li, label, div, section') || p;
    const r = document.createRange(); r.selectNodeContents(n);
    for (const c of r.getClientRects()) if (c.width > 1) things.push([`"${n.data.trim().slice(0, 30)}"`,
      {left: c.left, right: c.right, top: c.top, bottom: Math.max(c.bottom, 0)}, p]);
  }
  // what starts a new block under a button: a field's name, a table, a fold's row
  const below = [...main.querySelectorAll('label, table, dl, .card, .hmc-part, .foldsec, .folditem, .hmc-row')].filter(seen)
    .map(e => [`${e.tagName.toLowerCase()} "${(e.querySelector('summary') || e).textContent.trim().replace(/\s+/g, ' ').slice(0, 24)}"`, e.getBoundingClientRect(), e]);
  const over = (a, b) => Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1;
  const beside = (a, b) => Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 1;
  buttons.forEach((b, i) => {
    const r = b.getBoundingClientRect();
    for (const [what, t, el] of things) {
      if (b.contains(el) || el.contains(b) || !over(r, t)) continue;
      // a picker in a row of buttons is part of the row: Update's tag list, wrapped on a phone
      if (el.matches('select') && el.closest('.hmc-inline')?.parentElement.contains(b)) continue;
      const gap = r.top - t.bottom;
      if (gap > -4 && gap < 15.5) out.push(`"${name(b)}" ${gap.toFixed(1)} px under ${what}`);
    }
    for (const [what, q, el] of below) {
      if (b.contains(el) || el.contains(b) || !over(r, q)) continue;
      const gap = q.top - r.bottom;
      if (gap > -4 && gap < 15.5) out.push(`"${name(b)}" ${gap.toFixed(1)} px above ${what}`);
    }
    for (const c of buttons.slice(i + 1)) {
      const q = c.getBoundingClientRect();
      if (b.contains(c) || c.contains(b)) continue;
      const gap = beside(r, q) ? Math.max(q.left - r.right, r.left - q.right) : over(r, q) ? Math.max(q.top - r.bottom, r.top - q.bottom) : 99;
      if (gap > -4 && gap < 7.5) out.push(`"${name(b)}" ${gap.toFixed(1)} px from "${name(c)}"`);
    }
  });
  return [...new Set(out)];
}"""


def measure(origin: str, shots: Path | None) -> list[str]:
    failures: dict = {}
    with sync_playwright() as playwright:
        for engine in ('chromium', 'webkit'):
            browser = getattr(playwright, engine).launch()
            for width, height in ((1440, 900), (402, 874)):
                context = browser.new_context(viewport={'width': width, 'height': height}, service_workers='block')
                r = context.request.post(origin + '/_hmc/api/login', headers={'Origin': origin},
                                         data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'})
                assert r.ok
                context.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
                page = context.new_page()
                todo, done = list(ROOTS), set()
                while todo and len(done) < MOST:
                    path = todo.pop(0)
                    if path in done:
                        continue
                    done.add(path)
                    try:
                        answer = page.goto(origin + path)
                    except Error:                         # a link that downloads its file is no page
                        continue
                    if not answer.ok or 'text/html' not in (answer.headers.get('content-type') or ''):
                        continue
                    for _ in range(3):                    # lazy folds fill on open, and may hold folds
                        page.evaluate(OPEN_ALL)
                        page.wait_for_load_state('networkidle')
                    todo += [p for p in page.evaluate(LINKS) if p.startswith(FOLLOW) and p not in done]
                    found = page.evaluate(GAPS)
                    for f in found:
                        failures.setdefault(f'{path}: {f}', []).append(f'{engine} {width}')
                    if found and shots:
                        page.screenshot(path=shots / f'{engine}-{width}{path.replace("/", "_")}.png', full_page=True)
                print(f'{engine} {width} px: {len(done)} pages', flush=True)
                assert len(done) > 30, 'the menus were not followed'
                context.close()
            browser.close()
    return [f'{k}  [{", ".join(v)}]' for k, v in failures.items()]


def main() -> int:
    fixture = None
    if len(sys.argv) > 1:
        state = Path(sys.argv[1])
    else:
        state = Path(tempfile.mkdtemp(prefix='hmc-gaps-'))
        fixture = subprocess.Popen([sys.executable, str(Path(__file__).with_name('menu_fixture.py')), str(state)],
                                   env={**os.environ, 'HMC_FIXTURE_MENU': '1', 'HMC_FIXTURE_PLUGINS': '1'},
                                   stdout=subprocess.DEVNULL)
        while not (state / 'origin').exists():
            assert fixture.poll() is None, 'the fixture did not start'
            time.sleep(0.1)
    try:
        failures = measure((state / 'origin').read_text(), Path(sys.argv[2]) if len(sys.argv) > 2 else None)
    finally:
        if fixture:
            (state / 'done').touch()
    print('\n'.join(failures) or 'every button keeps its distance')
    return bool(failures)


if __name__ == '__main__':
    sys.exit(main())
