/* <hm-bar> — the app switcher of a managed app (2026-09-25)
 * CANONICAL COPY: hmkit/ui/hm-bar.js (+ hm-bar.css). Vendored byte-identical;
 * `tools/design-check` compares them. Never edit a vendored copy.
 *
 *   <link rel="stylesheet" href="hm-bar.css">
 *   <script type="module" src="hm-bar.js"></script>
 *   <hm-bar></hm-bar>                      first thing in <body>
 *   <div class="toolbar" data-hm-bar-slot="icon-btn">   the app's own first controls
 *
 * STANDALONE IT DRAWS NOTHING. It asks HMC for the app list; if nothing answers
 * at /_hmc/ the element hides itself and stops. So an app ships it unconditionally
 * and never needs a "managed" flag of its own, which is one flag fewer to drift
 * from the truth (governance.md: standalone stays complete, managed only adds).
 *
 * WHY LINKS AND NOT A SHELL: every app is mounted at hmc.<domain>/<app>/ on one
 * origin, so switching is a same-origin navigation and hm-bar.css turns on
 * cross-document View Transitions; the bar holds still while the page under it
 * changes. iframes were rejected by the operator, micro-frontends because they
 * couple every app's release to HMC's (HMC docs/solution.md §6).
 *
 * TOKEN REFRESH IS HERE. hm_access lives 15 minutes; hm_refresh has Path=/_hmc/
 * so no app backend ever receives it (solution.md §7). This element renews the
 * access cookie in the background, which is the only reason a managed app that
 * has been open for an hour still works. Nothing else in an app should call
 * /_hmc/api/refresh.
 *
 * ONE BUTTON, NOT A BAR. Signed in, it draws only the HMC button, with
 * the connection light on its corner, as the first control of the app's own toolbar (the element
 * marked `data-hm-bar-slot`); a page without one gets the button in a row of its own. It was a
 * row of its own above every app (HMC#61, 5.23.0): on a phone that is a second toolbar.
 * The button opens a drawer (HMC#61): a modal <dialog> (Esc, focus and the backdrop for free)
 * with the apps, current one marked, then HMC's own pages, including the one search over every
 * app (contract 1.8 §11), then household and this app's settings for an admin, which are HMC's
 * one Settings menu (HMC#44), not a second copy. HMC sends `me` and each app's `settings` with
 * the app list; an older HMC sends neither and the drawer just has fewer rows. Inside hmobile
 * the app's native settings join the drawer: when the web view exposes
 * `window.webkit.messageHandlers.hmobileSettings`, a row posts `open` to it.
 *
 * INSIDE A NATIVE CLIENT IT DRAWS NOTHING (contract §2). A User-Agent with
 * `HMobile/` means the app's own native bar is the chrome; drawn here too, a person saw two
 * headers. The element stays hidden (no space reserved) but keeps renewing the token, since
 * the web view still needs a live hm_access whoever draws the bar.
 *
 * /_hmc/ is the ONE root-relative prefix a mounted app may use: it is HMC's, on
 * purpose, and mount-check does not flag it. Built with DOM calls, no innerHTML,
 * no inline style: it must pass the same CSP it asks of the app.
 */
const REFRESH_MS = 10 * 60 * 1000;   // well inside the 15-minute token
const NATIVE = /\bHMobile\//.test(navigator.userAgent);

