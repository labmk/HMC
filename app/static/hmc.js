// HMC pages: the service worker, the update banner, the offline reload.
// No inline script anywhere; this file is the only behaviour HMC ships.
// What only the script makes work (a tree's twist buttons) is shown under this class, so a page
// without the script keeps its plain, fully drawn form.
document.documentElement.classList.add('hmc-js');
const meta = document.querySelector('meta[name="hmc-version"]');
const mine = meta ? meta.content : '';

// The words this file shows, in the reader's language: pages.layout puts the catalogue's js.* on
// <body data-say>. English pages carry none, and each call's English is the fallback.
const SAY = (() => { try { return JSON.parse(document.body.dataset.say || '{}'); } catch (_) { return {}; } })();
const say = (key, english, vars = {}) =>
  Object.entries(vars).reduce((s, [k, v]) => s.split(`{${k}}`).join(v), SAY[key] || english);

// Routing cards also arrive inside the lazy Settings panel. Keep the no-JS submit fallback.
document.addEventListener('change', e => {
  const form = e.target.closest('form[data-routing-toggle]');
  if (form && e.target.matches('input[name="enabled"]')) form.requestSubmit();
});

// A filter form marked data-autosubmit applies as a filter changes (Receipts); its Show button is
// only drawn inside <noscript>.
document.addEventListener('change', e => {
  const form = e.target.closest('form[data-autosubmit]');
  if (form && e.target.matches('select, input')) form.requestSubmit();
});

// Local only greys the row's cloud models (pages._cloud_attr); the server refuses them anyway.
// The row is the switch's cell (By purpose, data-lo-scope), else its fold body or form.
document.addEventListener('change', e => {
  if (!e.target.matches('input[data-local-only]')) return;
  const row = e.target.closest('[data-lo-scope]') || e.target.closest('.fold-body') || e.target.closest('form');
  if (!row) return;
  row.querySelectorAll('[data-cloud]').forEach(el => {
    el.disabled = e.target.checked && !(el.selected || el.checked);
  });
});

// Measurement also works with Refresh and ordinary POST forms when JS is off.
const watchedJobs = new WeakSet();
function watchJobs() {
  document.querySelectorAll('[data-job]').forEach(panel => {
    if (watchedJobs.has(panel)) return;
    watchedJobs.add(panel);
    const poll = async () => {
      if (!panel.isConnected) return;
      try {
        const response = await fetch('/_hmc/api/jobs/' + encodeURIComponent(panel.dataset.job), {cache: 'no-store'});
        if (!response.ok) return;
        const job = await response.json();
        if (!['queued', 'running'].includes(job.state)) {
          const label = panel.querySelector('[data-job-label]');
          label.textContent = job.error || (job.state === 'succeeded' ? (job.kind === 'measure' ? 'Complete. Refresh to review and start copying.' : 'Complete. Refresh to review results.') : job.state);
          panel.querySelector('progress')?.remove();
          panel.querySelector('form')?.remove();
          return;
        }
        const p = job.progress, label = panel.querySelector('[data-job-label]');
        label.textContent = job.label;
        if (job.state === 'running') {       // a queued job has no bar: it gets one when it starts
          let bar = panel.querySelector('progress');
          if (!bar) {
            bar = document.createElement('progress');
            bar.setAttribute('aria-label', job.label);
            label.after(bar);
          }
          if (p.total === null) bar.removeAttribute('value');
          else { bar.max = Math.max(1, p.total); bar.value = p.completed; }
        }
      } catch (_) { /* Refresh remains available when the network is down. */ }
      window.setTimeout(poll, 1500);
    };
    window.setTimeout(poll, 1500);
  });
}
watchJobs();
new MutationObserver(watchJobs).observe(document.body, {childList: true, subtree: true});

for (const button of document.querySelectorAll('[data-install]')) {
  button.addEventListener('click', () => {
    document.getElementById(`install-${button.dataset.install}`)?.showModal();
  });
}

// theme-color is what iOS tints its top edge with: the bar's own colour, read from the
// theme in force (light or dark), not the fixed grey in <head>.
const topBar = document.querySelector('.hmc-bar');
const themeMeta = document.querySelector('meta[name="theme-color"]');
if (topBar && themeMeta) themeMeta.content = getComputedStyle(topBar).backgroundColor;

if ('serviceWorker' in navigator) {
  // Scope /_hmc/: a root-scoped worker would intercept every mounted app.
  navigator.serviceWorker.register('/_hmc/sw.js', { scope: '/_hmc/' }).catch(() => {});
}

// hmkit webapp.md §5b: an installed PWA has no reload button. Compare, offer, never force.
async function checkVersion() {
  try {
    const r = await fetch('/_hmc/version', { cache: 'no-store' });
    if (!r.ok) return;
    const { version } = await r.json();
    const bar = document.querySelector('.hmc-update');
    if (bar && version && mine && version !== mine) bar.hidden = false;
  } catch (_) { /* offline: nothing to offer */ }
}
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') checkVersion();
});
setInterval(checkVersion, 30 * 60 * 1000);
// A page answering a POST sits at the POST's URL, and reloading it is a GET that
// route refuses (405). Put the form's page in the address bar instead, so the
// banner's Reload, a manual reload and a restored PWA all land on a real page.
let posted = !!document.querySelector('meta[name="hmc-posted"]');
if (posted && document.referrer) {
  const from = new URL(document.referrer);
  if (from.origin === location.origin) { history.replaceState(null, '', from.href); posted = false; }
}
document.addEventListener('click', e => {
  if (!e.target.closest('[data-reload]')) return;
  if (posted) location.assign('/_hmc/'); else location.reload();
});

// Sign-out purges the worker's caches (hmkit webapp.md §5).
document.addEventListener('submit', e => {
  if (e.target.getAttribute('action')?.endsWith('/_hmc/logout') && navigator.serviceWorker?.controller) {
    navigator.serviceWorker.controller.postMessage('signout');
  }
});

// Pressed and busy (hmkit blocks/ui.md): the submitter shows the request is out and
// cannot be pressed twice. Disabled after the event, or its name/value would be
// dropped from the post. A page restored from the back cache gets its buttons back.
document.addEventListener('submit', e => {
  if (e.defaultPrevented || e.target.method === 'dialog') return;
  const b = e.submitter || e.target.querySelector('button[type="submit"], button:not([type])');
  if (!b) return;
  b.setAttribute('aria-busy', 'true');
  setTimeout(() => { b.disabled = true; }, 0);
});
window.addEventListener('pageshow', e => {
  if (!e.persisted) return;
  for (const b of document.querySelectorAll('[aria-busy="true"]')) { b.removeAttribute('aria-busy'); b.disabled = false; }
});
// iOS Safari applies :active only when a touchstart listener exists.
document.addEventListener('touchstart', () => {}, { passive: true });

// The offline page tries again when HMC answers. The browser's `online` event alone
// never fired when the device stayed online and only HMC was gone (a restart, a
// page past the worker's deadline), so the page stayed Offline for good (HMC 3.06.2).
if (document.querySelector('[data-offline]') || document.title.startsWith('Offline')) {
  const back = async () => {
    try { if ((await fetch('/_hmc/healthz', { cache: 'no-store' })).ok) location.reload(); } catch (_) {}
  };
  setInterval(back, 5 * 1000);
  window.addEventListener('online', back);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) back(); });
}

// The account menu (hmkit blocks/ui.md, "Where they go"): a <details>, so it
// opens with JavaScript off; this adds what a menu owes a keyboard and a
// screen reader: aria-expanded, Escape, and a press elsewhere closing it.
// The Settings menu (HMC#298) is the same control, so the loop takes both.
for (const menu of document.querySelectorAll('.hmc-menu')) {
  const summary = menu.querySelector('summary');
  const sync = () => summary.setAttribute('aria-expanded', menu.open ? 'true' : 'false');
  sync();
  menu.addEventListener('toggle', sync);
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && menu.open) { menu.open = false; summary.focus(); }
  });
  document.addEventListener('click', e => { if (menu.open && !menu.contains(e.target)) menu.open = false; });
  // A button item that acts without leaving the page would leave the menu open behind it.
  menu.addEventListener('click', e => { if (e.target.closest('button[role="menuitem"]')) menu.open = false; });
}

