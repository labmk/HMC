// Search form metadata, never configured values. Nothing is stored outside this page.
const controls = 'input:not([type="hidden"]):not([type="submit"]):not([type="button"]), select, textarea';
const normalize = text => text.normalize('NFKC').toLocaleLowerCase().replace(/\s+/g, ' ').trim();
const textOnly = node => {
  if (!node) return '';
  const clone = node.cloneNode(true);
  for (const child of clone.querySelectorAll('input, select, textarea, button, .fold-sub, .hmc-info-panel')) child.remove();
  return clone.textContent.replace(/\s+/g, ' ').trim();
};

// A section is a fold that expands in place, or a named group inside a page (an app's setting
// groups are `section.subsec` headed by `.eg`). Both are destinations; a menu node is a page.
const SECTION = 'details.foldsec, section.subsec';
const head = section => section.querySelector(section.matches('details') ? ':scope > summary' : ':scope > .eg');

function fields(root) {
  const seen = new Map();
  return [...root.querySelectorAll(`${controls}, [data-setting-label]`)]
    .filter(field => field.closest('form') && !(field.matches('[data-setting-label]') && field.querySelector(controls))).map(field => {
    const metadata = field.closest('[data-setting-label]');
    const labels = [...(field.labels || [])].map(textOnly).filter(Boolean);
    const label = labels.join(' · ') || field.getAttribute('aria-label') || metadata?.dataset.settingLabel || field.name;
    const action = field.closest('form').getAttribute('action') || '';
    const name = field.name || metadata?.dataset.settingKey || '';
    const identity = JSON.stringify([action, name, label]);
    const occurrence = seen.get(identity) || 0;
    seen.set(identity, occurrence + 1);
    const key = JSON.stringify([action, name, label, occurrence]);
    const descriptions = (field.getAttribute('aria-describedby') || '').split(/\s+/)
      .filter(Boolean).map(id => textOnly(root.querySelector(`#${CSS.escape(id)}`)));
    const description = [metadata?.dataset.settingDescription, ...descriptions, field.getAttribute('title') || ''].filter(Boolean).join(' ');
    const sections = [];
    for (let parent = field.parentElement; parent && parent !== root; parent = parent.parentElement) {
      if (parent.matches(SECTION)) sections.unshift(textOnly(head(parent)));
    }
    return { field, label, description, sections, key, name };
  }).filter(item => item.label);
}

function folds(root) {
  const seen = new Map();
  return [...root.querySelectorAll(SECTION)].map(fold => {
    const field = head(fold);
    const label = textOnly(field);
    const sections = [];
    for (let parent = fold.parentElement; parent && parent !== root; parent = parent.parentElement) {
      if (parent.matches(SECTION)) sections.unshift(textOnly(head(parent)));
    }
    const identity = JSON.stringify([...sections, label]);
    const occurrence = seen.get(identity) || 0;
    seen.set(identity, occurrence + 1);
    return { field, label, sections, key: JSON.stringify([...sections, label, occurrence]) };
  }).filter(item => item.field && item.label);
}

// What was a fold of an app's page is a row to a page of its own (app/apppage.py): an address that
// names the fold, by any title it went by (data-was), goes to that page. The innermost title wins.
function movedRow(main, key) {
  let titles;
  try { titles = JSON.parse(key).slice(0, -1).map(normalize).reverse(); }
  catch (_) { return null; }
  const rows = [...main.querySelectorAll('a.foldlink[data-was]')];
  for (const title of titles) {
    const row = rows.find(a => [textOnly(a), ...a.dataset.was.split('|')].map(normalize).includes(title));
    if (row) return row;
  }
  return null;
}

// What the search's index names (app/searchindex.py): the field or section of that label, else the
// first whose label begins with it, else holds it.
function named(main, label) {
  const want = normalize(label);
  const items = [...fields(main), ...folds(main)];
  for (const fits of [text => text === want, text => text.startsWith(want), text => text.includes(want)]) {
    const found = items.find(item => fits(normalize(item.label)));
    if (found) return found;
  }
  // text of a table or a list: an app's name, a secret's, a grid's function
  const heads = [...main.querySelectorAll('h2, h3, h4, th, td, dt, label, legend, .eg, .field > span, strong, button, a')];
  const field = heads.find(node => normalize(textOnly(node) || node.textContent) === want);
  return field ? { field } : null;
}