class HmBar extends HTMLElement {
  connectedCallback() {
    this.hmc = (this.getAttribute('hmc') || '/_hmc/').replace(/\/?$/, '/');
    this.hidden = true;
    this.last = 0;
    this.load();
    this.onVis = () => {
      if (document.visibilityState === 'visible' && Date.now() - this.last > REFRESH_MS) this.refresh();
    };
    document.addEventListener('visibilitychange', this.onVis);
  }
  disconnectedCallback() {
    clearInterval(this.timer);
    document.removeEventListener('visibilitychange', this.onVis);
    if (this.watch) this.watch.disconnect();
    if (this.replace) window.removeEventListener('resize', this.replace);
    if (this.home) this.home.remove();
  }
  async api(path, opts = {}) {
    return fetch(this.hmc + 'api/' + path, { credentials: 'same-origin', ...opts });
  }
  async load() {
    let r;
    try { r = await this.api('apps'); } catch { return; }            // no HMC: standalone
    if (r.status === 401 && await this.refresh()) r = await this.api('apps');
    if (r.status === 401) return this.render([], false);
    if (!r.ok) return;                                                  // 404 etc: standalone
    // A 200 that is not JSON is standalone too: an app whose SPA fallback
    // answers every unknown path with its index.html says 200 to /_hmc/api/apps.
    // Unguarded, r.json() rejected and WebKit took the whole app down with it
    // (hmtree's direct address, 2026-10-14).
    let body;
    try { body = await r.json(); } catch { return; }
    const { apps, me } = body || {};
    if (!Array.isArray(apps)) return;
    this.render(apps, true, me);
    this.timer = setInterval(() => this.refresh(), REFRESH_MS);
  }
  async refresh() {
    if (this.embedded) return true;
    try {
      const r = await this.api('refresh', { method: 'POST' });
      this.last = Date.now();
      // A native client's web view holds hm_access only and renews it itself (contract 1.9 §4,
      // hmkit#129): its refresh answers 401 while the page works. HMC is down, or the person
      // signed out, only when `me` fails too; otherwise refresh is the embedder's, so stop.
      if (r.status === 401 && (await this.api('me')).ok) {
        this.embedded = true;
        clearInterval(this.timer);
        this.light('ok');
        return true;
      }
      this.light(r.ok ? 'ok' : 'down');
      return r.ok;
    } catch { this.light('down'); return false; }
  }
  light(state) {
    if (this.dot) {
      this.dot.dataset.state = state;
      this.dot.title = state === 'ok' ? 'HMC connected' : 'HMC unreachable';
    }
  }
  render(apps, signedIn, me) {
    if (NATIVE) return;                   // the native bar is the chrome; stay hidden
    const el = (tag, cls, text) => {
      const e = document.createElement(tag);
      if (cls) e.className = cls;
      if (text) e.textContent = text;
      return e;
    };
    const here = location.pathname;
    const mine = a => { const base = a.base_path.replace(/\/$/, '') + '/'; return here === base || here.startsWith(base); };
    this.dot = el('span', 'hm-bar__light');
    this.dot.setAttribute('role', 'status');
    if (signedIn) {
      // One button, the light riding on its corner. The app list, search and the HMC pages are
      // all in the drawer it opens (the row of app icons above the app's
      // own toolbar was a second toolbar on a phone).
      const home = el('button', 'hm-bar__home');
      home.type = 'button';
      home.setAttribute('aria-haspopup', 'dialog');
      home.setAttribute('aria-expanded', 'false');
      home.setAttribute('aria-label', 'HMC menu');
      home.append(el('span', 'hm-bar__label', 'HMC'), this.dot);
      this.home = home;
      this.replaceChildren(this.drawer(el, me || {}, apps, apps.find(mine), home));
      this.place();
      // A client-rendered app draws (and may redraw or hide) its toolbar after this runs, and a
      // width change can swap which slot is shown: watch for both, at most once a frame.
      let queued = false;
      this.replace = () => {
        if (queued) return;
        queued = true;
        requestAnimationFrame(() => { queued = false; this.place(); });
      };
      this.watch = new MutationObserver(this.replace);
      this.watch.observe(document.body, { childList: true, subtree: true, attributes: true,
                                          attributeFilter: ['class', 'hidden', 'style'] });
      window.addEventListener('resize', this.replace);
    } else {
      const nav = el('nav', 'hm-bar');
      nav.setAttribute('aria-label', 'HMC');
      const home = el('a', 'hm-bar__home', 'HMC');
      home.href = this.hmc;
      const login = el('a', 'hm-bar__login', 'Sign in');
      login.href = this.hmc + 'login?next=' + encodeURIComponent(here + location.search);
      nav.append(home, login, this.dot);
      this.replaceChildren(nav);
    }
    this.light('ok');
    this.hidden = false;
  }
  // THE BUTTON GOES INTO THE APP'S OWN TOOLBAR. An app marks the element that holds its first
  // controls with `data-hm-bar-slot`; its value is a class list the button takes on, so it looks
  // like the app's other buttons. The element itself stays first in <body>, where mount-check
  // looks for it and where it renews the token whatever the app draws. A page with no slot (a
  // login page, offline.html) gets the button in a row of its own.
  // SEVERAL SLOTS: the first one that is displayed wins, else the first. hmtrip has a top bar on
  // a phone and a side column from 900px, where that bar is display:none (5.24.1).
  place() {
    const home = this.home;
    const slots = [...document.querySelectorAll('[data-hm-bar-slot]')];
    const slot = slots.find(s => s.getClientRects().length) || slots[0];
    if (slot) {
      if (slot.firstElementChild === home) return;
      if (this.took) home.classList.remove(...this.took);   // the last slot's look
      this.took = slot.dataset.hmBarSlot.split(/\s+/).filter(Boolean);
      home.classList.add(...this.took);
      slot.prepend(home);
      this.dataset.slotted = '';
      if (this.row) { this.row.remove(); this.row = null; }
    } else if (!this.row || home.parentNode !== this.row) {
      if (!this.row) {
        this.row = document.createElement('nav');
        this.row.className = 'hm-bar';
        this.row.setAttribute('aria-label', 'HMC');
        this.prepend(this.row);
      }
      if (this.took) { home.classList.remove(...this.took); this.took = null; }
      this.row.append(home);
      delete this.dataset.slotted;
    }
  }
  drawer(el, me, apps, current, opener) {
    const dlg = el('dialog', 'hm-bar__drawer');
    dlg.setAttribute('aria-label', 'HMC');
    const head = el('div', 'hm-bar__drawer-head');
    head.append(el('p', 'hm-bar__who', me.display || me.handle || 'HMC'));
    const close = el('button', 'hm-bar__close', 'Close');
    close.type = 'button';
    close.addEventListener('click', () => dlg.close());
    head.append(close);
    dlg.append(head);
    const group = (title, rows) => {
      if (!rows.length) return;
      const sec = el('section', 'hm-bar__group');
      sec.append(el('h2', 'hm-bar__group-title', title));
      const ul = el('ul', 'hm-bar__rows');
      for (const r of rows) { const li = el('li'); li.append(r); ul.append(li); }
      sec.append(ul); dlg.append(sec);
    };
    const link = (text, href) => { const a = el('a', 'hm-bar__row', text); a.href = href; return a; };
    // The apps first: switching is what the drawer is opened for most. The current one is marked.
    group('Apps', apps.map(a => {
      const base = a.base_path.replace(/\/$/, '') + '/';
      const row = el('a', 'hm-bar__row');
      row.href = base;
      if (a === current) row.setAttribute('aria-current', 'page');
      const img = el('img', 'hm-bar__icon');
      img.alt = ''; img.width = 20; img.height = 20;
      if (a.icon) img.src = base + a.icon; else img.hidden = true;
      row.append(img, el('span', '', a.name || a.app));
      return row;
    }));
    group('HMC', [link('Home', this.hmc), link('Search', this.hmc + 'search'), link('Upload', this.hmc + 'upload'),
                  link('Receipts', this.hmc + 'receipts'), link('Account', this.hmc + 'account')]);
    const settings = [];
    if (me.is_admin) settings.push(link('Household', this.hmc + 'settings'));
    if (current && current.settings) settings.push(link(current.name || current.app, current.settings));
    const native = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.hmobileSettings;
    if (native) {
      const b = el('button', 'hm-bar__row', 'This iPhone');
      b.type = 'button';
      b.addEventListener('click', () => { dlg.close(); native.postMessage('open'); });
      settings.push(b);
    }
    group('Settings', settings);
    const out = el('form', 'hm-bar__signout');
    out.method = 'post'; out.action = this.hmc + 'logout';
    const bye = el('button', 'hm-bar__row', 'Sign out');
    bye.type = 'submit';
    out.append(bye); dlg.append(out);
    opener.addEventListener('click', () => { dlg.showModal(); opener.setAttribute('aria-expanded', 'true'); });
    dlg.addEventListener('close', () => opener.setAttribute('aria-expanded', 'false'));
    // A click on the backdrop lands on the dialog itself, outside every child: close.
    dlg.addEventListener('click', ev => { if (ev.target === dlg) dlg.close(); });
    return dlg;
  }
}
if (!customElements.get('hm-bar')) customElements.define('hm-bar', HmBar);