// The connection light, wired to HMC's own health route (hmkit webapp.md §6).
// It was <hm-bar>'s until HMC stopped drawing <hm-bar> on its own pages. Now
// an admin's attention light carries it (one status light): a lost link turns that dot
// red and leads its label; anyone else has the bare .hmc-light.
const light = document.querySelector('.hmc-attn, .hmc-light');
async function health() {
  if (!light) return;
  let ok = false;
  try { ok = (await fetch('/_hmc/healthz', { cache: 'no-store' })).ok; } catch (_) { ok = false; }
  const said = ok ? 'HMC connected' : 'HMC unreachable';
  if (light.classList.contains('hmc-attn')) {
    light.dataset.net = ok ? 'ok' : 'down';
    const label = ok ? light.dataset.label : `${said}. ${light.dataset.label}`;
    light.title = label; light.setAttribute('aria-label', label);
  } else {
    light.dataset.state = ok ? 'ok' : 'down';
    light.title = said; light.setAttribute('aria-label', said);
  }
}
if (light) { health(); setInterval(health, 60 * 1000); window.addEventListener('online', health); window.addEventListener('offline', health); }

// Log and report boxes (pages.log_box): a level filter and a Copy button.
// The bar ships `hidden`, so with JavaScript off every line shows and no
// button sits there doing nothing. Copy takes what is shown, not what is hidden.
function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
  const t = document.createElement('textarea');
  t.value = text; t.setAttribute('readonly', ''); t.style.position = 'fixed'; t.style.opacity = '0';
  document.body.append(t); t.select();
  const ok = document.execCommand('copy'); t.remove();
  return ok ? Promise.resolve() : Promise.reject(new Error('copy refused'));
}
function initLog(box) {
  const bar = box.querySelector('.hmc-log__bar');
  const lines = [...box.querySelectorAll('[data-level]')];
  const filter = () => {
    const on = new Set([...box.querySelectorAll('.hmc-log__levels input:checked')].map(i => i.value));
    for (const li of lines) li.hidden = !on.has(li.dataset.level);
  };
  box.addEventListener('change', e => { if (e.target.closest('.hmc-log__levels')) filter(); });
  if (lines.length) filter();
  const btn = box.querySelector('[data-copy]');
  const label = btn.textContent;
  btn.addEventListener('click', () => {
    const pre = box.querySelector('pre, [data-copy-text]');
    const text = pre ? pre.textContent : lines.filter(li => !li.hidden).map(li => li.textContent).join('\n');
    copyText(text).then(() => { btn.textContent = say('js.copied', 'Copied'); },
                        () => { btn.textContent = say('js.copy_failed', 'Copy failed'); })
      .finally(() => setTimeout(() => { btn.textContent = label; }, 1500));
  });
  bar.hidden = false;
}
for (const box of document.querySelectorAll('[data-log]')) initLog(box);
// The Logs fold loads its lines when opened (pages.logs_fold_lazy): asking the agent for
// them on every page view made a closed fold the slowest part of the app page.
function scopePanelIds(slot) {
  const prefix = (slot.dataset.panelSrc || '').replace(/[^a-z0-9]/gi, '-') + '-';
  const ids = new Map([...slot.querySelectorAll('[id]')].map(el => [el.id, prefix + el.id]));
  for (const el of slot.querySelectorAll('[id]')) el.id = ids.get(el.id);
  for (const el of slot.querySelectorAll('[for], [aria-describedby], [aria-labelledby], [aria-controls]')) {
    for (const attr of ['for', 'aria-describedby', 'aria-labelledby', 'aria-controls']) {
      if (el.hasAttribute(attr)) el.setAttribute(attr, el.getAttribute(attr).split(' ').map(id => ids.get(id) || id).join(' '));
    }
  }
}
// A tree of choices (contract 2.16, pages._tree_set): the twist opens a branch; ticking a node ticks
// what is under it too, each left editable, so a parent alone is a tick and an untick (2.17).
document.addEventListener('click', ev => {
  const twist = ev.target.closest('.hmc-tree__twist');
  if (!twist) return;
  const open = twist.closest('li').classList.toggle('hmc-tree--open');
  twist.setAttribute('aria-expanded', String(open));
});
document.addEventListener('change', ev => {
  const box = ev.target;
  if (!box.matches('.hmc-tree input[type=checkbox]')) return;
  for (const under of box.closest('li').querySelectorAll(':scope > ul input[type=checkbox]')) {
    under.checked = box.checked;
  }
});
function initPanels(root = document) {
  for (const slot of root.querySelectorAll('[data-logs-src], [data-panel-src]')) {
    if (slot.dataset.bound) continue;
    slot.dataset.bound = '1';
    const fold = slot.closest('details');
    // HMC#298: an app fold opens straight onto "Loading", never onto its no-script link.
    const loading = () => {
      const p = document.createElement('p');
      p.className = 'hmc-muted'; p.setAttribute('role', 'status'); p.textContent = say('js.loading', 'Loading settings…');
      slot.replaceChildren(p);
    };
    if (slot.dataset.panelSrc) loading();
    const load = async () => {
      // a slot outside any fold (a panel inlined in a page) loads at once
      if ((fold && !fold.open) || slot.dataset.loaded || slot.dataset.loading) return;
      slot.dataset.loading = '1';
      slot.setAttribute('aria-busy', 'true');
      try {
        const response = await fetch(slot.dataset.panelSrc || slot.dataset.logsSrc, { credentials: 'same-origin' });
        if (!response.ok || response.redirected) throw new Error(`Cannot load (${response.status})`);
        slot.innerHTML = await response.text();
        slot.dataset.loaded = '1';
        for (const box of slot.querySelectorAll('[data-log]')) initLog(box);
        initPanels(slot);
      } catch (_) {
        const p = document.createElement('p');
        p.className = 'hmc-inline';
        p.setAttribute('role', 'alert'); p.textContent = say('js.could_not_load', 'Could not load.');
        const retry = document.createElement('button');
        retry.type = 'button'; retry.textContent = say('js.retry', 'Retry');
        retry.addEventListener('click', () => { if (slot.dataset.panelSrc) loading(); load(); });
        p.append(retry);
        if (slot.dataset.fallback) {
          const open = document.createElement('a');
          open.href = slot.dataset.fallback; open.textContent = say('js.open_page', 'Open the page');
          open.className = 'btn'; p.append(open);
        }
        slot.replaceChildren(p);
      } finally {
        delete slot.dataset.loading;
        slot.removeAttribute('aria-busy');
      }
    };
    fold?.addEventListener('toggle', load);
    load();
  }
}
initPanels();
// The bar's bottom edge, for what fills the window under it (the framed app); its height changes
// with its rows and the safe area.
const bar = document.querySelector('.hmc-bar');
if (bar) {
  const top = () => document.documentElement.style.setProperty('--bar-bottom', `${Math.max(0, bar.getBoundingClientRect().bottom)}px`);
  new ResizeObserver(top).observe(bar);
  top();
}
function openLinkedApp() {
  const target = document.getElementById(location.hash.slice(1));
  // an app of the Apps list is a row to its page; a saved link to its fold still lands there
  if (target?.matches('a.hmc-approw')) location.replace(target.href);
}
openLinkedApp();
window.addEventListener('hashchange', openLinkedApp);

// An answer drawn into its slot: an app menu node's page gives its node (data-menu-node), any
// other page its <main>. The reader's scroll stays where it was.
function swapSlot(slot, doc, expanded, foldTitle) {
  const main = doc.querySelector('[data-menu-node]') || doc.querySelector('main');
  if (!main) throw new Error('Unexpected response');
  main.querySelector(':scope > h1')?.remove();
  main.querySelector(':scope > .hmc-back')?.remove();
  const y = window.scrollY;
  slot.innerHTML = main.innerHTML;
  if (slot.dataset.panelSrc) scopePanelIds(slot);
  for (const d of slot.querySelectorAll('details')) {
    if (expanded.includes(foldTitle(d))) d.open = true;
  }
  for (const box of slot.querySelectorAll('[data-log]')) initLog(box);
  initPanels(slot);
  // an app menu's Done stays announced but takes no line: shown, it pushed the list down a row
  if (doc.querySelector('[data-menu-node]')) slot.querySelector(':scope > p[role="status"]')?.classList.add('sr-only');
  window.scrollTo(0, y);
  // a refusal is shown; a success keeps the place, the changed row is the answer
  slot.querySelector('[role="alert"]')?.scrollIntoView({ block: 'nearest' });
}
const foldTitle = d => [...(d.querySelector(':scope > summary')?.childNodes || [])]
  .filter(n => n.nodeType === Node.TEXT_NODE).map(n => n.textContent).join('').trim();

// An app menu list's filter links swap the list in place, a fold's as its fragment.
document.addEventListener('click', async event => {
  const link = event.target.closest('.hmc-filterlinks a[href]');
  const slot = link?.closest('[data-panel-src], [data-menu-node]');
  if (!slot || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey) return;
  event.preventDefault();
  const url = new URL(link.href);
  if (slot.dataset.panelSrc) url.searchParams.set('fragment', '1');
  try {
    const response = await fetch(url, { credentials: 'same-origin' });
    if (!response.ok || response.redirected) throw new Error(`Cannot load (${response.status})`);
    const text = await response.text();
    const expanded = [...slot.querySelectorAll('details[open]')].map(foldTitle);
    const doc = new DOMParser().parseFromString(slot.dataset.panelSrc ? `<main>${text}</main>` : text, 'text/html');
    swapSlot(slot, doc, expanded, foldTitle);
    if (!slot.dataset.panelSrc) history.replaceState(null, '', link.href);
  } catch (_) {
    location.assign(link.href);
  }
});