// Destinations identify a label, or a form field or fold title path (the addresses older pages and
// apps link with), not a scoped inline-panel id.
function openDestination() {
  const section = location.hash.startsWith('#hmc-section=');
  const find = location.hash.startsWith('#hmc-find=');
  const prefix = section ? '#hmc-section=' : find ? '#hmc-find=' : '#hmc-setting=';
  if (!location.hash.startsWith(prefix)) return;
  let key;
  try { key = decodeURIComponent(location.hash.slice(prefix.length)); }
  catch (_) { return; }
  const main = document.querySelector('main');
  if (!main) return;
  const found = find ? named(main, key) : (section ? folds(main) : fields(main)).find(item => item.key === key);
  if (!found) {
    const row = section && movedRow(main, key);
    if (row) location.replace(row.href);
    return;
  }
  for (let parent = found.field.parentElement; parent; parent = parent.parentElement) {
    if (parent.matches('details')) parent.open = true;
  }
  document.querySelector('.hmc-setting-target')?.classList.remove('hmc-setting-target');
  found.field.classList.add('hmc-setting-target');
  if (!found.field.matches(controls)) found.field.tabIndex = -1;
  requestAnimationFrame(() => requestAnimationFrame(() => {
    found.field.focus({ preventScroll: true });
    found.field.scrollIntoView({ block: 'center' });
  }));
}
openDestination();
window.addEventListener('hashchange', openDestination);

// The search lives in the cog's menu panel: opening the cog puts the
// cursor in the field, the four views sit below it. It was a dialog behind a menu item.
const panel = document.querySelector('[data-settings-search]');
const menu = panel?.closest('details');
if (panel && menu) {
  const query = panel.querySelector('input');
  const status = panel.querySelector('[data-settings-search-status]');
  const results = panel.querySelector('[data-settings-search-results]');
  const retry = panel.querySelector('[data-settings-search-retry]');
  // The words are the page's, in the reader's language (pages.bar fills the data-say-* attributes).
  const say = panel.dataset;
  let entries = [];
  let state = '';     // '', 'loading', 'ready' or 'failed'
  let timer;

  function render() {
    const words = normalize(query.value).split(' ').filter(Boolean);
    results.replaceChildren();
    retry.hidden = state !== 'failed';
    if (!words.length) {
      status.textContent = say.sayEmpty;
      return;
    }
    const matches = entries.filter(item => words.every(word => item.search.includes(word)))
      .sort((a, b) => Number(normalize(b.label).startsWith(words.join(' '))) - Number(normalize(a.label).startsWith(words.join(' ')))
        || a.path.localeCompare(b.path) || a.label.localeCompare(b.label));
    for (const item of matches.slice(0, 30)) {
      const link = document.createElement('a');
      link.href = item.href;
      const label = document.createElement('strong');
      label.textContent = item.label;
      const path = document.createElement('span');
      path.textContent = item.path;
      link.append(label, path);
      if (item.hint) {
        const hint = document.createElement('span');
        hint.textContent = item.hint;
        link.append(hint);
      }
      const li = document.createElement('li');
      li.append(link);
      results.append(li);
    }
    if (state !== 'ready') {
      status.textContent = state === 'failed' ? say.sayUnavailable : say.sayLoading;
      return;
    }
    status.textContent = matches.length ? `${say.sayMatches.replace('{n}', matches.length)}${matches.length > 30 ? ` ${say.sayFirst}` : ''}.` : say.sayNone;
  }

  // One request for every name and address (app/searchindex.py), on the first letter.
  async function load() {
    state = 'loading';
    render();
    try {
      const response = await fetch('/_hmc/search/index', { credentials: 'same-origin', cache: 'no-store' });
      if (!response.ok) throw new Error('unavailable');
      entries = (await response.json()).entries.map(item => ({ ...item,
        search: normalize([item.label, item.hint, item.path].filter(Boolean).join(' ')) }));
      state = 'ready';
    } catch (_) {
      state = 'failed';
    }
    render();
  }

  function search() {
    clearTimeout(timer);
    if (normalize(query.value) && !state) load();
    else render();
  }
  query.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(search, 150); });
  retry.addEventListener('click', load);
  panel.hidden = false;
  // Focus inside the click that opens the menu: iOS raises the keyboard only for a focus
  // made in the tap's own call, and a <details> opens after its click handlers have run.
  // The panel is display:none until then, so open it here and let the default do nothing.
  const summary = menu.querySelector('summary');
  summary.addEventListener('click', event => {
    if (menu.open) return;
    event.preventDefault();
    menu.open = true;
    query.focus();
  });
  // Any other way the menu opens (a script, the toggle event) still lands in the field.
  menu.addEventListener('toggle', () => {
    if (!menu.open) clearTimeout(timer);
    else if (document.activeElement !== query) query.focus();
  });
  // Escape closes the menu and returns to the cog: hmc.js owns that for every menu.
  results.addEventListener('click', event => {
    const link = event.target.closest('a');
    if (link && !event.ctrlKey && !event.metaKey && !event.shiftKey && event.button === 0) {
      // Reopening the current destination does not emit hashchange: do what it would.
      if (link.href === location.href) {
        event.preventDefault();
        openDestination();
      }
      menu.open = false;
    }
  });
}
