"""Menu structure and look: every page of the menus, walked as a person would, against one list of rules.

Structure (once, over the tree the links make from Settings, System, Apps, People and Account):
  deep      a page is at most 3 taps below its section
  single    a page holds more than one row, control or fact; a page of one is part of its parent
  relay     a page whose only content is one link is not a page
  lonely    a caption or a fold groups more than one item
  crowd     more than 8 rows in a run carry captions
  onion     a fold never holds a fold that holds a fold
  back      every page below a section has Back, and it leads to a page that links to it
  title     the page's h1 is the name of the row that opened it
  twins     no two rows of one page share a name, and no name on one page leads to two places
  dead      every link answers

Look (every page, phone and desktop, every fold open):
  h1        exactly one h1
  headings  levels go down one at a time; h1 > h2 > h3 in size; one size per level on all pages
  bold      a line that looks like a heading is one
  section   24 px above a heading that follows content, 8 to 16 px below it
  gap       8 px between two cards, tables or forms
  button    16 px above and under a button, 8 px between two (gaps_acceptance's measure)
  small     no text under 12 px, no field under 16 px, no label or row under the body size
  target    what is touched is 44 px high on a phone
  wide      nothing sticks out of the page or its card; no text is cut off without an ellipsis
  prose     more than 14 words of explanation sit behind an (i) or in a fold
  primary   one primary button in a form's view
  caps      sentence case, no letter-spacing
  contrast  text 4.5:1 on its background, light and dark
  empty     no empty card, no heading over nothing; an empty list shows its Add form

Run: python3 tests/browser/look_acceptance.py [--state DIR] [--shots DIR] [--json FILE] [--only RULE,..]
HMC_CHROMIUM names a Chromium binary when Playwright's own is not installed; `--webkit` adds WebKit.
An exemption is a line in EXEMPT with its reason: removing the reason fails the check.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from playwright.sync_api import Error, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gaps_acceptance import GAPS, OPEN_ALL  # noqa: E402

ROOTS = {'/_hmc/settings': 'Settings', '/_hmc/system': 'System', '/_hmc/registry': 'Apps',
         '/_hmc/people': 'People', '/_hmc/account': 'Account'}
FOLLOW = (*ROOTS, '/_hmc/ops', '/_hmc/admin', '/_hmc/audit', '/_hmc/diag', '/_hmc/files', '/_hmc/attention')
DEEPEST = 3
MOST = 200
RUNS = (('phone', 402, 874, 'light'), ('phone-dark', 402, 874, 'dark'), ('desktop', 1440, 900, 'light'))
EXEMPT = {      # (rule, the path or its start): reason
    ('single', '/_hmc/registry/catalogue/'): 'a store page is what the app is and Install, as in any app store',
    ('single', '/_hmc/admin/apps/'): "how many settings an app has is the app's; the fixture's has one",
    ('single', '/_hmc/diag'): 'a list that is empty until a client sends a report',
    ('single', '/_hmc/system/offsite'): 'without the backup service the page only says so',
    ('back', '/_hmc/ops/'): 'an app HMC runs without enrolling is on Apps, which the fixture has none of',
    ('single', '/_hmc/system/web-access/adoption'): 'a preview: its rows and Apply appear when there is something to adopt',
}

LINKS = r"""() => [...document.querySelectorAll('main a[href]')].filter(a => !a.closest('.hmc-info-panel')).map(a => {
  const u = new URL(a.href), c = a.cloneNode(true);
  c.querySelectorAll('.fold-sub, .fold-n, .hmc-muted, .hmc-appicon, .hmc-info, .hmc-tile__note, .hmc-tile__mono, .hmc-tile__check, svg, .chip, code, small').forEach(x => x.remove());
  return {path: u.origin === location.origin ? u.pathname + (u.searchParams.has('place') ? u.search : '') : '', query: u.search, download: a.hasAttribute('download'),
    row: a.matches('.foldlink, .hmc-row'), back: a.matches('.backlink, .hmc-back, [rel=up]') || /^\W*(Back|Zurück)\b/.test(a.textContent.trim()),
    name: c.textContent.trim().replace(/\s+/g, ' ')};
})"""

SHAPE = r"""() => {
  const main = document.querySelector('main');
  const seen = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 1 && r.height > 1 && s.visibility !== 'hidden' && !el.closest('.visually-hidden, .sr-only, .hmc-info-panel'); };
  const txt = el => el.textContent.trim().replace(/\s+/g, ' ');
  const isBack = a => a.matches('.backlink, .hmc-back, [rel=up]') || /^\W*(Back|Zurück)\b/.test(txt(a));
  const rows = [...main.querySelectorAll('a.foldlink, .hmc-row, details.foldsec, details.folditem, tbody tr')].filter(seen)
    .filter(r => !r.parentElement.closest('details.foldsec, details.folditem, .hmc-row'));
  const fields = [...main.querySelectorAll('input:not([type=hidden]), select, textarea')].filter(seen);
  const buttons = [...main.querySelectorAll('button, a.btn, input[type=submit]')].filter(b => seen(b) && !b.matches('.hmc-info, .linklike, .hmc-help'));
  const facts = [...main.querySelectorAll('dt, .hmc-facts li, svg.hmc-chart, canvas, pre, table')].filter(seen);
  const links = [...main.querySelectorAll('a[href]')].filter(a => seen(a) && !isBack(a) && !a.matches('.btn'));
  const h1 = main.querySelector('h1');
  // runs of rows with nothing between them
  const runs = [];
  for (const box of new Set(rows.map(r => r.parentElement))) {
    let run = 0;
    for (const c of box.children) { if (c.matches('a.foldlink, .hmc-row, details.foldsec, details.folditem')) run++; else if (seen(c)) { runs.push(run); run = 0; } }
    runs.push(run);
  }
  // a caption over one item
  const lonely = [];
  for (const g of main.querySelectorAll('.hmc-group, section, .hmc-part')) {
    const h = g.querySelector(':scope > h2, :scope > h3, :scope > .eg');
    if (!h || !seen(g)) continue;
    const kids = [...g.querySelectorAll('a.foldlink, details.foldsec, details.folditem, .hmc-row')].filter(seen);
    if (kids.length === 1 && !g.querySelector('input:not([type=hidden]), select, textarea, table, dl, pre')) lonely.push(txt(h).slice(0, 40));
  }
  // a caption between rows: it names what follows it up to the next heading
  for (const h of main.querySelectorAll('h2, h3')) {
    if (!seen(h) || h.closest('.rb-col')) continue;
    let rows = 0, other = 0;
    for (let n = h.nextElementSibling; n && !n.matches('h1, h2, h3'); n = n.nextElementSibling) {
      if (!seen(n) && !n.matches('.hmc-info-panel')) continue;
      if (n.matches('a.foldlink')) rows++; else other++;
    }
    if (rows === 1 && !other) lonely.push(txt(h).slice(0, 40));
  }
  for (const d of main.querySelectorAll('details')) {
    const b = d.querySelector(':scope > .fold-body'); if (!b) continue;
    const inner = [...b.querySelectorAll('details, a.foldlink')], other = b.querySelector('input:not([type=hidden]), select, textarea, button, table, dl, pre');
    if (inner.length === 1 && !other) lonely.push('fold ' + txt(d.querySelector('summary')).slice(0, 40));
  }
  const onion = [...main.querySelectorAll('details details details')].filter(seen).map(d => txt(d.querySelector('summary') || d).slice(0, 40));
  const named = rows.filter(r => !r.matches('tr')).map(r => { const c = (r.querySelector(':scope > summary') || r).cloneNode(true);
    c.querySelectorAll('.fold-sub, .fold-n, .hmc-appicon, svg, form, button, code, small').forEach(x => x.remove()); return txt(c).slice(0, 60); });
  return {h1: h1 ? txt(h1) : '', rows: rows.length, fields: fields.length, buttons: buttons.length, facts: facts.length,
    links: links.length, run: Math.max(0, ...runs), lonely, onion, names: named.filter(Boolean),
    back: [...main.querySelectorAll('a[href]')].filter(isBack).map(a => new URL(a.href).pathname)[0] || '',
    heads: [...main.querySelectorAll('h2, h3')].filter(seen).length, text: main.innerText.trim().split(/\s+/).length, img: main.querySelectorAll('img, svg, canvas, iframe').length};
}"""

LOOK = r"""(phone) => {
  const main = document.querySelector('main'), out = [], add = (rule, what) => out.push([rule, what]);
  const box = el => el.getBoundingClientRect(), css = el => getComputedStyle(el);
  const seen = el => { const r = box(el), s = css(el);
    return r.width > 1 && r.height > 1 && s.visibility !== 'hidden' && s.opacity !== '0' && !el.closest('.visually-hidden, .sr-only'); };
  const txt = el => (el.textContent || '').trim().replace(/\s+/g, ' '), name = el => txt(el).slice(0, 44) || el.getAttribute('aria-label') || el.name || el.className;
  const px = el => parseFloat(css(el).fontSize), body = parseFloat(css(document.body).fontSize);
  // headings
  // (a board's column heads are its table's head row, and measured as text)
  const heads = [...main.querySelectorAll('h1, h2, h3, h4, h5, h6')].filter(h => seen(h) && !h.closest('.rb-col'));
  const folds = h => { let n = 0; for (let d = h.closest('details'); d; d = d.parentElement.closest('details')) n++; return n; };
  const h1 = heads.filter(h => h.tagName === 'H1');
  if (h1.length !== 1) add('h1', `${h1.length} h1`);
  let last = 0, box_ = null; const sizes = {};
  for (const h of heads) { const n = +h.tagName[1], own = h.closest('details');
    // a fold's summary is a title too: the first heading in it is one below that
    if (own !== box_) { box_ = own; if (own) last = 1 + folds(h); }
    if (last && n > last + 1) add('headings', `h${n} "${name(h)}" follows h${last}`);
    if (!last && n !== 1) add('headings', `the first heading is h${n} "${name(h)}"`);
    last = n; (sizes[n] ||= new Set()).add(px(h)); }
  for (const n in sizes) if (sizes[n].size > 1) add('headings', `h${n} in ${[...sizes[n]].sort().join(' and ')} px on one page`);
  const top = n => sizes[n] ? Math.max(...sizes[n]) : 0, low = n => sizes[n] ? Math.min(...sizes[n]) : Infinity;
  for (const n of [1, 2]) for (const m of [n + 1]) if (sizes[n] && sizes[m] && top(m) >= low(n)) add('headings', `h${m} ${top(m)} px is not smaller than h${n} ${low(n)} px`);
  // a line that looks like a heading
  for (const el of main.querySelectorAll('p, div, strong, b, .eg, legend')) {
    if (!seen(el) || el.children.length || !txt(el) || el.closest('h1, h2, h3, h4, summary, a, button, label, dl, table, .hmc-row, .hmc-tile, figure, li, .chip')) continue;
    const s = css(el); if (+s.fontWeight >= 600 && txt(el).length < 40 && (s.display === 'block' || el.matches('.eg, legend')) && !el.closest('fieldset > legend:not(.eg)') ) add('bold', `"${name(el)}" is bold text, not a heading`);
  }
  // distance around headings: to the nearest visible box above and below in its column
  const blocks = [...main.querySelectorAll('p, ul, ol, dl, table, form, .card, .hmc-row, a.foldlink, details, pre, .field, svg.hmc-chart, h1, h2, h3, .hmc-group')].filter(seen);
  const over = (a, b) => Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1;
  for (const h of heads.filter(h => h.tagName !== 'H1')) {
    const r = box(h); let up = Infinity, down = Infinity, under = null;
    for (const b of blocks) { if (b === h || b.contains(h) || h.contains(b)) continue; const q = box(b); if (!over(r, q)) continue;
      if (q.bottom <= r.top + 1) up = Math.min(up, r.top - q.bottom); else if (q.top >= r.bottom - 1 && q.top - r.bottom < down) { down = q.top - r.bottom; under = b; } }
    if (up < 23) add('section', `${up.toFixed(0)} px above ${h.tagName.toLowerCase()} "${name(h)}"`);
    if (down < 7) add('section', `${down.toFixed(0)} px under ${h.tagName.toLowerCase()} "${name(h)}"`);
    if (down === Infinity || (under && /^H[1-6]$/.test(under.tagName) && +under.tagName[1] <= +h.tagName[1])) add('empty', `nothing under ${h.tagName.toLowerCase()} "${name(h)}"`);
  }
  // cards, tables and forms next to each other
  const slabs = [...main.querySelectorAll('.card, table, .hmc-group > .card, .hmc-chart-card')].filter(seen).filter(c => !c.parentElement.closest('.card, table'));
  slabs.forEach((a, i) => slabs.slice(i + 1).forEach(b => { if (a.contains(b) || b.contains(a)) return; const r = box(a), q = box(b); if (!over(r, q)) return;
    const g = Math.max(q.top - r.bottom, r.top - q.bottom); if (g > -4 && g < 7.5) add('gap', `${g.toFixed(0)} px between two cards ("${name(b)}")`); }));
  for (const c of main.querySelectorAll('.card')) if (seen(c) && !txt(c) && !c.querySelector('input, svg, img, canvas')) add('empty', 'an empty card');
  // text
  const small = new Map(), walk = document.createTreeWalker(main, NodeFilter.SHOW_TEXT);
  const lum = c => { const f = c.map(v => { v /= 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; }); return .2126 * f[0] + .7152 * f[1] + .0722 * f[2]; };
  const rgba = s => { const m = s.match(/[\d.]+/g); if (!m) return null; const v = m.map(Number); if (s.startsWith('color(')) { v[0] *= 255; v[1] *= 255; v[2] *= 255; } return [v[0], v[1], v[2], v.length > 3 ? v[3] : 1]; };
  const ground = el => { for (let e = el; e; e = e.parentElement) { const s = css(e); if (s.backgroundImage !== 'none') return null; const c = rgba(s.backgroundColor); if (c && c[3] > .95) return c; if (c && c[3] > .02) return null; } return rgba(css(document.documentElement).backgroundColor); };
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    const p = n.parentElement; if (!n.data.trim() || !seen(p) || p.closest('script, style, svg, option')) continue;
    const size = px(p), s = css(p);
    if (size < 11.9 && !p.closest('.hmc-tile, sup, sub')) small.set(`${size} px "${n.data.trim().slice(0, 30)}"`, 1);
    if (p.closest('label, a.foldlink, summary, .hmc-row') && !p.closest('.fold-sub, .fold-n, .hmc-muted, .hmc-hint, .chip, code, small, .btn, button, time, dl, table, .hmc-info') && size < body - .5) small.set(`${size} px label "${n.data.trim().slice(0, 30)}", the page is ${body}`, 1);
    if (s.textTransform === 'uppercase') add('caps', `capitals "${n.data.trim().slice(0, 30)}"`);
    if (parseFloat(s.letterSpacing) > .2 && !p.closest('code, pre, .hmc-code')) add('caps', `letter-spacing ${s.letterSpacing} "${n.data.trim().slice(0, 30)}"`);
    if (!p.closest('[disabled], [aria-disabled=true]')) { const fg = rgba(s.color), bg = ground(p);
      if (fg && bg && fg[3] > .95) { const a = lum(fg), b = lum(bg), c = (Math.max(a, b) + .05) / (Math.min(a, b) + .05); if (c < 4.45) add('contrast', `${c.toFixed(1)}:1 "${n.data.trim().slice(0, 30)}"`); } }
  }
  for (const k of small.keys()) add('small', k);
  for (const f of main.querySelectorAll('input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=range]):not([type=file]), select, textarea'))
    if (seen(f) && phone && px(f) < 15.9) add('small', `field "${f.name || name(f)}" ${px(f)} px`);
  // touch targets
  if (phone) for (const t of main.querySelectorAll('button, a.btn, summary, a.foldlink, select, input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=range])')) {
    if (!seen(t) || t.closest('p') || t.matches('.linklike, .hmc-info')) continue; const h = box(t).height; if (h < 43) add('target', `${h.toFixed(0)} px high: ${t.tagName.toLowerCase()} "${name(t)}"`); }
  // sideways
  const W = document.documentElement.clientWidth;
  if (document.documentElement.scrollWidth > W + 1) add('wide', `the page scrolls sideways by ${document.documentElement.scrollWidth - W} px`);
  const scrolls = el => { for (let e = el.parentElement; e && e !== document.body; e = e.parentElement) if (/auto|scroll/.test(css(e).overflowX)) return e; return null; };
  for (const el of main.querySelectorAll('*')) { if (!seen(el) || el.closest('svg')) continue; const r = box(el), sc = scrolls(el);
    if (!sc && r.right > W + 1 && !(el.parentElement && box(el.parentElement).right > W + 1)) add('wide', `${el.tagName.toLowerCase()} "${name(el)}" ends ${(r.right - W).toFixed(0)} px past the edge`);
    const card = el.parentElement && el.parentElement.closest('.card'); if (card && !sc && r.right > box(card).right + 1 && !(box(el.parentElement).right > box(card).right + 1)) add('wide', `${el.tagName.toLowerCase()} "${name(el)}" sticks ${(r.right - box(card).right).toFixed(0)} px out of its card`);
    const s = css(el); if (el.children.length === 0 && txt(el) && /hidden|clip/.test(s.overflowX) && s.textOverflow !== 'ellipsis' && el.scrollWidth > el.clientWidth + 2) add('wide', `cut off: "${name(el)}"`);
    if (el.matches('input:not([type=hidden])') && !el.matches(':focus') && el.value && el.type !== 'password' && !el.value.includes('://') && el.scrollWidth > el.clientWidth + 2) add('wide', `cut off in its field: "${(el.name || name(el)).slice(0, 30)}"`); }
  // prose
  for (const p of main.querySelectorAll('p, .hmc-hint, li, .hmc-muted')) { if (!seen(p) || p.closest('details, .hmc-info-panel, [role=alert], [role=status], [data-status], pre, .hmc-report, dialog, table') || p.querySelector('p, input, select, button')) continue;
    const words = txt(p).split(' ').length; if (words > 14) add('prose', `${words} words in view: "${name(p)}"`); }
  // primaries: visible ones outside any other form or fold of their own
  for (const f of [main, ...main.querySelectorAll('form')]) { const pr = [...f.querySelectorAll('.btn-primary')].filter(b => seen(b) && (f === main ? !b.closest('form, details') : b.closest('form') === f)); if (pr.length > 1) add('primary', `${pr.length} primary buttons: ${pr.map(name).join(', ')}`); }
  const seenOnce = new Set();
  return {found: out.filter(([r, w]) => { const k = r + w; if (seenOnce.has(k)) return false; seenOnce.add(k); return true; }),
          sizes: Object.fromEntries(Object.entries(sizes).map(([k, v]) => [k, [...v]])), body};
}"""


def signed(browser, origin, width, height, scheme):
    context = browser.new_context(viewport={'width': width, 'height': height}, color_scheme=scheme, service_workers='block')
    r = context.request.post(origin + '/_hmc/api/login', headers={'Origin': origin},
                             data={'user': 'synthetic', 'passphrase': 'synthetic amber river stone'})
    assert r.ok
    context.add_cookies([{'name': 'hm_access', 'value': r.json()['access_token'], 'url': origin}])
    return context


def follows(path: str) -> bool:
    return path.startswith(FOLLOW)


def walk(origin: str, engine: str, run: tuple, shots: Path | None) -> dict:
    """One width and scheme over the whole tree: {path: {...}} in the order a person meets it."""
    label, width, height, scheme = run
    pages, dead = {}, []
    with sync_playwright() as playwright:
        exe = os.environ.get('HMC_CHROMIUM') if engine == 'chromium' else None
        browser = getattr(playwright, engine).launch(executable_path=exe)
        context = signed(browser, origin, width, height, scheme)
        page = context.new_page()
        todo = [(p, 0, '', name) for p, name in ROOTS.items()]
        while todo and len(pages) < MOST:
            path, depth, parent, name = todo.pop(0)
            if path in pages:
                continue
            try:
                answer = page.goto(origin + path)
            except Error:                                         # a download is no page
                continue
            if not answer.ok:
                dead.append((parent, f'"{name}" answers {answer.status} ({path})'))
                continue
            if 'text/html' not in (answer.headers.get('content-type') or ''):
                continue
            landed = page.evaluate("location.pathname + (location.search.includes('place=') ? location.search : '')")
            if landed in pages:
                continue
            shape = page.evaluate(SHAPE)                          # as it opens, folds shut
            for _ in range(3):
                page.evaluate(OPEN_ALL)
                page.wait_for_load_state('networkidle')
            links = page.evaluate(LINKS)
            look = page.evaluate(LOOK, width < 768)
            look['found'] += [['button', g] for g in page.evaluate(GAPS)]
            pages[landed] = {'depth': depth, 'parent': parent, 'name': name, 'shape': shape, 'look': look,
                             'links': [l for l in links if l['path']], 'asked': path}
            if shots:
                page.screenshot(path=shots / f'{label}{landed.replace("/", "_")}.png', full_page=True)
            for l in links:
                if l['path'] and not l['download'] and not l['back'] and follows(l['path']) and l['path'] not in pages:
                    todo.append((l['path'], depth + 1, landed, l['name']))
        browser.close()
    return {'run': f'{engine} {label}', 'pages': pages, 'dead': dead}


def structure(pages: dict, dead: list) -> list:
    out = [('dead', at, what) for at, what in dead]
    for path, p in pages.items():
        s, root = p['shape'], path in ROOTS
        items = s['rows'] + s['fields'] + s['buttons'] + s['facts']
        if p['depth'] > DEEPEST:
            out.append(('deep', path, f"{p['depth']} taps below its section"))
        if not root:
            if s['links'] == 1 and not s['fields'] and not s['buttons'] and not s['facts'] and s['text'] < 40:
                out.append(('relay', path, 'only one link'))
            elif s['heads'] < 2 and items <= 1 and s['text'] < 60 and s['img'] < 2:
                out.append(('single', path, f'{items} item on the page'))
            elif s['heads'] < 2 and s['fields'] <= 1 and s['rows'] == 0 and s['facts'] == 0 and s['buttons'] <= 1 and s['text'] < 60:
                out.append(('single', path, 'one control' if s['fields'] else 'one button'))
            if not s['back']:
                out.append(('back', path, 'no Back'))
            elif s['back'] in pages and path not in {l['path'] for l in pages[s['back']]['links']} \
                    and p['asked'] not in {l['path'] for l in pages[s['back']]['links']}:
                out.append(('back', path, f"Back goes to {s['back']}, which has no link here"))
            elif s['back'] not in pages:
                out.append(('back', path, f"Back leaves the menus: {s['back']}"))
            a, b = p['name'].lower().strip(' ›→'), s['h1'].lower()
            if a and b and a not in b and b not in a:
                out.append(('title', path, f'the row says "{p["name"][:40]}", the page "{s["h1"][:40]}"'))
        out += [('lonely', path, f'one item under "{x}"') for x in s['lonely']]
        out += [('onion', path, f'third fold deep: "{x}"') for x in s['onion']]
        if s['run'] > 8:
            out.append(('crowd', path, f"{s['run']} rows in a run without a caption"))
        names = defaultdict(set)
        for l in p['links']:
            if l['row'] and not l['back'] and l['name']:
                names[l['name']].add(l['path'] + l['query'])
        out += [('twins', path, f'"{n}" leads to {len(t)} places') for n, t in names.items() if len(t) > 1]
        rows = [n for n in s['names'] if n]
        out += [('twins', path, f'two rows named "{n}"') for n in sorted({n for n in rows if rows.count(n) > 1})
                if n not in names]
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--state'), ap.add_argument('--shots'), ap.add_argument('--json'), ap.add_argument('--only')
    ap.add_argument('--webkit', action='store_true')
    a = ap.parse_args()
    fixture = None
    if a.state:
        state = Path(a.state)
    else:
        state = Path(tempfile.mkdtemp(prefix='hmc-look-'))
        fixture = subprocess.Popen([sys.executable, str(Path(__file__).with_name('menu_fixture.py')), str(state)],
                                   env={**os.environ, 'HMC_FIXTURE_MENU': '1', 'HMC_FIXTURE_PLUGINS': '1', 'HMC_FIXTURE_MODELS': '1',
                                        'HMC_FIXTURE_CHANGED': '1'},
                                   stdout=subprocess.DEVNULL)
        while not (state / 'origin').exists():
            assert fixture.poll() is None, 'the fixture did not start'
            time.sleep(0.1)
    shots = Path(a.shots) if a.shots else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    origin = (state / 'origin').read_text()
    jobs = [(e, r) for e in ('chromium', *(('webkit',) if a.webkit else ())) for r in RUNS]
    try:
        with ThreadPoolExecutor(len(jobs)) as pool:
            runs = list(pool.map(lambda j: walk(origin, j[0], j[1], shots), jobs))
    finally:
        if fixture:
            (state / 'done').touch()
    found = defaultdict(set)
    for rule, path, what in structure(runs[0]['pages'], runs[0]['dead']):
        found[(rule, path, what)].add('tree')
    for r in runs:
        size = defaultdict(lambda: defaultdict(list))
        for path, p in r['pages'].items():
            for rule, what in p['look']['found']:
                found[(rule, path, what)].add(r['run'])
            for n, px in p['look']['sizes'].items():
                for x in px:
                    size[n][x].append(path)
        for n, by in size.items():
            if len(by) > 1:
                usual = max(by, key=lambda x: len(by[x]))
                for x, paths in by.items():
                    if x != usual:
                        for path in paths:
                            found[('headings', path, f'h{n} is {x:g} px here, {usual:g} px elsewhere')].add(r['run'])
        print(f"{r['run']}: {len(r['pages'])} pages", flush=True)
        assert len(r['pages']) > 30, 'the menus were not followed'
    only = set(a.only.split(',')) if a.only else None
    left = [(k, v) for k, v in found.items() if not any(k[0] == rule and k[1].startswith(at) for rule, at in EXEMPT) and (not only or k[0] in only)]
    if a.json:
        Path(a.json).write_text(json.dumps({'findings': [[*k, sorted(v)] for k, v in left], 'pages': {
            p: {k: v[k] for k in ('depth', 'parent', 'name', 'shape')} for p, v in runs[0]['pages'].items()}}, indent=1))
    by_rule = defaultdict(list)
    for (rule, path, what), where in left:
        by_rule[rule].append(f'  {path}: {what}  [{", ".join(sorted(where))}]')
    for rule, lines in sorted(by_rule.items(), key=lambda x: -len(x[1])):
        print(f'{rule}: {len(lines)}')
        print('\n'.join(sorted(lines)))
    print(f'{len(left)} findings' if left else 'the menus keep every rule')
    return bool(left)


if __name__ == '__main__':
    sys.exit(main())