// Keep a panel's forms in place, including refused edits. The server still serves
// ordinary forms and direct pages without JavaScript. Never store secret fields.
document.addEventListener('submit', async event => {
  const form = event.target;
  const slot = form.closest('[data-panel-src], [data-menu-node]');
  // A control named "action" shadows HTMLFormElement.action (secret create).
  // A button beside an open form posts its own command (formaction), not the form's.
  const action = event.submitter?.getAttribute('formaction') || form.getAttribute('action') || location.href;
  // data-full-page: an app menu form whose answer is a secret shown once stays on HMC's page (HMC#557)
  if (!slot || form.method.toLowerCase() !== 'post' || event.defaultPrevented || action.endsWith('/secret/reveal')
      || form.hasAttribute('data-full-page')) return;
  event.preventDefault();
  const data = new FormData(form);
  if (event.submitter?.name) data.append(event.submitter.name, event.submitter.value);
  const expanded = [...slot.querySelectorAll('details[open]')].map(foldTitle);
  const button = event.submitter;
  try {
    const response = await fetch(action, { method: 'POST', body: data, credentials: 'same-origin' });
    if (new URL(response.url).pathname === '/_hmc/login') throw new Error('Sign in again');
    const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
    // Reveal-once and recovery flows must retain their server headers and lifecycle.
    if (doc.querySelector('.hmc-secret') || doc.querySelector('meta[http-equiv="refresh"]')) {
      slot.innerHTML = `<p role="alert">${esc(say('js.open_app', 'Open the app page to use this action.'))}</p>`;
      return;
    }
    swapSlot(slot, doc, expanded, foldTitle);
  } catch (_) {
    let error = form.querySelector('[data-submit-error]');
    if (!error) { error = document.createElement('p'); error.dataset.submitError = ''; error.setAttribute('role', 'alert'); form.prepend(error); }
    error.textContent = say('js.not_confirmed', 'Could not confirm the result. Reload before retrying.');
  } finally {
    if (button?.isConnected) { button.disabled = false; button.removeAttribute('aria-busy'); }
  }
});

// Settings: an UNSET timezone or language preselects what this
// browser reports, so the admin confirms a value instead of hunting a list of
// 400 zones. Only a suggestion; nothing is saved until Save.
for (const sel of document.querySelectorAll('select[data-detect]')) {
  let want = '';
  try {
    want = sel.dataset.detect === 'tz'
      ? Intl.DateTimeFormat().resolvedOptions().timeZone
      : (navigator.language || '').split('-')[0];
  } catch (_) { /* no Intl: leave "Choose…" */ }
  if (want && [...sel.options].some(o => o.value === want)) sel.value = want;
}

// Location (docs/architecture.md): picked top down. A level is enabled only while the one
// above is set, clearing a level clears the ones below, a new country loads its cities, and a
// city from the list fills the timezone, which stays a select the admin can change after.
for (const form of document.querySelectorAll('form[data-location]')) {
  const $ = id => form.querySelector('#' + id);
  const country = $('loc-country'), city = $('loc-city'), zip = $('loc-zip'), addr = $('loc-address');
  const list = document.getElementById('loc-cities'), tz = $('loc-tz');
  const chain = [country, city, zip, addr];
  let redraw = () => {};          // the home map's, below, when the form has one
  const settle = () => chain.forEach((el, i) => {
    if (i === 0) return;
    const on = chain[i - 1].value.trim() !== '' && !chain[i - 1].disabled;
    if (!on) el.value = '';
    el.disabled = !on;
  });
  country.addEventListener('change', async () => {
    city.value = '';
    list.replaceChildren();
    settle();
    if (!country.value) return;
    try {
      const r = await fetch('/_hmc/api/geo/cities?country=' + encodeURIComponent(country.value),
                            {credentials: 'same-origin'});
      const d = await r.json();
      for (const c of d.choices || []) {
        const o = document.createElement('option');
        o.value = c.value; o.dataset.tz = (c.fills || {}).timezone || '';
        if (c.at && c.at.length === 2) o.dataset.ll = c.at.join(',');
        list.append(o);
      }
    } catch (_) { /* no list: Save loads it from the server */ }
    redraw(true);
  });
  city.addEventListener('input', () => {
    const hit = [...list.options].find(o => o.value === city.value);
    if (hit && [...tz.options].some(o => o.value === hit.dataset.tz)) tz.value = hit.dataset.tz;
    settle();
    redraw(true);
  });
  zip.addEventListener('input', () => { settle(); redraw(false); });
  addr.addEventListener('input', () => redraw(false));

  // The home map (docs/architecture.md). The server draws it (homemap.py); this redraws the
  // same SVG after a change, a zoom or a tap, which moves the pin into the hidden lat/lon fields.
  // The precision rule is places.home's: below the city only a pin makes the point closer.
  const map = form.querySelector('[data-map]');
  if (!map) continue;
  const box = map.querySelector('.hmc-map-box'), cap = map.querySelector('[data-map-caption]');
  const lat = form.querySelector('input[name="lat"]'), lon = form.querySelector('input[name="lon"]');
  const radius = {city: +map.dataset.radiusCity, postcode: +map.dataset.radiusPostcode,
                  address: +map.dataset.radiusAddress};
  const TILE = 256, W = 800, H = 240, NS = 'http://www.w3.org/2000/svg';
  let zoom = +(box.querySelector('svg') || {dataset: {}}).dataset.zoom || null;
  let drawn = null;          // the precision on screen: the server's, read once home() exists
  let ctr = null;            // the view's centre in world pixels at `zoom`; null: centred on home
  const ll = el => el && el.dataset.ll ? el.dataset.ll.split(',').map(Number) : null;
  const home = () => {
    const c = country.selectedOptions[0], cp = ll(c);
    const hit = city.value && [...list.options].find(o => o.value === city.value), at = ll(hit);
    if (at) {
      if (lat.value && lon.value && (addr.value.trim() || zip.value.trim())) {
        const p = addr.value.trim() ? 'address' : 'postcode';
        return {precision: p, lat: +lat.value, lon: +lon.value, r: radius[p]};
      }
      return {precision: 'city', lat: at[0], lon: at[1], r: radius.city};
    }
    if (cp) return {precision: 'country', lat: cp[0], lon: cp[1], r: +c.dataset.r};
    return null;
  };
  drawn = (home() || {}).precision || null;
  const world = (la, lo, z) => {
    const n = TILE * 2 ** z, s = Math.sin(Math.max(-85.05, Math.min(85.05, la)) * Math.PI / 180);
    return [(lo + 180) / 360 * n, (0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI)) * n];
  };
  const unworld = (x, y, z) => {
    const n = TILE * 2 ** z, k = Math.PI - 2 * Math.PI * y / n;
    return [Math.atan(Math.sinh(k)) * 180 / Math.PI, x / n * 360 - 180];
  };
  const mpp = (la, z) => 156543.03392 * Math.cos(la * Math.PI / 180) / 2 ** z;
  const fit = h => Math.max(2, Math.min(17, Math.floor(Math.log2(156543.03392 * Math.cos(h.lat * Math.PI / 180) * 70 / h.r))));
  const el = (tag, attrs) => {
    const n = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    return n;
  };
  const far = m => m >= 1000 ? Math.round(m / 1000) + ' km' : Math.round(m) + ' m';
  redraw = refit => {
    const h = home();
    if (!h) { box.replaceChildren(); cap.textContent = say('js.map_none', 'Choose a country to see it on the map.'); return; }
    // A new precision is a new scale: the pinned 100 m circle at the city's zoom was 2 px wide.
    if (refit || zoom === null || h.precision !== drawn) { zoom = fit(h); ctr = null; }
    drawn = h.precision;
    const n = 2 ** zoom, [cx, cy] = world(h.lat, h.lon, zoom);
    if (ctr) ctr[1] = Math.max(H / 2, Math.min(n * TILE - H / 2, ctr[1]));
    const [vx, vy] = ctr || [cx, cy], x0 = vx - W / 2, y0 = vy - H / 2;
    const svg = el('svg', {class: 'hmc-map-svg', viewBox: `${x0} ${y0} ${W} ${H}`, preserveAspectRatio: 'xMidYMid slice',
                           role: 'img', 'aria-label': say('js.map_label', 'Home, within {d}', {d: far(h.r)})});
    // One tile of margin round the box, so a drag shows map, not blank, until it settles.
    for (let ty = Math.floor((y0 - TILE) / TILE); ty <= Math.floor((y0 + H + TILE) / TILE); ty++) {
      if (ty < 0 || ty >= n) continue;
      for (let tx = Math.floor((x0 - TILE) / TILE); tx <= Math.floor((x0 + W + TILE) / TILE); tx++) {
        svg.append(el('image', {href: `/_hmc/tiles/${zoom}/${((tx % n) + n) % n}/${ty}.png`,
                                x: tx * TILE, y: ty * TILE, width: TILE, height: TILE}));
      }
    }
    svg.append(el('circle', {class: 'hmc-map-area', cx, cy, r: h.r / mpp(h.lat, zoom)}));
    // The pin shows wherever it is, also while it does not count yet (no postcode).
    if (lat.value && lon.value) {
      const [px, py] = world(+lat.value, +lon.value, zoom);
      svg.append(el('circle', {class: 'hmc-map-pin', cx: px, cy: py, r: 6}));
    }
    box.replaceChildren(svg);
    const from = say(`js.map_from.${h.precision}`, {country: 'the country', city: 'the city', postcode: 'the pinned postcode',
                                                    address: 'the pinned address'}[h.precision]);
    const tip = h.precision === 'city' ? say('js.map_tip_city', ' Tap the map to pin the house; a pin counts once a postcode is set.')
      : h.precision === 'country' ? '' : say('js.map_tip', ' Tap the map to move the pin.');
    cap.textContent = say('js.map_caption', 'Within {d}, from {source}.{tip}', {d: far(h.r), source: from, tip});
  };
  // Pinch, drag and ctrl-wheel (a trackpad pinch) move the viewBox live; when the gesture ends,
  // `snap` rounds to the nearest tile zoom and redraws there, so tiles stay sharp. The page
  // still scrolls: a plain wheel is left alone, and touch-action is off only on the map box.
  const ptrs = new Map();
  let g = null, moved = false, wheelEnd = 0;
  const begin = svg => {
    const vb = svg.viewBox.baseVal, ps = [...ptrs.values()];
    const mid = [ps.reduce((a, p) => a + p[0], 0) / ps.length, ps.reduce((a, p) => a + p[1], 0) / ps.length];
    const at = new DOMPoint(mid[0], mid[1]).matrixTransform(svg.getScreenCTM().inverse());
    const dist = ps.length > 1 ? Math.hypot(ps[0][0] - ps[1][0], ps[0][1] - ps[1][1]) : 0;
    return {svg, vb: [vb.x, vb.y, vb.width, vb.height], k: svg.getScreenCTM().a, mid, at, dist};
  };
  // Keep the world point `at` under the screen point that started at g.mid and has moved by d,
  // with the scale s: the slice offset does not change, because width/s * k*s is constant.
  const view = (g, s, dx, dy) => {
    s = Math.max(2 ** (2 - zoom) * g.vb[2] / W, Math.min(2 ** (17 - zoom) * g.vb[2] / W, s));
    const [x, y, w, hh] = g.vb, ks = g.k * s;
    g.svg.setAttribute('viewBox', `${g.at.x - (g.at.x - x) / s - dx / ks} ${g.at.y - (g.at.y - y) / s - dy / ks} ${w / s} ${hh / s}`);
  };
  const snap = () => {
    const svg = box.querySelector('svg');
    if (!svg) return;
    const vb = svg.viewBox.baseVal, z = Math.max(2, Math.min(17, zoom + Math.round(Math.log2(W / vb.width))));
    const f = 2 ** (z - zoom);
    ctr = [(vb.x + vb.width / 2) * f, (vb.y + vb.height / 2) * f];
    zoom = z;
    redraw(false);
  };
  box.addEventListener('pointerdown', e => {
    const svg = box.querySelector('svg');
    if (!svg || e.button > 0) return;
    try { box.setPointerCapture(e.pointerId); } catch (_) { /* a pointer already gone */ }
    ptrs.set(e.pointerId, [e.clientX, e.clientY, e.clientX, e.clientY]);
    if (ptrs.size === 1) moved = false;
    g = begin(svg);
  });
  box.addEventListener('pointermove', e => {
    const p = ptrs.get(e.pointerId);
    if (!p || !g) return;
    p[0] = e.clientX; p[1] = e.clientY;
    if (ptrs.size > 1 || Math.hypot(p[0] - p[2], p[1] - p[3]) > 6) moved = true;
    if (!moved) return;
    const ps = [...ptrs.values()];
    const mid = [ps.reduce((a, q) => a + q[0], 0) / ps.length, ps.reduce((a, q) => a + q[1], 0) / ps.length];
    const s = g.dist ? Math.hypot(ps[0][0] - ps[1][0], ps[0][1] - ps[1][1]) / g.dist : 1;
    view(g, s, mid[0] - g.mid[0], mid[1] - g.mid[1]);
  });
  const lift = e => {
    if (!ptrs.delete(e.pointerId)) return;
    const svg = box.querySelector('svg');
    if (ptrs.size) { g = begin(svg); return; }   // one finger of a pinch lifted: go on as a drag
    g = null;
    if (moved) snap();
  };
  box.addEventListener('pointerup', lift);
  box.addEventListener('pointercancel', lift);
  box.addEventListener('wheel', e => {
    const svg = box.querySelector('svg');
    if (!svg || !(e.ctrlKey || e.metaKey)) return;
    e.preventDefault();
    const w = {svg, vb: (b => [b.x, b.y, b.width, b.height])(svg.viewBox.baseVal), k: svg.getScreenCTM().a,
               at: new DOMPoint(e.clientX, e.clientY).matrixTransform(svg.getScreenCTM().inverse())};
    view(w, Math.exp(-e.deltaY / 100), 0, 0);
    clearTimeout(wheelEnd);
    wheelEnd = setTimeout(snap, 250);
  }, {passive: false});
  // A tap pins the house: the SVG's own matrix turns the tap into world pixels at this zoom.
  // A drag or a pinch ends in a click too; `moved` says it was not a tap.
  box.addEventListener('click', e => {
    const svg = box.querySelector('svg');
    if (moved) { moved = false; return; }
    if (!svg || !city.value || city.disabled) return;
    const pt = new DOMPoint(e.clientX, e.clientY).matrixTransform(svg.getScreenCTM().inverse());
    const [la, lo] = unworld(pt.x, pt.y, zoom);
    lat.value = la.toFixed(6); lon.value = lo.toFixed(6);
    redraw(false);
  });
  const tools = map.querySelector('.hmc-map-zoom');
  tools.hidden = false;
  tools.addEventListener('click', e => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.hasAttribute('data-unpin')) { lat.value = lon.value = ''; redraw(true); return; }
    if (b.hasAttribute('data-recentre')) { redraw(true); return; }
    const z = Math.max(2, Math.min(17, zoom + Number(b.dataset.zoom)));
    if (ctr) ctr = ctr.map(c => c * 2 ** (z - zoom));
    zoom = z;
    redraw(false);
  });
}

// The upload drop zone (S5 Part D): the file input works alone, with JavaScript off; this only
// lets a file dropped anywhere on its label land in the input, and shows where it will land.
for (const zone of document.querySelectorAll('.hmc-drop')) {
  const input = zone.querySelector('input[type="file"]');
  if (!input) continue;
  const over = on => e => { e.preventDefault(); if (on) zone.dataset.over = ''; else delete zone.dataset.over; };
  zone.addEventListener('dragover', over(true));
  zone.addEventListener('dragleave', over(false));
  zone.addEventListener('drop', e => {
    over(false)(e);
    if (e.dataTransfer && e.dataTransfer.files.length) {
      input.files = e.dataTransfer.files;
      input.dispatchEvent(new Event('change'));
    }
  });
}

// The send table: a line a file, a column an app. A header box ticks a
// whole column. Works on the server-rendered table (JS off sends it as a plain form) and on
// the one built below.
const esc = t => String(t).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
function columnBoxes(table) {
  table.querySelectorAll('thead th.hmc-mx__app').forEach((th, k) => {
    if (th.querySelector('input')) return;
    const all = document.createElement('input');
    all.type = 'checkbox';
    all.setAttribute('aria-label', say('js.every_file', 'Every file to {app}', {app: th.textContent}));
    const label = document.createElement('label');
    label.append(...th.childNodes, all);
    th.append(label);
    const boxes = () => [...table.querySelectorAll('tbody tr:not([data-done])')]
      .map(tr => tr.cells[k + 1] && tr.cells[k + 1].querySelector('input[type="checkbox"]:not(:disabled)'))
      .filter(Boolean);
    all.addEventListener('change', () => boxes().forEach(b => { b.checked = all.checked; }));
    table.addEventListener('change', e => {
      if (e.target === all) return;
      const bs = boxes();
      all.checked = bs.length > 0 && bs.every(b => b.checked);
      all.indeterminate = !all.checked && bs.some(b => b.checked);
    });
  });
}
document.querySelectorAll('table.hmc-mx').forEach(columnBoxes);

// A file's SHA-256, for an upload in parts (contract 1.59): WebCrypto hashes only a whole buffer,
// so a 2 GB video would be read into memory at once; this one takes the file a slice at a time.
const SHA_K = Int32Array.from([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2]);
const sha256 = () => {
  const h = Int32Array.from([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
  const w = new Int32Array(64), tail = new Uint8Array(64);
  const rot = (x, n) => (x >>> n) | (x << (32 - n));
  let have = 0, total = 0;
  const block = (v, o) => {
    for (let i = 0; i < 16; i++) w[i] = (v[o + 4 * i] << 24) | (v[o + 4 * i + 1] << 16) | (v[o + 4 * i + 2] << 8) | v[o + 4 * i + 3];
    for (let i = 16; i < 64; i++) {
      const x = w[i - 15], y = w[i - 2];
      w[i] = (w[i - 16] + (rot(x, 7) ^ rot(x, 18) ^ (x >>> 3)) + w[i - 7] + (rot(y, 17) ^ rot(y, 19) ^ (y >>> 10))) | 0;
    }
    let a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], f = h[5], g = h[6], k = h[7];
    for (let i = 0; i < 64; i++) {
      const t1 = (k + (rot(e, 6) ^ rot(e, 11) ^ rot(e, 25)) + ((e & f) ^ (~e & g)) + SHA_K[i] + w[i]) | 0;
      const t2 = ((rot(a, 2) ^ rot(a, 13) ^ rot(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) | 0;
      k = g; g = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a; a = (t1 + t2) | 0;
    }
    h[0] = (h[0] + a) | 0; h[1] = (h[1] + b) | 0; h[2] = (h[2] + c) | 0; h[3] = (h[3] + d) | 0;
    h[4] = (h[4] + e) | 0; h[5] = (h[5] + f) | 0; h[6] = (h[6] + g) | 0; h[7] = (h[7] + k) | 0;
  };
  const update = v => {
    total += v.length;
    let i = 0;
    if (have) {
      i = Math.min(64 - have, v.length);
      tail.set(v.subarray(0, i), have);
      have += i;
      if (have < 64) return;
      block(tail, 0);
      have = 0;
    }
    for (; i + 64 <= v.length; i += 64) block(v, i);
    tail.set(v.subarray(i));
    have = v.length - i;
  };
  const hex = () => {
    const bits = total * 8, pad = new Uint8Array((have < 56 ? 64 : 128) - have), dv = new DataView(pad.buffer);
    pad[0] = 0x80;
    dv.setUint32(pad.length - 8, Math.floor(bits / 2 ** 32));
    dv.setUint32(pad.length - 4, bits >>> 0);
    update(pad);
    return [...h].map(x => (x >>> 0).toString(16).padStart(8, '0')).join('');
  };
  return {update, hex};
};

// The upload page with JavaScript on: each file goes up on its own (no count limit, no single
// huge request), three at a time, with a bar each; the server answers with the targets and
// the preselection, and the line fills in. Send then posts each line's ticks, three at a time.
const upForm = document.querySelector('form.hmc-up');
if (upForm && window.FormData && window.XMLHttpRequest) {
  const apps = JSON.parse(upForm.dataset.apps || '[]');
  const limit = Number(upForm.dataset.limit) || Infinity;
  // HMC#488: a file over Settings > Upload's part size goes in parts (contract 1.59), on every
  // path: through Cloudflare one request body stops at 100 MB.
  const partsAbove = Number(upForm.dataset.partsAbove) || Infinity;
  const input = upForm.querySelector('input[type="file"]');
  const DRAWS = ['image/jpeg', 'image/png', 'image/gif', 'image/webp', 'image/avif'];
  input.required = false;
  upForm.querySelector('button[type="submit"]').remove();
  const box = document.createElement('form');
  box.className = 'hmc-form hmc-wide';
  box.hidden = true;
  box.innerHTML = '<p class="hmc-hint" data-sum aria-live="polite"></p><div class="hmc-mx__wrap"><table class="hmc-mx">'
    + '<thead><tr><th scope="col" class="hmc-mx__file">File</th>'
    + apps.map(a => `<th scope="col" class="hmc-mx__app" data-app="${esc(a.app)}"><span>${esc(a.label)}</span></th>`).join('')
    + '</tr></thead><tbody></tbody></table></div>'
    + '<p class="hmc-hint">An unticked file is deleted, not kept.</p>'
    + '<p class="hmc-mx-bar"><button class="btn-primary" type="submit" disabled>Send</button>'
    + '<a class="btn" href="/_hmc/receipts">Receipts</a></p>';
  upForm.after(box);
  const table = box.querySelector('table');
  const tbody = table.tBodies[0];
  const send = box.querySelector('button[type="submit"]');
  const sum = box.querySelector('[data-sum]');
  columnBoxes(table);
  const lines = [];
  let running = 0;
  const queue = [];

  const tally = () => {
    const n = s => lines.filter(l => l.st === s).length;
    const parts = [[n('up'), 'uploading'], [n('wait'), 'waiting'], [n('ready'), 'ready'],
      [n('sending'), 'sending'], [n('sent'), 'sent'], [n('bad'), 'failed']].filter(p => p[0]);
    sum.textContent = parts.map(p => p.join(' ')).join(', ');
    send.disabled = !lines.some(l => l.st === 'ready') || lines.some(l => ['up', 'wait', 'sending'].includes(l.st));
  };
  const state = (l, text, tone) => {
    l.state.textContent = text;
    if (tone) l.state.dataset.tone = tone; else delete l.state.dataset.tone;
  };
  const pump = () => {
    while (running < 3 && queue.length) {
      running++;
      queue.shift()().finally(() => { running--; pump(); tally(); });
    }
  };

  const fill = (l, body) => {
    l.sid = body.spool;
    const takes = new Set(body.targets.map(t => t.app));
    const pre = new Map(body.preselected.map(p => [p.app, p.hint || '']));
    apps.forEach((a, k) => {
      const td = l.tr.cells[k + 1];
      if (!takes.has(a.app)) {
        td.dataset.off = '';
        td.innerHTML = `<span aria-hidden="true">·</span><span class="sr-only">${esc(say('js.not_type', '{app} does not take this type', {app: a.label}))}</span>`;
        return;
      }
      td.innerHTML = `<label><input type="checkbox"${pre.has(a.app) ? ' checked' : ''} data-app="${esc(a.app)}"`
        + ` data-hint="${esc(pre.get(a.app) || '')}" aria-label="${esc(say('js.to', '{name} to {app}', {name: l.name, app: a.label}))}"></label>`;
    });
    if (!takes.size) { l.st = 'bad'; state(l, say('js.no_type', 'No app takes this type'), 'bad'); return; }
    l.st = 'ready';
    state(l, say('js.ready', 'Ready'));
    table.dispatchEvent(new Event('change'));
  };

  const upload = l => () => new Promise(done => {
    l.st = 'up';
    const bar = document.createElement('progress');
    bar.max = 1; bar.value = 0;
    l.state.replaceChildren(bar);
    const xhr = new XMLHttpRequest();
    xhr.open('POST', '/_hmc/api/ingest');
    xhr.responseType = 'json';
    xhr.upload.onprogress = e => { if (e.lengthComputable) bar.value = e.loaded / e.total; };
    xhr.onload = () => {
      if (xhr.status === 201 && xhr.response) fill(l, xhr.response);
      else {
        l.st = 'bad';
        state(l, xhr.status === 401 ? say('js.signed_out', 'Signed out: reload the page')
          : (xhr.response && xhr.response.error) || say('js.upload_failed', 'Upload failed'), 'bad');
      }
      done();
    };
    xhr.onerror = () => { l.st = 'bad'; state(l, say('js.no_connection', 'No connection'), 'bad'); done(); };
    const fd = new FormData();
    fd.append('file', l.file, l.name);
    xhr.send(fd);
  });

  const json = (method, url, body) => fetch(url, {method, headers: {'Content-Type': 'application/json'},
    body: body === undefined ? undefined : JSON.stringify(body)})
    .then(async r => ({status: r.status, body: await r.json().catch(() => null)}));
  const put = (url, blob, bar, base, size) => new Promise(done => {
    const xhr = new XMLHttpRequest();
    xhr.open('PUT', url);
    xhr.upload.onprogress = e => { bar.value = (base + e.loaded) / size; };
    xhr.onload = () => done(xhr.status);
    xhr.onerror = () => done(0);
    xhr.send(blob);
  });
  // Hashed first (the start announces the sha256), then each part, a failed one sent once more;
  // complete without targets spools the file and answers as one POST ingest does.
  const inParts = l => async () => {
    l.st = 'up';
    const bar = document.createElement('progress');
    bar.max = 1; bar.value = 0;
    const word = document.createElement('span');
    word.textContent = say('js.checking', 'Checking') + ' ';
    l.state.replaceChildren(word, bar);
    const fail = text => { l.st = 'bad'; state(l, text, 'bad'); };
    try {
      const s = sha256(), size = l.file.size, step = 4 << 20;
      for (let o = 0; o < size; o += step) {
        s.update(new Uint8Array(await l.file.slice(o, o + step).arrayBuffer()));
        bar.value = Math.min(o + step, size) / size;
      }
      const start = await json('POST', '/_hmc/api/ingest/uploads',
        {bytes: size, sha256: s.hex(), name: l.name, type: l.file.type || 'application/octet-stream'});
      if (start.status !== 201) return fail(start.status === 401 ? say('js.signed_out', 'Signed out: reload the page')
                                            : (start.body && start.body.error) || say('js.upload_failed', 'Upload failed'));
      const {upload, part_bytes: pb} = start.body;
      const base = `/_hmc/api/ingest/uploads/${encodeURIComponent(upload)}`;
      word.textContent = say('js.sending', 'Sending') + ' ';
      bar.value = 0;
      for (let n = 0; n * pb < size; n++) {
        const blob = l.file.slice(n * pb, (n + 1) * pb);
        let st = await put(`${base}/parts/${n}`, blob, bar, n * pb, size);
        if (st !== 204) st = await put(`${base}/parts/${n}`, blob, bar, n * pb, size);
        if (st !== 204) {
          json('DELETE', base);
          return fail(st === 401 ? say('js.signed_out', 'Signed out: reload the page')
                      : st ? say('js.upload_failed', 'Upload failed') : say('js.no_connection', 'No connection'));
        }
      }
      const end = await json('POST', `${base}/complete`, {});
      if (end.status === 201 && end.body) fill(l, end.body);
      else fail((end.body && end.body.error) || say('js.upload_failed', 'Upload failed'));
    } catch (err) {
      fail(say('js.no_connection', 'No connection'));
    }
  };

  const add = file => {
    const tr = document.createElement('tr');
    const pic = DRAWS.includes(file.type)
      ? `<img class="hmc-mx__img" alt="" src="${URL.createObjectURL(file)}">`
      : `<span class="hmc-mx__img hmc-mx__ext" aria-hidden="true">${esc((file.name.split('.').pop() || '').slice(0, 4).toUpperCase())}</span>`;
    tr.innerHTML = `<th scope="row" class="hmc-mx__file"><div class="hmc-mx__f">${pic}<span class="hmc-mx__name" title="${esc(file.name)}">${esc(file.name)}</span>`
      + '<span class="hmc-mx__state hmc-muted"></span></div></th>'
      + apps.map(() => '<td class="hmc-mx__cell" data-off></td>').join('');
    tbody.append(tr);
    const l = {file, name: file.name, tr, state: tr.querySelector('.hmc-mx__state'), st: 'wait'};
    lines.push(l);
    if (file.size > limit) {
      l.st = 'bad';
      state(l, say('js.over', 'Over the {mb} MB limit, not sent', {mb: Math.round(limit / 1048576)}), 'bad');
    } else {
      state(l, say('js.waiting', 'Waiting'));
      queue.push(file.size > partsAbove ? inParts(l) : upload(l));
    }
  };

  input.addEventListener('change', () => {
    if (!input.files.length) return;
    box.hidden = false;
    [...input.files].forEach(add);
    input.value = '';
    tally();
    pump();
  });

  // A box left after Send meant "not there": a dot, so the line reads as done.
  const clear = l => l.tr.querySelectorAll('.hmc-mx__cell input').forEach(b => {
    const td = b.closest('td');
    td.dataset.off = '';
    td.innerHTML = '<span aria-hidden="true">·</span>';
  });

  const deliver = l => () => {
    const picks = [...l.tr.querySelectorAll('input[data-app]:checked')]
      .map(b => ({app: b.dataset.app, hint: b.dataset.hint || null}));
    l.st = 'sending';
    state(l, picks.length ? say('js.sending', 'Sending') : say('js.deleting', 'Deleting'));
    l.tr.querySelectorAll('input').forEach(b => { b.disabled = true; });
    const req = picks.length
      ? fetch(`/_hmc/api/ingest/${l.sid}/send`, {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({targets: picks})})
      : fetch(`/_hmc/api/ingest/${l.sid}`, {method: 'DELETE'});
    return req.then(async r => {
      const body = r.status === 204 ? {} : await r.json().catch(() => ({}));
      l.tr.dataset.done = '';
      if (!r.ok) { l.st = 'bad'; state(l, body.error || say('js.not_sent', 'Not sent'), 'bad'); return; }
      l.st = 'sent';
      if (!picks.length) { clear(l); state(l, say('js.sent_nowhere', 'Sent nowhere, deleted')); return; }
      // Each receipt replaces its app's box with a mark: the table now says where it landed,
      // an automatic copy (HMfoto on to another app) included.
      const rs = body.receipts || [];
      const ok = ['delivered', 'added', 'duplicate'];
      for (const x of rs) {
        const k = apps.findIndex(a => a.app === x.app);
        if (k < 0) continue;
        const good = ok.includes(x.result);
        const td = l.tr.cells[k + 1];
        td.removeAttribute('data-off');
        td.innerHTML = `<span class="hmc-mx__mark" data-tone="${good ? 'good' : 'bad'}" title="${esc(x.result + (x.detail ? ': ' + x.detail : ''))}">`
          + `${good ? '✓' : '✗'}${x.parent ? ' auto' : ''}<span class="sr-only"> ${esc(x.result)}</span></span>`;
      }
      clear(l);
      const failed = rs.filter(x => !ok.includes(x.result));
      state(l, failed.length ? failed.map(x => `${x.app}: ${x.detail || x.result}`).join(', ') : say('js.sent', 'Sent'),
        failed.length ? 'bad' : 'good');
    }, () => { l.st = 'bad'; state(l, say('js.no_connection', 'No connection'), 'bad'); });
  };

  box.addEventListener('submit', e => {
    e.preventDefault();
    lines.filter(l => l.st === 'ready').forEach(l => queue.push(deliver(l)));
    tally();
    pump();
  });
  window.addEventListener('beforeunload', e => {
    if (lines.some(l => ['up', 'wait', 'ready', 'sending'].includes(l.st))) e.preventDefault();
  });
}

// A native control or bookmark names the actual fold, rather than merely landing
// at the top of Settings. Open its ancestors before scrolling to it.
function openSection() {
  const hash = decodeURIComponent(location.hash.slice(1));
  let target;
  if (hash.startsWith('section=')) {
    const title = hash.slice(8);
    target = [...document.querySelectorAll('details.foldsec')].find(d => {
      const summary = d.querySelector(':scope > summary');
      return summary && [...summary.childNodes].filter(n => n.nodeType === Node.TEXT_NODE).map(n => n.textContent).join('').trim() === title;
    });
  } else if (hash) {
    const anchor = document.getElementById(hash);
    // An anchor inside a fold (the Catalogue filter form) opens the folds around it: WebKit,
    // unlike Chromium, does not open a closed <details> for a fragment it holds.
    target = anchor?.matches('details') ? anchor : anchor?.querySelector('details') || anchor;
  }
  if (!target) return;
  for (let node = target; node; node = node.parentElement) {
    if (node.matches('details')) node.open = true;
  }
  setTimeout(() => target.scrollIntoView({ block: 'start' }), 0);
}
openSection();
window.addEventListener('hashchange', openSection);

// Info notes (HMC#471, reworked 2026-11-19): every explanatory note folds behind one ℹ placed
// right of the name it explains, a field's label or, for a section's notes, the open fold's
// title, and opens under that name on press. the first version put a (i)
// beside the control and covered only notes a control named, so the Apps, System and Settings
// pages kept a "?" of their own (concise) and plain hints, and one item could show two buttons.
// Now a name owns one button and one panel, and every note it owns is moved into that panel.
// A note is a p.hmc-hint, or any .hmc-hint a control's aria-describedby names; one that is
// state (data-status, role, aria-live) stays in view. Panels filled on open (lazy folds) are
// handled as they arrive. Without JavaScript every note stays where the server put it.
const INFO_SKIP = '[data-status], [role], [aria-live], [data-info], .hmc-settings-search *, .hmc-menu *';
function infoOwner(note) {
  const control = note.id && document.querySelector(`[aria-describedby~="${CSS.escape(note.id)}"]`);
  const label = control && (control.labels?.[0] || control.closest('label'));
  if (label) return label;
  const own = note.closest('label');
  if (own) return own;
  const field = note.closest('.field');
  const head = field && field.querySelector(':scope > label, :scope > legend');
  if (head) return head;
  const legend = note.closest('fieldset')?.querySelector(':scope > legend');
  if (legend) return legend;
  for (let p = note.previousElementSibling; p; p = p.previousElementSibling) {
    if (p.matches('h2, h3, h4')) return p;
    if (!p.matches('p.hmc-hint, .hmc-info-panel')) break;
  }
  const box = note.closest('form, section, .card');
  const title = box && box.querySelector(':scope > h2, :scope > h3');
  if (title && !box.contains(note.closest('details'))) return title;
  const fold = note.closest('details:not(.hmc-menu)');
  return fold?.querySelector(':scope > summary') || document.querySelector('main h1');
}
function infoAttach(owner) {
  if (owner.hmcInfo) return owner.hmcInfo;
  const panel = document.createElement('div');
  panel.className = 'hmc-info-panel';
  panel.id = 'info-' + Math.random().toString(36).slice(2, 10);
  panel.hidden = true;
  const body = owner.matches('summary') && owner.parentElement.querySelector(':scope > .fold-body');
  if (body) body.prepend(panel); else owner.after(panel);
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'hmc-info';
  button.setAttribute('aria-controls', panel.id);
  button.setAttribute('aria-expanded', 'false');
  button.innerHTML = '<span aria-hidden="true">ℹ︎</span>';
  button.addEventListener('click', ev => {
    ev.preventDefault();           // a summary would fold, a label would toggle its checkbox
    panel.hidden = !panel.hidden;
    button.setAttribute('aria-expanded', String(!panel.hidden));
  });
  owner.hmcInfo = { panel, button };
  return owner.hmcInfo;
}
function infoNotes() {
  const notes = new Set(document.querySelectorAll('p.hmc-hint'));
  for (const c of document.querySelectorAll('[aria-describedby]')) {
    for (const id of c.getAttribute('aria-describedby').split(/\s+/)) {
      const n = id && document.getElementById(id);
      if (n && n.classList.contains('hmc-hint')) notes.add(n);
    }
  }
  const touched = new Set();
  for (const note of notes) {
    if (note.matches(INFO_SKIP) || note.querySelector('input, select, textarea, button')) continue;
    const owner = infoOwner(note);
    if (!owner) continue;
    note.setAttribute('data-info', '');
    infoAttach(owner).panel.append(note);
    touched.add(owner);
  }
  for (const owner of touched) {
    const { button } = owner.hmcInfo;
    if (button.isConnected) continue;
    // The name without the notes or controls inside it, for the button and the control: a
    // button inside a label would otherwise lend its own label to the control's name.
    const copy = owner.cloneNode(true);
    for (const x of copy.querySelectorAll('input, select, textarea, button, .fold-sub, .fold-n, .hmc-info-panel')) x.remove();
    const name = copy.textContent.replace(/\s+/g, ' ').trim() || 'this';
    button.setAttribute('aria-label', say('js.about', 'About {name}', {name}));
    const control = owner.matches('label') && owner.control;
    if (control && !control.hasAttribute('aria-label') && !control.hasAttribute('aria-labelledby')) {
      control.setAttribute('aria-label', name);
    }
    const sub = owner.matches('summary') && owner.querySelector(':scope > .fold-sub, :scope > .fold-n');
    if (sub) sub.before(button); else owner.append(button);
  }
}
infoNotes();
let infoQueued = false;
new MutationObserver(() => {
  if (infoQueued) return;
  infoQueued = true;
  requestAnimationFrame(() => { infoQueued = false; infoNotes(); });
}).observe(document.body, { childList: true, subtree: true });

// Hold to reveal (HMC#300, native hmobile#146): the passphrase shows only while the eye
// is held, by pointer or by Space/Enter, and is masked again on release, cancel, focus
// loss, a hidden tab or a submit. There is no remembered state, and the field is a
// password field at every submit, so password managers see what they always saw.
// pointerdown's default is prevented so a press does not move focus off the field.
for (const button of document.querySelectorAll('[data-reveal]')) {
  const input = document.getElementById(button.dataset.reveal);
  if (!input) continue;
  const show = () => { input.type = 'text'; button.setAttribute('aria-pressed', 'true'); };
  const hide = () => { input.type = 'password'; button.setAttribute('aria-pressed', 'false'); };
  button.addEventListener('pointerdown', ev => {
    if (ev.button !== 0) return;
    ev.preventDefault();
    try { button.setPointerCapture(ev.pointerId); } catch (_) { /* capture is a nicety */ }
    show();
  });
  button.addEventListener('mousedown', ev => ev.preventDefault());
  for (const type of ['pointerup', 'pointercancel', 'lostpointercapture', 'blur', 'keyup']) {
    button.addEventListener(type, hide);
  }
  button.addEventListener('keydown', ev => {
    if (ev.key === ' ' || ev.key === 'Enter') { ev.preventDefault(); if (!ev.repeat) show(); }
  });
  button.addEventListener('click', ev => ev.preventDefault());
  button.addEventListener('contextmenu', ev => ev.preventDefault());
  input.addEventListener('blur', hide);
  input.form?.addEventListener('submit', hide, true);
  document.addEventListener('visibilitychange', () => { if (document.hidden) hide(); });
  window.addEventListener('pagehide', hide);
  window.addEventListener('blur', hide);
  button.hidden = false;
}

// Home (HMC#446, HMC#448; contract 1.52): a long press on a tile opens its menu, iOS style:
// Rearrange, and for an app Open first. Holding and then moving goes straight to rearranging.
// In rearranging a tile is dragged, or moved by the arrow keys, and each drop saves the order to
// HMC (PUT /_hmc/api/home), so the phone and every browser show the same one. The press must not
// end in the tile's click: a held link would open the app (hmkit design/style.md, "a tap and a
// drag end in the same click"). With JavaScript off the tiles are plain links.
(() => {
  const list = document.querySelector('ul[data-home]');
  if (!list) return;
  const bar = document.querySelector('[data-home-edit]');
  const errorBox = document.querySelector('[data-home-error]');
  const HOLD_MS = 500, SLOP = 10;
  let press = null, swallow = false, editing = false, drag = null, menu = null;
  const tiles = () => [...list.querySelectorAll(':scope > li[data-key]')];
  const keyOf = li => li.dataset.key;

  // The launcher shown at the entry URL (?start, no default yet) drops it, so choosing a default
  // and then reloading stays here: only opening HMC afresh goes to the default (web.home).
  const markHome = () => {
    if (new URLSearchParams(location.search).has('start')) history.replaceState(history.state, '', location.pathname);
  };
  markHome();

  const save = async body => {
    errorBox.hidden = true;
    try {
      const r = await fetch('/_hmc/api/home', {method: 'PUT', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || `HTTP ${r.status}`);
      return await r.json();
    } catch (err) {
      errorBox.textContent = say('js.not_saved', 'Not saved: {why}', {why: err.message});
      errorBox.hidden = false;
      return null;
    }
  };
  const saveOrder = () => save({order: tiles().map(keyOf)});

  // What waits in each app (contract 1.51). Asked after the page is drawn, since apps answer it, and
  // again when the page is looked at again. An app that did not answer keeps its last count.
  const drawCounts = async () => {
    let got;
    try {
      const r = await fetch('/_hmc/api/badges', {credentials: 'same-origin'});
      if (!r.ok) return;
      got = await r.json();
    } catch (_) { return; }
    const by = new Map(got.apps.map(a => [a.app, a]));
    for (const li of list.querySelectorAll('li[data-app]')) {
      const row = by.get(li.dataset.app), old = li.querySelector('.hmc-tile__count');
      if (row?.state === 'failed' && !row.count) continue;
      if (!row?.count) { old?.remove(); continue; }
      const n = old || document.createElement('span');
      n.className = 'hmc-tile__count';
      n.textContent = row.count > 99 ? '99+' : row.count;
      n.setAttribute('role', 'img');
      n.setAttribute('aria-label', say('js.n_waiting', '{n} waiting', {n: row.count}));
      if (!old) li.querySelector('.hmc-tile').append(n);
    }
  };
  drawCounts();
  document.addEventListener('visibilitychange', () => { if (!document.hidden) drawCounts(); });

  const closeMenu = () => { if (menu) { menu.remove(); menu = null; } };
  const setDefault = async li => {
    const app = li.hasAttribute('data-default') ? null : li.dataset.app;
    const home = await save({default: app});
    if (!home) return;
    for (const t of tiles()) {
      const on = home.default !== null && t.dataset.app === home.default;
      t.toggleAttribute('data-default', on);
      const note = t.querySelector('[data-first-note]');
      if (note) note.hidden = !on;
    }
    markHome();
  };
  const openMenu = li => {
    closeMenu();
    menu = document.createElement('div');
    menu.className = 'hmc-tilemenu';
    menu.setAttribute('role', 'menu');
    const item = (label, act) => {
      const b = document.createElement('button');
      b.type = 'button'; b.setAttribute('role', 'menuitem'); b.textContent = label;
      b.addEventListener('click', ev => { ev.preventDefault(); ev.stopPropagation(); swallow = false; closeMenu(); act(); });
      menu.append(b);
    };
    if (li.dataset.app) {
      item(li.hasAttribute('data-default') ? say('js.stop_first', 'Stop opening first') : say('js.open_first', 'Open first'), () => setDefault(li));
    }
    item(say('js.rearrange', 'Rearrange'), () => startEditing(li));
    li.append(menu);
    menu.querySelector('button').focus();
  };

  const startEditing = focus => {
    editing = true;
    list.classList.add('hmc-apps--edit');
    bar.hidden = false;
    (focus?.querySelector('a') || tiles()[0]?.querySelector('a'))?.focus();
  };
  const stopEditing = () => {
    editing = false;
    list.classList.remove('hmc-apps--edit');
    bar.hidden = true;
  };
  bar.querySelector('[data-home-done]').addEventListener('click', stopEditing);

  // The tile under a point, by elementFromPoint (hmkit: the one visibility oracle both engines share).
  const tileAt = (x, y) => document.elementFromPoint(x, y)?.closest('ul[data-home] > li[data-key]');
  const beginDrag = (li, ev) => {
    closeMenu();
    if (!editing) startEditing(li);
    drag = {li, id: ev.pointerId};
    li.classList.add('hmc-tile--dragging');
    try { li.setPointerCapture(ev.pointerId); } catch (_) { /* a pointer already gone */ }
  };
  const moveDrag = ev => {
    const over = tileAt(ev.clientX, ev.clientY);
    if (!over || over === drag.li) return;
    const all = tiles();
    list.insertBefore(drag.li, all.indexOf(over) > all.indexOf(drag.li) ? over.nextSibling : over);
  };
  const endDrag = async () => {
    if (!drag) return;
    drag.li.classList.remove('hmc-tile--dragging');
    drag = null;
    await saveOrder();
  };

  list.addEventListener('pointerdown', ev => {
    const li = ev.target.closest('li[data-key]');
    if (!li || !ev.isPrimary || ev.button > 0 || ev.target.closest('.hmc-tilemenu')) return;
    if (editing) { ev.preventDefault(); swallow = true; beginDrag(li, ev); return; }
    swallow = false;                     // a right click before this one ends in no click
    press = {li, x: ev.clientX, y: ev.clientY, id: ev.pointerId, held: false,
             timer: setTimeout(() => { press.held = true; swallow = true; openMenu(li); }, HOLD_MS)};
  });
  list.addEventListener('pointermove', ev => {
    if (drag && ev.pointerId === drag.id) { moveDrag(ev); return; }
    if (!press || ev.pointerId !== press.id) return;
    if (Math.hypot(ev.clientX - press.x, ev.clientY - press.y) < SLOP) return;
    if (press.held) { beginDrag(press.li, ev); press = null; }       // hold, then move: rearrange
    else { clearTimeout(press.timer); press = null; }                // a scroll, not a hold
  });
  const release = ev => {
    if (press && ev.pointerId === press.id) { clearTimeout(press.timer); press = null; }
    if (drag && ev.pointerId === drag.id) endDrag();
  };
  for (const type of ['pointerup', 'pointercancel']) list.addEventListener(type, release);
  // Once held, the finger moves the tile, not the page.
  document.addEventListener('touchmove', ev => { if (drag || press?.held) ev.preventDefault(); }, {passive: false});
  list.addEventListener('dragstart', ev => ev.preventDefault());    // the browser's own link drag
  // Android and a desktop's right button: the same menu, not the browser's.
  list.addEventListener('contextmenu', ev => {
    const li = ev.target.closest('li[data-key]');
    if (!li || ev.target.closest('.hmc-tilemenu')) return;
    ev.preventDefault();
    if (press) { clearTimeout(press.timer); press = null; }
    if (!editing && !menu?.isConnected) openMenu(li);
    swallow = true;
  });
  list.addEventListener('click', ev => {
    if (ev.target.closest('.hmc-tilemenu')) return;
    if (swallow || editing) {
      if (ev.target.closest('li[data-key]')) ev.preventDefault();
      swallow = false;
    }
  }, true);
  document.addEventListener('pointerdown', ev => { if (menu && !menu.contains(ev.target)) closeMenu(); });
  document.addEventListener('keydown', ev => {
    if (ev.key === 'Escape') { if (menu) { const li = menu.parentElement; closeMenu(); li.querySelector('a')?.focus(); } else if (editing) stopEditing(); return; }
    if (!editing) return;
    const li = document.activeElement?.closest('ul[data-home] > li[data-key]');
    const step = {ArrowLeft: -1, ArrowUp: -1, ArrowRight: 1, ArrowDown: 1}[ev.key];
    if (!li || !step) return;
    ev.preventDefault();
    const all = tiles(), i = all.indexOf(li), j = i + step;
    if (j < 0 || j >= all.length) return;
    list.insertBefore(li, step < 0 ? all[j] : all[j].nextSibling);
    li.querySelector('a').focus();
    saveOrder();
  });
  // A keyboard reaches the menu with the context-menu key or Shift+F10 on a focused tile.
  list.addEventListener('keydown', ev => {
    if (ev.key !== 'ContextMenu' && !(ev.key === 'F10' && ev.shiftKey)) return;
    const li = ev.target.closest('li[data-key]');
    if (li && !editing) { ev.preventDefault(); openMenu(li); }
  });
})();

// A menu page keeps itself current (layout's `live`): while it is shown and idle, every LIVE_MS
// and when it comes back into view it reads the page again, with every panel that is open, and
// puts the new content in place, the folds that were open open again and the scroll kept. Nothing is replaced while a field has focus or holds an edit, a dialog
// is open, or the answer cannot be read whole: a half-read page never replaces a whole one.
(() => {
  const LIVE_MS = 30 * 1000;
  const main = document.querySelector('main');
  // A refused POST's answer keeps its error and the values typed: reading the page again would drop both.
  const refused = document.querySelector('meta[name="hmc-posted"]') && main?.querySelector('[role="alert"]');
  if (!main || !document.querySelector('meta[name="hmc-live"]') || posted || refused) return;
  let edited = false, busy = false, last = null;
  main.addEventListener('input', () => { edited = true; });
  main.addEventListener('change', () => { edited = true; });
  main.addEventListener('submit', () => { edited = false; });   // sent: its answer replaces it
  const idle = () => document.visibilityState === 'visible' && !edited
    && !document.querySelector('dialog[open], .rb-pop, [aria-busy="true"]')
    && !document.activeElement?.closest('input, textarea, select, [contenteditable]');
  const read = async url => {
    const r = await fetch(url, { credentials: 'same-origin', cache: 'no-store' });
    if (!r.ok || r.redirected) throw new Error(`Cannot load (${r.status})`);
    return r.text();
  };
  async function refresh() {
    if (busy || !idle()) return;
    busy = true;
    try {
      const doc = new DOMParser().parseFromString(await read(location.pathname + location.search), 'text/html');
      const fresh = doc.querySelector('main');
      if (!fresh) return;
      // The panels open now are read too, so nothing flashes "Loading"; one inside another is
      // found once its parent is filled.
      const open = new Set([...main.querySelectorAll('[data-panel-src][data-loaded], [data-logs-src][data-loaded]')]
        .map(s => s.dataset.panelSrc || s.dataset.logsSrc));
      const queue = [...fresh.querySelectorAll('[data-panel-src], [data-logs-src]')];
      while (queue.length) {
        const slot = queue.shift(), src = slot.dataset.panelSrc || slot.dataset.logsSrc;
        if (!open.has(src)) continue;
        slot.innerHTML = await read(src);
        slot.dataset.loaded = '1';
        queue.push(...slot.querySelectorAll('[data-panel-src], [data-logs-src]'));
      }
      const html = fresh.innerHTML;
      if (html === last || !idle()) return;
      last = html;
      const y = window.scrollY;
      const opened = [...main.querySelectorAll('details[open][id]')].map(d => d.id);
      main.innerHTML = html;
      for (const id of opened) { const d = document.getElementById(id); if (d) d.open = true; }
      for (const slot of main.querySelectorAll('[data-panel-src][data-loaded], [data-logs-src][data-loaded]')) slot.dataset.bound = '1';
      for (const box of main.querySelectorAll('[data-log]')) initLog(box);
      initPanels(main);
      openLinkedApp();
      requestAnimationFrame(() => window.scrollTo(0, y));
    } catch (_) { /* offline or signed out: the page stays as it is */ }
    finally { busy = false; }
  }
  setInterval(refresh, LIVE_MS);
  document.addEventListener('visibilitychange', refresh);
})();
