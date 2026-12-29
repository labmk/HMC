"""Server-rendered HTML. No inline script, no inline style: HMC shares the
origin it governs, so it passes the same CSP it demands of every mounted app
(hmkit contract/spec.md §2). Everything interpolated goes through `e()`.
"""
from __future__ import annotations

import datetime
import json
import re
import sqlite3
from urllib.parse import quote, urlencode, urlsplit
import time
from contextvars import ContextVar
from html import escape
from functools import wraps

from . import access, appmenu, attention, auditlog, config, db, host, routing, modelcat, models, settings, static
from . import i18n, iconset
from .i18n import lang, t
from . import overrides as ovr
from . import links as linkmod
from . import menuweb
from . import home as homemod

# The method of the request being answered, set by web.guard. A page rendered in answer
# to a POST sits at the POST's URL; a reload there is a GET the route refuses with
# {"detail":"Method Not Allowed"} (the update banner after a self-update, 1.26.2).
# The page says so, and hmc.js moves the address back to the form's page.
METHOD: ContextVar[str] = ContextVar("hmc_method", default="GET")
PATH: ContextVar[str] = ContextVar("hmc_path", default="")     # the request's path: menuweb.target finds the page a POST acted on
# HMC#269: a request from HMobile's web view (User-Agent `HMobile/`, hmkit contract §2). Its
# native bar is the chrome, so HMC's header is not drawn and reserves no space; with both, a
# person saw two headers.
NATIVE: ContextVar[bool] = ContextVar("hmc_native", default=False)

# img-src blob: is the upload page's thumbnails: hmc.js draws each chosen picture from the
# browser's own copy (URL.createObjectURL) while it uploads, before HMC has a byte of it.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
       "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")


def e(v) -> str:
    return escape("" if v is None else str(v), quote=True)


# HMC's own views, in the bar's left zone after the mark (hmkit blocks/ui.md,
# "Where they go"). The mark is Home, the launcher, because opening an app is the
# one thing HMC is for. Four short words (HMC#148): the old three-word labels did not
# fit a 402 px phone, so the settings label was cut to "Ge" and Audit was off screen
# with no way to reach it. Settings is the
# household's values; System is HMC itself, Audit included.
VIEWS = [("people", "/_hmc/people"), ("registry", "/_hmc/registry"), ("settings", "/_hmc/settings"),
         ("system", "/_hmc/system")]


TOP_LEVEL = {"Home", "People", "Apps", "Settings", "System", "Account", "Info", "Attention", "Upload", "Receipts",
             "Search", "Photo sync"}

# The `search` glyph of hmkit ui/icons.js, as hm-bar.js draws it (hmkit 5.22.0).
SEARCH_SVG = ('<svg viewBox="0 0 24 24" width="20" height="20" fill="currentColor" aria-hidden="true" '
              'focusable="false"><path d="M10.5 3a7.5 7.5 0 1 0 4.55 13.46l4.24 4.25 1.42-1.42-4.25-4.24A7.5 '
              '7.5 0 0 0 10.5 3zm0 2a5.5 5.5 0 1 1 0 11 5.5 5.5 0 0 1 0-11z"/></svg>')
# The `settings` (a cog) and `upload` glyphs of hmkit ui/icons.js, for the bar's second row (HMC#298).
SETTINGS_SVG = ('<svg viewBox="0 0 24 24" width="22" height="22" fill="currentColor" aria-hidden="true" '
                'focusable="false"><path d="M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8zm0 6a2 2 0 1 1 0-4 2 2 0 0 1 0 4z"/>'
                '<path d="m19.4 13-.1-1 .1-1 2-1.5-2-3.5-2.4 1a7.6 7.6 0 0 0-1.7-1l-.4-2.5h-4l-.4 2.5c-.6.2-1.2.6-1.7 '
                '1l-2.4-1-2 3.5L4.7 11l-.1 1 .1 1-2 1.5 2 3.5 2.4-1c.5.4 1.1.8 1.7 1l.4 2.5h4l.4-2.5c.6-.2 1.2-.6 '
                '1.7-1l2.4 1 2-3.5z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/></svg>')
UPLOAD_SVG = ('<svg viewBox="0 0 24 24" width="22" height="22" fill="currentColor" aria-hidden="true" '
              'focusable="false"><path d="M12 3 6.5 8.5 7.9 9.9l3.1-3.1V16h2V6.8l3.1 3.1 1.4-1.4z"/>'
              '<path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2h-2v2H6v-2z"/></svg>')
# The `show` glyph of hmkit ui/icons.js, for the hold-to-reveal passphrase control (HMC#300).
SHOW_SVG = ('<svg viewBox="0 0 24 24" width="20" height="20" fill="currentColor" aria-hidden="true" '
            'focusable="false"><path d="M12 5c-5 0-9.3 3.1-11 7.5C2.7 16.9 7 20 12 20s9.3-3.1 11-7.5C21.3 8.1 17 '
            '5 12 5zm0 13a9.2 9.2 0 0 1-8.3-5.5A9.2 9.2 0 0 1 12 7a9.2 9.2 0 0 1 8.3 5.5A9.2 9.2 0 0 1 12 18zm0-9a3.5 '
            '3.5 0 1 0 0 7 3.5 3.5 0 0 0 0-7z"/></svg>')


ROUTING, ACTIVITY = "/_hmc/routing", "/_hmc/routing/activity"
BOARD_SVG = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
             'aria-hidden="true" focusable="false"><rect x="2" y="4" width="6" height="5" rx="1"/><rect x="2" y="15" '
             'width="6" height="5" rx="1"/><rect x="16" y="9.5" width="6" height="5" rx="1"/><path d="M8 6.5h3v11H8M11 12h5"/></svg>')
LIST_SVG = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
            'aria-hidden="true" focusable="false"><path d="M9 6h12M9 12h12M9 18h12"/><circle cx="4" cy="6" r="1"/>'
            '<circle cx="4" cy="12" r="1"/><circle cx="4" cy="18" r="1"/></svg>')


def routing_views(user, current: str) -> str:
    """Routing's two views (hmkit blocks/ui.md "Views are icons"): the rule board and its Activity.
    A member may see Activity alone, so gets no switcher."""
    if not user or not user["is_admin"]:
        return ""
    def a(href, say, svg, name):
        cur = ' aria-current="page"' if name == current else ""
        return f'<a href="{href}"{cur} aria-label="{e(say)}" title="{e(say)}">{svg}</a>'
    return (f'<nav class="views" aria-label="{e(t("rt.views"))}">'
            + a(ROUTING, t("rt.view.rules"), BOARD_SVG, "rules") + a(ACTIVITY, t("rt.view.activity"), LIST_SVG, "activity")
            + '</nav>')


def style_menu(user) -> str:
    """Style in the account menu (contract 2.34): the two ways app icons are drawn, the person's
    own for every client. A plain form that lands back on this page, so it works without script;
    a page that answered a POST has no address to go back to, and lands on Home."""
    back = PATH.get() if METHOD.get() == "GET" else "/_hmc/"
    now = iconset.of(user)
    items = "".join(f'<button role="menuitemradio" type="submit" name="style" value="{s}" '
                    f'aria-checked="{"true" if s == now else "false"}">{e(t(f"style.{s}"))}</button>' for s in iconset.STYLES)
    return (f'<form method="post" action="/_hmc/account" class="hmc-menu__style" role="group" aria-label="{e(t("style.title"))}">'
            f'<input type="hidden" name="action" value="style"><input type="hidden" name="back" value="{e(back)}">'
            f'<span aria-hidden="true">{e(t("style.title"))}</span><div>{items}</div></form>')


def style_card(user) -> str:
    """The same choice on the Account page, which a native client opens where it has no bar."""
    now = iconset.of(user)
    rows = "".join(f'<label><input type="radio" name="style" value="{s}"{" checked" if s == now else ""}> '
                   f'{e(t(f"style.{s}"))}</label>' for s in iconset.STYLES)
    return (f'<form method="post" action="/_hmc/account" class="card hmc-form"><h2>{e(t("style.title"))}</h2>'
            f'<input type="hidden" name="action" value="style">'
            f'<fieldset class="hmc-choices"><legend>{e(t("style.icons"))}</legend>{rows}</fieldset>'
            f'<button type="submit">{e(t("form.save"))}</button></form>')


def bar(user, here: str) -> str:
    """ONE bar (HMC#24). HMC used to draw <hm-bar> above its own header, and
    primitives' .app-frame is position:fixed, so the frame was laid over the
    bar: two "HMC" marks, one shifted, and the shifted one scrolled. On HMC's
    own pages this bar is the only chrome; it takes <hm-bar>'s
    view-transition-name so the switch into a mounted app keeps it still."""
    cur = ' aria-current="page"'
    mark = (f'<a class="hmc-mark" href="/_hmc/" aria-label="{e(t("bar.home"))}"{cur if here == "apps" else ""}>'
            f'<img src="{static.url((iconset.file("hmc") if user else None) or "icon.svg")}" alt="" width="28" height="28"></a>')
    if user is None:
        return f'<header class="hmc-bar">{mark}<span class="wordmark">HMC</span></header>'
    initial = (user["display"] or user["handle"] or "?")[:1].upper()
    menu = (f'<details class="hmc-menu"><summary aria-haspopup="menu" '
            f'aria-label="{e(t("bar.account", name=user["display"]))}"><span class="hmc-avatar">{e(initial)}</span></summary>'
            f'<div class="hmc-menu__list" role="menu">'
            f'<p class="hmc-menu__who">{e(user["display"])}<br><code>{e(user["handle"])}</code></p>'
            f'<a role="menuitem" href="/_hmc/routing"{cur if here == "routing" else ""}>{e(t("settings.routing"))}</a>'
            f'<a role="menuitem" href="/_hmc/sync"{cur if here == "sync" else ""}>{e(t("bar.sync"))}</a>'
            f'<a role="menuitem" href="/_hmc/account"{cur if here == "account" else ""}>{e(t("bar.account_item"))}</a>'
            f'<a role="menuitem" href="/_hmc/info"{cur if here == "info" else ""}>{e(t("bar.info"))}</a>'
            f'{style_menu(user)}'
            f'<form method="post" action="/_hmc/logout"><button role="menuitem" type="submit">{e(t("bar.sign_out"))}</button></form>'
            f'</div></details>')
    # ONE status light: two green dots side by side, one for the
    # link and one for attention, read as one thing said twice. An admin's light is the
    # attention light, and hmc.js turns it red when HMC stops answering; anyone else (or an
    # admin whose attention state is unreadable) gets the bare connection light. Either way
    # the link state is only ever written by script (hmkit design/webapp.md §6).
    attn = attention_light(here, handle=user["handle"]) if user["is_admin"] else ""
    light = attn or f'<span class="hmc-light" role="img" aria-label="{e(t("bar.connection"))}"></span>'
    # HMC#298, the same header as the native Home (hmobile#140): mark, content search, the
    # name, the status light, the account. The magnifier is always "search every app";
    # settings search moved into the Settings menu below, so one glyph means one thing.
    find_all = e(t("bar.search"))
    search = (f'<a class="hmc-search-link" href="/_hmc/search" aria-label="{find_all}" '
              f'title="{find_all}"{cur if here == "search" else ""}>{SEARCH_SVG}</a>')
    # The second row: a Settings menu and Upload, two icons. HMC#148 fitted four view words
    # into a 375 px bar beside everything else and still had to drop the magnifier on a
    # phone; a menu is a column and has room for the names (hmkit blocks/ui.md).
    settings_menu = ""
    if user["is_admin"]:
        items = "".join(f'<a href="{h}"{cur if here == k else ""}>{e(t(f"view.{k}"))}</a>' for k, h in VIEWS)
        on = ' data-current' if here in {k for k, _ in VIEWS} else ""
        # the cog opens the settings search itself, cursor in the field,
        # the four views below it, not a menu item that opens a dialog (a second step to the
        # one thing most visits to the cog are for). The search block ships `hidden`: it needs
        # settings-search.js, and without script the panel is the four links as before. The
        # panel is therefore not role="menu" (a searchbox and a results list are not menu items).
        says = "".join(f' data-say-{k}="{e(t(f"search.{k}"))}"' for k in ("empty", "matches", "first", "none", "loading",
                                                                             "unavailable"))
        finder = (f'<div class="hmc-settings-search" data-settings-search hidden{says}>'
                  f'<label class="sr-only" for="settings-search-query">{e(t("bar.find_label"))}</label>'
                  f'<input id="settings-search-query" type="search" placeholder="{e(t("bar.find_placeholder"))}" '
                  'autocomplete="off" spellcheck="false" enterkeyhint="search">'
                  '<p class="hmc-hint" data-settings-search-status role="status" aria-live="polite">'
                  f'{e(t("search.empty"))}</p>'
                  f'<button type="button" data-settings-search-retry hidden>{e(t("bar.find_retry"))}</button>'
                  f'<ul data-settings-search-results aria-label="{e(t("bar.find_results"))}"></ul></div>')
        cog = e(t("bar.settings"))
        settings_menu = (f'<details class="hmc-menu hmc-nav"{on}><summary aria-label="{cog}" '
                         f'title="{cog}">{SETTINGS_SVG}</summary>'
                         f'<div class="hmc-menu__list hmc-menu__list--settings">{finder}'
                         f'<nav class="hmc-menu__views" aria-label="HMC">{items}</nav></div></details>')
    up = e(t("bar.upload"))
    upload = (f'<a class="hmc-tool" href="/_hmc/upload" aria-label="{up}" title="{up}"'
              f'{cur if here == "upload" else ""}>{UPLOAD_SVG}</a>')
    admin_attr = ' data-admin="1"' if user["is_admin"] else ""
    return (f'<header class="hmc-bar"{admin_attr}>{mark}{search}<span class="wordmark">HMC</span>{light}{menu}'
            f'<div class="hmc-bar__tools">{settings_menu}{upload}</div></header>')


def attention_light(here: str = "", state: dict | None = None, handle: str | None = None) -> str:
    """HMC#47: the worst unacknowledged item as a dot, in the bar's right zone; it is also
    the connection light (hmc.js sets data-net="down", which wins over the level). The count beside a red or yellow dot is there so colour is never the only
    signal (the house accent and --danger are neighbours, tokens.css). Admins only: the items are
    administration. Unreadable: no light at all, never a green that was not computed."""
    if state is None:
        state = attention.light(handle)
    if state is None:
        return ""
    level = state["level"]
    n = state["red"] + state["yellow"]
    label = t("attn.label", state=t(f"attn.{level}")) + (t("attn.open", n=n) if n else "")
    count = f'<span class="hmc-attn__n">{n}</span>' if n else ""
    cur = ' aria-current="page"' if here == "attention" else ""
    return (f'<a class="hmc-attn" href="/_hmc/attention" data-level="{level}" aria-label="{e(label)}" '
            f'title="{e(label)}" data-label="{e(label)}"{cur}><span class="hmc-attn__dot"></span>{count}</a>')


def concise(render):
    @wraps(render)
    def wrapped(*args, **kwargs):
        body = render(*args, **kwargs)
        def help_paragraph(match):
            attrs, text = match[1], match[2]
            if 'role=' in attrs or any(x in attrs for x in ('hmc-error', 'hmc-flash')):
                return match[0]
            # Long prose becomes an info note, which hmc.js folds behind the ℹ of the name it
            # explains like every other .hmc-hint (HMC#471). It was a "?"
            # of its own here, so one item showed a ? and an (i).
            prose = not attrs.strip() and len(re.sub('<[^>]+>', '', text)) > 100
            if not prose or re.search(r'<(?:button|input|select)|class="btn', text):
                return match[0]
            return f'<p class="hmc-hint">{text}</p>'
        return re.sub(r'<p([^>]*)>(.*?)</p>', help_paragraph, body, flags=re.S)
    return wrapped


def fold(summary: str, body: str, open_: bool = False, sub: str = "", cls: str = "", node: str = "",
         anchor: str = "") -> str:
    """The kit's fold (hmkit blocks/settings.md): the body sits in .fold-body,
    which carries the padding. Without it every form inside a fold ran into
    the fold's border (HMC#24)."""
    sub_html = f'<span class="fold-sub">{sub}</span>' if sub else ""
    # `open` is a fold waiting on you, or the one a POST just acted on: menuweb reads it to pick
    # the page that answers the POST (menuweb.target).
    shown = " open" if open_ else ""
    # node: the menu id, so menuweb finds the node's fold and draws it as its page
    data = f' data-node="{e(node)}"' if node else ""
    data += f' id="{e(anchor)}"' if anchor else ""
    return (f'<details class="foldsec{" " + cls if cls else ""}"{data}{shown}><summary>{summary}{sub_html}</summary>'
            f'<div class="fold-body">{body}</div></details>')


def part(title: str, body: str, anchor: str = "") -> str:
    """A block of a page under its own heading, open: for what a page shows whole, where a fold
    would only be one more tap."""
    ident = f' id="{e(anchor)}"' if anchor else ""
    return (f'<section class="hmc-part"{ident}><h3 class="hmc-part__title">{title}</h3>'
            f'<div class="fold-body">{body}</div></section>')


def web_fold(parts: dict, extra: str = "") -> str:
    """Web access, its parts under headings; open on a refused edit."""
    body = parts.get("public", "") + parts.get("network", "") + extra
    return fold(e(t("app.web")), body, 'role="alert"' in body)


def scope_ids(body: str, prefix: str) -> str:
    """App panels coexist: each label and described-by must target its own field."""
    ids = re.findall(r'\bid="([^"]+)"', body)
    for ident in sorted(set(ids), key=len, reverse=True):
        unique = e(prefix) + "-" + ident
        body = body.replace(f'id="{ident}"', f'id="{unique}"')
        body = body.replace(f'for="{ident}"', f'for="{unique}"')
        body = body.replace(f'form="{ident}"', f'form="{unique}"')   # an inline field's form (2.10)
        body = re.sub(r'(aria-(?:describedby|labelledby|controls)=")([^"]+)(")',
                      lambda m: m[1] + " ".join(unique if x == ident else x for x in m[2].split()) + m[3], body)
    return body


def lazy_fold(title: str, source: str, fallback: str, key: str = "", sub: str = "", node: str = "",
              anchor: str = "", open_: bool = False) -> str:
    """An app's fold, filled when opened. The link is for a browser without JavaScript;
    hmc.js swaps it for a loading line before the fold can open (HMC#298: the link showed
    for the length of the fetch, then vanished), and offers it again only beside Retry."""
    ident = f' id="app-{e(key)}"' if key else f' id="{e(anchor)}"' if anchor else ""
    state = f' <span class="fold-sub">{e(sub)}</span>' if sub else ""
    ident += f' data-node="{e(node)}"' if node else ""
    ident += " open" if open_ else ""
    return (f'<details class="foldsec hmc-lazy"{ident}><summary>{title}{state}</summary>'
            f'<div class="fold-body" data-panel-src="{e(source)}" data-fallback="{e(fallback)}">'
            f'<a class="hmc-lazy__open" href="{e(fallback)}">{th("apps.open", name=title)}</a></div></details>')


def slot(path: str, title: str, whole: str = "") -> str:
    """Content that takes its time, filled in once the page is there (hmc.js initPanels) from `path`
    with `fragment=1`. No script: a link to it on a page of its own."""
    ask = path + ("&" if "?" in path else "?") + "fragment=1"
    return (f'<div data-panel-src="{e(ask)}" data-fallback="{e(path + whole)}">'
            f'<a class="hmc-lazy__open" href="{e(path + whole)}">{th("apps.open", name=title)}</a></div>')


def network_part(resource: str, row: dict | None, error: str = "", app: str = "") -> str:
    if row is None:
        return part(e(t("net.title")), f'<p class="hmc-error" role="status">{e(error or t("net.none"))}</p>')
    body = (f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else "")
    body += (f'<form method="post" action="/_hmc/system/web-access/{e(resource)}">'
            f'<input type="hidden" name="revision" value="{e(row["revision"])}">'
            '<input type="hidden" name="return_to" value="app">'
            f'<input type="hidden" name="app" value="{e(app or resource)}">'   # the page the fold sits on: bckp's policy is hmbckp's
            f'<div class="field"><label for="net-{e(resource)}">{e(t("net.subnets"))}</label>'
            f'<textarea id="net-{e(resource)}" name="source_ranges" rows="5" spellcheck="false" '
            f'required title="{e(t("net.subnets_title"))}">'
            f'{e(chr(10).join(row["source_ranges"]))}</textarea></div>'
            f'<button type="submit" class="btn-primary">{e(t("form.save"))}</button></form>')
    return part(e(t("net.title")), body)


def script_words() -> str:
    """The words hmc.js and settings-search.js show, in the request's language, as the
    body's data-say (js.*, and view.* for the settings search's trail). English sends none: each
    script carries its English as the fallback, so an English page is unchanged."""
    if lang() == i18n.FALLBACK:
        return ""
    en, mine = i18n.tables()[i18n.FALLBACK], i18n.tables().get(lang(), {})
    words = {k: mine.get(k) or v for k, v in en.items() if k.startswith(("js.", "view."))}
    return f' data-say="{e(json.dumps(words, ensure_ascii=False, separators=(",", ":")))}"'


def map_caption(home: dict) -> str:
    """homemap.caption in the request's language (the same words hmc.js says as the pin moves)."""
    p = home.get("precision", "none")
    if p == "none":
        return t("js.map_none")
    tip = "" if p == "country" else t("js.map_tip_city") if p == "city" else t("js.map_tip")
    return t("js.map_caption", d=homemap_distance(home["radius_m"]), source=t(f"js.map_from.{p}"), tip=tip)


def homemap_distance(m: float) -> str:
    return f"{m / 1000:.0f} km" if m >= 1000 else f"{m:.0f} m"


_OUTLINE = re.compile(r"<(/?)(h[1-6]|details)\b")


def outline(html: str) -> str:
    """The headings of a page's body numbered by their place, as h2 under the page's h1 and one down
    per level; inside a fold, whose summary is a title too, from h3. A block is drawn on more than
    one page, so its own markup cannot know its level: it only says which of its headings is the
    larger. tests/browser/look_acceptance.py holds every page to it."""
    scopes: list[list[int]] = [[]]
    closing: list[str] = []

    def number(m) -> str:
        end, tag = m[1], m[2]
        if tag == "details":
            if end:
                if len(scopes) > 1:
                    scopes.pop()
            else:
                scopes.append([])
            return m[0]
        if end:
            return "</" + (closing.pop() if closing else tag)
        above, n = scopes[-1], int(tag[1])
        while above and above[-1] >= n:
            above.pop()
        above.append(n)
        closing.append(f"h{min(len(scopes) + len(above), 6)}")
        return "<" + closing[-1]
    return _OUTLINE.sub(number, html)


def layout(title: str, body: str, user=None, back: bool = True, flash: str = "", narrow: bool = False,
           here: str = "", passkey: bool = False, board: bool = False, icon: str = "", top: bool = False,
           live: bool = False, views: str = "") -> str:
    # Back is for SUB-pages, and goes to their parent (hmkit webapp.md: a real
    # href). A top-level view is reached from the bar, so Back there only
    # repeated the mark. `back` is True (to the launcher), False, or a parent href.
    # `top`: a top-level view whose title is translated, so TOP_LEVEL's English cannot match it.
    # `live`: a menu page hmc.js reads again every LIVE_MS while it is idle, so a change shows.
    # `views`: a view switcher (routing_views), on the heading's row.
    # A parent's href is always shown: a node page titled "Upload" is not the top-level Upload.
    if back is True and (top or title in TOP_LEVEL) or back and top:
        back = False
    href = back if isinstance(back, str) else "/_hmc/"
    back_link = f'<p class="hmc-back"><a href="{e(href)}">&larr; {e(t("shell.back"))}</a></p>' if back else ""
    flash_html = f'<p class="hmc-flash" role="status">{e(flash)}</p>' if flash else ""
    return f"""<!doctype html>
<html lang="{lang()}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<meta name="theme-color" content="#1f2937">
<meta name="hmc-version" content="{e(config.VERSION)}">
{'<meta name="hmc-posted" content="1">' if METHOD.get() == "POST" else ""}
{'<meta name="hmc-live" content="1">' if live else ""}
<title>{e(title)} · HMC</title>
<link rel="manifest" href="/_hmc/manifest.webmanifest">
<link rel="icon" href="{static.url('icon.svg')}" type="image/svg+xml">
<link rel="apple-touch-icon" href="{static.url('icon-180.png')}">
<link rel="stylesheet" href="{static.url('tokens.css')}">
<link rel="stylesheet" href="{static.url('primitives.css')}">
<link rel="stylesheet" href="{static.url('hmc.css')}">
<script type="module" src="{static.url('hmc.js')}"></script>
{f'<script type="module" src="{static.url("settings-search.js")}"></script>' if user is not None and user["is_admin"] else ''}
{f'<script type="module" src="{static.url("passkey.js")}"></script>' if passkey else ''}
{f'<link rel="stylesheet" href="{static.url("board.css")}"><script type="module" src="{static.url("board.js")}"></script>' if board else ''}
{f'<link rel="stylesheet" href="{static.url("views.css")}">' if views else ''}
</head>
<body{script_words()}>
<div class="app-frame hmc{' hmc-native' if NATIVE.get() else ''}">
{'' if NATIVE.get() else bar(user, here)}
<main{' class="hmc-narrow"' if narrow else ' class="hmc-launcher"' if here == 'apps' else ''}>
{back_link}
{'<div class="hmc-h1-row">' if views else ''}<h1{' class="sr-only"' if here == 'apps' else ' class="hmc-h1-app"' if icon else ''}>{icon}{e(title)}</h1>{views + '</div>' if views else ''}
{flash_html}
{outline(body)}
</main>
<p class="hmc-update" hidden>{e(t("shell.update"))} <button type="button" class="btn-primary" data-reload>{e(t("shell.reload"))}</button></p>
</div>
</body>
</html>"""


def th(key: str, _quote: bool = True, **markup) -> str:
    """A translated sentence with HTML in it: the catalogue's text escaped, then each {name}
    filled with markup the caller already escaped (a name in <strong>). _quote=False where the
    English was written raw with an apostrophe, so it stays byte-identical."""
    return escape(t(key), quote=_quote).format(**markup)


def field(label: str, name: str, value: str = "", kind: str = "text", id_: str = "", hint: str = "",
          reveal: bool = False, status: bool = False, **attrs) -> str:
    """hint: a line under the control in normal case. The kit sets a field label
    in capitals, so a rule about case written INTO the label was shown as its
    opposite: "Id (lowercase, e.g. grafana)" read "ID (LOWERCASE, E.G. GRAFANA)"
    (HMC#32). Anything whose letters matter goes in the hint.
    reveal: a passphrase shown only while its eye button is held (HMC#300, as native
    hmobile#146). The button ships hidden and hmc.js unhides it, so without JavaScript
    there is no control that does nothing; the field stays type=password for autofill.
    status: the hint is the field's state (waiting, refused), not an info note, so hmc.js
    leaves it in view instead of folding it behind the field's info button (HMC#471)."""
    fid = e(id_ or f"f-{name}")
    extra = " ".join(f'{k.replace("_", "-")}="{e(v)}"' for k, v in attrs.items())
    described = ""
    if hint:
        extra += f' aria-describedby="{fid}-hint"'
        described = f'<p class="hmc-hint" id="{fid}-hint"{" data-status" if status else ""}>{e(hint)}</p>'
    control = f'<input id="{fid}" name="{e(name)}" type="{kind}" value="{e(value)}" {extra}>'
    if reveal:
        control = (f'<div class="hmc-reveal-wrap">{control}<button type="button" class="hmc-reveal" '
                   f'data-reveal="{fid}" aria-controls="{fid}" aria-pressed="false" '
                   f'aria-label="Hold to show passphrase" hidden>{SHOW_SVG}</button></div>')
    return f'<div class="field"><label for="{fid}">{e(label)}</label>{control}{described}</div>'


def select_field(label: str, name: str, opts: list, current: str, fid: str, title: str = "") -> str:
    """A dropdown in the kit's field shape; `opts` is (value, label) pairs. `title` as field()'s."""
    fid = e(fid)
    tip = (f' title="{e(title)}"' if label else f' aria-label="{e(title)}"') if title else ""
    o = "".join(f'<option value="{e(v)}"{" selected" if v == current else ""}>{e(t)}</option>' for v, t in opts)
    lab = f'<label for="{fid}">{e(label)}</label>' if label else ""
    return f'<div class="field">{lab}<select id="{fid}" name="{e(name)}"{tip}>{o}</select></div>'


def demo_login(people, password: str, next_reset) -> str:
    names = " / ".join(f"<code>{e(h)}</code>" for h, _ in people)
    when = f'<p class="hmc-hint">{e(t("demo.next", when=_when(next_reset)))}</p>' if next_reset else ""
    return (f'<div class="hmc-flash"><p>{th("demo.login", names=names, password=f"<code>{e(password)}</code>")}</p>{when}</div>')


def login(error: str = "", next_: str = "/_hmc/", handle: str = "", passkey_rp: str = "", note: str = "") -> str:
    """passkey_rp: the RP ID when passkeys are offered here (passkeys.offered), else ''. The button
    is hidden until passkey.js finds a secure context, WebAuthn and a host the RP ID covers: a
    control that cannot work is absent, not greyed (hmkit blocks/accounts.md)."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    pk = (f"""
<div class="hmc-passkey" data-passkey-login data-rp="{e(passkey_rp)}" hidden>
<button type="button" class="btn-quiet" data-passkey-go>{e(t("login.passkey"))}</button>
<p class="hmc-error" role="alert" data-passkey-error hidden></p>
</div>""" if passkey_rp else "")
    return layout(t("login.title"), f"""{note}{err}
<form method="post" action="/_hmc/login" class="card hmc-form">
{field(t("login.user"), "user", handle, autocomplete="username", autocapitalize="none", spellcheck="false", required="required")}
{field(t("pol.passphrase"), "passphrase", "", "password", reveal=True, autocomplete="current-password", required="required")}
<input type="hidden" name="next" value="{e(next_)}">
<button class="btn-primary" type="submit">{e(t("login.title"))}</button>
</form>{pk}
<p class="hmc-hint">{th("login.locked_out", link='<a href="/_hmc/recover">', end="</a>")}</p>""", back=False, narrow=True,
                  passkey=bool(passkey_rp))


def setup(suggestion: str, error: str = "", handle: str = "", display: str = "",
          code: bool = False, demo: bool = False) -> str:
    """demo: only the administrator's passphrase is asked (demo.py). code: the installer left a setup code (accounts.setup_code_required), so it is asked
    first. Never echoed back into the form: a wrong one is typed again."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    code_field = field(t("setup.code"), "code", "", autocomplete="off", autocapitalize="none",
                       spellcheck="false", required="required",
                       hint=t("setup.code_hint")) if code else ""
    who = "" if demo else f"""{field(t("login.user"), "handle", handle, autocomplete="username", autocapitalize="none", spellcheck="false", required="required")}
{field(t("setup.display"), "display", display)}
"""
    moving = "" if demo else f"""<p class="hmc-hint">{th("setup.moving", link='<a href="/_hmc/setup/restore">', end="</a>")}</p>"""
    return layout(t("setup.hmc_title"), f"""<p>{e(t("demo.setup_lead") if demo else t("setup.lead"))}</p>{err}
<form method="post" action="/_hmc/setup" class="card hmc-form">
{code_field}
{who}{field(t("setup.passphrase"), "passphrase", suggestion, "text", autocomplete="new-password", required="required")}
<p class="hmc-hint">{e(t("setup.suggested"))}</p>
<button class="btn-primary" type="submit">{e(t("setup.create"))}</button>
</form>
{moving}""", back=False, narrow=True)


def restore_form(snaps: list[dict], error: str = "", code: bool = False, key_here: bool = False) -> str:
    """Before the first admin (HMC#34, docs/architecture.md). snaps: restore.offered()."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    code_field = field(t("setup.code"), "code", "", autocomplete="off", autocapitalize="none",
                       spellcheck="false", required="required",
                       hint=t("setup.code_hint")) if code else ""
    found = "".join(
        f'<label><input type="radio" name="snapshot" value="{e(x["name"])}"{" checked" if i == 0 else ""}>'
        f' {e(x["name"])} <span class="hmc-hint">{x["size"] // 1024} KB</span></label>'
        for i, x in enumerate(snaps))
    none = (f'<p class="hmc-hint" data-status>{th("restore.none", False, b="<code>backups/</code>", k="<code>keys/</code>")}</p>'
            if not snaps else "")
    # Absent, not disabled, where this HMC has no key to seal under (onboarding.md §1c).
    key_field = field(t("restore.key"), "secrets_key", "", "password", autocomplete="off",
                      hint=t("restore.key_hint")) if key_here else (
        f'<p class="hmc-hint" data-status>{e(t("restore.no_key"))}</p>')
    return layout(t("restore.title"), f"""<p>{e(t("restore.lead"))}</p>{err}
<form method="post" action="/_hmc/setup/restore" enctype="multipart/form-data" class="card hmc-form">
{code_field}
<fieldset class="hmc-choices"><legend>{e(t("restore.in_folder"))}</legend>{found}{none}</fieldset>
<fieldset class="hmc-choices"><legend>{e(t("restore.upload"))}</legend>
<input type="file" name="file" accept=".sqlite,application/vnd.sqlite3,application/x-sqlite3" aria-label="{e(t("restore.file"))}">
<p class="hmc-hint">{th("restore.file_hint", name="<code>hmc-20261007.sqlite</code>")}</p></fieldset>
{key_field}
<button class="btn-primary" type="submit">{e(t("restore.button"))}</button>
</form>
<p><a href="/_hmc/setup">{e(t("restore.fresh"))}</a></p>""", back=False, narrow=True)


def restore_done(r: dict) -> str:
    """r: restore.restore()'s result."""
    secrets = ("" if not r["secrets_sealed"] else
               f'<li>{e(t("restore.secrets", opened=r["secrets_opened"], sealed=r["secrets_sealed"]))} '
               + (e(t("restore.secrets_rest")) + "</li>"
                  if r["secrets_opened"] < r["secrets_sealed"] else "</li>"))
    lost = r.get("untrusted") or []
    keys = ("" if not lost else
            f'<p class="hmc-error">{th("restore.lost", False, apps=e(", ".join(lost)), k="<code>keys/</code>")}</p>')
    return layout(t("restore.done_title"), f"""<p>{e(t("restore.done"))}</p>
<ul><li>{e(t("restore.admins", names=", ".join(r["admins"])))}</li>
<li>{e(t("restore.counts", people=r["people"], apps=r["apps"]))}</li>{secrets}</ul>{keys}
<p>{escape(t("restore.next"), quote=False)}</p>
<p><a class="btn btn-primary" href="/_hmc/login">{e(t("login.title"))}</a></p>""", back=False, narrow=True)


def recovery_shown(code: str, then: str, then_label: str, title: str = "",
                   lead: str = "") -> str:
    """The one time a recovery code is on a screen (onboarding.md §4: in something that stays,
    selectable, with a Copy that falls back to selecting on a plain-http origin)."""
    return layout(title or t("rec.title"), f"""{lead}<p>{th("rec.shown", once=f"<strong>{e(t('rec.shown_once'))}</strong>", path="<code>/root/hmc-secrets-key.backup</code>")}</p>
{copy_block(code)}
<p class="hmc-hint">{th("rec.shown_hint", path="<code>/_hmc/recover</code>")}</p>
<p><a class="btn btn-primary" href="{e(then)}">{e(then_label)}</a></p>""", back=False, narrow=True)


SETUP_TITLES = {"policy": "Host policy passphrase", "household": "Household", "location": "Location", "alarm": "Alarm chat",
                "ai": "AI key", "sizing": "AI sizing", "apps": "Apps", "modules": "Modules",
                "declarations": "Declarations"}


def setup_title(step: str) -> str:
    """SETUP_TITLES[step] in the request's language; SETUP_TITLES keeps its English for the API."""
    return t(f"setup.t.{step}") if step in SETUP_TITLES else step


def setup_step(user, step: str, body: str, error: str = "", n: int = 0, total: int = 0) -> str:
    """One signed-in page of the first-setup flow: the question, its form, and Skip. Skip
    writes nothing (a skipped page keeps the default) and moves on; every page is also a
    fold under Settings or System."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    skip = (f'<form method="post" action="/_hmc/setup/{e(step)}/skip" class="hmc-form">'
            f'<button class="btn-quiet" type="submit">{e(t("setup.skip"))}</button></form>')
    return layout(setup_title(step), f"""<p class="hmc-hint" data-status>{e(t("setup.page", n=n, total=total))}</p>{err}
{body}{skip}""", user, back=False, narrow=True)


def setup_policy_body(passphrase_set: bool | None, agent_error: str, suggestion: str) -> str:
    if passphrase_set is None:
        return f'<p class="hmc-error" role="alert">{e(t("setup.pol_down", why=agent_error))}</p>'
    return f"""<p>{e(t("setup.pol_lead"))}</p>
<form method="post" action="/_hmc/setup/policy" class="card hmc-form">
{field(t("setup.pol_field"), "passphrase", suggestion, "text", autocomplete="new-password", required="required", hint=t("setup.pol_hint"))}
<button class="btn-primary" type="submit">{e(t("setup.pol_set"))}</button>
</form>"""


def setup_household_body(current: dict) -> str:
    """current: {ref_id: value} already set. A select preselects from the browser (hmc.js
    data-detect) while its ref is unset."""
    sels = ""
    for rid in ("hm/language", "hm/timezone"):
        meta = CATALOG_META[rid]
        fname, flabel = meta["field"]
        cur = current.get(rid, "")
        default = cur or ("auto" if rid == "hm/theme" else "")
        blank = "" if default else f'<option value="" selected>{e(t("set.opt.unset"))}</option>'
        opts = blank + "".join(f'<option value="{e(c)}"{" selected" if c == default else ""}>{e(name)}</option>'
                               for c, name in meta["choices"])
        detect = f' data-detect="{e(meta["detect"])}"' if meta.get("detect") and not cur else ""
        name = rid.split("/")[1]
        sels += (f'<div class="field"><label for="hh-{name}">{e(t(f"setup.hh.{name}"))}</label>'
                 f'<select id="hh-{name}" name="{name}"{detect}>{opts}</select></div>')
    return f"""<p>{e(t("setup.hh_lead"))}</p>
<form method="post" action="/_hmc/setup/household" class="card hmc-form">
{sels}
<button class="btn-primary" type="submit">{e(t("form.save"))}</button>
</form>"""


def setup_location_body(values: dict, tz: str, error: str = "") -> str:
    """The setup flow's Location page (docs/architecture.md): where the household is, as
    precisely as it wants. Every app that declares a home setting is told this point."""
    return f"""<p>{e(t("setup.loc_lead"))}</p>
<div class="card">{location_form(values, tz, False, error, action="/_hmc/setup/location", price=False)}</div>"""


def setup_alarm_body(chat: str) -> str:
    return f"""<p>{e(t("setup.alarm_lead"))}</p>
<form method="post" action="/_hmc/setup/alarm" class="card hmc-form">
{field(t("alarm.token"), "token", "", "password", id_="setup-token", autocomplete="off", required="required", hint=t("setup.write_only"))}
{field(t("alarm.chat"), "chat", chat, id_="setup-chat", autocomplete="off", autocapitalize="off", required="required", hint=t("setup.chat_hint"))}
<button class="btn-primary" type="submit">{e(t("cf.save"))}</button>
</form>"""


def setup_ai_body(has_key: bool) -> str:
    link = '<a href="/_hmc/settings/models">'
    note = (f'<p class="hmc-hint" data-status>{th("setup.ai_has", link=link, end="</a>")}</p>' if has_key else "")
    return f"""<p>{e(t("setup.ai_lead"))}</p>{note}
<form method="post" action="/_hmc/setup/ai" class="card hmc-form">
{field(t("ref.openai_key"), "secret", "", "password", id_="setup-ai", autocomplete="off", required="required", hint=t("setup.ai_hint"))}
<button class="btn-primary" type="submit">{e(t("form.save"))}</button>
</form>"""


def setup_declarations_body(text: str, changes, error: str) -> str:
    """The setup flow's last page: a consumer repository's declarations (hm's
    `homesrv.declarations.json`, say) planned and applied, as under System › Declarations."""
    return (f'<p>{e(t("setup.decl_lead"))}</p>'
            f'<div class="card">{declarations_body(text, changes, None, error, "/_hmc/setup/declarations")}</div>')


# --- S8b: Models (models.py) ------------------------------------------------

def _gb(n) -> str:
    return f"{n / 1e9:.0f} GB" if n else t("host.unknown_value")


def _model_text(v) -> str:
    if not v:
        return "not set"
    if v["backend"] == "none":
        return "off"
    return f'{v["backend"]} {v["model"]}'


MODEL_TITLES = {
    "text.extract": "Text: structured extraction", "text.label": "Text: labels",
    "text.ask": "Text: questions and answers", "embed.image": "Images: search vectors", "embed.text": "Documents: routing vectors",
    "ocr": "Images: text recognition (OCR)", "vision.describe": "Images: descriptions",
    "vision.extract": "Images: structured extraction",
}

# modelcat's fixed words (a row's privacy and key, a cost's reason) by their English; mdl.w.*.
_CAT_WORDS = {"not measured": "not_measured", "not set": "not_set", "no price": "no_price",
              "not priced for this function": "unpriced", "not offered": "not_offered", "no key": "no_key",
              "cloud, key held": "key_held", "off": "off", "on this host": "this_host"}


def cat_say(word: str) -> str:
    """A modelcat word in the request's language; a sum, a name or a sentence with figures in it
    stays as modelcat wrote it, as the API returns it."""
    if word in _CAT_WORDS:
        return t(f"mdl.w.{_CAT_WORDS[word]}")
    unit = re.fullmatch(r"(\S+) per 1M tokens", word or "")
    return t("mdl.w.unit", cur=unit[1]) if unit else word


def title_say(p: str) -> str:
    """MODEL_TITLES[p] in the request's language; MODEL_TITLES keeps its English for the menu,
    the review page and the apps' handover."""
    return t(f"mdl.fn.{p}") if p in MODEL_TITLES else p


def review_block(r: dict) -> str:
    """Review the catalogue (docs/architecture.md): the button, the last run, a waiting
    proposal, and the schedule as a checkbox and a dropdown."""
    last = r.get("last")
    # The status is written into the hint unescaped, as it always was: only the failure's own
    # reason is the job's text.
    if not r["key"]:
        status = t("mdl.rv.needs_key")
    elif last and last["state"] == "queued":
        status = t("job.waiting") + "."
    elif last and last["state"] == "running":
        status = t("mdl.rv.running")
    elif last and last["state"] == "failed":
        status = t("mdl.rv.failed", why=last["error"] or t("mdl.rv.no_reason"))
    elif last:
        status = t("mdl.rv.last", date=time.strftime("%Y-%m-%d", time.localtime(last["created"])))
    else:
        status = t("mdl.rv.never")
    if r["next"]:
        status += " " + e(t("mdl.rv.next", at=_when(r["next"])))
    if r["pending"]:
        status += " " + th("mdl.rv.pending", n=r["pending"], link='<a href="/_hmc/admin/tasks/modelreview">',
                           end="</a>")
    every = "".join(f'<option value="{v}"{" selected" if v == r["every"] else ""}>{e(t(f"set.opt.{v}"))}</option>'
                    for v in ("weekly", "monthly", "quarterly"))
    return (f'<p><a class="btn" href="/_hmc/admin/tasks/modelreview">{e(t("mdl.rv.button"))}</a></p>'
            f'<p class="hmc-hint">{th("mdl.rv.hint", who=e(r["reviewer"]))} {status}</p>'
            '<form method="post" action="/_hmc/admin/models/review-schedule" class="hmc-form">'
            f'<label class="hmc-check"><input type="checkbox" role="switch" name="auto" value="on"'
            f'{" checked" if r["auto"] == "on" else ""}> {e(t("mdl.rv.schedule"))}</label>'
            f'<div class="field"><label for="mr-every">{e(t("mdl.rv.every"))}</label><select id="mr-every" name="every">{every}</select>'
            f'<p class="hmc-hint">{e(t("set.ai.review_every.hint"))}</p></div>'
            f'<button class="btn-primary" type="submit">{e(t("mdl.rv.save"))}</button></form>')


def _model_page(r: dict, cur: str, error: str, typed: dict) -> tuple[str, bool]:
    """One catalogue model as a page of its own (its facts and, for a cloud model, the price form),
    opened from its row of the Catalogue table. Returns (html, holds the refused form)."""
    from . import modelcat
    form, mine = "", False
    facts = [(t("mdl.backend"), e(r["backend"])), (t("mdl.privacy"), e(cat_say(r["privacy"])) + (f" ({e(cat_say(r['key']))})" if r["key"] else ""))]
    for p in r["purposes"]:
        facts.append((title_say(p), th("mdl.capability", what=e(r["capability"][p])) + '<br>'
                                    + th("mdl.cost_line", cost=e(cat_say(modelcat.cost_text(r["cost"][p], cur))))))
    m = r["model"]
    pid = re.sub(r"[^A-Za-z0-9]+", "-", f'{r["backend"]}-{m}')
    if r["cloud"]:
        ok = r["price_currency"] == cur and r["price_in"] is not None
        note = (th("mdl.price_asof", pin=f'{r["price_in"]:g}', pout=f'{r["price_out"]:g}', unit=e(cat_say(r["price_unit"])),
                   date=e(r["price_as_of"]))
                + (e(t("mdl.seeded_paren")) if r["price_as_of"] == modelcat.SEEDED else "")
                if r["price_in"] is not None else e(t("mdl.no_price")))
        if r["price_in"] is not None and not ok:
            note += th("mdl.priced_in", was=e(r["price_currency"] or t("mdl.no_currency")), cur=e(cur))
        facts.append((t("mdl.price"), note))
        d = {k: typed.get(f"{k}:{m}", dflt) for k, dflt in (
            ("in", f'{r["price_in"]:g}' if ok else ""), ("out", f'{r["price_out"]:g}' if ok else ""),
            ("asof", r["price_as_of"] if ok else ""))}
        # One form per model: a model is a page of its own, so a shared Save below the table
        # would not be on it.
        mine = any(k.endswith(f":{m}") for k in typed)
        err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error and mine else ""
        form = (err + '<form method="post" action="/_hmc/admin/models/prices" class="hmc-form">'
                + field(t("mdl.in_price", cur=cur), f"in:{m}", d["in"], id_=f"mc-{pid}-in", inputmode="decimal", autocomplete="off")
                + field(t("mdl.out_price", cur=cur), f"out:{m}", d["out"], id_=f"mc-{pid}-out", inputmode="decimal", autocomplete="off")
                + field(t("set.ai.kwh_price_as_of"), f"asof:{m}", d["asof"], id_=f"mc-{pid}-asof", placeholder="YYYY-MM-DD", autocomplete="off",
                        hint=t("mdl.asof_hint"))
                + f'<button class="btn-primary" type="submit">{e(t("mdl.save_price"))}</button></form>')
    else:
        when = th("mdl.measured", date=e(r["cost_measured_at"])) if r["cost_measured_at"] else ""
        # 1.50 (HMC#364): an app that runs the model now times it on Measure; until then it reads so.
        inside = "" if r["backend"] == "ollama" else e(t("mdl.inside"))
        facts.append((t("mdl.speed"), th("mdl.s_per_job", n=f'{r["s_per_job"]:g}') + when if r["s_per_job"]
                      else e(t("mdl.unmeasured")) + inside))
        facts.append((t("mdl.power"), f'{r["watts"]:g} W ({e(r["watts_source"] or t("host.unknown_value"))}){when}' if r["watts"]
                      else e(t("mdl.not_measured")) + inside))
    # The page is `<Models>/mc-<id>`, reached from the table's row (menuweb draws a `data-page`
    # fold as its own page and leaves it out of the Models page, docs/architecture.md 2).
    html = (f'<details class="foldsec" data-page="mc-{pid}" id="mc-{pid}"{" open" if mine else ""}><summary>{e(m)}</summary>'
            f'<div class="fold-body">{_facts(facts)}{form}</div></details>')
    return html, mine


CATALOGUE_SORTS = (("", "Catalogue order"), ("price", "Price"), ("cost", "Cost per 1000 jobs"))


def catalogue_filter(view: dict, decl: dict, flt: dict | None) -> list[dict]:
    """The catalogue rows a filter keeps, in its sort (docs/architecture.md 2). flt: `where`
    (local, cloud or a backend), `purpose`, `app` (rows serving a function that app declares),
    `sort` (price, cost). A row with no figure to sort by goes last, in catalogue order."""
    from . import models
    flt = flt or {}
    where, purpose, app_, sort = (flt.get(k, "") for k in ("where", "purpose", "app", "sort"))
    rows = view["rows"]
    if where == "local":
        rows = [r for r in rows if not r["cloud"]]
    elif where == "cloud":
        rows = [r for r in rows if r["cloud"]]
    elif where:
        rows = [r for r in rows if r["backend"] == where]
    if purpose in models.PURPOSES:
        rows = [r for r in rows if purpose in r["purposes"]]
    if app_:
        wants = {p for p, apps in decl.items() if app_ in (apps or [])}
        rows = [r for r in rows if wants & set(r["purposes"])]

    def cost(r: dict) -> float | None:
        ps = [purpose] if purpose in r["purposes"] else r["purposes"]
        got = [r["cost"][p][0] for p in ps if r["cost"].get(p, (None,))[0] is not None]
        return min(got) if got else None

    def price(r: dict) -> tuple | None:
        if r["cloud"]:      # per 1M tokens, input plus output; local models (electricity) first
            return None if r["price_in"] is None or r["price_out"] is None else (1, r["price_in"] + r["price_out"])
        c = cost(r)
        return None if c is None else (0, c)

    key = {"price": price, "cost": cost}.get(sort)
    if key:
        rows = sorted(rows, key=lambda r: (key(r) is None, key(r) or 0))
    return rows


def _catalogue_filters(view: dict, decl: dict, flt: dict, shown: int) -> str:
    """The filter and sort bar: a GET form, so a filtered view is a link and works without scripts.
    The form's address is the Models page, so the filtered view is that page again."""
    from . import models
    backends = sorted({r["backend"] for r in view["rows"]})
    where = [("", t("mdl.f.anywhere")), ("local", t("mdl.f.local")), ("cloud", t("mdl.f.cloud"))] + [(b, b) for b in backends]
    fns = [("", t("mdl.f.any_fn"))] + [(p, title_say(p)) for p in models.PURPOSES]
    apps = [("", t("mdl.f.any_app"))] + [(a, a) for a in sorted({a for v in decl.values() for a in v or []})]
    on = any(flt.get(k) for k in ("where", "purpose", "app"))
    total = len(view["rows"])
    count = e(t("mdl.f.n_of", n=shown, total=total)) if on else e(t("mdl.f.n", total=total))
    clear = f' <a class="btn" href="/_hmc/settings/models#mc-filter">{e(t("mdl.f.all"))}</a>' if on or flt.get("sort") else ""
    sorts = [("", t("mdl.f.order")), ("price", t("mdl.price")), ("cost", t("mdl.cost"))]
    return (f'<form method="get" action="/_hmc/settings/models#mc-filter" id="mc-filter" class="hmc-mc-filter">'
            + select_field(t("mdl.f.where"), "where", where, flt.get("where", ""), "mc-where")
            + select_field(t("mdl.f.function"), "purpose", fns, flt.get("purpose", ""), "mc-purpose")
            + select_field(t("mdl.f.app"), "app", apps, flt.get("app", ""), "mc-app")
            + select_field(t("mdl.f.sort"), "sort", sorts, flt.get("sort", ""), "mc-sort")
            + f'<p class="hmc-mc-filter__go"><button class="btn" type="submit">{e(t("mdl.f.show"))}</button>{clear}'
            + f' <span class="hmc-muted">{count}</span></p></form>')


def feed_block(feed: dict) -> str:
    """The model feed (HMC#512): its URL, the version last applied, when it was fetched, and a
    failed fetch in words. feed: {"url", "state": modelfeed.state()}."""
    st = feed.get("state") or {}
    if not feed.get("url"):
        status = e(t("mdl.feed.off"))
    elif not st.get("fetched"):
        status = e(t("mdl.feed.not_yet"))
    else:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(st["fetched"]))
        status = (th("mdl.feed.version", when=when, version=e(st["version"])) if st.get("version")
                  else th("mdl.feed.fetched", when=when))
        if st.get("error"):
            status += " " + th("mdl.feed.failed", why=e(st["error"]))
        elif st.get("changed"):
            status += " " + th("mdl.feed.changed", what=e("; ".join(st["changed"])))
    return (f'<h4 id="mc-feed">{e(t("set.ai.model_feed"))}</h4>'
            f'<p class="hmc-hint">{e(t("mdl.feed.hint"))} {status}</p>'
            '<form method="post" action="/_hmc/admin/models/feed" class="hmc-form">'
            + field(t("mdl.feed.url"), "url", feed.get("url", ""), id_="mc-feed-url", autocomplete="off", spellcheck="false",
                    hint=t("mdl.feed.url_hint"))
            + f'<button class="btn" type="submit">{e(t("mdl.feed.save"))}</button></form>')


def shutdowns_block(rows: list[dict], choices: dict, error: str = "", typed: str = "", feed: dict | None = None) -> str:
    """Model shutdowns (HMC#491): the models with an end date, each with its replacement, and the
    form a provider's notice is pasted into. rows: retire.retiring(); choices: {(backend, model): [names]}.
    feed: the model feed's URL and state (HMC#512), drawn below the notice form."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    body = ""
    for m in rows:
        opts = [("", t("mod.none"))] + [(n, n) for n in choices.get((m["backend"], m["model"]), [])]
        pid = re.sub(r"[^A-Za-z0-9]+", "-", f'sd-{m["backend"]}-{m["model"]}')
        body += (f'<tr><th scope="row" class="hmc-mx__file">{e(m["model"])}<br><span class="hmc-muted">'
                 f'{e("; ".join(m["users"]) or t("mdl.not_used"))}</span></th><td colspan="2">'
                 '<form method="post" action="/_hmc/admin/models/shutdowns" class="hmc-form">'
                 f'<input type="hidden" name="backend" value="{e(m["backend"])}">'
                 f'<input type="hidden" name="model" value="{e(m["model"])}">'
                 + field(t("mdl.sd.on"), "retires_on", m["retires_on"], kind="date", id_=f"{pid}-on",
                         hint=t("mdl.sd.on_hint"))
                 + select_field(t("mdl.sd.replacement"), "replacement", opts, m["replacement"], f"{pid}-rep")
                 + f'<button class="btn" type="submit" aria-label="{e(t("mdl.save_named", name=m["model"]))}">{e(t("form.save"))}</button></form></td></tr>')
    table = ('<div class="hmc-mx__wrap"><table class="hmc-mx hmc-mx--ai"><thead><tr>'
             f'<th scope="col" class="hmc-mx__file">{e(t("mdl.model"))}</th><th scope="col" colspan="2">{e(t("mdl.sd.date_rep"))}</th>'
             f'</tr></thead><tbody>{body}</tbody></table></div>') if rows else ""
    return (f'<div class="subsec" id="mc-shutdowns"><h3>{e(t("mdl.sd.title"))}</h3>'
            f'<p class="hmc-hint">{th("mdl.sd.hint", False)}</p>'
            + err + table
            + '<form method="post" action="/_hmc/admin/models/shutdowns/notice" class="hmc-form">'
            + f'<div class="field"><label for="mc-notice">{e(t("mdl.sd.notice"))}</label>'
            f'<textarea id="mc-notice" name="notice" rows="5" spellcheck="false">{e(typed)}</textarea></div>'
            + f'<button class="btn-primary" type="submit">{e(t("mdl.sd.read"))}</button></form>'
            + (feed_block(feed) if feed is not None else "") + '</div>')


def _catalogue_add(typed: dict, error: str) -> str:
    """Add a model (docs/architecture.md 4), with the concept of where models come from."""
    from . import modelcat
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    be = typed.get("backend", "ollama")
    ticks = "".join(
        f'<label class="hmc-check"><input type="checkbox" name="purpose" value="{p}"'
        f'{" checked" if p in typed.get("purpose", []) else ""}> {e(title_say(p))}</label>'
        for p in modelcat.ADD_FUNCTIONS)
    return (f'<div class="subsec" id="mc-add"><h3>{e(t("mdl.add.title"))}</h3>'
            f'<p class="hmc-hint">{e(t("mdl.add.hint"))}</p>'
            + err + '<form method="post" action="/_hmc/admin/models/add" class="hmc-form">'
            + select_field(t("mdl.add.runs_on"), "backend", [("ollama", t("mdl.add.ollama")), ("openai", t("mdl.add.openai"))], be, "mc-add-backend")
            + field(t("mdl.model"), "model", typed.get("model", ""), id_="mc-add-model", autocomplete="off",
                    spellcheck="false", hint=t("mdl.add.model_hint"))
            + f'<fieldset class="hmc-choices"><legend>{e(t("mdl.add.functions"))}</legend>{ticks}</fieldset>'
            + field(t("mdl.add.in"), "price_in", typed.get("price_in", ""), id_="mc-add-in",
                    inputmode="decimal", autocomplete="off", hint=t("mdl.add.in_hint"))
            + field(t("mdl.add.out"), "price_out", typed.get("price_out", ""), id_="mc-add-out",
                    inputmode="decimal", autocomplete="off")
            + f'<button class="btn-primary" type="submit">{e(t("mdl.add.button"))}</button></form></div>')


def _new_models(st: dict) -> str:
    """Check for new models (modelnew.py): the button, and what the last check found."""
    status = ""
    if st.get("checked"):
        status = th("mdl.new.last", when=time.strftime("%Y-%m-%d %H:%M", time.localtime(st["checked"])),
                    what=e(", ".join(st.get("added") or []) or t("mdl.new.nothing")))
        if st.get("failed"):
            status += " " + e(t("mdl.new.failed", who=", ".join(st["failed"])))
    return ('<form method="post" action="/_hmc/admin/models/new" class="hmc-form">'
            f'<button class="btn" type="submit">{e(t("mdl.new.button"))}</button>'
            f'<p class="hmc-hint">{e(t("mdl.new.hint"))} {status}</p></form>')


def catalogue_fold(view: dict, rows: dict, decl: dict, own: dict, error: str = "", typed: dict | None = None,
                   review: dict | None = None, flt: dict | None = None, add_typed: dict | None = None,
                   add_error: str = "", remove_error: str = "", shutdowns: str = "", new: dict | None = None) -> str:
    """Catalogue = Overview: models and prices (docs/architecture.md 2:
    one table per question). Every model with its price, cost per 1000 jobs and who uses it now;
    its name opens its page (facts, price form). The basis, Measure and Review sit under it.
    view: modelcat.view(); rows: models.current(); decl: models.declared(); own: models.overrides();
    typed: the refused price form; review: web._review_state(); new: modelnew.state(), the last check for new models."""
    from . import models, modelcat
    typed = typed or {}
    cur = view["currency"]

    users: dict[tuple, list[str]] = {}
    for p in models.PURPOSES:
        for a in decl.get(p) or []:
            o = own.get((a, p))
            v = o["value"] if o else rows[p]["value"]
            if v and v["backend"] != "none":
                users.setdefault((v["backend"], v["model"]), []).append(f"{a}: {_short(p)}")
    defaults: dict[tuple, list[str]] = {}
    for p in models.PURPOSES:
        v = rows[p]["value"]
        if v and v["backend"] != "none":
            defaults.setdefault((v["backend"], v["model"]), []).append(_short(p))
    flt = flt or {}
    body, pages_, placed, nokey = "", "", False, 0
    for r in view["rows"]:      # every model's page, whatever the filter shows
        page, mine = _model_page(r, cur, error, typed)
        pages_ += page
        placed |= mine
    shown = catalogue_filter(view, decl, flt)
    for r in shown:
        k = (r["backend"], r["model"])
        nokey += bool(r["key"])
        if r["cloud"]:
            price = (th("mdl.price_pair", pin=f'{r["price_in"]:g}', pout=f'{r["price_out"]:g}', unit=e(cat_say(r["price_unit"])))
                     + (f'<br><span class="hmc-muted">{th("mdl.as_of", date=e(r["price_as_of"]))}'
                        + (e(t("mdl.seeded_comma")) if r["price_as_of"] == modelcat.SEEDED else "") + "</span>")
                     if r["price_in"] is not None else e(t("mdl.no_price")))
        else:
            price = (th("mdl.s_per_job", n=f'{r["s_per_job"]:g}') + f', {r["watts"]:g} W' if r["s_per_job"] and r["watts"]
                     else f'<span class="hmc-muted">{e(t("mdl.electricity_only"))}</span>')
        costs = "<br>".join(f'{e(_short(p))}: <strong>{e(cat_say(modelcat.overview_cost(r, p, cur)))}</strong>'
                            for p in r["purposes"])
        use = ""
        if k in defaults:
            use += th("mdl.default_for", what=e(", ".join(defaults[k])))
        if k in users:
            use += ("<br>" if use else "") + e(", ".join(users[k]))
        pid = re.sub(r"[^A-Za-z0-9]+", "-", f'{r["backend"]}-{r["model"]}')
        body += (f'<tr><th scope="row" class="hmc-mx__file"><a href="/_hmc/settings/models/mc-{pid}">{e(r["model"])}</a><br>'
                 f'<span class="hmc-muted">{e(cat_say(r["privacy"]))}{", " + e(cat_say(r["key"])) if r["key"] else ""}</span></th>'
                 f'<td>{price}</td><td>{costs}</td><td>{use or f"<span class=hmc-muted>{e(t('mdl.not_used'))}</span>"}</td>'
                 f'<td>{_remove_cell(r, bool(use))}</td></tr>')
    in_use = len(set(users) | set(defaults))
    table = (f'<div class="hmc-mx__wrap"><table class="hmc-mx hmc-mx--ai"><thead><tr>'
             f'<th scope="col" class="hmc-mx__file">{e(t("mdl.model"))}</th><th scope="col">{e(t("mdl.price"))}</th>'
             f'<th scope="col">{e(t("mdl.cost"))}</th><th scope="col">{e(t("mdl.used_for"))}</th>'
             f'<th scope="col"><span class="sr-only">{e(t("mdl.remove"))}</span></th></tr></thead>'
             f'<tbody>{body}</tbody></table></div>')
    tokens = "; ".join(t("mdl.tokens", fn=_short(p), pin=i, pout=o) for p, (i, o) in modelcat.TOKENS.items())
    kwh = (th("mdl.kwh", price=e(view["kwh_price"]), cur=e(cur)) + (th("mdl.kwh_asof", date=e(view["kwh_as_of"])) if view["kwh_as_of"] else "")
           if view["kwh_price"] else e(t("mdl.kwh_unset")))
    note = (f'<p class="hmc-hint">{th("mdl.basis", tokens=e(tokens), kwh=kwh)}</p>')
    measure = (f'<p><a class="btn" href="/_hmc/admin/tasks/benchmark">{e(t("mdl.measure"))}</a></p>'
               f'<p class="hmc-hint">{e(t("mdl.measure_hint"))}</p>')
    err = "" if placed or not error else f'<p class="hmc-error" role="alert">{e(error)}</p>'
    err += f'<p class="hmc-error" role="alert">{e(remove_error)}</p>' if remove_error else ""
    empty = f'<p class="hmc-muted">{e(t("mdl.f.none"))}</p>' if not shown else ""
    body = (_new_models(new or {}) + _catalogue_filters(view, decl, flt, len(shown)) + err + (table if shown else empty) + note
            + shutdowns + _catalogue_add(add_typed or {}, add_error) + measure + (review_block(review) if review else "") + pages_)
    sub = e(t("mdl.cat_sub", n=len(view["rows"]), used=in_use)) + (e(t("mdl.no_key_n", n=nokey)) if nokey else "")
    return fold(e(t("mdl.catalogue")), body, bool(error or typed or add_error or add_typed or remove_error), sub=sub)


def _remove_cell(r: dict, used: bool) -> str:
    """Remove, or why not: a model the household or an app uses is pointed elsewhere first."""
    if used:
        return f'<span class="hmc-muted">{e(t("mdl.in_use"))}</span>'
    return ('<form method="post" action="/_hmc/admin/models/remove" class="hmc-mx__form">'
            f'<input type="hidden" name="backend" value="{e(r["backend"])}">'
            f'<input type="hidden" name="model" value="{e(r["model"])}">'
            f'<button class="btn" type="submit" aria-label="{e(t("mdl.remove_named", name=r["model"]))}">{e(t("mdl.remove"))}</button></form>')


def _cloud_attr(cloud: bool, local_only: bool, chosen: bool) -> str:
    """A cloud model under Local only is shown greyed and cannot be picked;
    hmc.js flips it with the switch. The chosen one stays enabled, so the form still sends it and
    the save says why it is refused instead of losing the value."""
    if not cloud:
        return ""
    return " data-cloud" + (" disabled" if local_only and not chosen else "")


def _model_text(value: dict | None) -> str:
    if not value:
        return t("ref.not_set")
    return t("mdl.off") if value["backend"] == "none" else f'{value["backend"]} {value["model"]}'


# Column heads of the by-purpose table: the function in two short lines, so seven columns fit a
# phone's page before the table scrolls sideways.
MODEL_SHORT = {
    "text.extract": ("Text", "extraction"), "text.label": ("Text", "labels"), "text.ask": ("Text", "Q&A"),
    "embed.image": ("Images", "search"), "embed.text": ("Documents", "routing"), "ocr": ("Images", "OCR"), "vision.describe": ("Images", "captions"),
    "vision.extract": ("Images", "extraction"),
}


def _head(p: str) -> tuple[str, str]:
    """MODEL_SHORT[p] in the request's language (mdl.head.*, mdl.tail.*)."""
    return (t(f"mdl.head.{p}"), t(f"mdl.tail.{p}")) if p in MODEL_SHORT else (p, "")


def _short(p: str) -> str:
    return " ".join(_head(p))


def purpose_grid(view: dict, rows: dict, decl: dict, own: dict, custom: set, unlinked: dict,
                 error: str = "", typed: dict | None = None, recommend: dict | None = None) -> str:
    """By purpose = Overview: apps and functions (docs/architecture.md 2). The household row
    and one per app, each a group of cells, one per function; a cell is the model that row gets, a dropdown of
    the catalogue's models for that function (best measured first), with Local only and what 1000
    jobs cost. An app row has only the functions it declares. One form, one Save at the end. The
    cells wrap to the window: a table of eight functions scrolled sideways or cut the model names.
    rows: models.current(); decl: models.declared(); own: models.overrides(); custom: models.custom();
    unlinked: models.unlinked(); typed: a refused form, with its error;
    recommend: {purpose: (backend, model)} marked "Recommended" (docs/architecture.md 3)."""
    from . import models, modelcat
    typed, recommend = typed or {}, recommend or {}
    cur = view["currency"]
    by_key = {(r["backend"], r["model"]): r for r in view["rows"]}
    cands = {p: sorted((r for r in view["rows"] if p in r["purposes"]), key=lambda r: r["rank"][p])
             for p in models.PURPOSES}
    apps = sorted({a for v in decl.values() for a in v})

    def cost(v: dict | None, p: str) -> str:
        if not v or v["backend"] == "none":
            return ""
        r = by_key.get((v["backend"], v["model"]))
        return cat_say(modelcat.overview_cost(r, p, cur)) if r else t("mdl.not_listed")

    def options(p: str, pick: str, lo: bool, first: str) -> str:
        listed = [(f'{r["backend"]}|{r["model"]}', f'{r["model"]} ({r["backend"]}{", " + cat_say(r["key"]) if r["key"] else ""})'
                   + (t("mdl.rec_suffix") if recommend.get(p) == (r["backend"], r["model"]) else ""), r["cloud"])
                  for r in cands[p]]
        if pick and pick != "none|" and pick not in {k for k, _, _ in listed}:   # set by hand or an older catalogue
            b_, _, m_ = pick.partition("|")
            listed.insert(0, (pick, t("mdl.not_listed_pick", model=m_, backend=b_), b_ in models.CLOUD))
        return first + "".join(
            f'<option value="{e(k)}"{" selected" if k == pick else ""}{_cloud_attr(cloud, lo, k == pick)}>{e(label)}</option>'
            for k, label, cloud in listed) + f'<option value="none|"{" selected" if pick == "none|" else ""}>{e(t("set.opt.off"))}</option>'

    def cell(row: str, p: str, pick: str, lo: bool, first: str, used: dict | None, marks: str) -> str:
        scope = f"{row}:" if row else ""
        pid = f'mg-{"app-" + re.sub(r"[^A-Za-z0-9]+", "-", row) if row else "household"}-{p.replace(".", "-")}'
        rec = recommend.get(p)
        on = bool(rec and used and (used["backend"], used["model"]) == rec)
        chip = f' <span class="chip" data-tone="good">{e(t("mdl.recommended"))}</span>' if on else ""
        if rec and not on and not row:     # where the household would choose it
            chip = f' <span class="hmc-muted">{th("mdl.recommended_is", model=e(rec[1]))}</span>'
        cloud = f' <span class="chip" data-tone="wait">{e(t("mdl.cloud"))}</span>' if used and used["backend"] in models.CLOUD else ""
        c = cost(used, p)
        return (f'<div class="hmc-mg__cell" data-lo-scope><label for="{pid}">{e(_short(p))}</label><select id="{pid}" name="{e(scope + p)}:choice">'
                f'{options(p, pick, lo, first)}</select>'
                f'<label class="hmc-check hmc-mx__lo"><input type="checkbox" role="switch" name="{e(scope + p)}:local_only" value="1" '
                f'data-local-only{" checked" if lo else ""}> {e(t("mdl.local_only"))}</label>'
                f'<span class="hmc-mx__state">' + "<br>".join(x for x in ((cloud + chip + marks).strip(), e(c)) if x)
                + '</span></div>')

    def group_(title: str, cells: str) -> str:
        return f'<fieldset class="hmc-mg"><legend>{e(title)}</legend><div class="hmc-mg__cells">{cells}</div></fieldset>'

    # The household row: every function, each "backend|model" or not set.
    cells = ""
    for p in models.PURPOSES:
        v = rows[p]["value"]
        now = f'{v["backend"]}|{v.get("model") or ""}' if v else ""
        pick = typed.get(f"{p}:choice", now) if typed else now
        lo = (typed.get(f"{p}:local_only") == "1") if typed else rows[p]["local_only"]
        first = "" if pick else f'<option value="" selected>{e(t("ref.not_set"))}</option>'
        marks = f' <span class="hmc-muted">{e(t("mdl.custom"))}</span>' if p in custom else ""
        cells += cell("", p, pick, lo, first, v, marks)
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    groups = group_(t("settings.household"), cells)
    n_own, n_cloud = 0, 0
    for a in apps:
        cells = ""
        for p in models.PURPOSES:
            if a not in (decl.get(p) or []):
                continue
            o, mine = own.get((a, p)), f"{a}:{p}:choice" in typed
            n_own += bool(o)
            now = f'{o["value"]["backend"]}|{o["value"]["model"] or ""}' if o else ""
            pick = typed.get(f"{a}:{p}:choice", now) if mine else now
            lo = ((typed.get(f"{a}:{p}:local_only") == "1") if mine
                  else o["local_only"] if o else rows[p]["local_only"])
            used = (o["value"] if o else rows[p]["value"]) if not mine else (
                {"backend": pick.partition("|")[0], "model": pick.partition("|")[2]} if pick else rows[p]["value"])
            n_cloud += bool(used and used["backend"] in models.CLOUD)
            first = f'<option value=""{" selected" if not pick else ""}>{e(t("mdl.household_default"))}</option>'
            follows = "" if pick else f' <span class="hmc-muted">{e(_model_text(rows[p]["value"]))}</span>'
            marks = follows + (f' <span class="hmc-muted">{e(t("mdl.own"))}</span>' if o else "") + (
                f' <span class="hmc-muted">{e(t("mdl.not_handed"))}</span>' if a in (unlinked.get(p) or []) else "")
            cells += cell(a, p, pick, lo, first, used, marks)
        groups += group_(t("mdl.hmc_row") if a == models.HMC else a, cells)
    waiting = sum(len(v) for v in unlinked.values())
    link = (f'<label class="hmc-check"><input type="checkbox" role="switch" name="link" value="1" checked> '
            f'{e(t("mdl.hand_over", n=waiting))}</label>'
            if waiting else "")
    hint = f'<p class="hmc-hint">{th("mdl.grid_hint", False)}</p>'
    sub = e(t("mdl.n_apps", n=len(apps)) + (t("mdl.n_own", n=n_own) if n_own else "") + (t("mdl.n_cloud", n=n_cloud) if n_cloud else ""))
    form = (f'{err}<form id="mg" method="post" action="/_hmc/admin/models">{groups}{link}{hint}'
            f'<div class="actions"><button class="btn-primary" type="submit">{e(t("form.save"))}</button></div></form>')
    return fold(e(t("mdl.by_purpose")), form, bool(error or typed), sub=sub)


def ladder_fold(view: dict, rows: dict, decl: dict, own: dict, hh: dict, mine: dict, gateway: set,
                error: str = "", typed: dict | None = None) -> str:
    """The ladder (HMC#658, contract 2.20): per function a model reads with, the household's three
    rungs and, under it, each app on the gateway that declares it. Basic is the By purpose cell and
    is shown, not chosen, here; advanced and best are chosen from the catalogue. An app's rung left
    on "Household" follows the household's. One form, one Save.
    rows: models.current(); own: models.overrides(); hh: ladder.household(); mine: ladder.own();
    gateway: the apps that call through HMC; typed: a refused form."""
    from . import ladder, models
    typed = typed or {}
    cands = {p: sorted((r for r in view["rows"] if p in r["purposes"]), key=lambda r: r["rank"][p]) for p in ladder.LADDERED}

    def pick(name: str, p: str, now: dict | None, first: str, label: str) -> str:
        cur = typed.get(name, "" if now is None else f'{now["backend"]}|{now.get("model") or ""}') if typed else \
            ("" if now is None else f'{now["backend"]}|{now.get("model") or ""}')
        listed = [(f'{r["backend"]}|{r["model"]}', f'{r["model"]} ({r["backend"]})') for r in cands[p]]
        if cur and cur != "none|" and cur not in {k for k, _ in listed}:
            listed.insert(0, (cur, cur.replace("|", " ")))
        opts = first + "".join(f'<option value="{e(k)}"{" selected" if k == cur else ""}>{e(v)}</option>' for k, v in listed)
        opts += f'<option value="none|"{" selected" if cur == "none|" else ""}>{e(t("set.opt.off"))}</option>'
        return f'<td><select name="{e(name)}" form="ml" aria-label="{e(label)}">{opts}</select></td>'

    body = ""
    for p in ladder.LADDERED:
        users = [a for a in decl.get(p) or [] if a in gateway]
        if not decl.get(p):
            continue
        base = rows[p]["value"]
        tds = "".join(pick(f"-:{p}:{r}", p, hh[p][r], "" if hh[p][r] is not None else
                           f'<option value="" selected>{e(t("ref.not_set"))}</option>', f"{title_say(p)}, {r}")
                      for r in ladder.UPPER)
        body += (f'<tr><th scope="row">{e(title_say(p))}</th><td>{e(t("settings.household"))}</td>'
                 f'<td>{e(_model_text(base))}</td>{tds}</tr>')
        for a in users:
            o = own.get((a, p))
            b = o["value"] if o else base
            tds = "".join(pick(f"{a}:{p}:{r}", p, mine.get((a, p, r)),
                               f'<option value="">{e(t("mdl.ladder_follow", model=(hh[p][r] or {}).get("model") or t("mdl.off")))}</option>',
                               f"{title_say(p)}, {a}, {r}")
                          for r in ladder.UPPER)
            body += f'<tr><td></td><td>{e(a)}</td><td>{e(_model_text(b))}</td>{tds}</tr>'
    if not body:
        return ""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    head = "".join(f'<th scope="col">{e(k)}</th>' for k in
                   (t("mdl.ladder_fn"), t("mdl.for"), t("mdl.rung_basic"), t("mdl.rung_advanced"), t("mdl.rung_best")))
    table = (f'<div class="hmc-mx__wrap"><table class="hmc-mx hmc-mx--ladder"><thead><tr>{head}</tr></thead>'
             f'<tbody>{body}</tbody></table></div>')
    form = (f'<form id="ml" method="post" action="/_hmc/admin/models/ladder" class="hmc-form">'
            f'<button class="btn-primary" type="submit">{e(t("form.save"))}</button></form>')
    hint = f'<p class="hmc-hint">{e(t("mdl.ladder_hint"))}</p>'
    return fold(e(t("mdl.ladder")), err + hint + table + form, bool(error), anchor="ladder",
                sub=e(t("mdl.ladder_sub", n=len(gateway))))


@concise
def models_fold(tier: str, unlinked: dict, rows: dict, error: str = "", open_: bool = False,
                engine: dict | None = None, missing: list | None = None, catalogue: str = "", grid: str = "",
                has_key: bool = True, custom: set = frozenset()) -> str:
    """The Models fold under Household (docs/architecture.md): the tier, then two tables, one per
    question (docs/architecture.md 2): By purpose (pages.purpose_grid, which model each row
    gets, chosen there) and Catalogue (pages.catalogue_fold, what each model costs). A purpose's
    model is picked from the catalogue, never typed. rows: models.current();
    error: a refused tier or pull (a refused row shows in its table); engine: models.engine_state();
    missing: the tier's models Ollama lacks, None when it was not asked (S7a D5b)."""
    from . import models
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    topts = "".join(f'<option value="{tn}"{" selected" if tn == tier else ""}>{tn}: {e(tier_needs(tn))}</option>'
                    for tn in models.TIER_NAMES)
    blank = "" if tier else f'<option value="" selected disabled>{e(t("ref.choose"))}</option>'
    tier_form = f"""<form method="post" action="/_hmc/admin/models/tier" class="hmc-form">
<div class="field"><label for="m-tier">{e(t("mdl.tier"))}</label><select id="m-tier" name="tier" required>{blank}{topts}</select>
<p class="hmc-hint">{e(t("mdl.tier_hint"))} <a href="/_hmc/admin/sizing">{e(t("mdl.check_sizing"))}</a></p></div>
<button class="btn-primary" type="submit">{e(t("mdl.use_tier"))}</button></form>"""
    tier_form += engine_lines(engine or {}, missing)
    key = ("" if has_key else f'<p class="hmc-hint" data-status>{e(t("mdl.no_key"))}</p>')
    n_custom = t("mdl.n_custom", n=len(custom)) if custom else ""
    sub = e(t("mdl.tier_sub", tier=tier) + n_custom) if tier else e(t("ref.not_set"))
    if (engine or {}).get("running"):
        sub += e(t("mdl.pulling_sub"))
    pending = sum(len(v) for p, v in unlinked.items() if rows[p]["value"] is not None)
    if pending:   # nothing set yet is not "not handed over": there is nothing to hand
        sub += e(t("mdl.n_not_handed", n=pending))
    return fold(e(t("mdl.title")), '<div id="models"></div>' + err + tier_form + key + grid + catalogue, open_ or bool(error),
                sub=sub)


def tier_needs(tier: str) -> str:
    """models.TIER_NEEDS in the request's language; the module keeps its English for the API."""
    from . import models
    return t(f"mdl.needs.{tier}") if tier in models.TIER_NEEDS else tier


def _pull_line(model: str, p: dict) -> str:
    st = p.get("state", "")
    if st == "pulling":
        done, total = p.get("completed"), p.get("total")
        size = (t("mdl.pull_size", done=f"{(done or 0) / 1e9:.1f}", total=f"{total / 1e9:.1f}", pct=100 * (done or 0) // total)
                if isinstance(total, int) and total > 0 else "")
        what = f'{e(p.get("status") or t("mdl.pulling"))}{e(size)}'
    elif st == "failed":
        what = th("mdl.pull_failed", why=e(p.get("error") or ""))
    else:
        what = e(st)
    return f"<li><code>{e(model)}</code>: {what}</li>"


def engine_lines(engine: dict, missing: list | None) -> str:
    """The engine's deploy line and each pull (S7a D5b), and the button while models are
    missing and nothing runs. Progress is read on reload: the page needs no script."""
    out = ""
    if engine.get("engine"):
        out += f'<p class="hmc-hint" data-status>{th("mdl.engine", what=e(engine["engine"]))}</p>'
    pulls = engine.get("pulls") or {}
    if pulls:
        out += '<ul class="hmc-hint">' + "".join(_pull_line(m, p) for m, p in pulls.items()) + "</ul>"
    if engine.get("running"):
        out += f'<p class="hmc-hint" data-status>{e(t("mdl.running"))}</p>'
    elif missing:
        names = ", ".join(f"<code>{e(m)}</code>" for m in missing)
        out += f"""<form method="post" action="/_hmc/admin/models/pull" class="hmc-form">
<p class="hmc-hint" data-status>{th("mdl.lacks", names=names)}</p>
<button class="btn" type="submit">{e(t("mdl.pull"))}</button></form>"""
    return out


def sizing_body(facts: dict | None, facts_error: str, ollama: str, tags: list | None, tags_error: str,
                proposal: tuple[str, str], current: str, action: str, items_note: str = "",
                warn: str = "", deployable: bool = False) -> str:
    """The sizing page (first setup and "Check sizing"): the host's facts, the proposal, and each
    tier's cost in this host's numbers. The admin confirms or picks another; above the proposal
    warns and is allowed."""
    from . import models
    tier, why = proposal
    if facts:
        gpus = ", ".join(facts.get("gpus") or []) or t("mod.none")
        hf = (f'<table><tbody><tr><th scope="row">{e(t("host.f.mem"))}</th><td>{th("mdl.mem", total=_gb(facts.get("mem_total")), free=_gb(facts.get("mem_available")))}</td></tr>'
              f'<tr><th scope="row">{e(t("mdl.cores"))}</th><td>{e(facts.get("cores") or t("host.unknown_value"))}</td></tr>'
              f'<tr><th scope="row">GPU</th><td>{e(gpus)}</td></tr></tbody></table>')
    else:
        hf = f'<p class="hmc-error" role="alert">{th("mdl.no_agent", why=e(facts_error))}</p>'
    if tags is None and deployable:
        ol = f'<p class="hmc-hint" data-status>{e(t("mdl.ollama_none"))}</p>'
    elif tags is None:
        ol = f'<p class="hmc-hint" data-status>{th("mdl.ollama_err", why=e(tags_error))}</p>'
    else:
        held = ", ".join(e(tag) for tag in tags) or e(t("mdl.no_models"))
        ol = f'<p class="hmc-hint" data-status>{th("mdl.ollama_holds", at=f"<code>{e(ollama)}</code>", held=held)}</p>'
    trows = ""
    for tn in models.TIER_NAMES:
        want = models.tier_rows(tn, ollama).get("text.extract", {})
        missing = ""
        if tags is not None and want.get("backend") == "ollama" and not models.held(want["model"], tags):
            missing = " " + th("mdl.needs_pull", model=f'<code>{e(want["model"])}</code>')
        mark = e(t("mdl.proposed_mark")) if tn == tier else ""
        # One span: `.hmc-choices label` is a flex row, and every bare child became a column.
        trows += (f'<label class="hmc-check"><input type="radio" name="tier" value="{tn}"'
                  f'{" checked" if tn == (current or tier) else ""}> <span><strong>{tn}</strong>{mark}: '
                  f'{e(tier_needs(tn))}.{missing}</span></label>')
    reembed = f'<p class="hmc-hint">{e(t("mdl.reembed", s=models.EMBED_S_PER_ITEM))}{e(items_note)}</p>'
    w = f'<p class="hmc-error" role="alert">{e(warn)}</p>' if warn else ""
    return f"""<p>{e(t("mdl.sizing_lead"))}</p>
{hf}{ol}
<p>{th("mdl.proposed", tier=f"<strong>{e(tier)}</strong>", why=e(why))}</p>{w}
<form method="post" action="{e(action)}" class="card hmc-form">
<fieldset class="hmc-choices"><legend>{e(t("mdl.tier"))}</legend>{trows}</fieldset>
{field(t("set.ai.ollama"), "ollama", ollama, id_="sz-ollama", autocomplete="off", autocapitalize="off", spellcheck="false", placeholder="http://host:11434", hint=t("mdl.ollama_hint_deploy") if deployable else t("mdl.ollama_hint"))}
{reembed}
<button class="btn-primary" type="submit">{e(t("mdl.use_tier"))}</button>
</form>"""


def setup_apps_body(rows: list[dict], error: str | None) -> str:
    """rows: catalogue.offer(). An app whose newest tag cannot be read is listed, not offered."""
    if error:
        return f'<p class="hmc-error" role="alert">{e(t("setup.apps_down", why=error))}</p>'
    if not rows:
        return f'<p>{e(t("setup.apps_all"))}</p>'
    items = ""
    for r in rows:
        if r["error"]:
            items += (f'<li><span class="hmc-check" aria-disabled="true">{e(r["name"])}</span> '
                      f'<span class="hmc-hint">{e(r["error"])}</span></li>')
        else:
            items += (f'<li><label class="hmc-check"><input type="checkbox" name="app" value="{e(r["name"])}">'
                      f' {e(r["name"])}</label> <span class="hmc-hint">{e(r["tag"])}</span></li>')
    return f"""<p>{e(t("setup.apps_lead"))}</p>
<form method="post" action="/_hmc/setup/apps" class="card hmc-form">
<ul class="hmc-list">{items}</ul>
<button class="btn-primary" type="submit">{e(t("setup.apps_deploy"))}</button>
</form>"""


def setup_away_body(apps: list[str]) -> str:
    """The apps page after a restore: what waits for its data, and the order that brings it back."""
    steps = "".join(f"<li>{e(s)}</li>" for s in (t("setup.away_1"), t("setup.away_2"), t("setup.away_3")))
    return (f'<p>{e(t("setup.away_lead"))}</p><p><strong>{e(", ".join(apps))}</strong></p><ol>{steps}</ol>'
            f'<p class="hmc-hint">{e(t("setup.away_hint"))}</p>')


def _module_checks(on: set, rows) -> str:
    """rows: modules.MODULES. One switch per module, with what it installs."""
    return "".join(
        f'<li><label class="hmc-check"><input type="checkbox" role="switch" name="module" value="{e(n)}"'
        f' aria-describedby="mod-{e(n)}-hint"{" checked" if n in on else ""}> {e(module_say(n, title))}</label> '
        f'<span class="hmc-hint" id="mod-{e(n)}-hint">{e(module_say(n, what, "what"))} {e(installs_say(prods))}</span></li>'
        for n, title, what, prods in rows)


def module_say(name: str, english: str, part: str = "title") -> str:
    """modules.MODULES's title or line in the request's language; English for a module the
    catalogue does not know. The module list keeps its English for the API and the menu."""
    if f"mod.{name}" not in i18n.tables()[i18n.FALLBACK]:
        return english
    return t(f"mod.{name}.what") if part == "what" else t(f"mod.{name}")


def installs_say(prods) -> str:
    return t("mod.installs", list=", ".join(prods)) if prods else t("mod.installs_none")


def setup_modules_body(on: set, rows) -> str:
    return f"""<p>{e(t("mod.setup_lead"))}</p>
<form method="post" action="/_hmc/setup/modules" class="card hmc-form">
<ul class="hmc-list">{_module_checks(on, rows)}</ul>
<button class="btn-primary" type="submit">{e(t("mod.save"))}</button>
</form>"""


def modules_fold(on: set, rows, error: str = "") -> str:
    """System > Modules (docs/architecture.md): the setup page's switches."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    body = (err + '<form method="post" action="/_hmc/system/modules" class="hmc-form">'
            f'<ul class="hmc-list">{_module_checks(on, rows)}</ul>'
            f'<button class="btn-primary" type="submit">{e(t("mod.save"))}</button></form>'
            f'<p class="hmc-hint">{e(t("mod.hint"))}</p>')
    names = [module_say(n, title) for n, title, _, _ in rows if n in on]
    return f'<div id="modules">{fold(e(t("mod.title")), body, open_=bool(error), sub=e(", ".join(names)) or e(t("mod.none")))}</div>'


@concise
def demo_fold(s: dict, every, error: str = "") -> str:
    """System > Demo: the reset's schedule and its two buttons. s: demo.state()."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    if s["error"]:
        err += f'<p class="hmc-error" role="alert">{e(t("demo.failed", why=s["error"]))}</p>'
    waits = f'<p class="hmc-hint" data-status>{e(t(f"demo.waits.{s["waiting"]}"))}</p>' if s["waiting"] else ""
    facts = "".join(f"<dt>{e(k)}</dt><dd>{e(_when(v))}</dd>" for k, v in (
        (t("demo.kept_at"), s["kept_at"]), (t("demo.last_reset"), s["last_reset"]),
        (t("demo.next_reset"), s["next_reset"])))
    opts = [(str(n), t("demo.hourly") if n == 1 else t("demo.daily") if n == 24 else t("demo.hours", n=n)) for n in every]
    off = " disabled" if s["waiting"] else ""
    body = (f'{err}<p>{e(t("demo.lead"))}</p>{waits}<dl class="hmc-facts">{facts}</dl>'
            '<form method="post" action="/_hmc/system/demo" class="hmc-form">'
            f'{select_field(t("demo.every"), "every", opts, str(s["every"]), "demo-every")}'
            f'{field(t("demo.at"), "at", s["at"], "time", id_="demo-at", required="required")}'
            f'<button class="btn-primary" type="submit">{e(t("form.save"))}</button></form>'
            '<form method="post" action="/_hmc/system/demo" class="hmc-actions hmc-gap">'
            f'<button type="submit" name="action" value="keep"{off}>{e(t("demo.keep"))}</button>'
            f'<button type="submit" name="action" value="reset"{off}>{e(t("demo.reset"))}</button></form>'
            f'<p class="hmc-hint">{e(t("demo.hint"))}</p>')
    return fold(e(t("demo.title")), body, open_=bool(error), sub=e(t("demo.next", when=_when(s["next_reset"]))))


def recover_page(suggestion: str, error: str = "", handle: str = "", display: str = "") -> str:
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    return layout(t("recover.title"), f"""<p>{e(t("recover.lead"))}</p>{err}
<form method="post" action="/_hmc/recover" class="card hmc-form">
{field(t("rec.title"), "code", "", autocomplete="off", autocapitalize="characters", spellcheck="false", required="required")}
{field(t("login.user"), "handle", handle, autocomplete="username", autocapitalize="none", spellcheck="false", required="required", hint=t("recover.user_hint"))}
{field(t("setup.display"), "display", display)}
{field(t("recover.passphrase"), "passphrase", suggestion, "text", autocomplete="new-password", required="required")}
<button class="btn-primary" type="submit">{e(t("recover.button"))}</button>
</form>""", back="/_hmc/login", narrow=True)


@concise
def policy_passphrase_fold(passphrase_set: bool | None, error: str = "") -> str:
    """The host policy's passphrase, changed beside the recovery code. None: the agent did not say.
    The first one is set on Host policy, with the first saved change."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    if passphrase_set is None:
        body = err or f'<p class="hmc-error" role="alert">{e(t("pol.unreachable"))}</p>'
    elif not passphrase_set:
        body = err + f'<p>{th("pol.pp_first", link=f'<a href="/_hmc/system/policy">{e(t("pol.title"))}</a>')}</p>'
    else:
        body = (err + '<form method="post" action="/_hmc/admin/policy/passphrase" class="hmc-form">'
                f'{field(t("pol.current"), "passphrase", "", "password", id_="pol-old", autocomplete="off")}'
                f'{field(t("pol.new"), "new_passphrase", "", "password", id_="pol-new", autocomplete="new-password", hint=t("pol.min12"))}'
                f'<button class="btn-quiet" type="submit">{e(t("pol.change"))}</button></form>')
    return fold(e(t("pol.pp_title")), body, open_=bool(error))


def recovery_fold(at: int | None) -> str:
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(at)) if at else None
    status = (f'<p class="hmc-hint" data-status>{e(t("rec.exists", when=when))}</p>' if when else
              f'<p class="hmc-error" role="status">{e(t("rec.none"))}</p>')
    form = ('<form method="post" action="/_hmc/admin/recovery" class="hmc-form">'
            f'{field(t("rec.passphrase"), "passphrase", "", "password", id_="rec-pass", autocomplete="current-password", required="required", hint=t("rec.hint"))}'
            f'<button class="btn-quiet" type="submit">{e(t("rec.make"))}</button></form>')
    return fold(e(t("rec.title")), status + form, open_=not when, sub=e(t("ref.set")) if when else e(t("ref.not_set")))


UPDATE_STATE = {"started": "starting", "pulling": "pulling the image", "restarting": "restarting HMC",
                "ok": "done", "rolled_back": "rolled back", "failed": "failed"}


@concise
def hmc_update_fold(version: str, status: dict | None, newer: list[str], error: str | None) -> str:
    """HMC's own version and update (S8 Part D). `status` is the agent's hmc_status."""
    title = e(t("ver.title"))
    if status is None:
        body = (f'<p>{e(t("ver.running", v=version))}</p><p class="hmc-hint" data-status>{e(t("ver.no_update", why=error))}</p>')
        return fold(title, body, sub=version)
    agent_v = status.get("agent_version") or t("host.unknown_value")
    image = f'<code>{e(status["image"])}</code>'
    body = f'<p class="hmc-wrap">{th("ver.running_from", v=e(version), image=image, agent=e(agent_v))}</p>'
    up = status.get("update")
    if up:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(up.get("updated") or 0))
        state = up.get("state")
        said = t(f"ver.state.{state}") if state in UPDATE_STATE else state
        to = f'<code>{e(up.get("to"))}</code>'
        body += (f'<p class="hmc-hint hmc-wrap" data-status>'
                 f'{th("ver.last", to=to, state=e(said), when=e(when))}'
                 f'{": " + e(up["detail"]) if up.get("detail") else ""}.</p>')
    if status.get("tags_error"):
        body += f'<p class="hmc-hint" data-status>{e(t("ver.not_listed", why=status["tags_error"]))}</p>'
    elif newer:
        opts = "".join(f'<option value="{e(tag)}">{e(tag)}</option>' for tag in newer)
        body += ('<form method="post" action="/_hmc/admin/hmc/update" class="hmc-form">'
                 f'<div class="field"><label for="hmc-tag">{e(t("ops.update_to"))}</label>'
                 f'<select id="hmc-tag" name="tag">{opts}</select></div>'
                 f'<p class="hmc-hint">{e(t("ver.update_hint"))}</p>'
                 f'<button class="btn-primary" type="submit">{e(t("ops.update"))}</button></form>')
    else:
        body += f'<p class="hmc-hint" data-status>{e(t("ver.none_newer"))}</p>'
    body += hmc_limits_form(status) + hmc_repository_form(status)
    return fold(title, body, sub=version_sub(version, len(newer)))


def version_sub(version: str, newer: int) -> str:
    return e(t("ver.sub", v=version, n=newer)) if newer else version


_MEM_HINT = "A whole number of Mi or Gi, like 1536Mi. Empty: the solution size's."


def hmc_limits_form(status: dict) -> str:
    """HMC's own limits (HMC#472), as every app's Limits: memory the operator's or the solution
    size's, the CPU typed; the agent restarts HMC with them and puts the previous ones back if it
    is not healthy."""
    from . import sizing
    from . import appcontrol as ac
    lim = status.get("limits")
    if lim is None:
        return f'<p class="hmc-hint" data-status>{e(t("ver.lim_no", why=status.get("limits_error") or t("host.unknown_value")))}</p>'
    mem = sizing.shown("hmc", None).get("memory", "")
    return (f'<h3>{e(t("ops.limits"))}</h3><form method="post" action="/_hmc/admin/hmc/limits" class="hmc-form">'
            f'<p class="hmc-hint" data-status>{e(t("ver.lim_now", mem=lim.get("memory") or t("ops.no_limit"), cpu=lim.get("cpu") or t("ops.no_limit")))}</p>'
            f'{field(t("ops.mem_limit"), "memory", mem, id_="f-hmc-mem", autocapitalize="none", spellcheck="false", hint=t("ops.mem_hint", note=size_note("hmc")))}'
            f'{field(t("ops.cpu_limit"), "cpu", lim.get("cpu", ""), id_="f-hmc-cpu", autocapitalize="none", spellcheck="false", hint=t("ops.cpu_hint"))}'
            f'<p class="hmc-hint">{e(t("ver.lim_hint"))}</p>'
            f'<button class="btn-primary" type="submit">{e(t("ops.apply"))}</button></form>')


def hmc_repository_form(status: dict) -> str:
    """HMC's own image from another repository, at the version it runs."""
    return (f'<h3>{e(t("dep.repo"))}</h3><form method="post" action="/_hmc/admin/hmc/repository" class="hmc-form">'
            f'{field(t("dep.repo"), "repository", status.get("repo") or "", id_="f-hmc-repo", autocapitalize="none", spellcheck="false", hint=t("ver.repo_hint"))}'
            f'<button class="btn-primary" type="submit">{e(t("ops.apply"))}</button></form>')


def catalogue_icon(name: str | None) -> str:
    """A catalogue product's tile picture (its entry's `icon`, a file in app/static/), or ""
    when it declares none, so the caller falls back to the letter."""
    return f'<img src="{static.url(name)}" alt="" width="64" height="64">' if name else ""


def app_icon(a) -> str:
    """The square before an app's name wherever HMC lists or heads an app (
    "a dedicated square area same for every app before the name"): HMC's drawing in the person's
    style, else the app's own icon when it declares one, else its first letter in the same square, so the
    names line up whatever the app ships. `a` is a registry row, or an app name not enrolled."""
    from . import catalogue as cat
    if isinstance(a, str):
        key, name, own, base = a, a, None, ""
    else:
        doc = json.loads(a["contract"]) if "contract" in a.keys() else {}
        key, name, own, base = a["app"], a["name"], doc.get("icon"), a["base_path"]
    product = a["product"] if not isinstance(a, str) and "product" in a.keys() else None
    drawn = cat.icons().get(key) or iconset.file(key, product) or cat.hm_icon(key)
    if drawn:
        pic = f'<img src="{static.url(drawn)}" alt="" width="32" height="32">'
    elif own and base:
        pic = f'<img src="{e(base.rstrip("/") + "/" + own)}" alt="" width="32" height="32">'
    else:
        pic = f'<span class="hmc-appicon__mono">{e((name or key)[:1].upper())}</span>'
    return f'<span class="hmc-appicon" aria-hidden="true">{pic}</span>'


def link_icon(l) -> str:
    """A link's tile image (HMC#32), or its first letter when it has none. `l`
    is a row or the dict from links.visible(); both carry what icon_url needs."""
    url = l["icon"] if isinstance(l, dict) else linkmod.icon_url(l)
    if url:
        return f'<img src="{e(url)}" alt="" width="64" height="64">'
    return f'<span class="hmc-tile__mono" aria-hidden="true">{e(l["name"][:1].upper())}</span>'


ICON_FORM = """<input type="file" name="icon_file" accept="image/png,image/jpeg,image/gif,image/webp,image/svg+xml,image/x-icon,.ico" aria-label="Icon file">"""


def icon_form() -> str:
    """ICON_FORM with its label in the request's language."""
    return ICON_FORM.replace('aria-label="Icon file"', f'aria-label="{e(t("links.icon_file"))}"')


def reveal_table(reveals) -> str:
    """The admin secrets of catalogue apps HMC generated as it deployed them (S7a D2),
    shown once to the person who chose them (onboarding.md §4)."""
    if not reveals:
        return ""
    rows = "".join(f'<tr><th scope="row">{e(r["name"])}<br><code>{e(r.get("account") or "hmadmin")}</code></th>'
                   f'<td>{e(r["passphrase"])}'
                   + (f'<p class="hmc-hint">{e(r["note"])}</p>' if r.get("note") else "")
                   + '</td></tr>' for r in reveals)
    # S7a D2: a catalogue app's own admin secret (Grafana's admin, Vaultwarden's admin token)
    # comes through here too, with where it signs in written under it.
    return (f'<p class="hmc-error" role="alert">{e(t("home.reveal"))}</p>'
            f'<div class="hmc-scroll"><table class="hmc-people"><thead><tr><th>{e(t("mdl.f.app"))}</th><th>{e(t("pol.passphrase"))}</th>'
            f'</tr></thead><tbody>{rows}</tbody></table></div>')


def mobile_apps() -> str:
    # Platform marks identify installation destinations, as explicitly requested
    # in HMC#281; they are not replacements for the shared semantic icon set.
    icons = {
        "ios": '<path d="M16.5 12.4c0-2 1.6-3 1.7-3.1-1-1.5-2.6-1.7-3.2-1.7-1.4-.2-2.7.8-3.4.8s-1.8-.8-3-.8C6.9 7.6 5 9 5 11.9c0 1.8.7 3.8 1.5 5.2.7 1.1 1.6 2.4 2.8 2.3 1.1 0 1.5-.7 2.9-.7s1.8.7 3 .7c1.2 0 2-1.2 2.7-2.3.8-1.3 1.1-2.5 1.1-2.5s-2.5-1-2.5-2.2zM14.3 5.9c.6-.8 1.1-1.9 1-2.9-1 .1-2.2.7-2.9 1.5-.6.7-1.2 1.8-1 2.8 1.1.1 2.2-.6 2.9-1.4z"/>',
        "android": '<path fill-rule="evenodd" d="M6.2 3.3 7.6 5.7A8 8 0 0 1 12 4.5c1.6 0 3.1.4 4.4 1.2l1.4-2.4.9.5-1.5 2.5A8 8 0 0 1 20 12H4a8 8 0 0 1 2.8-5.7L5.3 3.8zM8 8a1 1 0 1 0 0 2 1 1 0 0 0 0-2zm8 0a1 1 0 1 0 0 2 1 1 0 0 0 0-2zM4 13h16v6a1 1 0 0 1-1 1h-1v3h-3v-3H9v3H6v-3H5a1 1 0 0 1-1-1z"/>',
    }
    controls, dialogs = [], []
    for platform, label, message in (
        ("ios", "iOS", t("home.ios")),
        ("android", "Android", t("home.android")),
    ):
        name = t("home.hmc_for", platform=label)
        glyph = (f'<svg viewBox="0 0 24 24" width="22" height="22" fill="currentColor" '
                 f'aria-hidden="true" focusable="false">{icons[platform]}</svg>')
        attrs = f'class="btn hmc-mobile-app" aria-label="{e(name)}" title="{e(name)}"'
        url = settings.get(f"mobile.{platform}_url")
        if url:
            controls.append(f'<a {attrs} href="{e(url)}" rel="noopener">{glyph}</a>')
        else:
            controls.append(f'<button {attrs} type="button" data-install="{platform}" '
                            f'aria-haspopup="dialog" aria-controls="install-{platform}">{glyph}</button>')
            dialogs.append(f'<dialog id="install-{platform}" class="hmc-install" aria-labelledby="install-{platform}-title">'
                           f'<h2 id="install-{platform}-title">{e(name)}</h2><p>{e(message)}</p>'
                           f'<form method="dialog"><button class="btn" autofocus>{e(t("home.close"))}</button></form></dialog>')
    return f'<nav class="hmc-mobile-apps" aria-label="{e(t("home.mobile"))}">' + ''.join(controls) + '</nav>' + ''.join(dialogs)


def admin_tiles(pages_: list) -> str:
    """An admin's row of products' own admin pages (catalogue `admin_page`), under the tiles:
    not part of the arranged row, so dragging and the default app never see them."""
    if not pages_:
        return ""
    tiles = "".join(f'<li><a class="hmc-tile" href="{e(p["url"])}" rel="noopener">'
                    f'{catalogue_icon(p.get("icon")) or link_icon({"name": p["title"], "icon": None})}'
                    f'{tile_name(p["title"])}'
                    f'<span class="hmc-tile__note">{e(t("home.admin_page"))}</span></a></li>' for p in pages_)
    return f'<h2>{e(t("home.admin_pages"))}</h2><ul class="hmc-apps hmc-apps--admin">{tiles}</ul>'


def admin_link(url: str | None) -> str:
    """The app page's link to the product's own administration (catalogue `admin_page`)."""
    return (f'<p><a class="btn" href="{e(url)}" target="_blank" rel="noopener">{e(t("as.admin"))}</a> '
            f'<span class="hmc-hint">{e(url)}</span></p>') if url else ""


def framed(user, name: str, src: str) -> str:
    """An app under HMC's bar (catalogue `frame`): the bar is the way back, the frame fills the rest."""
    return layout(name, f'<iframe class="hmc-frame" src="{e(src)}" title="{e(name)}"></iframe>',
                  user, back=False, here="apps", top=True)


def tile_name(name: str) -> str:
    """A tile's name (hmkit style.md, Home and the bar are paper): two lines, broken between words.
    One word wider than the tile is drawn smaller, by its length, and only then cut; the text in
    the page stays whole for a screen reader."""
    longest = max((len(w) for w in re.split(r"[\s-]+", name)), default=0)
    size = "" if longest < 11 else " hmc-tile__name--long" if longest < 14 else " hmc-tile__name--longest"
    return f'<span class="hmc-tile__name{size}">{e(name)}</span>'


def launcher(user, apps, links=(), reveals=(), order=(), admin_pages=()) -> str:
    """Apps the person was granted, then links shown to them (HMC#25). With
    neither, an administrator is pointed at the Registry and anyone else gets
    an EMPTY page (HMC#28): "an administrator installs apps here" told a person
    with no grant that apps exist and that they were not given one.
    Search and Upload are the bar's (HMC#298): the Home search box and the wide Upload
    button repeated the magnifier and the Upload icon one row above them.
    `order` is the person's Home (HMC#446): tiles in that order, apps and links mixed. A long
    press opens a tile's menu (hmc.js): Rearrange, and for an app Open first (HMC#448), which
    `apps[].default` marks. With JavaScript off the tiles are plain links."""
    shown = reveal_table(reveals)
    # HMC#311: the catalogue is Home's last tile, for an admin, not a button on Apps settings
    add = ('<li><a class="hmc-tile hmc-tile--add" href="/_hmc/registry/catalogue">'
           '<span class="hmc-tile__mono" aria-hidden="true">+</span>'
           f'<span class="hmc-tile__name">{e(t("home.add"))}</span></a></li>' if user["is_admin"] else "")
    extra = admin_tiles(list(admin_pages)) if user["is_admin"] else ""
    if not apps and not links:
        body = (f'<ul class="hmc-apps">{add}</ul>' if add else "")
        return layout(t("bar.home"), shown + body + extra + mobile_apps(), user, back=False, here="apps", top=True)

    # A catalogue app has no hm-app.json icon (S7a D3): its tile is the picture its catalogue
    # entry declares (`icon`, app/static/), else a link's first letter.
    def app_tile(a):
        first = a.get("default")
        return (f'<li data-key="{e(a["app"])}" data-app="{e(a["app"])}"{" data-default" if first else ""}>'
                f'<a class="hmc-tile" href="{e(f"/_hmc/open/{a['app']}" if a.get("framed") else a["base_path"].rstrip("/") + "/")}">'
                + (catalogue_icon(a.get("catalogue_icon") or iconset.file(a["app"], a.get("product")))
                   or (f'<img src="{e(a["base_path"].rstrip("/") + "/" + a["icon"])}" alt="" width="64" height="64">'
                       if a["icon"] else link_icon(a))) +
                f'{tile_name(a["name"])}'
                f'<span class="hmc-tile__note" data-first-note{"" if first else " hidden"}>{e(t("home.first"))}</span></a></li>')

    def link_tile(l):
        return (f'<li data-key="{e(homemod.link_key(l["id"]))}"><a class="hmc-tile" href="{e(l["url"])}" rel="noopener">'
                f'{link_icon(l)}'
                f'{tile_name(l["name"])}'
                f'<span class="hmc-tile__note">{e(t("home.link"))}</span></a></li>')
    tiles = [app_tile(row) if kind == "app" else link_tile(row) for kind, row in homemod.tiles(apps, links, order)]
    # The Done bar and the error line sit BELOW the grid: shown above it, they pushed every tile
    # down under the finger that had just started a drag, and the drop landed on the wrong tile.
    return layout(t("bar.home"), shown + f'<ul class="hmc-apps" data-home>{"".join(tiles)}{add}</ul>'
                  '<p class="hmc-error" role="alert" data-home-error hidden></p>'
                  '<p class="hmc-home-edit" data-home-edit hidden>'
                  f'<span class="hmc-hint">{e(t("home.drag"))}</span>'
                  f'<button type="button" class="btn-primary" data-home-done>{e(t("home.done"))}</button></p>' + extra + mobile_apps(),
                  user, back=False, here="apps", top=True)


def passkeys_fold(rp: str, rows, off: bool) -> str:
    """The Passkeys fold on Account (HMC#337): the account holder's own devices, no admin in the
    loop. rows: passkeys.rows. off: an administrator turned passkeys off for this account (the
    rows stay and may be removed; nothing new may be added)."""
    def day(ts) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else t("pk.never")
    items = "".join(
        f'<li class="hmc-passkey-row"><form method="post" action="/_hmc/passkeys/{e(r["id"])}/rename" class="hmc-actions">'
        f'<label class="sr-only" for="pk-{e(r["id"][:12])}">{e(t("pk.name"))}</label>'
        f'<input id="pk-{e(r["id"][:12])}" name="nickname" value="{e(r["nickname"])}" maxlength="60" required>'
        f'<button type="submit">{e(t("pk.rename"))}</button></form>'
        f'<p class="hmc-hint" data-status>{e(t("pk.added", added=day(r["created"]), used=day(r["last_used"])))}</p>'
        f'<form method="post" action="/_hmc/passkeys/{e(r["id"])}/delete">'
        f'<button type="submit" class="btn-quiet">{e(t("pk.remove"))}</button></form></li>' for r in rows)
    listing = (f'<ul class="hmc-passkey-list">{items}</ul>' if rows
               else f'<p class="hmc-hint" data-status>{e(t("pk.none"))}</p>')
    if off:
        add = f'<p class="hmc-hint" data-status>{e(t("pk.off"))}</p>'
    else:
        add = (f'<div class="hmc-passkey" data-passkey-add data-rp="{e(rp)}" hidden>'
               f'{field(t("pk.device_name"), "nickname", "", id_="pk-new", maxlength="60", autocomplete="off")}'
               f'<button type="button" class="btn-primary" data-passkey-go>{e(t("pk.add"))}</button>'
               '<p class="hmc-error" role="alert" data-passkey-error hidden></p></div>')
    return fold(t("pk.title"), f"""{listing}{add}
<p class="hmc-hint">{e(t("pk.hint"))}</p>""", sub=f"{len(rows)}" if rows else "")


def profile_fields(prof: dict, pre: str = "f") -> str:
    """The five profile inputs (contract 2.3, profile.py), shared by Account and People's Manage
    profile; `pre` keeps the ids unique where one page holds a form per person. An empty box clears."""
    def v(f):
        x = prof.get(f)
        return "" if x is None else (f"{x:.2f}".rstrip("0").rstrip(".") if isinstance(x, float) else str(x))
    # The classes are the German tax office's own numerals, the same in every language.
    tax = select_field(t("profile.tax_class"), "tax_class",
                       [("", t("profile.not_set"))] + [(c, c) for c in ("I", "II", "III", "IV", "V", "VI")],
                       v("tax_class"), f"{pre}-tax_class")
    return f"""{field(t("profile.full_name"), "full_name", v("full_name"), id_=f"{pre}-full_name", autocomplete="name", maxlength="200", hint=t("profile.full_name_hint"))}
{field(t("profile.birth_date"), "birth_date", v("birth_date"), "date", id_=f"{pre}-birth_date", autocomplete="bday", min="1900-01-01")}
{field(t("profile.retirement_age"), "retirement_age", v("retirement_age"), "number", id_=f"{pre}-retirement_age", min="50", max="80", step="1", inputmode="numeric")}
{field(t("profile.pension"), "pension_estimate", v("pension_estimate"), "number", id_=f"{pre}-pension_estimate", min="0", max="100000", step="0.01",
       inputmode="decimal", hint=t("profile.pension_hint"))}
{tax}"""


def profile_form(prof: dict) -> str:
    """The person's profile (contract 2.3, profile.py): optional facts an app may need once, a
    birth date for a retirement projection, kept here so no app asks twice."""
    return f"""<form method="post" action="/_hmc/account" class="card hmc-form">
<h2>{e(t("profile.title"))}</h2>
<input type="hidden" name="action" value="profile">
{profile_fields(prof)}
<button type="submit">{e(t("form.save"))}</button>
<p class="hmc-hint">{e(t("profile.hint"))}</p>
</form>"""


def instance_requests_card(products: list[tuple[str, str]], mine: list[dict]) -> str:
    """Account's "Ask for an app" (HMC#670): an instance of an installed HM app of one's own,
    which an admin installs or refuses; the person's requests with their state below the form.
    "" when no HM app is installed to ask an instance of."""
    if not products:
        return ""
    opts = "".join(f'<option value="{e(p)}">{e(n)}</option>' for p, n in products)
    said = {"open": t("ask.state.open"), "approved": t("ask.state.approved"), "done": t("ask.state.done"),
            "refused": t("ask.state.refused")}
    rows = "".join(f'<li><code>{e(r["name"])}</code> · {e(said.get(r["state"], r["state"]))}</li>' for r in mine)
    return (f'<form method="post" action="/_hmc/account/instances" class="card hmc-form">'
            f'<h2>{e(t("ask.title"))}</h2><p class="hmc-hint">{e(t("ask.hint"))}</p>'
            f'<div class="field"><label for="ask-product">{e(t("ask.product"))}</label>'
            f'<select id="ask-product" name="product">{opts}</select></div>'
            + field(t("store.instance_name"), "name", "", id_="ask-name", required="required", autocomplete="off",
                    autocapitalize="none", spellcheck="false", pattern="[a-z][a-z0-9]{1,23}",
                    hint=t("store.instance_hint"))
            + field(t("store.display_name"), "display", "", id_="ask-display", maxlength="40", autocomplete="off",
                    hint=t("store.display_hint"))
            + field(t("ask.note"), "note", "", id_="ask-note", maxlength="300", autocomplete="off")
            + f'<button type="submit">{e(t("ask.send"))}</button>'
            + (f'<ul class="hmc-hint" data-status>{rows}</ul>' if rows else "") + '</form>')


def routing_card(choices: list[dict]) -> str:
    """Account's "Where your items go" (HMC#670 phase 3): for each product the person opens more
    than one instance of, the one their routed items go to. "" when there is no such product."""
    if not choices:
        return ""
    rows = ""
    for c in choices:
        opts = "".join(f'<option value="{e(a)}"{" selected" if a == c["app"] else ""}>{e(n)}</option>'
                       for a, n in c["apps"])
        rows += (f'<div class="field"><label for="route-{e(c["product"])}">{e(c["product"])}</label>'
                 f'<select id="route-{e(c["product"])}" name="{e(c["product"])}">{opts}</select></div>')
    return (f'<form method="post" action="/_hmc/account/routing" class="card hmc-form">'
            f'<h2>{e(t("route.title"))}</h2><p class="hmc-hint">{e(t("route.hint"))}</p>{rows}'
            f'<button type="submit">{e(t("form.save"))}</button></form>')


def send_new(user, items: list[dict], targets: list[dict], error: str = "") -> str:
    """Send to (HMC#670 phase 4): the items picked in one instance and the instance to send them to.
    items: [{uri, label}] the person can see; targets: [{app, label}]."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    if not items or not targets:
        return layout(t("send.title"), err + f'<p class="hmc-hint">{e(t("send.none"))}</p>', user, narrow=True)
    rows = "".join(f'<li>{e(i["label"])}<input type="hidden" name="uri" value="{e(i["uri"])}"></li>' for i in items)
    opts = "".join(f'<option value="{e(a["app"])}">{e(a["label"])}</option>' for a in targets)
    return layout(t("send.title"), f"""{err}<form method="post" action="/_hmc/send" class="card hmc-form">
<p class="hmc-hint">{e(t("send.hint"))}</p><ul>{rows}</ul>
<div class="field"><label for="send-to">{e(t("send.to"))}</label><select id="send-to" name="to">{opts}</select></div>
{field(t("send.note"), "note", "", id_="send-note", maxlength="300", autocomplete="off")}
<button type="submit">{e(t("send.send"))}</button></form>""", user, narrow=True)


def send_view(user, s: dict, flash: str = "", error: str = "") -> str:
    """One send (sendto.view): its items, its state and the buttons this person may press."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    said = {k: t(f"send.state.{k}") for k in ("open", "accepted", "refused", "cancelled")}
    rows = "".join(f'<li>{e(i["label"])}</li>' for i in s["items"])
    result = ""
    if s["result"]:
        result = '<p data-status>' + e(", ".join(f"{k} {v}" for k, v in sorted(s["result"].items()))) + '</p>'
    buttons = "".join(f'<button type="submit" name="action" value="{a}"{" class=secondary" if a != "accept" else ""}>'
                      f'{e(t(f"send.{a}"))}</button>' for a in s["can"])
    form = f'<form method="post" action="/_hmc/send/{e(s["id"])}" class="hmc-actions">{buttons}</form>' if buttons else ""
    note = f'<p>{e(s["note"])}</p>' if s["note"] else ""
    return layout(t("send.title"), f"""{err}<section class="card">
<p>{th("send.story", who=f"<strong>{e(s['sender'])}</strong>", src=e(s["from_label"]), dst=e(s["to_label"]))}</p>
{note}<ul>{rows}</ul><p class="hmc-hint">{e(said.get(s["state"], s["state"]))}</p>{result}{form}</section>""",
                  user, flash=flash, narrow=True)


def account(user, flash: str = "", error: str = "", passkeys: str = "", prof: dict | None = None,
            asks: str = "") -> str:
    """passkeys: the Passkeys fold (passkeys_fold), or '' where passkeys are not offered.
    prof: the person's profile (profile.read). `error` comes from accounts and profile, which the
    phone's API shares, and stays English until those modules translate."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    admin = f' · {e(t("account.admin"))}' if user['is_admin'] else ''
    return layout(t("bar.account_item"), f"""<p>{th("account.signed_in", name=f"<strong>{e(user['display'])}</strong>")}
(<code>{e(user['handle'])}</code>){admin}.</p>{err}
<form method="post" action="/_hmc/account" class="card hmc-form">
<h2>{e(t("account.change_title"))}</h2>
{field(t("account.current"), "current", "", "password", autocomplete="current-password", required="required")}
{field(t("account.new"), "new", "", "password", autocomplete="new-password", required="required")}
<button class="btn-primary" type="submit">{e(t("account.change"))}</button>
<p class="hmc-hint">{e(t("account.change_hint"))}</p>
</form>
<form method="post" action="/_hmc/account" class="card hmc-form">
<h2>{e(t("account.email_title"))}</h2>
<input type="hidden" name="action" value="email">
{field(t("account.email"), "email", user["email"] or "", "email", autocomplete="email")}
<button type="submit">{e(t("form.save"))}</button>
</form>
{style_card(user)}
{profile_form(prof or {})}
{asks}
{passkeys}""", user, flash=flash, narrow=True, here="account", passkey=bool(passkeys), top=True)


def info(user, hmc_version: str, apps: list[dict]) -> str:
    """HMC's version and the version of every app this person may open (contract 1.57, operator
    2026-11-21): what to quote when something looks wrong, readable by anyone signed in. The same
    data as `GET apps`, so the phone's Info reads the same numbers."""
    rows = "".join(f'<tr><td>{e(a["name"])}</td><td><code>{e(a["version"] or t("info.unknown"))}</code></td></tr>'
                   for a in sorted(apps, key=lambda a: (a["name"] or a["app"]).lower()))
    table = (f'<div class="hmc-scroll"><table class="hmc-people"><thead><tr><th>{e(t("info.app"))}</th>'
             f'<th>{e(t("info.version"))}</th></tr></thead>'
             f'<tbody>{rows}</tbody></table></div>' if rows else f'<p class="hmc-hint">{e(t("info.none"))}</p>')
    return layout(t("bar.info"), f'<p>HMC <code>{e(hmc_version)}</code></p>{table}', user, narrow=True, here="info",
                  top=True)


# The board's row and preset keys (contract 1.66 §4); their words are `sync.row.*`, `sync.preset.*`
# and `sync.explain.*`, with the photo app's name as {app}.
SYNC_ROWS = ("new_items", "new_albums", "album_contents", "deleted_items", "deleted_albums")
SYNC_PRESETS = ("equal", "hmfoto_primary", "device_primary")


def sync(user, board: dict, app_name: str, flash: str = "", error: str = "") -> str:
    """The sync board (contract 1.66 §4, HMC#545): the person's own photo-library policy, the same
    one every device reads. Plain forms, no script: the phone opens it in a mounted web view, and a
    stale revision comes back as the current board with the error above it, never merged."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    if not board["app"]:
        return layout(t("bar.sync"), f'{err}<p class="hmc-hint">{e(t("sync.no_app"))}</p>',
                      user, flash=flash, narrow=True, here="sync", top=True)
    rev = f'<input type="hidden" name="revision" value="{board["revision"]}">'
    ON = ' class="btn-primary" aria-pressed="true"'
    words = {w: t(f"sync.dir.{w}", app=app_name) for w in ("off", "to_hmfoto", "to_device", "both")}
    presets = "".join(
        f'<button type="submit" name="preset" value="{k}"{ON if board["preset"] == k else ""}>'
        f'{e(t(f"sync.preset.{k}", app=app_name))}</button>' for k in SYNC_PRESETS)
    explain = "".join(f'<li><strong>{e(t(f"sync.preset.{k}", app=app_name))}</strong>: '
                      f'{e(t(f"sync.explain.{k}", app=app_name))}</li>' for k in SYNC_PRESETS)
    rows = ""
    for k in SYNC_ROWS:
        r = board["rows"][k]
        label = t(f"sync.row.{k}")
        if r["allowed"] == ["off"]:
            rows += (f'<div class="field"><label for="sync-{k}">{e(label)}</label>'
                     f'<select id="sync-{k}" disabled><option>{e(t("sync.not_yet"))}</option></select></div>')
        else:
            rows += select_field(label, f"row:{k}", [(v, words[v]) for v in r["allowed"]], r["value"], f"sync-{k}")
    cl = board["cleanup"]
    devices = "".join(
        f'<tr><td>{e(d["name"] or d["device"])}</td><td>{e(_sync_run(d["last_run"]))}</td><td>{e(d["seen"][:16].replace("T", " "))}</td></tr>'
        for d in board["devices"])
    devices = (f'<div class="hmc-scroll"><table class="hmc-people"><thead><tr><th>{e(t("sync.device"))}</th>'
               f'<th>{e(t("sync.last_run"))}</th><th>{e(t("sync.seen"))}</th></tr></thead>'
               f'<tbody>{devices}</tbody></table></div>' if devices else f'<p class="hmc-hint">{e(t("sync.no_device"))}</p>')
    now = t(f"sync.preset.{board['preset']}", app=app_name) if board["preset"] in SYNC_PRESETS else t("sync.custom")
    return layout(t("bar.sync"), f"""{err}
<form method="post" action="/_hmc/sync" class="card hmc-form">
<h2>{e(t("sync.presets"))}</h2>{rev}
<p class="hmc-hint">{e(t("sync.now", preset=now))}</p>
<div class="hmc-actions">{presets}</div>
<ul class="hmc-hint">{explain}</ul>
</form>
<form method="post" action="/_hmc/sync" class="card hmc-form">
<h2>{e(t("sync.rows"))}</h2>{rev}
<label class="hmc-check"><input type="checkbox" role="switch" name="sync" value="on"{" checked" if board["sync"] else ""}> {e(t("sync.with", app=app_name))}</label>
<p class="hmc-hint">{e(t("sync.off_hint"))}</p>
{rows}
{field(t("sync.after_days"), "after_days", "" if cl["after_days"] is None else str(cl["after_days"]), "number",
       hint=t("sync.after_hint"), min="1", max="3650", inputmode="numeric")}
<label class="hmc-check"><input type="checkbox" name="keep_favourites" value="on"{" checked" if cl["keep_favourites"] else ""}> {e(t("sync.keep_favourites"))}</label>
<button class="btn-primary" type="submit" name="action" value="save">{e(t("form.save"))}</button>
</form>
<section class="card hmc-form"><h2>{e(t("sync.devices"))}</h2>{devices}</section>""", user, flash=flash, narrow=True, here="sync",
                  top=True)


def _sync_run(run) -> str:
    if not run:
        return t("sync.run_none")
    kind = t(f"sync.kind.{run['kind']}") if run["kind"] in ("sync", "force", "check") else run["kind"]
    out = t("sync.run", kind=kind, at=run["finished"][:16].replace("T", " "),
            up=run.get("uploaded", 0), deleted=run.get("deleted", 0))
    return out + (t("sync.run_failed", n=run["failed"]) if run.get("failed") else "")


def passphrase_shown(handle: str, pw: str) -> str:
    """A new passphrase, shown once: the two values and Copy, no prose (operator,
    2026-10-21). Copy takes the passphrase only, so it pastes into a login field."""
    return (f'<div class="hmc-flash hmc-shown" role="status" data-log>'
            f'<dl class="hmc-shown__dl"><dt>{e(t("people.user"))}</dt><dd>„{e(handle)}“</dd>'
            f'<dt>{e(t("people.passphrase"))}</dt><dd>„<code data-copy-text>{e(pw)}</code>“</dd></dl>'
            f'<div class="hmc-log__bar" hidden>'
            f'<button type="button" class="btn-quiet hmc-log__copy" data-copy>{e(t("people.copy"))}</button>'
            f'</div></div>')


def level_say(v: str) -> str:
    """An access level's words; the option's value stays the stored code."""
    return t(f"people.level.{v}")


def passkey_toggle(base: str, p, passkeys: dict | None) -> str:
    """Beside the passphrase reset (hmkit blocks/accounts.md). Turning off keeps the devices,
    ends the account's sessions and refuses an assertion; it is NOT the lost-phone lever."""
    if passkeys is None:
        return ""
    n = passkeys.get(p["handle"], 0)
    off = bool(p["passkeys_off"])
    return (f'<form method="post" action="{base}/passkeys" class="hmc-gap">'
            f'<input type="hidden" name="allow" value="{"on" if off else "off"}">'
            f'<p class="hmc-hint" data-status>'
            f'{e(t("people.pk_off_state", n=n) if off else t("people.pk_on_state", n=n))}</p>'
            f'<button type="submit">{e(t("people.pk_allow") if off else t("people.pk_turn_off"))}</button></form>')


def people(user, rows, apps, levels, flash: str = "", error: str = "", suggestion: str = "",
           links=(), shown=frozenset(), opened: str = "", notice: str = "", passkeys: dict | None = None,
           profiles: dict | None = None, demo_people: dict | None = None) -> str:
    """demo_people: on a demo (demo.py), its two people: nobody is added, disabled or promoted,
    and these two keep their password. rows: HMC people. apps: every enrolled app. levels:
    {(app, handle): access row}, HMC's own record (docs/architecture.md §A). links and
    shown: link tiles and {(link, handle)} who sees them (HMC#25).

    A card per person, not a table (HMC#24): a row that holds a name, four
    actions, two forms and one dropdown per app is wider than a phone at two
    apps, and the table scrolled sideways under the thumb.

    Each card is a fold: closed, the page is the list
    of everyone with name, handle and role, which is what you scan for
    (hmkit blocks/settings.md, "a folded item's summary"). `opened` is the
    person just acted on; their fold comes back open so a POST keeps your place.

    passkeys: {handle: devices enrolled}, or None where passkeys are not offered at all (no
    RP ID), so the per-account toggle is absent rather than greyed (HMC#337).

    profiles: {handle: profile.read}. Manage profile under Manage lets an admin set anyone's,
    a child's too, who has no Account page (contract 2.11: apps read household birth dates)."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    cards = []
    for p in rows:
        h = e(p["handle"])
        access_rows = []
        for a in apps:
            r = levels.get((a["app"], p["handle"]))
            cur = r["level"] if r else "off"
            if access.admins_only(a) and not p["is_admin"]:
                access_rows.append(f'<div class="hmc-access"><span class="hmc-access__name">{e(a["name"])}</span>'
                                   f'<span class="hmc-muted">{e(t("people.admins_only"))}</span></div>')
                continue
            choices = access.options(a)
            if "on" in choices and cur != "off":
                cur = "on"
            opts = "".join(f'<option value="{v}"{" selected" if v == cur else ""}>{e(level_say(v))}</option>'
                           for v in choices)
            state = ""
            if r and r["error"]:
                state = f'<span class="hmc-error hmc-access__state">{e(r["error"])}</span>'
            elif r and not r["applied"]:
                state = f'<span class="hmc-muted hmc-access__state">{e(t("people.not_applied"))}</span>'
            access_rows.append(
                f'<div class="hmc-access">'
                f'<label for="lv-{h}-{e(a["app"])}">{e(a["name"])}</label>'
                f'<select id="lv-{h}-{e(a["app"])}" name="lv:{h}:{e(a["app"])}" form="people-access">{opts}</select>'
                f'{state}</div>')
        for l in links:
            on = (l["id"], p["handle"]) in shown
            opts = "".join(f'<option value="{v}"{" selected" if (v == "on") == on else ""}>{e(level_say(v))}</option>'
                           for v in ("off", "on"))
            access_rows.append(
                f'<div class="hmc-access">'
                f'<label for="ln-{h}-{e(l["id"])}">{e(l["name"])} <span class="hmc-muted">{e(t("people.link"))}</span></label>'
                f'<select id="ln-{h}-{e(l["id"])}" name="ln:{h}:{e(l["id"])}" form="people-access">{opts}</select>'
                f'</div>')
        signs_in = bool(p["sign_in"])
        if not signs_in:
            access_rows = []    # a person who never signs in opens no app; apps see them in `household`
        status = "disabled" if p["disabled"] else ("admin" if p["is_admin"] else "member" if signs_in else "no sign-in")
        actions = "".join(
            f'<button type="submit" name="action" value="{v}">{e(t(f"people.do.{v}"))}</button>' for v in (
                (["unadmin"] if p["is_admin"] else ["admin"]) if signs_in else []) +
            (["enable"] if p["disabled"] else ["disable"]) + (["reset"] if signs_in else ["allow-sign-in"]))
        if demo_people is not None:
            actions = ""
        fixed = demo_people is not None and p["handle"] in demo_people
        base = f'/_hmc/people/{h}'
        sign_in = (f"""<form method="post" action="{base}" class="hmc-gap">
<input type="hidden" name="action" value="setpw">
{field(t("people.setpw_label"), "passphrase", "", "password", autocomplete="new-password", required="required", id_=f"p-{p['handle']}")}
<button type="submit">{e(t("people.setpw"))}</button></form>{passkey_toggle(base, p, passkeys)}""" if signs_in else
                   f'<p class="hmc-hint">{e(t("people.no_sign_in_hint"))}</p>')
        if fixed:
            sign_in = f'<p class="hmc-hint">{e(t("demo.people"))}</p>'
        buttons = f'<form method="post" action="{base}" class="hmc-actions">{actions}</form>' if actions else ""
        manage = fold(t("people.manage"), f"""{buttons}
<form method="post" action="{base}">
<input type="hidden" name="action" value="profile">
{field(t("people.display"), "display", p["display"], id_=f"d-{p['handle']}")}
{field(t("people.email"), "email", p["email"] or "", "email", autocomplete="off", id_=f"m-{p['handle']}")}
<button type="submit">{e(t("people.save_profile"))}</button></form>
{sign_in}""")
        prof = (profiles or {}).get(p["handle"]) or {}
        set_ = sum(v is not None for v in prof.values())
        facts = fold(t("people.manage_profile"), f"""<form method="post" action="{base}" class="hmc-form">
<input type="hidden" name="action" value="facts">
{profile_fields(prof, f"pf-{p['handle']}")}
<button type="submit">{e(t("form.save"))}</button></form>""", sub=f"{set_}/{len(prof)}" if prof else "")
        email = f'<span class="hmc-muted">{e(p["email"])}</span>' if p["email"] else ""
        access_html = (f'<div class="hmc-access-list">{"".join(access_rows)}</div>' if access_rows else "")
        is_open = " open" if p["handle"] == opened else ""
        cards.append(
            f'<details class="folditem hmc-person" id="person-{h}"{is_open}>'
            f'<summary><span class="hmc-person__name">{e(p["display"])}</span>'
            f'<span class="fold-sub">{h}</span>'
            f'<span class="chip hmc-status-{status.replace(" ", "-")}">{e(t(f"people.st.{status.replace(' ', '-')}"))}</span></summary>'
            f'<div class="fold-body">{email}{access_html}{manage}{facts}</div></details>')
    add = fold(t("people.add_title"), f"""<form method="post" action="/_hmc/people/new">
{field(t("people.username"), "handle", "", autocapitalize="none", spellcheck="false", required="required")}
{field(t("people.display"), "display")}
{field(t("people.passphrase"), "passphrase", suggestion, "text", autocomplete="new-password", required="required")}
<label class="hmc-check"><input type="checkbox" role="switch" name="is_admin" value="1"> {e(t("people.administrator"))}</label>
<label class="hmc-check"><input type="checkbox" role="switch" name="no_sign_in" value="1"> {e(t("people.no_sign_in"))}</label>
<button class="btn-primary" type="submit">{e(t("people.add"))}</button>
</form>""")
    # one Save for every select of the page: the selects sit in the
    # cards and name this form, so the cards' own forms (Manage) are not nested in it
    save = ('<form method="post" action="/_hmc/people/_save" id="people-access" class="hmc-gap hmc-actions">'
            f'<button class="btn-primary" type="submit">{e(t("form.save"))}</button></form>'
            if any(a for a in apps) or links else "")
    if demo_people is not None:
        add = ""
    return layout(t("view.people"), notice + err + "".join(cards) + save + add, user, flash=flash, here="people",
                  top=True)


def catalogue_page(user, sections: list, error: str = "") -> str:
    """The Apps catalogue: every product a tile, an installed one with a
    green check in its corner; a tile opens the product's page. It was a fold on Apps, which
    grew with every entry and put Install among the installed apps' folds. Three sections, one
    per tier (catalogue.TIERS, HMC#311), reached from Home's + tile."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    def tile(c) -> str:
        note = (t("store.installed") if c["installed"] else t("store.available") if c["why"] is None
                else store_why(c["why"].split(":")[0]))
        check = (f'<span class="hmc-tile__check" role="img" aria-label="{e(t("store.installed_aria"))}">&#10003;</span>'
                 if c["installed"] else "")
        mono = f'<span class="hmc-tile__mono" aria-hidden="true">{e(c["title"][:1].upper())}</span>'
        return (f'<li><a class="hmc-tile hmc-tile--product" href="/_hmc/registry/catalogue/{e(c["product"])}">'
                f'{check}{catalogue_icon(c.get("icon")) or mono}'
                f'{tile_name(c["title"])}'
                f'<span class="hmc-tile__note">{e(note)}</span></a></li>')
    # catalogue.TIERS keeps the English; the page says a known tier in the request's language
    body = "".join(
        f'<h2 id="tier-{e(key)}">{e(tier_say(key, title))}</h2><p class="hmc-hint">{e(tier_say(key, hint, "hint"))}</p>'
        + (f'<ul class="hmc-apps">{"".join(tile(c) for c in rows)}</ul>' if rows
           else f'<p class="hmc-muted">{e(t("store.tier_empty"))}</p>')
        for (key, title, hint), rows in sections)
    return layout(t("store.title"), err + body, user, back="/_hmc/registry", here="registry")


def store_why(word: str) -> str:
    """A tile's note: catalogue's reason word (`blocked`, ...) in the request's language."""
    return {"adapter only": t("store.why.adapter"), "blocked": t("store.why.blocked"),
            "already in HMC": t("store.why.already"),
            "no Linux arm64 image": t("store.why.arm64")}.get(word, word)


def tier_say(key: str, english: str, part: str = "title") -> str:
    """catalogue.TIERS's title or hint for `key` in the request's language; English for a tier
    the catalogue file does not know."""
    known = {("hm", "title"): t("store.tier.hm"), ("hm", "hint"): t("store.tier.hm_hint"),
             ("system", "title"): t("store.tier.system"), ("system", "hint"): t("store.tier.system_hint"),
             ("deploy", "title"): t("store.tier.deploy"), ("deploy", "hint"): t("store.tier.deploy_hint")}
    return known.get((key, part), english)


def product_page(user, c: dict, versions: list[dict], restorable: dict | None = None,
                 error: str = "", install: dict | None = None, asked: dict | None = None,
                 waiting: list[dict] | None = None) -> str:
    """One product: what it is and Install, a version per image, the newest its registry lists
    preselected (HMC does not police a third-party product's versions).
    Installed: Install is shown greyed out. Uninstall is not here, deliberately: it is each
    app's Redeploy fold. `restorable` (offsite.restorable) offers an app's data back from an
    opened copy (docs/architecture.md), checked: a host that opened one is putting things back.
    `asked`: a person's open instance request (instreq, HMC#670); it fills the instance's name
    and display name, and the page offers Refuse beside Install.
    `waiting`: apps of the product a restored HMC knows (away.rows). An HM app's instances each get
    their own Install, a third-party product's apps come together."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    restorable = restorable or {}
    asked = asked or {}
    cannot = "".join(f"<li>{e(x)}</li>" for x in c["cannot"])
    again = c["tier"] == "hm" and c["installed"]    # HMC#670: a further instance, under its own name
    off = (c["installed"] and not again) or c["why"] is not None
    def pick(v) -> str:
        opts = "".join(f'<option value="{e(tag)}"{" selected" if tag == v["default"] else ""}>{e(tag)}'
                       f'{e(t("store.tested")) if tag == v["pinned"] else ""}</option>' for tag in v["tags"])
        hint = (e(t("store.versions_failed", repo=v["repo"], error=v["error"])) if v["error"]
                else e(t("store.versions", repo=v["repo"])))
        return (f'<div class="field"><label for="cv-{e(v["app"])}">{e(t("store.version", app=v["app"]))}</label>'
                f'<select id="cv-{e(v["app"])}" name="{e(v["app"])}"{" disabled" if off else ""}>{opts}</select>'
                f'<p class="hmc-hint">{hint}</p></div>')
    back = [(a, restorable[a]) for a in c["apps"] if a in restorable]
    def data_back(a, p) -> str:
        return (f'<label class="hmc-check"><input type="checkbox" role="switch" name="restore" value="1" checked> '
                f'{e(t("store.restore", app=a, where=OFFSITE_LABEL.get(p["kind"], p["kind"]), when=_when(p["time"])))}'
                f'</label>')
    waiting = waiting or []
    hm = c["tier"] == "hm"
    def forget(name: str = "") -> str:
        return (f'<form method="post" action="/_hmc/registry/catalogue/{e(c["product"])}/forget" class="hmc-inline">'
                f'<input type="hidden" name="name" value="{e(name)}">'
                f'<button class="btn-danger" type="submit">{e(t("store.away_forget"))}</button></form>')
    empty = (f'<p class="hmc-hint">{e(t("store.away_empty"))} '
             f'<a href="/_hmc/system/offsite">{e(t("store.away_open"))}</a></p>')
    returning = "".join(
        f'<section class="card"><h2>{e(w["label"] or w["name"])}</h2><p class="hmc-muted">{e(t("store.away", app=w["app"]))}</p>'
        f'<form method="post" action="/_hmc/registry/catalogue/{e(c["product"])}/install" class="hmc-form">'
        f'<input type="hidden" name="name" value="{e(w["app"])}">'
        + (data_back(w["app"], restorable[w["app"]]) if w["app"] in restorable else empty)
        + f'<button class="btn-primary" type="submit"{" disabled" if c["why"] else ""}>'
        f'{e(t("store.install", name=w["app"]))}</button></form>{forget(w["app"])}</section>'
        for w in waiting) if hm else ""
    offer = "".join(data_back(a, p) for a, p in back[:1]) + (        f'<p class="hmc-hint" data-status>{e(t("store.restore_also", apps=", ".join(a for a, _ in back[1:])))}</p>'
        if back[1:] else "") + (empty if waiting and not hm and not back else "")
    state = (t("store.instances", apps=", ".join(c["instances"])) if again
             else t("store.installed_state") if c["installed"] else c["why"] if c["why"] else "")
    named = (f'<div class="field"><label for="ci-name">{e(t("store.instance_name"))}</label>'
             f'<input id="ci-name" name="name" required pattern="[a-z][a-z0-9]{{1,23}}" autocomplete="off" '
             f'value="{e(asked.get("name", ""))}" placeholder="{e(c["product"])}anna">'
             f'<p class="hmc-hint">{e(t("store.instance_hint"))}</p></div>'
             f'<div class="field"><label for="ci-display">{e(t("store.display_name"))}</label>'
             f'<input id="ci-display" name="display" maxlength="40" autocomplete="off" value="{e(asked.get("display", ""))}">'
             f'<p class="hmc-hint">{e(t("store.display_hint"))}</p></div>') if again else ""
    if asked and again:
        named += f'<input type="hidden" name="request" value="{asked["id"]}">'
        note = (f'<div class="hmc-flash" role="status"><p>{e(t("store.asked", who=asked["who"], name=asked["name"]))}</p>'
                + (f'<p>{e(asked["note"])}</p>' if asked.get("note") else "") + '</div>')
        refuse = (f'<form method="post" action="/_hmc/registry/catalogue/{e(c["product"])}/refuse" class="hmc-inline">'
                  f'<input type="hidden" name="request" value="{asked["id"]}">'
                  f'<button class="btn-danger" type="submit">{e(t("store.refuse"))}</button></form>')
    else:
        note = refuse = ""
    act = (f'<form method="post" action="/_hmc/registry/catalogue/{e(c["product"])}/install" class="hmc-form">'
           + named + "".join(pick(v) for v in versions) + ("" if off else offer)
           + f'<button class="btn-primary" type="submit"{" disabled" if off else ""}>'
           + e(t("store.install_another", name=c["title"]) if again else t("store.install", name=c["title"])) + '</button>'
           + (f'<p class="hmc-muted">{e(state)}</p>' if state else "") + '</form>') + refuse
    if waiting and hm:
        # the product's own name is one of those that wait, or a new instance is asked for by name
        act = returning + ("" if any(w["app"] == c["product"] for w in waiting) and not again else act)
    elif waiting:
        act = (f'<p class="hmc-muted">{e(t("store.away", app=", ".join(w["app"] for w in waiting)))}</p>'
               + act + forget())
    install = install or {}
    last = install.get("last")
    if install.get("running"):
        status = f'<p class="hmc-flash" role="status">{e(t("store.running"))}</p>'
    elif last and last["result"] != "ok":
        status = (f'<p class="hmc-error" role="alert">'
                  f'{e(t("store.last", when=_when(last["ts"]), detail=last["detail"]))}</p>')
    elif last and not c["installed"]:
        # installed, then uninstalled since: the line is history, not news
        status = f'<p class="hmc-muted">{e(t("store.last", when=_when(last["ts"]), detail=last["detail"]))}</p>'
    else:
        status = ""
    limits = fold(e(t("store.cannot")), f'<ul>{cannot}</ul>', sub=str(len(c["cannot"]))) if cannot else ""
    body = (f'{status}{note}<p>{e(c["summary"])}</p><p class="hmc-hint" data-status>'
            f'{e(t("store.apps", apps=", ".join(c["apps"]) or t("store.apps_none")))}</p>{act}{limits}')
    return layout(c["title"], err + body, user, back="/_hmc/registry/catalogue", here="registry")


def registry_page(user, apps, flash: str = "", error: str = "", links=(), managed=()) -> str:
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    def app_fold(a):
        key, title = (a, a) if isinstance(a, str) else (a["app"], a["name"])
        adapter = isinstance(a, str) or a["state"] == "adapter"
        fallback = f"/_hmc/ops/{e(key)}" if adapter else f"/_hmc/registry/{e(key)}"
        # no adapters in what a person reads (HMC#311): the row's state stays the DB's word
        # and the DB's 'enrolled' reads "installed": an app comes from the App Store, there is no enrolling
        state = (t("apps.st.not_installed") if isinstance(a, str) else t("apps.st.catalogue") if adapter
                 else t("apps.st.installed") if a["state"] == "enrolled"
                 else t("apps.st.pending") if a["state"] == "pending" else a["state"])
        return (f'<a class="foldsec foldlink hmc-approw" id="app-{e(key)}" href="{fallback}">{app_icon(a)}'
                f'<span class="hmc-approw__name">{e(title)}</span><span class="fold-sub">{e(state)}</span></a>')
    hm = "".join(app_fold(a) for a in apps if a["state"] != "adapter")
    cat = "".join(app_fold(a) for a in apps if a["state"] == "adapter")
    cat += "".join(app_fold(a) for a in managed)
    table = (f'<h2>{e(t("apps.hm"))}</h2>' + (hm or f'<p class="hmc-muted">{e(t("apps.nothing"))}</p>')
             + f'<p><a class="btn" href="/_hmc/registry/catalogue">{e(t("apps.store"))}</a></p>')
    # the catalogue itself is Home's + tile (HMC#311)
    deployments = f'<h2>{e(t("apps.catalogue"))}</h2>' + (cat or f'<p class="hmc-muted">{e(t("apps.none"))}</p>')
    def edit_fold(l) -> str:
        """Everything about a link but its id is editable after it is added
       : name and address in one form, the icon below."""
        lid = e(l["id"])
        act = f'/_hmc/registry/links/{lid}/icon'
        remove = (f'<form method="post" action="{act}"><input type="hidden" name="action" value="remove">'
                  f'<button type="submit">{e(t("links.icon_remove"))}</button></form>' if l["icon"] else "")
        return fold(t("links.edit"), f"""<form method="post" action="/_hmc/registry/links/{lid}/edit">
{field(t("links.name"), "name", l["name"], required="required", id_=f"le-{lid}-name")}
{field(t("links.address"), "url", l["url"], "url", required="required", id_=f"le-{lid}-url")}
<button class="btn-primary" type="submit">{e(t("form.save"))}</button></form>
<h3>{e(t("links.icon"))}</h3>
<form method="post" action="{act}"><input type="hidden" name="action" value="site">
<button type="submit">{e(t("links.icon_site"))}</button></form>
<form method="post" action="{act}" enctype="multipart/form-data"><input type="hidden" name="action" value="upload">
<div class="field">{icon_form()}</div><button type="submit">{e(t("links.upload"))}</button></form>{remove}""")
    link_rows = "".join(
        f'<li class="card hmc-row hmc-link"><span class="hmc-tile">{link_icon(l)}</span>'
        f'<strong>{e(l["name"])}</strong><code>{e(l["url"])}</code>'
        f'{edit_fold(l)}'
        f'<form method="post" action="/_hmc/registry/links/{e(l["id"])}/delete">'
        f'<button class="btn-danger" type="submit">{e(t("links.remove", name=l["name"]))}</button></form></li>' for l in links)
    link_list = f'<ul class="hmc-list">{link_rows}</ul>' if links else ""
    add = f"""<form method="post" action="/_hmc/registry/links" enctype="multipart/form-data">
<p class="hmc-hint">{e(t("links.add_hint"))}</p>
{field(t("links.id"), "id", "", autocapitalize="none", spellcheck="false", required="required", id_="l-id",
       hint=t("links.id_hint"))}
{field(t("links.name"), "name", "", required="required", id_="l-name")}
{field(t("links.address"), "url", "", "url", placeholder="https://grafana.example.com/", required="required", id_="l-url")}
<fieldset class="field hmc-choices"><legend>{e(t("links.icon"))}</legend>
<div><label><input type="radio" name="icon_source" value="site" checked> {e(t("links.src_site"))}</label>
<label><input type="radio" name="icon_source" value="upload"> {e(t("links.src_upload"))}</label>
<label><input type="radio" name="icon_source" value="none"> {e(t("links.src_none"))}</label></div>
{icon_form()}
<p class="hmc-hint">{e(t("links.icon_hint"))}</p></fieldset>
<button class="btn-primary" type="submit">{e(t("links.add"))}</button>
</form>"""
    # an empty list has one thing to do, so its form is open (hmkit blocks/settings.md)
    link_form = fold(t("links.add_title"), add) if links else add
    return layout(t("view.registry"), err + table + deployments
                  + f"<h2>{e(t('links.title'))}</h2>" + link_list + link_form,
                  user, flash=flash, here="registry", top=True)


LEVELS = ("fail", "warn", "info", "pass")


def log_box(lines: list[tuple[str, str]]) -> str:
    """A report or log as lines of (level, text), with a Copy button top right
    and a level filter (a gate report is read to find the
    one FAIL and pasted into a chat). The toolbar is `hidden` until hmc.js
    wires it, so with JavaScript off every line shows and nothing is dead."""
    counts = {lv: sum(1 for l, _ in lines if l == lv) for lv in LEVELS}
    only_pass = counts["pass"] == len(lines)
    chips = "".join(
        f'<label class="hmc-log__lvl st-{lv}"><input type="checkbox" value="{lv}"'
        f'{" checked" if lv != "pass" or only_pass else ""}> {lv.upper()} <span class="fold-n">{n}</span></label>'
        for lv, n in counts.items() if n)
    items = "".join(f'<li class="st-{e(lv)}" data-level="{e(lv)}"><b>{e(lv.upper())}</b> {e(t)}</li>'
                    for lv, t in lines)
    return (f'<div class="hmc-log" data-log><div class="hmc-log__bar" hidden>'
            f'<div class="hmc-log__levels" role="group" aria-label="Show levels">{chips}</div>'
            f'<button type="button" class="btn-quiet hmc-log__copy" data-copy>Copy</button></div>'
            f'<ul class="hmc-report">{items}</ul></div>')


def copy_block(text: str) -> str:
    """A <pre> to paste somewhere else, with the same Copy button."""
    return (f'<div class="hmc-log" data-log><div class="hmc-log__bar" hidden>'
            f'<button type="button" class="btn-quiet hmc-log__copy" data-copy>Copy</button></div>'
            f'<pre class="hmc-copy">{e(text)}</pre></div>')


def gate_html(report: dict | None) -> str:
    if not report:
        return ""
    out = []
    if report.get("error"):
        out.append(f'<p class="hmc-error">{e(report["error"])}</p>')
    for tool in ("contract-check", "mount-check"):
        rep = report.get(tool)
        if isinstance(rep, str):
            out.append(f"<h3>{tool}</h3>{copy_block(rep)}")
        elif isinstance(rep, dict):
            lines = [((r.get("status") or "info").lower(),
                      f'{r.get("check")}{(": " + r["why"]) if r.get("why") else ""}')
                     for r in rep.get("results", [])]
            out.append(f"<h3>{tool}: {e(t('app.gate_pass')) if rep.get('passed') else e(t('app.gate_fail'))}</h3>{log_box(lines)}")
    return "".join(out)


def contract_item(app: str, report: dict | None) -> str:
    """The contract check as a sub fold like the others of Status and update: its answer in the
    summary, open only when it failed."""
    reps = [r for r in ((report or {}).get(tool) for tool in ("contract-check", "mount-check")) if isinstance(r, dict)]
    failed = bool((report or {}).get("error")) or any(not r.get("passed") for r in reps)
    warned = sum((x.get("status") or "").lower() == "warn" for r in reps for x in r.get("results", []))
    said = [t("app.gate_fail") if failed else t("app.gate_pass")] if report else []
    said += [t("app.gate_warned", n=warned)] if warned else []
    sub = f'<span class="fold-sub">{e(" · ".join(said))}</span>' if said else ""
    return (f'<details class="folditem"{" open" if failed else ""}><summary>{e(t("app.contract"))}{sub}</summary>'
            f'<div class="fold-body"><form method="post" action="/_hmc/registry/{e(app)}/recheck">'
            f'<button type="submit">{e(t("app.recheck"))}</button></form>{gate_html(report)}</div></details>')


# --- An app's own menu nodes on the web page (contract 1.71 §4 Menu, HMC#557 phase 2b) -------
# The native clients draw the same nodes from `menu/apps/<app>`; here each top-level node is a row
# after HMC's, to a page of its own (a group at `/_hmc/apps/<app>/menu/<id>`, any other node at
# `/_hmc/registry/<app>/menu/<id>`), and every form posts to HMC at the latter, which forwards it as
# the proxy does and answers that page: with JavaScript off a form still works, and with it hmc.js
# swaps the answer into the node's `data-menu-node`.

def menu_url(app: str, ident: str, query: str = "") -> str:
    return f"/_hmc/registry/{quote(app)}/menu/{quote(ident)}" + (f"?{query}" if query else "")


def menu_text(v) -> str:
    """An app's title or label in the request's language when the app wrote one for it (§13: a
    text per language), else appmenu.text's English. appmenu.text stays English for the menu API."""
    if isinstance(v, dict) and v.get(lang()):
        return str(v[lang()])
    return appmenu.text(v)


_LINKABLE = re.compile(r"^(?:/[^\s/][^\s]*|https?://[^\s]+)$")


def fact_value(v) -> str:
    """A fact's text, escaped; an address (a path on this origin, or an http(s) URL with no
    space) is a link that opens in a new tab. hmbi's Exposures listed each wall display's address
    as text, and the operator had to copy it to try one (2026-12-07: "I need links to test")."""
    t = menu_text(v)
    if isinstance(t, str) and _LINKABLE.match(t):
        return f'<a href="{e(t)}" target="_blank" rel="noopener">{e(t)}</a>'
    return e(t)


def menu_anchor(ident: str) -> str:
    """The id an app's node fold carries on the app's page, so a link can name it
    (`/_hmc/registry/<app>#menu-<id>`, its slashes as dashes)."""
    return "menu-" + re.sub(r"[^A-Za-z0-9_-]", "-", ident)


def app_link(base: str, href: str) -> str:
    """An app's own `link` (contract 2.10): its relative href against the app's address; `.` is the
    app's home page."""
    return (base or "").rstrip("/") + "/" + re.sub(r"^(?:\./)+|^\.$", "", href)


def group_url(app: str, ident: str) -> str:
    """An app's group, a page of its own: its children as rows (hmkit blocks/settings.md "A menu node
    is a page"). Any other node is at `menu_url`."""
    return f"/_hmc/apps/{quote(app)}/menu/{quote(ident)}"


def app_menu_rows(app: str, nodes: list, base: str = "") -> str:
    """Each node a row (hmkit blocks/settings.md "A menu node is a page"): a group opens its page
    (`group_url`), an app's own link (2.10) the app's page, any other node its page (`menu_url`).
    A row names its node by `menu_anchor`. For: no row fetches its body after load."""
    out = []
    for n in nodes:
        kind = n.get("kind")
        if kind == "form" and len(n.get("form") or []) == 1 and not n.get("read"):
            # one input is no page of its own: it opens in the list, and answers on its page
            title = menu_text(n.get("title")) or n["id"]
            out.append(fold(e(title), menu_form(menu_url(app, n["id"]), n, {}, submit_label(n, n, title), prefix=n["id"]),
                            anchor=menu_anchor(n["id"]), node=n["id"]))
            continue
        href = (app_link(base, n["href"]) if kind == "link" else
                group_url(app, n["id"]) if kind == "group" else menu_url(app, n["id"]))
        out.append(menuweb.link_row(href, menu_text(n.get("title")) or n["id"],
                                    node=n["id"], anchor=menu_anchor(n["id"])))
    return "".join(out)


def status_facts(nodes: list, body_of) -> str:
    """The app's own facts of its `status` place (contract 2.27), drawn in Status and update under
    HMC's: one place says how the app is doing. Nothing is a page of its own."""
    return "".join(f'<div data-menu-node class="hmc-status-own" id="{e(menu_anchor(n["id"]))}">{body_of(n)}</div>'
                   for n in nodes)


def plugin_rows(app: str, nodes: list, base: str = "", body_of=None) -> str:
    """The Plugins card ("state on the top level, no need to press to see it;
    a plugin a button opening one page with all its states and controls"). The `state` facts node
    (its id's last part) is drawn on the card, `body_of(node)` its server-rendered body; any other
    node is a row to its page, as `app_menu_rows` draws it (a plugin group's page shows every
    child at once, `plugin_part`). An app wrapping all its plugins in one group (its id `plugins`)
    is drawn as its children: the card already says Plugins."""
    out = []
    for n in nodes:
        kind = n.get("kind")
        if kind == "group" and n["id"].rsplit("/", 1)[-1] == "plugins" and "children" in n:
            out.append(plugin_rows(app, n["children"], base, body_of))
        elif kind == "facts" and n["id"].rsplit("/", 1)[-1] == "state":
            out.append(plugin_part(app, n, base, body_of))
        else:
            out.append(app_menu_rows(app, [n], base))
    return "".join(out)


def plugin_count(nodes: list) -> int:
    """The plugins behind the row: each node but the state card, a wrapper's children for it."""
    return sum(plugin_count(n["children"]) if n.get("kind") == "group" and n["id"].rsplit("/", 1)[-1] == "plugins"
               and "children" in n else n["id"].rsplit("/", 1)[-1] != "state" for n in nodes)


def plugin_part(app: str, n: dict, base: str = "", body_of=None) -> str:
    """One node drawn open under its caption, its body (`body_of(node)`) read while the page renders.
    Its own `data-menu-node` is what hmc.js swaps when a form in it is posted, so the part answers in
    place. The part carries the node's anchor, so a link to it lands on the part."""
    title, kind = menu_text(n.get("title")) or n["id"], n.get("kind")
    if kind == "link":
        return f'<p class="hmc-menu-link"><a href="{e(app_link(base, n["href"]))}">{e(title)}</a></p>'
    if kind == "group" and "children" in n:
        inner = "".join(plugin_part(app, c, base, body_of) for c in n["children"])
    else:
        inner = f'<div data-menu-node>{body_of(n) if body_of else ""}</div>'
    return part(e(title), inner, menu_anchor(n["id"]))


def _tree_set(key: str, label: str, choices: list, labels: dict, picked: list, opener: str) -> str:
    """A `set` with `tree` (contract 2.16): path choices nested under the longest other choice each
    starts with plus `/`, every node a checkbox. A node with children has a twist button (hmc.js) and
    starts closed unless something under it is ticked; with JavaScript off every level shows. Ticking
    a node ticks what is under it as well (hmc.js), each left editable: a tick is its node alone (2.17)."""
    kids: dict = {c: [] for c in choices}
    roots = []
    for c in choices:
        # the longest choice that is a `/` prefix of it, by its own prefixes: a tree of every file
        # in an archive is thousands of choices, too many to compare each with each
        parts = c.split("/")
        parent = next((p for p in ("/".join(parts[:n]) for n in range(len(parts) - 1, 0, -1)) if p in kids), None)
        (kids[parent] if parent else roots).append(c)

    def node(c: str) -> str:
        name = menu_text(labels.get(c)) or c.rsplit("/", 1)[-1]
        box = (f'<label class="hmc-check"><input type="checkbox" name="{e(key)}" value="{e(c)}"'
               f'{" checked" if c in picked else ""}> {e(name)}</label>')
        if not kids[c]:
            return f'<li><div class="hmc-tree__row">{box}</div></li>'
        opened = any(p.startswith(c + "/") for p in picked)
        twist = (f'<button type="button" class="hmc-tree__twist" aria-expanded="{str(opened).lower()}" '
                 f'aria-label="{e(opener)} {e(name)}"></button>')
        return (f'<li class="hmc-tree__branch{" hmc-tree--open" if opened else ""}"><div class="hmc-tree__row">{twist}{box}</div>'
                f'<ul>{"".join(node(k) for k in kids[c])}</ul></li>')
    return (f'<fieldset class="field hmc-tree"><legend>{e(label)}</legend>'
            f'<ul>{"".join(node(r) for r in roots)}</ul></fieldset>')


def _menu_input(x: dict, value, fid: str) -> str:
    """One input of a §13 action form or a menu form (§4 Menu: `set`, `lines`, `file`)."""
    key, typ, label = x["key"], x.get("type", "string"), menu_text(x.get("label")) or x["key"]
    hint = menu_text(x.get("help"))
    labels = x.get("choices_labels") or {}
    if typ == "bool":
        on = " checked" if value is True or str(value).lower() in ("1", "true", "on", "yes") else ""
        return (f'<div class="field"><label class="hmc-check"><input id="{e(fid)}" type="checkbox" role="switch" '
                f'name="{e(key)}" value="true"{on}> {e(label)}</label></div>')
    if typ == "enum":
        cur = "" if value is None else str(value)
        opts = [(str(c), menu_text(labels.get(str(c))) or str(c)) for c in x.get("choices") or []]
        if cur not in [c for c, _ in opts]:
            opts.insert(0, ("", t("task.choose")))
        return select_field(label, key, opts, cur, fid)
    if typ == "set" and x.get("tree"):
        return _tree_set(key, label, [str(c) for c in x.get("choices") or []], labels,
                         value if isinstance(value, list) else [], t("menu.tree_open"))
    if typ == "set":
        picked = value if isinstance(value, list) else []
        boxes = "".join(f'<label class="hmc-check"><input type="checkbox" name="{e(key)}" value="{e(str(c))}"'
                        f'{" checked" if c in picked else ""}> {e(menu_text(labels.get(str(c))) or str(c))}</label>'
                        for c in x.get("choices") or [])
        return f'<fieldset class="field"><legend>{e(label)}</legend>{boxes}</fieldset>'
    if typ in ("lines", "items"):
        shown = "\n".join(map(str, value)) if isinstance(value, list) else ""
        hint = hint or (t("menu.lines") if typ == "lines" else t("menu.items"))
        return (f'<div class="field"><label for="{e(fid)}">{e(label)}</label>'
                f'<textarea id="{e(fid)}" name="{e(key)}" rows="5" spellcheck="false" '
                f'aria-describedby="{e(fid)}-hint">{e(shown)}</textarea>'
                f'<p class="hmc-hint" id="{e(fid)}-hint">{e(hint)}</p></div>')
    if typ == "file":
        accept = f' accept="{e(",".join(x["accepts"]))}"' if x.get("accepts") else ""
        if x.get("max_bytes") and not hint:
            hint = (t("menu.max_mb", n=x["max_bytes"] // 1048576 or 1) if x["max_bytes"] >= 1048576
                    else t("menu.max_bytes", n=x["max_bytes"]))
        desc = f' aria-describedby="{e(fid)}-hint"' if hint else ""
        return (f'<div class="field"><label for="{e(fid)}">{e(label)}</label>'
                f'<input id="{e(fid)}" type="file" name="{e(key)}"{accept}{desc} required>'
                + (f'<p class="hmc-hint" id="{e(fid)}-hint">{e(hint)}</p>' if hint else "") + "</div>")
    shown = "" if value is None or typ == "secret" else str(value)
    kind = {"int": "number", "url": "url", "secret": "password", "date": "date",
            "datetime": "datetime-local"}.get(typ, "text")
    attrs = {"step": "1", "inputmode": "numeric"} if typ == "int" else \
        {"autocomplete": "off"} if typ == "secret" else {}
    if typ == "item" and not hint:
        hint = t("menu.item_id")
    return field(label, key, shown, kind, id_=fid, hint=hint, reveal=typ == "secret", **attrs)


def submit_label(node: dict, w: dict, label: str) -> str:
    """The word on a form's button. The page's title already names the form, so a label that repeats
    it says what the press does instead: Upload with a file, else Save. A confirmed form keeps its own
    name: Save on a reset would hide what it does."""
    if w.get("confirm") or label != menu_text(node.get("title")):
        return label
    return t("fm.upload") if any(x.get("type") == "file" for x in w.get("form") or []) else t("form.save")


def menu_form(action: str, w: dict, values: dict, button: str, prefix: str = "", beside: str = "") -> str:
    """A node's form, a create or an item action: multipart when it holds a file, the confirm
    word asked last, a danger button when it is destructive. `beside`: buttons in the submit's row."""
    inputs = w.get("form") or []
    pid = re.sub(r"[^a-z0-9-]", "-", (prefix or action).lower())
    body = "".join(_menu_input(x, values.get(x["key"], x.get("default")), f"m-{pid}-{x['key']}") for x in inputs)
    c = w.get("confirm")
    if c:
        body += field(menu_text(c.get("label")) or t("spc.type", word=c["word"]), "confirm", "",
                      id_=f"m-{pid}-confirm", hint=t("rt.type_word", word=c["word"]), status=True, autocomplete="off",
                      autocapitalize="none", spellcheck="false", required="required")
    multi = ' enctype="multipart/form-data"' if any(x.get("type") == "file" for x in inputs) else ""
    # a secret shown once stays on HMC's own page: hmc.js would swap it into the fold (data-full-page)
    once = " data-full-page" if w.get("once") else ""
    submit = f'<button class="{"btn-danger" if c else "btn-primary"}" type="submit">{e(button or t("rt.send"))}</button>'
    if beside:
        submit = f'<div class="hmc-commands">{submit}{beside}</div>'
    return f'<form method="post" action="{e(action)}"{multi}{once}>{body}{submit}</form>'


def menu_commands(app: str, node: dict) -> str:
    """A facts or resource node's `commands` (contract 2.7) as a row of buttons: an item action
    with no item, so the same form as one (a `form` or a `confirm` asks first, opened from its
    button), posting to `?command=<id>`. Empty when the node declares none."""
    commands = node.get("commands") or []
    # contract 2.13: a settings page's form, drawn under the values with its label on the button
    open_ = next((c for c in commands if c.get("open") and c.get("form") and not c.get("confirm")), None)
    url = lambda c: menu_url(app, node["id"], urlencode({"command": c["id"]}))
    say = lambda c: menu_text(c.get("label")) or c["id"]
    plain = lambda c: not (c.get("form") or c.get("confirm") or c.get("once"))
    forms, beside = [], ""
    for c in commands:
        action, label = url(c), say(c)
        if c is open_:
            continue
        if open_ and plain(c):
            # beside the open form's button, posting its own command: HMC sends a command only the
            # inputs of its own form, so the open form's ticks never reach it
            beside += f'<button type="submit" formaction="{e(action)}" formnovalidate>{e(label)}</button>'
        elif c.get("form") or c.get("confirm"):
            # the button only; its inputs and the confirm word open under the row when pressed, so
            # Reset, Destroy and Finish stay three buttons, not three forms down the page
            danger = " btn-danger" if c.get("confirm") else ""
            forms.append(f'<details class="hmc-command"><summary class="btn{danger}">{e(label)}</summary>'
                         + menu_form(action, c, {}, label, prefix=f"{node['id']}-cmd-{c['id']}") + "</details>")
        else:
            # a secret answered once stays on HMC's own page, as menu_form's (hmc.js data-full-page)
            once = " data-full-page" if c.get("once") else ""
            forms.append(f'<form method="post" action="{e(action)}"{once}><button type="submit">{e(label)}</button></form>')
    opened = menu_form(url(open_), open_, {}, submit_label(node, open_, say(open_)), prefix=f"{node['id']}-cmd-{open_['id']}",
                       beside=beside) if open_ else ""
    return opened + (f'<div class="hmc-commands">{"".join(forms)}</div>' if forms else "")


def _inline(a: dict) -> bool:
    """Contract 2.10: an action of one `string` input and no confirm is drawn in its item's row."""
    f = a.get("form") or []
    return len(f) == 1 and f[0].get("type", "string") == "string" and not a.get("confirm")


def menu_filters(app: str, node: dict, flt: str, page: str = "") -> str:
    """A resource's `filters` (contract 2.10) as links above its list, the shown one marked; the
    first is shown when none is named. `page`: the facts node the list sits in, whose page they open."""
    fl = node.get("filters") or []
    if not fl:
        return ""
    cur = flt if any(f["id"] == flt for f in fl) else fl[0]["id"]
    links = "".join(f'<a href="{e(menu_url(app, page or node["id"], urlencode({"filter": f["id"]})))}"'
                    + (' aria-current="true"' if f["id"] == cur else "") + f'>{e(menu_text(f.get("label")) or f["id"])}</a>'
                    for f in fl)
    return f'<nav class="hmc-filterlinks" aria-label="{e(t("menu.show"))}">{links}</nav>'


def menu_rows(app: str, node: dict, items: list, flt: str = "") -> str:
    """A resource's items as one row each (contract 2.10): title, facts as columns, then the actions
    at the row's end. An inline action's input sits in its fact's column, prefilled with the fact, and
    posts with its button through `form=`; an item that does not offer it shows the fact as text. The
    item's `note` is a second line under that input, else under the title."""
    acts = node.get("actions") or []
    keys: list[str] = []
    for it in items:
        keys += [k for k in (it.get("facts") or {}) if k not in keys]
    rows = []
    for n, it in enumerate(items):
        offered = it.get("actions")
        mine = [a for a in acts if offered is None or a["id"] in offered]
        inline = next((a for a in mine if _inline(a)), None)
        ikey = inline["form"][0]["key"] if inline else None
        facts, note = it.get("facts") or {}, menu_text(it.get("note"))
        note_html = f'<span class="hmc-note">{e(note)}</span>' if note else ""
        q = lambda a: urlencode({"action": a["id"], "item": it["id"], **({"filter": flt} if flt else {})})
        fid = f"r{n}-{re.sub(r'[^A-Za-z0-9_-]', '-', inline['id'])}" if inline else ""
        cells = []
        for k in keys:
            if k == ikey:
                x = inline["form"][0]
                cells.append(f'<td class="hmc-edit"><input form="{e(fid)}" name="{e(k)}" value="{e(str(facts.get(k) or ""))}" '
                             f'aria-label="{e(menu_text(x.get("label")) or k)}" autocomplete="off">{note_html}</td>')
                note_html = ""
            else:
                cells.append(f'<td data-key="{e(k)}">{fact_value(facts.get(k))}</td>' if facts.get(k) else '<td></td>')
        buttons = []
        for a in mine:
            label = menu_text(a.get("label")) or a["id"]
            url = menu_url(app, node["id"], q(a))
            if a is inline:
                buttons.append(f'<form id="{e(fid)}" method="post" action="{e(url)}"><button type="submit">{e(label)}</button></form>')
            elif a.get("form") or a.get("confirm"):
                danger = " btn-danger" if a.get("confirm") else ""
                buttons.append(f'<details class="hmc-command"><summary class="btn{danger}">{e(label)}</summary>'
                               + menu_form(url, a, {}, label, prefix=f"{it['id']}-{a['id']}") + "</details>")
            else:
                buttons.append(f'<form method="post" action="{e(url)}"><button type="submit">{e(label)}</button></form>')
        title = e(menu_text(it.get("title")) or it["id"])
        rows.append(f'<tr><th scope="row">{title}{note_html}</th>{"".join(cells)}'
                    f'<td class="hmc-row-acts">{"".join(buttons)}</td></tr>')
    head = "".join(f'<th scope="col">{e(k)}</th>' for k in keys)
    return (f'<div class="hmc-scroll"><table class="hmc-rows"><thead><tr><td></td>{head}<td></td></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def app_menu_node(user, row, node: dict, data, error: str = "", flash: str = "", values: dict | None = None,
                  once: tuple[str, str] | None = None, embedded: bool = False, flt: str = "",
                  kids: list | None = None, page: str = "", back: str = "", body_of=None) -> str:
    """One app node's page. `data` is what its read, list or load answered (a group's children for a
    load), None when there is nothing to read or the app did not answer. `back` is the parent's page;
    `body_of`, given for a plugin's group, draws each child open on the page (`plugin_part`)."""
    app, kind = row["app"], node.get("kind")
    url = menu_url(app, node["id"])
    out = [f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else "",
           f'<p role="status">{e(flash)}</p>' if flash else ""]
    if once:
        out.append(f'<div class="hmc-secret"><p role="status">{e(t("menu.once"))}</p>'
                   f'{copy_block(once[1])}</div>')
    if kind == "facts" and isinstance(data, dict):
        vals = data.get("values") or {}
        out.append(_facts([(menu_text(f.get("label")) or f["key"], fact_value(vals.get(f["key"])))
                           for f in node.get("fields") or []]) or f'<p class="hmc-muted">{e(t("menu.nothing_show"))}</p>')
        out.append(menu_commands(app, node))
        # contract 2.10: the facts node's lists in its card, each under a rule and its title
        for c, cdata, cerr in kids or []:
            out.append(f'<hr class="hmc-rule"><h3 class="hmc-subhead">{e(menu_text(c.get("title")) or c["id"])}</h3>'
                       + app_menu_node(user, row, c, cdata, error=cerr, embedded=True, flt=flt, page=node["id"]))
    elif kind == "log" and isinstance(data, dict):
        out.append(copy_block("\n".join(map(str, data.get("lines") or []))) if data.get("lines")
                   else f'<p class="hmc-muted">{e(t("menu.no_lines"))}</p>')
    elif kind == "series" and isinstance(data, dict):
        if data.get("state") != "ok":
            out.append(f'<p class="hmc-muted">{e(data.get("detail") or data.get("state") or "")}</p>')
        else:
            out.append(_facts([(menu_text(s.get("title")) or s.get("id", ""),
                                e(f'{s["points"][-1][1]:g} {s.get("unit", "")}'.strip()) if s.get("points")
                                else e(s.get("state") or t("menu.no_data"))) for s in data.get("series") or []]))
    elif kind == "resource":
        items = (data or {}).get("items") or [] if isinstance(data, dict) else []
        out.append(menu_commands(app, node))
        out.append(menu_filters(app, node, flt, page))
        if isinstance(data, dict):
            say = t("menu.add_first") if node.get("create") and not flt else t("menu.none_yet")
            out.append(menu_rows(app, node, items, flt) if items else f'<p class="hmc-muted">{e(say)}</p>')
        if node.get("create"):
            add = menu_form(menu_url(app, node["id"], "create=1"), node["create"], values or {}, t("mdl.add.button"), prefix="create")
            # an empty list has one thing to do, so its form is open (HMC#731)
            first = isinstance(data, dict) and not items and not flt
            out.append(add if first else fold(e(t("mdl.add.button")), add, open_=bool(error and values)))
    elif kind == "form":
        shown = {**((data or {}).get("values") or {} if isinstance(data, dict) else {}), **(values or {})}
        out.append(menu_form(url, node, shown, submit_label(node, node, menu_text(node.get("title"))), prefix=node["id"]))
    elif kind == "group":
        # a group's page: its load's answer, else its own children (a deep link names one, 2.10)
        kids = data if isinstance(data, list) else node.get("children")
        if isinstance(kids, list):
            rows = ("".join(plugin_part(app, c, row["base_path"], body_of) for c in kids) if body_of
                    else app_menu_rows(app, kids, row["base_path"]))
            out.append(rows or f'<p class="hmc-muted">{e(t("menu.nothing_here"))}</p>')
    body = "".join(out)
    if embedded:
        return body
    # data-menu-node: hmc.js answers its forms and filter links in place; a reload per Accept or
    # Skip lost the reader's place in a long list. A plugin group's page holds one per part instead.
    shown = body if body_of else f'<div data-menu-node>{body}</div>'
    return layout(menu_text(node.get("title")) or node["id"], shown, user,
                  here="registry", back=back or f"/_hmc/registry/{app}")


# --- Central admin (S3, docs/architecture.md §C2) -----------------------------------

# The four refs this stage knows, fixed (app/central.py CATALOG): label, its
# one non-secret field (name, label) if any, whether it also carries a secret,
# and the fixed choices as (value, shown) pairs. Every non-secret ref is a
# dropdown: the operator asked "which value? why would I have to type this?"
# of a free-text Timezone, and a typo there is a value every app accepts and
# then fails on. `detect` names what hmc.js may preselect from the browser
# while the ref is still unset.
#
# llm/openai has NO base_url field any more (1.03.0): it was stored and never
# pushed, and hmtrip and hmbi both call api.openai.com directly, so the field
# asked for a value nothing read.
def _zones() -> list[tuple[str, str]]:
    import zoneinfo
    legacy = ("Etc/", "SystemV/", "posix", "right/", "US/", "Canada/", "Mexico/", "Brazil/", "Chile/")
    names = sorted(z for z in zoneinfo.available_timezones()
                   if "/" in z and not z.startswith(legacy))
    return [("UTC", "UTC")] + [(z, z.replace("_", " ")) for z in names]


LANGUAGES = [("en", "English"), ("ru", "Русский"), ("hy", "Հայերեն"), ("uk", "Українська"),
             ("de", "Deutsch"), ("fr", "Français"), ("es", "Español"), ("it", "Italiano")]
# Light and dark follow the device, never the household (hmkit design/style.md
# "Theme switching"): a household Dark made HMC and hmtrip dark while HMArchive followed the phone.
# Tron went in 4.01.0 ("concentrate on proper light and dark modes"), so Auto is
# the one value: no page offers the choice, and the ref stays only so an app that declares it resolves.
THEMES = [("auto", "Auto (follows the device)")]

CATALOG_META = {
    "llm/openai": {"label": "OpenAI key", "field": None, "secret": True, "choices": None},
    "llm/anthropic": {"label": "Anthropic key", "field": None, "secret": True, "choices": None},
    "llm/gemini": {"label": "Google key", "field": None, "secret": True, "choices": None},
    "hm/timezone": {"label": "Household timezone", "field": ("value", "Timezone"), "secret": False,
                    "choices": _zones(), "detect": "tz"},
    "hm/language": {"label": "Household language", "field": ("value", "Language"), "secret": False,
                    "choices": LANGUAGES, "detect": "lang"},
    "hm/theme": {"label": "Household theme", "field": ("value", "Theme"), "secret": False,
                 "choices": THEMES},
}


# Values a choice no longer offers but still accepts, stored as their replacement: a setup file or
# a client written before 2.92.0 still says "dark", and refusing it would fail a whole onboarding.
RETIRED = {"hm/theme": {"light": "auto", "dark": "auto", "tron": "auto"}}


def choice_ok(ref_id: str, value: str) -> bool:
    choices = CATALOG_META[ref_id]["choices"]
    return not choices or value in {c for c, _ in choices} or value in RETIRED.get(ref_id, {})


def current_choice(ref_id: str, value):
    """The stored form of a choice: a retired value becomes its replacement."""
    return RETIRED.get(ref_id, {}).get(value, value) if isinstance(value, str) else value


# The three states of a secret ref's stored value (central.stored_state), as plain text.
STORED_TEXT = {
    "stored": "Stored encrypted",
    "not-stored": "Not stored: typed values are dropped",
    "not-stored-yet": "Not stored yet: type it once to store it",
}


def stored_text(row) -> str:
    """The stored-value state of a secret ref row as plain text, or "" when no secret is
    set. central is imported here, not at the top: central -> registry -> settings imports
    central.fp, so a top-level import from this module closes that loop."""
    from . import central
    return STORED_TEXT.get(central.stored_state(row), "")


def stored_say(row) -> str:
    """stored_text in the request's language; stored_text keeps its English, which the Keys
    page compares."""
    from . import central
    state = central.stored_state(row)
    return t(f"ref.stored.{state}") if state in STORED_TEXT else ""


def language_field(row, typed: str | None = None) -> str:
    """The household's language, first on Settings › Household."""
    fname, _ = CATALOG_META["hm/language"]["field"]
    current = (json.loads(row["fields_json"]) if row and row["fields_json"] else {}).get(fname, "") if typed is None else typed
    blank = "" if current else f'<option value="" selected>{e(t("ref.choose"))}</option>'
    opts = blank + "".join(f'<option value="{e(c)}"{" selected" if c == current else ""}>{e(name)}</option>'
                           for c, name in CATALOG_META["hm/language"]["choices"])
    return (f'<div class="field"><label for="hh-language">{e(t("ref.language"))}</label>'
            f'<select id="hh-language" name="language"{"" if current else ' data-detect="language"'}>{opts}</select></div>')


def household_fold(language: str, values: dict, tz: str, can_ask: bool, error: str = "", note: str = "") -> str:
    """Settings › Household: the language, then the location with the timezone, one Save (HMC#731)."""
    return fold(e(t("settings.household")), location_form(
        values, tz, can_ask, error, note, lead=f'{language}<h3 class="hmc-subhead">{e(t("loc.title"))}</h3>\n'),
        open_=bool(error or note))


def location_form(values: dict, tz: str, can_ask: bool, error: str = "", note: str = "",
                  action: str = "/_hmc/admin/location", price: bool = True, lead: str = "") -> str:
    """Settings, Location (docs/architecture.md): country, city, postcode, address top down,
    the household timezone (hm/timezone, pushed to every app) and the electricity price with its
    Ask AI button. `values` holds every settings.LOCATION key, saved or as typed. A level below an
    empty one is disabled; with JavaScript off a new country's cities appear after Save, and
    hmc.js enables the next level as the one above is filled. `note` is the AI's answer, shown
    while its price sits unsaved in the field. `lead`: fields above the country, in the same form."""
    from . import homemap, places
    v = values
    cc, city, zip_ = v["location.country"], v["location.city"], v["location.zip"]
    off = lambda parent: {} if parent else {"disabled": "disabled"}
    ll = lambda pt: f' data-ll="{pt[0]},{pt[1]}"' + (f' data-r="{pt[2]}"' if len(pt) > 2 else "") if pt else ""
    copts = f'<option value="">{e(t("set.opt.unset"))}</option>' + "".join(
        f'<option value="{e(c)}"{ll(places.point(c))}{" selected" if c == cc else ""}>{e(n)}</option>'
        for c, n in places.countries())
    cities = "".join(f'<option value="{e(n)}" data-tz="{e(z)}"{ll(places.point(cc, n))}></option>'
                     for n, z in places.cities(cc).items())
    home = places.home(v | {"timezone": tz})
    pin = (float(v["location.lat"]), float(v["location.lon"])) if v["location.lat"] and v["location.lon"] else None
    # The map (docs/architecture.md): drawn by the server, so it shows with JavaScript off;
    # the zoom buttons and the tap that pins are hmc.js's, so they ship hidden.
    mapbox = f"""<div class="field hmc-map" data-map data-radius-city="{places.RADIUS['city']}" data-radius-postcode="{places.RADIUS['postcode']}" data-radius-address="{places.RADIUS['address']}">
<div class="hmc-map-box">{homemap.svg(home, pin)}</div>
<div class="hmc-map-zoom" hidden><button class="btn" type="button" data-zoom="1" aria-label="{e(t("loc.zoom_in"))}">+</button><button class="btn" type="button" data-zoom="-1" aria-label="{e(t("loc.zoom_out"))}">−</button><button class="btn" type="button" data-recentre>{e(t("loc.recentre"))}</button><button class="btn" type="button" data-unpin>{e(t("loc.unpin"))}</button></div>
<input type="hidden" name="lat" value="{e(v['location.lat'])}"><input type="hidden" name="lon" value="{e(v['location.lon'])}">
<p class="hmc-hint" data-status data-map-caption>{e(map_caption(home))}</p>
<p class="hmc-hint" data-status>{e(t("loc.map_note", attribution=homemap.ATTRIBUTION))}</p></div>"""
    tzs = ('<option value=""' + ("" if tz else " selected") + f'>{e(t("set.opt.unset"))}</option>' + "".join(
        f'<option value="{e(c)}"{" selected" if c == tz else ""}>{e(name)}</option>' for c, name in _zones()))
    cur = v["ai.currency"]
    curopts = "".join(f'<option value="{c}"{" selected" if c == cur else ""}>{e(name)}</option>'
                      for c, name in (("EUR", "€ EUR"), ("USD", "$ USD")))
    asof = v["ai.kwh_price_as_of"]
    ask = (f'<button class="btn" type="submit" formaction="/_hmc/admin/location/ask-price" formnovalidate'
           f'{"" if can_ask else " disabled"}>{e(t("loc.ask"))}</button>')
    ask_hint = t("loc.ask_hint") if can_ask else t("loc.ask_needs")
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    said = f'<p class="hmc-hint" role="status">{e(note)}</p>' if note else ""
    kwh = v["ai.kwh_price"]
    # The setup flow's page (docs/architecture.md) asks the place only; the price is Settings'.
    prices = f"""<div class="field"><label for="loc-currency">{e(t("set.ai.currency"))}</label><select id="loc-currency" name="currency">{curopts}</select></div>
<div class="field"><label for="loc-price">{e(t("set.ai.kwh_price"))}</label>
<div class="hmc-price"><input id="loc-price" name="kwh_price" value="{e(kwh)}" inputmode="decimal" autocomplete="off" aria-describedby="loc-price-hint">{ask}</div>
<p class="hmc-hint" id="loc-price-hint">{e(ask_hint)}{e(t("loc.as_of", date=asof) if asof else "")} {e(t("loc.taxes"))}</p>{said}</div>
""" if price else ""
    return f"""<form method="post" action="{e(action)}" class="hmc-form" data-location>
{err}{lead}<div class="field"><label for="loc-country">{e(t("set.location.country"))}</label>
<select id="loc-country" name="country">{copts}</select></div>
{field(t("set.location.city"), "city", city, id_="loc-city", list="loc-cities", autocomplete="off", hint=t("loc.city_hint"), **off(cc))}
<datalist id="loc-cities">{cities}</datalist>
{field(t("set.location.zip"), "zip", zip_, id_="loc-zip", autocomplete="off", **off(city))}
{field(t("set.location.address"), "address", v["location.address"], id_="loc-address", autocomplete="off", hint=t("loc.address_hint"), **off(zip_))}
{mapbox}
<div class="field"><label for="loc-tz">{e(t("ref.timezone"))}</label><select id="loc-tz" name="timezone"{"" if tz else ' data-detect="tz"'}>{tzs}</select>
<p class="hmc-hint">{e(t("loc.tz_hint"))}</p></div>
{prices}<p class="hmc-hint" data-status>{e(places.ATTRIBUTION)}</p>
<button class="btn-primary" type="submit">{e(t("form.save"))}</button>
</form>"""


@concise
def api_tokens_fold(rows, scopes, shown=None) -> str:
    """The "API tokens" fold (docs/architecture.md): who may call /_hmc/api/ops/*.
    `shown` is (name, token) right after creation: the only time the text exists
    here, so the fold opens on it. A revoked token stays listed, struck out, so
    the audit trail has a name to point at."""
    def when(ts):
        return e(time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))) if ts else e(t("time.never"))
    def edit(r):
        # Scopes change in place; the token text stays the same, so nothing on the caller's side moves.
        held = r["scopes"].split()
        ticks = "".join(f'<label><input type="checkbox" name="scope" value="{e(s)}"'
                        f'{" checked" if s in held else ""}> <code>{e(s)}</code></label>' for s in scopes)
        return (f'<details><summary>{e(t("tok.edit"))}</summary>'
                f'<form method="post" action="/_hmc/admin/api-tokens/{r["id"]}/scopes" class="hmc-form">'
                f'<fieldset class="field hmc-choices"><legend>{e(t("tok.scopes_of", name=r["name"]))}</legend>'
                f'<div>{ticks}</div></fieldset>'
                f'<button class="btn-primary" type="submit">{e(t("tok.save"))}</button></form></details>')
    items = "".join(
        f'<tr><th scope="row">{e(r["name"])}</th><td>{e(r["scopes"])}</td><td>{when(r["created_at"])}</td>'
        f'<td>{when(r["last_used_at"])}</td><td>'
        + (th("tok.revoked", when=when(r["revoked_at"])) if r["revoked_at"] else
           edit(r) +
           f'<form method="post" action="/_hmc/admin/api-tokens/{r["id"]}/revoke" class="hmc-inline">'
           f'<button class="btn-danger" type="submit">{e(t("tok.revoke"))}</button></form>')
        + "</td></tr>" for r in rows)
    table = (f'<div class="hmc-scroll"><table><thead><tr><th>{e(t("cert.name"))}</th><th>{e(t("tok.scopes"))}</th>'
             f'<th>{e(t("tok.created"))}</th><th>{e(t("tok.last_used"))}</th><th></th></tr></thead><tbody>{items}</tbody></table></div>'
             if rows else f'<p class="hmc-muted">{e(t("tok.none"))}</p>')
    boxes = "".join(f'<label><input type="checkbox" name="scope" value="{e(s)}"> '
                    f'<code>{e(s)}</code></label>' for s in scopes)
    new = ""
    if shown:
        new = (f'<p class="hmc-error" role="alert">{th("tok.shown", name=f"<b>{e(shown[0])}</b>")}</p>{copy_block(shown[1])}')
    form = (f'<form method="post" action="/_hmc/admin/api-tokens" class="hmc-form">'
            f'{field(t("cert.name"), "name", hint=t("tok.name_hint"))}'
            f'<fieldset class="field hmc-choices"><legend>{e(t("tok.scopes"))}</legend><div>{boxes}</div></fieldset>'
            f'<p class="hmc-hint">{th("tok.calls", path="<code>/_hmc/api/ops/*</code>", auth="<code>Authorization: Bearer</code>", scope="<code>apps.update</code>")}</p>'
            f'<button class="btn-primary" type="submit">{e(t("tok.create"))}</button></form>')
    live = sum(1 for r in rows if not r["revoked_at"])
    return fold(e(t("tok.title")), new + table + f"<h3>{e(t('tok.new'))}</h3>" + form, open_=bool(shown),
                sub=e(t("tok.active", n=live)))


def tvs_fold(tvs: list, error: str = "") -> str:
    """System › TVs (HMC#673): TVs in developer mode, HMTv installed and paired from here."""
    def act(tv, what, label, cls):
        return (f'<form method="post" action="/_hmc/admin/tvs/{e(tv["id"])}/{what}" class="hmc-inline">'
                f'<button class="{cls}" type="submit">{e(label)}</button></form>')
    rows = "".join(
        f'<tr><th scope="row">{e(tv["name"])}</th><td>{e(tv["host"])}</td><td>{e(tv["handle"])}</td>'
        f'<td>{e(tv["result"] or "never")}</td><td>{act(tv, "install", "Install HMTv", "btn-primary")}'
        f'{act(tv, "remove", "Remove", "btn-danger")}</td></tr>' for tv in tvs)
    table = (f'<div class="hmc-scroll"><table><thead><tr><th>Name</th><th>Address</th><th>Whose screen</th>'
             f'<th>Last install</th><th></th></tr></thead><tbody>{rows}</tbody></table></div>'
             if tvs else '<p class="hmc-muted">No TV yet.</p>')
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    add = (f'<form method="post" action="/_hmc/admin/tvs" class="hmc-form">'
           f'{field("Name", "name")}{field("Address", "host", hint="The TV\'s IPv4 address in the house")}'
           f'{field("Passphrase", "passphrase", kind="password", hint="Shown by the Developer Mode app on the TV, with Key Server on")}'
           f'{field("Whose screen", "person", hint="Empty: yours")}'
           f'<button class="btn-primary" type="submit">Add TV</button></form>')
    add = fold("Add a TV", add, open_=not tvs)
    return fold("TVs", err + table + add, open_=bool(error))


def tv_package_fold(package: dict | None) -> str:
    """The HMTv package Install HMTv copies to a TV."""
    held = (f'{package["size"]} bytes, sha256 <code>{e(package["sha256"][:12])}</code>' if package else "none")
    return fold("HMTv package", (
        f'<form method="post" action="/_hmc/admin/tvs/package" enctype="multipart/form-data" class="hmc-form">'
        f'<p class="hmc-hint">Held: {held}</p>'
        f'<div class="field"><label for="tv-ipk">Package (.ipk)</label><input id="tv-ipk" type="file" name="file" accept=".ipk" required></div>'
        f'<button class="btn-primary" type="submit">Upload</button></form>'))


def radio_fold(host: str, error: str = "", typed: str | None = None) -> str:
    """The radio's address, and the row to its alarm: a page of its own, read from the radio, so a
    radio that is off slows nothing here."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    alarm = (f'<a class="foldsec foldlink" href="/_hmc/system/radio">{e(t("radio.alarm"))}</a>' if host else "")
    return fold(e(t("radio.title")), (
        f'{err}{alarm}<form method="post" action="/_hmc/system/radio" class="hmc-form">'
        f'{field(t("radio.address"), "host", host if typed is None else typed, hint=t("radio.address_hint"), inputmode="decimal")}'
        f'<button class="btn-primary" type="submit">{e(t("form.save"))}</button></form>'), open_=bool(error))


def radio_page(user, view: dict, error: str = "", typed: dict | None = None, flash: str = "") -> str:
    """System › TVs and radio › the alarm (hmradio#2), read from the radio. `typed`: a refused form
    comes back as it was sent."""
    a = typed or view["alarm"]
    body = f'<p class="hmc-error" role="alert">{e(error or view["error"])}</p>' if error or view["error"] else ""
    if a:
        nxt = (view["alarm"] or {}).get("next")
        state = th("radio.next", at=f"<b>{e(str(nxt)[:16].replace('T', ' '))}</b>") if nxt else e(t("radio.off"))
        days = "".join(f'<label><input type="checkbox" name="day{d}" value="1"{" checked" if d in a["days"] else ""}> '
                       f'{e(t(f"radio.day.{d}"))}</label>' for d in range(7))
        stations = [("", t("radio.last"))] + [(str(s["id"]), s["name"]) for s in view["stations"]]
        body += (f'<p>{state}</p><form method="post" action="/_hmc/system/radio/alarm" class="hmc-form">'
                 f'<div class="hmc-choices"><label><input type="checkbox" name="enabled" value="1"'
                 f'{" checked" if a["enabled"] else ""}> {e(t("radio.enabled"))}</label></div>'
                 f'{field(t("radio.time"), "time", "%02d:%02d" % (a["hour"], a["minute"]), kind="time", required="required")}'
                 f'<fieldset class="field hmc-choices hmc-days"><legend>{e(t("radio.days"))}</legend><div>{days}</div>'
                 f'<p class="hmc-hint">{e(t("radio.days_hint"))}</p></fieldset>'
                 f'{select_field(t("radio.station"), "station", stations, str(a["station"] or ""), "f-station")}'
                 f'{field(t("radio.volume"), "volume", str(a["volume"]), kind="number", min="5", max="100", required="required")}'
                 f'<button class="btn-primary" type="submit">{e(t("form.save"))}</button></form>')
    return layout(t("radio.title"), body, user, flash=flash, here="system", back="/_hmc/system/tvs")


_CF_WHY = ("tunnel", "dns", "zone")


@concise
def cloudflare_fold(state, zone: str, permissions, result=None) -> str:
    """The "Cloudflare" fold (docs/architecture.md step 0): the exact token to create, and whether
    the kept one passed. `state` is the kept token's record or None; `result` is a check that
    just failed, shown in place of the kept one so the admin sees which permission is missing."""
    # A permission's scope, name and level are Cloudflare's dashboard words and stay English;
    # what it is for is ours (cf.why.<key>).
    spec = "".join(f"<li>{e(scope)}: <b>{e(name)}: {e(level)}</b>, {e(t(f'cf.why.{key}') if key in _CF_WHY else why)}</li>"
                   for key, scope, name, level, why in permissions)
    howto = (f'<p class="hmc-hint">{e(t("cf.spec"))}</p><ul>{spec}</ul>'
             f'<p class="hmc-hint">{e(t("cf.only", zone=zone or t("cf.zone_default")))}</p>')
    shown = result or state
    checks = ""
    if shown:
        rows = "".join(f'<tr><th scope="row">{e(k)}</th><td>{e(t("cf.present") if ok else t("cf.missing"))}</td>'
                       f'<td>{e(detail)}</td></tr>' for k, (ok, detail) in shown["checks"].items())
        checks = (f'<div class="hmc-scroll"><table><thead><tr><th>{e(t("cf.check"))}</th><th>{e(t("cf.result"))}</th>'
                  f'<th>{e(t("cf.detail"))}</th></tr></thead><tbody>{rows}</tbody></table></div>'
                  f'<p class="hmc-hint">{e(t("cf.read_proves"))}</p>')
    form = (f'<form method="post" action="/_hmc/admin/cloudflare" class="hmc-form">'
            f'{field(t("cf.zone"), "zone", (state or {}).get("zone") or zone, hint=t("cf.zone_hint"))}'
            f'{field(t("cf.token"), "token", "", "password", autocomplete="off", placeholder=t("ref.token_set") if state else t("ref.not_set_cap"), title=t("cf.token_title"))}'
            f'<button class="btn-primary" type="submit">{e(t("cf.save"))}</button></form>')
    return fold("Cloudflare", (f'<p class="hmc-error" role="alert">{e(t("cf.refused"))}</p>' if result else "") + checks + form + fold(e(t("cf.permissions")), howto), open_=bool(result),
                sub=e(t("ref.set")) if state else e(t("ref.not_set")))


# The preset words of settings.CHOICES by their English (set.opt.*); a value only the request
# knows (an app, a journal size, a currency) shows as it is.
_OPT = {"Off": "off", "On": "on", "Not set": "unset", "Full": "full", "Light": "light", "External": "external",
        "Daily": "daily", "Weekly": "weekly", "Monthly": "monthly", "Quarterly": "quarterly"}


def setting_say(key: str, label: str, what: str) -> tuple[str, str]:
    """settings.KEYS's label and hint in the request's language (`set.<key>`, `set.<key>.hint`).
    settings keeps its English for the API, the native menu and the error a refused value names."""
    if f"set.{key}" not in i18n.tables()[i18n.FALLBACK]:
        return label, what
    return t(f"set.{key}"), t(f"set.{key}.hint")


def choice_say(key: str, opts: list) -> list:
    """A dropdown's (value, label) pairs with the preset words in the request's language."""
    return [(v, t(f"set.grade.{v}") if key == "space.grade" and v in ("S", "M", "L")
             else t(f"set.opt.{_OPT[say]}") if say in _OPT else say) for v, say in opts]


def setting_fields(rows, values=None, extra: dict | None = None) -> str:
    """`extra`: choices known only at request time, by key (routing.default_app's apps).
    A key with choices is a dropdown and a bounded number a number field (settings.CHOICES,
    RANGES): a text box is only for an open value, never a word from a list to be typed in."""
    values = values or {}
    extra = extra or {}
    fields = ""
    for key, label, what, value, source in rows:
        value = values.get(key, value)
        label, what = setting_say(key, label, what)
        if key == "attention.quiet":
            start, _, end = value.partition("-")
            def time_options(current):
                times = {f"{h:02d}:{m:02d}" for h in range(24) for m in (0, 30)}
                if current:
                    times.add(current)
                return f'<option value="">{e(t("set.opt.off"))}</option>' + "".join(
                    f'<option value="{e(hm)}"{' selected' if hm == current else ''}>{e(hm)}</option>' for hm in sorted(times))
            fields += (f'<fieldset class="hmc-choices"><legend>{e(label)}</legend><div class="hmc-time-range">'
                       f'<div class="field"><label for="quiet-start">{e(t("set.quiet_start"))}</label><select id="quiet-start" name="quiet_start">{time_options(start)}</select></div>'
                       f'<div class="field"><label for="quiet-end">{e(t("set.quiet_end"))}</label><select id="quiet-end" name="quiet_end">{time_options(end)}</select></div>'
                       '</div></fieldset>')
        elif (opts := settings.choices(key, value, extra.get(key))) is not None:
            fid = f"set-{key.replace('.', '-')}"
            fields += select_field(label, key, choice_say(key, opts), value, fid, title=what)
        elif key in settings.RANGES:
            lo, hi = settings.RANGES[key]
            fields += field(label, key, value, "number", id_=f"set-{key.replace('.', '-')}", title=what,
                            min=str(lo), max=str(hi), step="1", inputmode="numeric")
        else:
            fields += field(label, key, value, "url" if key in settings.URLS else "text",
                            id_=f"set-{key.replace('.', '-')}", title=what,
                            autocomplete="off", autocapitalize="off", spellcheck="false")
    return fields


def operations_fold(rows, values=None, error: str = "", action: str = "/_hmc/admin/settings",
                    title: str = "Operations", extra: dict | None = None, folded: bool = True) -> str:
    """Settings as one form with its Save (setting_fields)."""
    fields = setting_fields(rows, values, extra)
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    form = f'<form method="post" action="{e(action)}" class="hmc-form">{fields}<button class="btn-primary" type="submit">{e(t("form.save"))}</button></form>'
    return (fold(e(title), err + form, open_=bool(error)) if folded else
            f'<section class="subsec"><h3>{e(title)}</h3>{err}{form}</section>')


@concise
def push_form(now: dict, typed: dict | None = None, error: str = "") -> str:
    """Phones (contract 2.35): the Apple key that lets HMC push, write-only like the bot token."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    v = {**now, **(typed or {})}
    off = {"autocomplete": "off", "autocapitalize": "off", "spellcheck": "false"}
    hint = t("push.key_hint")
    more = (f'<button class="btn-quiet" type="submit" formaction="/_hmc/admin/push/test" formnovalidate '
            f'title="{e(t("push.test_hint"))}">{e(t("alarm.test"))}</button>'
            f'<button class="btn-quiet" type="submit" formaction="/_hmc/admin/push/remove" formnovalidate>'
            f'{e(t("push.remove"))}</button>') if now.get("set") else ""
    return (f'<form method="post" action="/_hmc/admin/push" class="hmc-form"><h3 class="hmc-subhead">{e(t("push.title"))}</h3>{err}'
            f'<div class="field"><label for="push-key">{e(t("push.key"))}</label>'
            f'<textarea id="push-key" name="key" rows="5" spellcheck="false" autocomplete="off" autocapitalize="off" '
            f'placeholder="{e(t("ref.token_set") if now.get("set") else t("ref.not_set_cap"))}"></textarea>'
            f'<p class="hmc-hint">{e(hint)}</p></div>'
            + field(t("push.key_id"), "key_id", v.get("key_id", ""), id_="push-key-id", **off)
            + field(t("push.team_id"), "team_id", v.get("team_id", ""), id_="push-team-id", **off)
            + field(t("push.topic"), "topic", v.get("topic", ""), id_="push-topic", hint=t("push.topic_hint"), **off)
            + f'<div class="hmc-actions"><button class="btn-primary" type="submit">{e(t("form.save"))}</button>{more}</div></form>')


def notifications_fold(token_set: bool, chat: str, chat_source: str, often: list, chat_typed: str | None = None,
                       often_typed: dict | None = None, error: str = "", push: dict | None = None,
                       push_typed: dict | None = None, push_error: str = "") -> str:
    """Settings › Notifications (HMC#731): where messages go, Telegram's bot token (write-only, like
    Cloudflare's) and chat id, then how often (settings.ATTENTION). One Save; the test sends with what is saved."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    source = t(f"alarm.src.{chat_source}") if chat_source in ("saved", "environment", "none") else chat_source
    body = (f'{err}<form method="post" action="/_hmc/admin/alarms" class="hmc-form">'
            f'<h3 class="hmc-subhead">{e(t("alarm.telegram"))}</h3>'
            + field(t("alarm.token"), "token", "", "password", id_="alarm-token", autocomplete="off", hint=t("alarm.token_hint"),
                    placeholder=t("ref.token_set") if token_set else t("ref.not_set_cap"))
            + field(t("alarm.chat"), "chat", chat if chat_typed is None else chat_typed, id_="alarm-chat",
                    autocomplete="off", autocapitalize="off", hint=t("alarm.chat_hint", source=source))
            + f'<h3 class="hmc-subhead">{e(t("alarm.often"))}</h3>{setting_fields(often, often_typed)}'
            f'<div class="hmc-actions"><button class="btn-primary" type="submit">{e(t("form.save"))}</button>'
            f'<button class="btn-quiet" type="submit" formaction="/_hmc/admin/alarms/test" formnovalidate '
            f'title="{e(t("alarm.test_hint"))}">{e(t("alarm.test"))}</button></div></form>'
            + push_form(push or {"set": False}, push_typed, push_error))
    return fold(e(t("settings.notifications")), body, open_=bool(error or push_error),
                sub=e(t("ref.set")) if token_set and chat else e(t("ref.not_set")))


POLICY_FIELDS = (   # (key, label, hint): allow.json, the agent's limit (docs/architecture.md)
    ("registries", "Registries", "Image prefixes an app may come from, each ending in /, comma separated."),
    ("rootful", "Rootful apps", "Apps that may run as root on the host; * for every app."),
    ("host_network", "Host network apps", "Apps that may use the host's network; * for every app."),
    ("middlewares", "Traefik middlewares", "Middlewares an app's router may name, comma separated."),
    ("postgres_image", "Postgres image", "Repository only; the agent adds the major. Empty refuses resources.postgres."),
    ("cloudflared_image", "Cloudflared image", "Full reference for an app's tunnel connector. Empty refuses resources.tunnel."),
)


def _host_grants(grants: dict, shipped: dict | None = None) -> str:
    """S7a D4: the per-app host grants, read only. D4a: the release ships what its catalogue
    needs (agent/grants.json, root-owned beside the agent); a grant in allow.json is the root
    edit for anything else, and replaces the shipped one for the same app. Neither is edited
    here: the passphrase is typed into HMC, and a grant is the whole host."""
    shipped = shipped or {}
    rel = shipped.get("host") or {}
    both = {**{a: (g, "release") for a, g in rel.items()}, **{a: (g, "allow.json") for a, g in grants.items()}}
    lists = "; ".join(f"{label}: {', '.join(shipped[k])}" for k, label in
                      (("rootful", t("pol.rootful_lc")), ("host_network", t("pol.hostnet_lc"))) if shipped.get(k))
    n = len(shipped.get("registries") or [])
    allow = "<code>/etc/hmc-agent/allow.json</code>"
    rel_hint = (f'<p class="hmc-hint">{e(t("pol.release_one", n=n) if n == 1 else t("pol.release_n", n=n))}'
                f'{"; " + e(lists) if lists else ""}. {e(t("pol.shipped"))}</p>') if n or lists or rel else ""
    if not both:
        return rel_hint + f'<p class="hmc-hint" data-status>{th("pol.no_grants", allow=allow)}</p>'
    rows = "".join(
        f"<tr><td>{e(app)}</td><td>{e(', '.join(f'{p} {m}' for p, m in (g.get('paths') or {}).items()))}</td>"
        f"<td>{e(', '.join(g.get('devices') or []))}</td><td>{e(', '.join(g.get('capabilities') or []))}</td>"
        f"<td>{e(t('pol.src_release')) if src == 'release' else src}</td></tr>"
        for app, (g, src) in sorted(both.items()))
    return (rel_hint + f'<h3>{e(t("pol.grants"))}</h3><p class="hmc-hint">{th("pol.grants_hint", allow=allow)}</p>'
            f'<div class="hmc-scroll"><table><thead><tr><th>{e(t("mdl.f.app"))}</th><th>{e(t("pol.paths"))}</th><th>{e(t("pol.devices"))}</th>'
            f'<th>{e(t("pol.caps"))}</th><th>{e(t("pol.from"))}</th></tr></thead><tbody>{rows}</tbody></table></div>')


@concise
def host_policy_fold(policy, passphrase_set: bool, error: str = "", typed=None, changed=None,
                     shipped: dict | None = None) -> str:
    """The "Host policy" fold: the agent's allow.json. `policy` is None when the agent could not
    be asked; `typed` is the refused form shown back; `changed` the keys the last save moved.
    The passphrase is never shown back: HMC does not keep it (that is the point of it)."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    title = e(t("pol.title"))
    if policy is None:
        return fold(title, err or f'<p class="hmc-error" role="alert">{e(t("pol.unreachable"))}</p>',
                    open_=True, sub=e(t("pol.unreachable_sub")))
    shown = typed or {k: ", ".join(v) if isinstance(v, list) else (v or "") for k, v in policy.items()}
    fields = "".join(field(t(f"pol.f.{key}"), f"p.{key}", shown.get(key, ""), id_=f"pol-{key}", hint=t(f"pol.f.{key}.hint"),
                           autocomplete="off", autocapitalize="off", spellcheck="false")
                     for key, label, hint in POLICY_FIELDS)
    pp_hint = t("pol.pp_hint") if passphrase_set else t("pol.pp_new")
    why = f'<p class="hmc-hint">{e(t("pol.why"))}</p>'
    why += _host_grants(policy.get("host") or {}, shipped)
    done = (f'<p class="hmc-hint" data-status>{e(t("pol.changed", what=", ".join(changed) or t("host.nothing")))}</p>'
            if changed is not None else "")
    form = (f'<form method="post" action="/_hmc/admin/policy" class="hmc-form">{fields}'
            f'{field(t("pol.passphrase"), "passphrase", "", "password", id_="pol-pass", hint=pp_hint, autocomplete="off")}'
            f'<button class="btn-primary" type="submit">{e(t("form.save"))}</button></form>')
    return fold(title, err + done + why + form, open_=bool(error) or changed is not None,
                sub=e(t("pol.pp_set") if passphrase_set else t("pol.pp_none")))


SPEND_NAMES = {"openai": "OpenAI", "anthropic": "Anthropic", "gemini": "Google", "ollama": "Ollama"}


def _tokens(n: int) -> str:
    return f"{n / 1e6:.1f} M" if n >= 1e6 else f"{n / 1e3:.0f} k" if n >= 1e3 else str(n)


def ai_spend(usage: dict, forecast: dict | None = None) -> str:
    """HMC#658: per provider, a bar per month over the last 13 (aigate.months): its height is the
    cost where the catalogue prices the model, else the tokens. The figures are in a table under it.
    `forecast` is aiprofile.forecast: the month's cost at the last week's pace (HMC#713)."""
    if not usage:
        return f'<p class="muted">{e(t("spend.none"))}</p>'
    cards = []
    for b, rows in usage.items():
        priced = any(r["cost"] for r in rows)
        val = [(r["cost"] or 0) if priced else r["in"] + r["out"] for r in rows]
        top = max(val) or 1
        W, H, slot = 390, 120, 30
        bars = "".join(
            f'<rect class="spend-bar" x="{i * slot + 4}" y="{H - 18 - (H - 26) * v / top:.1f}" width="{slot - 8}" '
            f'height="{(H - 26) * v / top:.1f}"><title>{e(r["month"])}</title></rect>'
            f'<text class="spend-ax" x="{i * slot + slot / 2}" y="{H - 4}" text-anchor="middle">{e(r["month"][5:])}</text>'
            for i, (r, v) in enumerate(zip(rows, val)))
        cur = next((r["currency"] for r in rows if r["currency"]), "")
        total = sum(r["cost"] or 0 for r in rows)
        head = (modelcat.money(total, cur) if priced and cur else
                t("spend.tokens", n=_tokens(sum(r["in"] + r["out"] for r in rows))))
        figs = "".join(f'<tr><th scope="row">{e(r["month"])}</th><td>{r["calls"]}</td><td>{e(_tokens(r["in"]))}</td>'
                       f'<td>{e(_tokens(r["out"]))}</td><td>{e(modelcat.money(r["cost"], r["currency"] or cur) if r["cost"] is not None else "–")}</td></tr>'
                       for r in reversed(rows) if r["calls"])
        due, due_cur = (forecast or {}).get(b, (0, ""))
        ahead = f'<p class="hmc-hint">{e(t("spend.forecast", amount=modelcat.money(due, due_cur)))}</p>' if due and due_cur else ""
        cards.append(
            f'<div class="spend-card"><h3>{e(SPEND_NAMES.get(b, b))} <span class="muted">{e(head)}</span></h3>'
            f'<svg class="spend" viewBox="0 0 {W} {H}" role="img" aria-label="{e(t("spend.aria", name=SPEND_NAMES.get(b, b)))}">{bars}</svg>{ahead}'
            f'<details><summary>{e(t("spend.figures"))}</summary><table class="spend-figs"><thead><tr><th>{e(t("spend.month"))}</th>'
            f'<th>{e(t("spend.calls"))}</th><th>{e(t("spend.in"))}</th><th>{e(t("spend.out"))}</th><th>{e(t("spend.cost"))}</th></tr></thead>'
            f'<tbody>{figs}</tbody></table></details></div>')
    return f'<p class="muted">{e(t("spend.note"))}</p>' + "".join(cards)


def ai_split(split: list) -> str:
    """This month per provider, app and rung (aigate.split): which app spent it, and on which rung."""
    if not split:
        return ""
    rows = "".join(
        f'<tr><th scope="row">{e(SPEND_NAMES.get(r["backend"], r["backend"]))}</th><td>{e(r["app"])}</td>'
        f'<td>{e(t(f"mdl.rung_{r['rung']}") if r["rung"] in ("basic", "advanced", "best") else r["rung"])}</td>'
        f'<td>{r["calls"]}{e(t("spend.failed", n=r["failed"])) if r["failed"] else ""}</td><td>{e(_tokens(r["tokens"] or 0))}</td>'
        f'<td>{e(modelcat.money(r["cost"], r["currency"]) if r["cost"] is not None and r["currency"] else "–")}</td></tr>'
        for r in split)
    head = "".join(f"<th>{e(k)}</th>" for k in (t("spend.provider"), t("mdl.for"), t("spend.rung"), t("spend.calls"),
                                                t("spend.tokens_h"), t("spend.cost")))
    return fold(e(t("spend.split")), f'<div class="hmc-mx__wrap"><table class="spend-figs"><thead><tr>{head}</tr></thead>'
                f'<tbody>{rows}</tbody></table></div>')


AI_KEYS = (("openai", "llm/openai", "openai"), ("anthropic", "llm/anthropic", "anthropic"),
           ("gemini", "llm/gemini", "google"))       # provider, its key's ref, its name in Settings


def ai_tokens_fold(refs: dict, ollama: str = "", threads: str = "", threads_auto: int = 0, usage: dict | None = None,
                   limits: list | None = None, split: list | None = None, error: str = "",
                   typed: dict | None = None, forecast: dict | None = None) -> str:
    """Settings › AI tokens: what each provider cost per month through the gateway and this month by
    app and rung, then a card per provider, its key and its monthly limit (HMC#658, #731), and the
    local engine's. One Save. A refused form keeps what was typed except a key, which is never echoed."""
    typed = typed or {}
    by = {r["backend"]: r for r in limits or []}
    spent: dict = {}
    for r in by.values():
        spent[r["currency"]] = spent.get(r["currency"], 0) + r["spent"]
    total = ", ".join(modelcat.money(v, c) for c, v in spent.items() if v) or modelcat.money(0, next(iter(spent), "USD"))
    cards = ""
    for b, rid, name in AI_KEYS:
        row, r = refs.get(rid), by.get(b, {"limit": None, "currency": "USD", "spent": 0, "over": False})
        state = f' <span class="chip" data-tone="bad">{e(t("spend.over"))}</span>' if r["over"] else ""
        limit = typed.get(f"limit:{b}", "" if r["limit"] is None else f'{r["limit"]:g}')
        cards += (f'<section class="card"><h3 class="hmc-subhead">{e(t(f"settings.{name}"))}{state}</h3>'
                  + field(t("ref.key"), f"key:{b}", "", "password", id_=f"key-{b}", autocomplete="off",
                          placeholder=t("ref.token_set") if row and row["secret_fp"] else t("ref.not_set_cap"),
                          title=t("ref.key_title"))
                  + field(t("spend.limit", currency=r["currency"]), f"limit:{b}", limit, id_=f"lim-{b}", inputmode="decimal",
                          autocomplete="off", placeholder=t("spend.no_limit"), status=True,
                          hint=t("spend.spent", amount=modelcat.money(r["spent"], r["currency"]))) + '</section>')
    cards += (f'<section class="card"><h3 class="hmc-subhead">{e(t("settings.local"))}</h3>'
              + field(t("set.ai.ollama"), "ollama", typed.get("ollama", ollama), id_="ai-endpoint", placeholder="http://host:11434")
              + field(t("set.ai.threads"), "threads", typed.get("threads", threads), id_="ai-threads", inputmode="numeric",
                      autocomplete="off", placeholder=str(threads_auto), hint=t("settings.threads_hint", n=threads_auto))
              + '</section>')
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    body = (fold(e(t("spend.title")), ai_spend(usage or {}, forecast) + ai_split(split or []), anchor="ai-spend",
                 sub=e(t("spend.spent", amount=total)))
            + f'<p class="hmc-hint">{e(t("spend.limits_hint"))}</p>'
              f'{err}<form method="post" action="/_hmc/admin/ai-tokens" class="hmc-form" id="ai-limits">{cards}'
              f'<button class="btn-primary" type="submit">{e(t("form.save"))}</button></form>')
    return fold(e(t("settings.ai_tokens")), body, open_=bool(error))


def settings_page(user, body: str, flash: str = "", error: str = "") -> str:
    """Settings, the household's values (HMC#148): `body` is the menu tree drawn by menuweb (HMC#616)."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    return layout(t("bar.settings"), err + body, user, flash=flash, here="settings", top=True, live=True)


def node_page(user, section: str, title: str, body: str, back: str, flash: str = "", error: str = "") -> str:
    """A menu node as a page (hmkit blocks/settings.md): Back, the title, the node's content, and
    its children as rows. `section` is the view the bar marks (settings or system)."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    return layout(title, err + f'<div class="hmc-node">{body}</div>', user, flash=flash, here=section, back=back,
                  live=True)


def group(title: str, body: str) -> str:
    """A named run of rows (HMC#520): the heading splits the list of rows into cards."""
    return f'<h2 class="hmc-group">{e(title)}</h2>{body}' if body else ""


AUDIT_RESULT = {"ok": "ok", "fail": "failed", "denied": "refused"}


def _audit_table(rows, detail: bool = False) -> str:
    """Newest first. With `detail` each row's last cell opens on the whole event, as the JSONL
    and the API carry it (HMC#76); the System fold shows the plain detail text."""
    def last(r):
        if not detail:
            return e(r["detail"])
        # The whole event, as its JSONL line has it: a copied block must say who did what to
        # what, not only the columns' leftovers.
        body = json.dumps({k: v for k, v in auditlog.event(r).items() if v not in (None, "")},
                          indent=1, ensure_ascii=False)
        return (f'<details class="hmc-audit-row"><summary>{e(r["detail"] or t("aud.fields"))}</summary>'
                f'<pre>{e(body)}</pre></details>')
    items = "".join(
        f"<tr><td>{e(time.strftime('%Y-%m-%d %H:%M', time.localtime(r['ts'])))}</td><td>{e(r['actor'])}</td>"
        f"<td>{e(r['action'])}</td><td>{e(r['target'])}</td>"
        + (f"<td>{e(audit_result(r['result'] or 'ok'))}</td>" if detail else "")
        + f"<td>{last(r)}</td></tr>" for r in rows)
    head = f"<th>{e(t('cf.result'))}</th>" if detail else ""
    return (f'<div class="hmc-scroll"><table><thead><tr><th>{e(t("aud.time"))}</th><th>{e(t("aud.who"))}</th>'
            f'<th>{e(t("aud.what"))}</th><th>{e(t("aud.target"))}</th>'
            f'{head}<th>{e(t("cf.detail"))}</th></tr></thead><tbody>{items}</tbody></table></div>')


def audit_result(code: str) -> str:
    """AUDIT_RESULT in the request's language; the export and the API keep the code."""
    return t(f"aud.res.{code}") if code in AUDIT_RESULT else code


def diag_page(user, files: list[dict], hours: int) -> str:
    """HMC#265: what clients sent to the `diag` target, newest first, each a download."""
    def size(n):
        return f"{n} B" if n < 1024 else f"{n / 1024:.0f} KB" if n < 1048576 else f"{n / 1048576:.1f} MB"
    rows = "".join(
        f'<tr><td><a href="/_hmc/diag/{e(f["name"])}" download><code>{e(f["name"])}</code></a></td>'
        f'<td>{e(time.strftime("%Y-%m-%d %H:%M", time.localtime(f["at"])))}</td><td>{size(f["size"])}</td></tr>'
        for f in files)
    table = (f'<div class="hmc-scroll"><table><thead><tr><th>{e(t("aud.report"))}</th><th>{e(t("aud.received"))}</th>'
             f'<th>{e(t("off.size"))}</th></tr></thead><tbody>{rows}</tbody></table></div>'
             if files else f'<p class="hmc-muted">{e(t("aud.no_reports"))}</p>')
    hint = f'<p class="hmc-hint">{th("aud.diag_hint", diag="<code>diag</code>", hours=hours)}</p>'
    return layout(t("aud.diag"), hint + table, user, back="/_hmc/system", here="system")


def audit_page(user, rows, f: dict, older: int | None, retention: str = "", flash: str = "",
               error: str = "") -> str:
    """The audit trail (HMC#76): filters, a page of rows newest first, Older, and Download
    JSONL for the same filters. `older` is the id the next page starts below, None at the end."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""

    def inp(name, label, hint):
        return (f'<label class="hmc-filter"><span>{e(label)}</span><input name="{name}" value="{e(f.get(name, ""))}" '
                f'placeholder="{e(hint)}" autocomplete="off" autocapitalize="off" spellcheck="false"></label>')
    res = "".join(f'<option value="{v}"{" selected" if f.get("result", "") == v else ""}>{e(say)}</option>'
                  for v, say in [("", t("aud.any"))] + [(k, audit_result(k)) for k in AUDIT_RESULT])
    form = (f'<form class="hmc-filters" method="get" action="/_hmc/audit">'
            + inp("since", t("aud.since"), t("aud.since_ph")) + inp("until", t("aud.until"), t("aud.until_ph"))
            + inp("actor", t("aud.who"), t("aud.who_ph")) + inp("action", t("aud.what"), t("aud.what_ph"))
            + inp("target", t("aud.target"), t("aud.target_ph"))
            + f'<label class="hmc-filter"><span>{e(t("cf.result"))}</span><select name="result">{res}</select></label>'
            f'<button class="btn" type="submit">{e(t("mdl.f.show"))}</button></form>')
    q = {k: v for k, v in f.items() if v}
    dl = f'<a class="btn" href="/_hmc/audit.jsonl{e(("?" + urlencode(q)) if q else "")}">{e(t("aud.download"))}</a>'
    nav = [dl]
    if older is not None:
        nav.append(f'<a class="btn" href="/_hmc/audit?{e(urlencode({**q, "before": older}))}">{e(t("aud.older"))}</a>')
    table = _audit_table(rows, detail=True) if rows else f'<p class="hmc-muted">{e(t("aud.nothing"))}</p>'
    body = err + form + table + f'<p class="hmc-actions">{" ".join(nav)}</p>' + retention
    return layout(t("aud.title"), body, user, flash=flash, here="system", back="/_hmc/system")


def system_page(user, body: str, flash: str = "", error: str = "") -> str:
    """HMC itself (HMC#148): `body` is the System tree drawn by menuweb (HMC#616); the household's
    values are on Settings."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    return layout(t("sys.title"), err + body, user, flash=flash, here="system", top=True, live=True)


def declarations_body(text: str = "", changes=None, result=None, error: str = "",
                      action: str = "/_hmc/system/declarations") -> str:
    """Paste a document, see its plan, apply it (docs/architecture.md): System's
    fold and the setup flow's page (docs/architecture.md). The plan is what the
    API's plan answers; a change HMC does not apply says why. Apply is offered only under a
    plan, with the document carried along."""
    body = (f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else "")
    if result is not None:
        failed = "".join(f"<li><code>{e(a)}</code>: {e(w)}</li>" for a, w in sorted(result["failed"].items()))
        body += (f'<p role="status">{e(t("decl.applied", n=len(result["applied"]), list=", ".join(result["applied"]) or t("decl.nothing")))}</p>'
                 + (f"<p>{e(t('decl.not_started'))}</p><ul>{failed}</ul>" if failed else ""))
    if changes is not None:
        if not changes:
            body += f'<p role="status">{e(t("decl.no_changes"))}</p>'
        else:
            val = lambda v: "" if v is None else _show(v)
            # The why of a change HMC does not apply is the declarations module's, in English.
            rows = "".join(
                f'<tr><td>{e(c["part"])}</td><td><code>{e(c["key"])}</code></td><td>{e(val(c["from"]))}</td>'
                f'<td>{e(val(c["to"]))}</td><td>{e(t("decl.yes")) if c["apply"] else e(t("decl.no", why=c.get("why", "")))}</td></tr>'
                for c in changes)
            body += (f'<div class="hmc-scroll"><table class="hmc-people hmc-decl"><thead><tr><th>{e(t("decl.part"))}</th>'
                     f'<th>{e(t("decl.key"))}</th><th>{e(t("decl.now"))}</th><th>{e(t("decl.wanted"))}</th>'
                     f'<th>{e(t("decl.applied_col"))}</th></tr></thead><tbody>{rows}</tbody></table></div>')
    act = sum(1 for c in changes or () if c["apply"])
    apply_btn = (f'<button class="btn-primary" type="submit" name="action" value="apply">'
                 f'{e(t("decl.apply_one", n=act) if act == 1 else t("decl.apply_n", n=act))}</button> '
                 if act and not error and result is None else "")
    return body + (f'<form method="post" action="{e(action)}" class="hmc-form">'
             f'<label for="f-declarations">{e(t("decl.document"))}</label>'
             f'<textarea id="f-declarations" name="document" rows="8" spellcheck="false">{e(text)}</textarea>'
             f'<p class="hmc-actions">{apply_btn}<button type="submit" name="action" value="plan">{e(t("decl.plan"))}</button></p></form>'
             f'<p class="hmc-hint">{e(t("decl.hint"))} '
             f'<a href="/_hmc/api/declarations" download="declarations.json">{e(t("decl.download"))}</a></p>')


def declarations_fold(text: str = "", changes=None, result=None, error: str = "") -> str:
    """System › Declarations: download the export, paste a document, plan, apply."""
    body = declarations_body(text, changes, result, error)
    sub = (e(t("decl.sub_none")) if changes == [] else e(t("decl.sub_n", n=len(changes))) if changes else "")
    return f'<div id="declarations">{fold(e(t("decl.title")), body, open_=changes is not None or bool(error), sub=sub)}</div>'


def adoption_page(user, preview, error=''):
    body = f'<p><a href="/_hmc/system/web-access/adoption">{e(t("wa.preview"))}</a></p>'
    if error:
        body += '<p class="hmc-error" role="alert">'+e(error)+'</p>'
    if preview:
        state = preview['state']
        body += '<p>'+e(t(f'wa.state.{state}') if state in ('preview', 'applied') else state.title())+'</p>'
        rows = ''.join('<tr><td>'+e(r['resource'])+'</td><td>'+e(r['router'])+'</td><td>'
                       + '<br>'.join(e(c) for c in r['source_ranges'])+'</td></tr>' for r in preview.get('edits', []))
        body += ('<div class="hmc-scroll"><table><thead><tr><th>'+e(t('wa.resource'))+'</th><th>'+e(t('wa.router'))
                 + '</th><th>'+e(t('wa.preserved'))+'</th></tr></thead><tbody>'+rows+'</tbody></table></div>')
        if preview['state'] == 'preview' and preview.get('edits'):
            body += ('<form method="post" action="/_hmc/system/web-access/adoption">'
                     '<input type="hidden" name="revision" value="'+e(preview['revision'])+'">'
                     '<button class="btn-primary" type="submit">'+e(t('ops.apply'))+'</button></form>')
        elif not preview.get('edits'):
            body += '<p>'+e(t('wa.none_needed'))+'</p>'
    if error or preview and preview.get('recovered'):
        body += fold(e(t('wa.recovery')), '<p>'+e(t('wa.recovery_review'))+'</p>'
                     '<code>tools/traefik-web-access-adopt &lt;'+e(t('wa.traefik_dir'))+'&gt;</code>'
                     '<p>'+e(t('wa.recovery_widen'))+'</p>')
    return layout(t('wa.adopt'), body, user, here='system', back='/_hmc/system/web-access')


def network_map(resources: list[dict], topo: dict) -> str:
    """Web access's read-only board (HMC#637): LAN, Traefik, the apps, their tunnels, the Internet,
    left to right. topo, from web._network_topology: origin (HMC's host), edge ([{app,
    host}], an app on its own tunnel), apps (on HMC's origin), known (registered apps), hosts
    (resource -> Traefik names, empty when Traefik cannot be asked), owner (resource -> app). No node accepts a link, so
    nothing drags; without JS the columns are five lists of links."""
    node = lambda nid, name, sub="": (
        f'<div class="rb-node" data-node="{e(nid)}"><span class="rb-name">{name}</span>'
        + (f'<span class="rb-sub">{sub}</span>' if sub else "") + '</div>')
    links: list[dict] = []
    link = lambda a, b, tone="person": links.append({"from": a, "to": b, "tone": tone})
    known = set(topo["known"])
    # One node per app: a policy belongs to the app named like it, or whose own hostname it is
    # (bckp, hmbckp); topo["owner"] maps resource -> app, a resource with no app stands for itself.
    owner = {r["resource"]: topo["owner"].get(r["resource"], r["resource"]) for r in resources}
    apps = {"hmc": None} | {a: None for a in list(topo["apps"]) + [x["app"] for x in topo["edge"]]}
    for r in resources:
        apps.setdefault(owner[r["resource"]], None)
    for r in resources:
        apps[owner[r["resource"]]] = r
    def where(a):
        if a == "hmc":
            return e(a.upper())
        href = f"/_hmc/registry/{quote(a, safe='')}" if a in known else f"/_hmc/system/web-access/{quote(a, safe='')}"
        return f'<a href="{e(href)}">{e(a)}</a>'
    def reach(row):
        if row is None:
            return ""
        ranges = row["source_ranges"]
        if any(x in ("0.0.0.0/0", "::/0") for x in ranges):
            return e(t("wa.map_open"))
        more = f' +{len(ranges) - 3}' if len(ranges) > 3 else ""
        return e(", ".join(ranges[:3]) + more)
    # Left to right as a request travels: LAN -> Traefik -> app <- tunnel <- Internet. The board
    # draws a wire from a row's right edge to the next column's left, so the tunnel side links app
    # to tunnel to Internet.
    lan = [node("lan", e(t("wa.map_lan")))]
    traefik = [node("traefik", e(t("wa.map_traefik")), e(t("wa.map_traefik_sub")))]
    link("lan", "traefik")
    tunnels = [node("t:hmc", e(topo["origin"]))]
    link("t:hmc", "internet")
    for a in ["hmc"] + list(topo["apps"]):
        link(f"a:{a}", "t:hmc")
    for x in topo["edge"]:
        tunnels.append(node(f"t:edge:{x['app']}", e(x["host"])))
        link(f"a:{x['app']}", f"t:edge:{x['app']}")
        link(f"t:edge:{x['app']}", "internet")
    tos = []
    for a, row in apps.items():
        sub = reach(row)
        names = topo["hosts"].get(row["resource"], []) if row else []
        if names:
            sub += (" · " if sub else "") + e(", ".join(names))
        tos.append(node(f"a:{a}", where(a), sub))
        if row:
            link("traefik", f"a:{a}", "person" if any(x in ("0.0.0.0/0", "::/0") for x in row["source_ranges"]) else "trying")
    internet = [node("internet", e(t("wa.map_internet")))]
    col = lambda head, rows: f'<div class="rb-col"><h2>{e(head)}</h2>{"".join(rows)}</div>'
    import json as _json
    # What the two wire tones mean, drawn with the board's own strokes (board.css .person, .trying).
    key = lambda tone, text: (f'<li><svg class="rb-wires" viewBox="0 0 40 8" aria-hidden="true"><g class="{tone}">'
                              f'<path class="line" d="M2 4H38"/></g></svg>{e(text)}</li>')
    legend = ('<ul class="hmc-netmap-key">' + key("person", t("wa.map_key_open"))
              + key("trying", t("wa.map_key_limited")) + '</ul>')
    return (legend + f'<div class="hmc-netmap"><section class="rb rb-map" id="board" data-board data-links="{e(_json.dumps(links))}">'
            '<svg class="rb-wires" aria-hidden="true"></svg>'
            + col(t("wa.map_col_lan"), lan) + col(t("wa.map_traefik"), traefik) + col(t("wa.map_app"), tos)
            + col(t("wa.map_col_tunnel"), tunnels) + col(t("wa.map_internet"), internet) + '</section></div>')


def web_access_page(user, resources, error='', selected=None, topo=None):
    body = (f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else '')
    body += ('<p><a class="btn" href="/_hmc/system/web-access/adoption">'+e(t('wa.adopt'))+'</a></p>'
             '<p>'+e(t('wa.lead'))+'</p><p class="hmc-hint">'+e(t('wa.hint'))+'</p>')
    if not resources and not error:
        body += '<p>'+e(t('wa.none'))+'</p>'
    if selected is None and topo is not None:
        body += network_map(resources, topo)
    if selected is None:
        rows = ''.join('<tr><td><a href="/_hmc/system/web-access/' + e(r['resource']) + '">'
                       + e(r['resource']) + '</a></td><td>'
                       + '<br>'.join('<code>' + e(v) + '</code>' for v in r['source_ranges'])
                       + '</td></tr>' for r in resources)
        body += '<table><thead><tr><th>'+e(t('wa.resource'))+'</th><th>'+e(t('net.subnets'))+'</th></tr></thead><tbody>' + rows + '</tbody></table>'
    for row in (r for r in resources if r['resource'] == selected):
        resource = e(row['resource'])
        content = ('<form method="post" action="/_hmc/system/web-access/' + resource + '">'
                   '<input type="hidden" name="revision" value="' + e(row['revision']) + '">'
                   '<label>'+e(t('net.subnets'))+'<textarea name="source_ranges" rows="7" spellcheck="false" '
                   'required>' + e('\n'.join(row['source_ranges'])) + '</textarea></label>'
                   '<button type="submit" class="btn-primary">'+e(t('form.save'))+'</button></form>')
        body += content
        return layout(t('app.part', name=selected, part=t('wa.title')), body, user, here='system',
                      back='/_hmc/system/web-access')
    return layout(t('wa.title'), body, user, here='system', board=topo is not None, back='/_hmc/system')


def central_ref_detail(user, ref_id: str, row, holdings, flash: str = "") -> str:
    meta = CATALOG_META.get(ref_id, {"label": ref_id})
    rows = "".join(f'<tr><td>{e(h["app"])}</td><td><code>{e(h["key"])}</code></td></tr>' for h in holdings)
    table = (f'<table><thead><tr><th>{e(t("mdl.f.app"))}</th><th>{e(t("ref.key"))}</th></tr></thead>'
             f'<tbody>{rows}</tbody></table>' if holdings else f'<p class="hmc-muted">{e(t("ref.no_holder"))}</p>')
    text = stored_text(row) if CATALOG_META.get(ref_id, {}).get("secret") else ""
    stored = f'<p class="hmc-hint" data-status>{e(stored_say(row))}.</p>' if text else ""
    if text == STORED_TEXT["stored"]:
        stored += (f'<form method="post" action="/_hmc/admin/refs/{e(ref_id)}/forget" class="hmc-inline">'
                   f'<button class="btn-danger" type="submit">{e(t("ref.forget"))}</button></form>')
    title = {"llm/openai": t("ref.openai_key"), "llm/anthropic": t("ref.anthropic_key"),
             "llm/gemini": t("ref.gemini_key"), "hm/language": t("setup.hh.language"),
             "hm/timezone": t("setup.hh.timezone"), "hm/theme": t("ref.hh_theme")}.get(ref_id, meta["label"])
    return layout(title, stored + table, user, flash=flash, here="settings",
                  back="/_hmc/settings")


def _counts(c: dict) -> str:
    return ", ".join(f"{e(k)} {e(v)}" for k, v in c.items()) or e(t("host.nothing"))


def reset_panel(user, row, scopes: list[dict] | None, error: str = "", done: dict | None = None,
                scope: str = "", embedded: bool = False) -> str:
    """Reset data (contract 1.20 §15, HMC#296): the scopes with what each removes NOW, the app
    id typed to confirm, one danger button that snapshots first. After a reset, the outcome as
    the audit line recorded it, with the snapshot the data can be restored from."""
    a = e(row["app"])
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    out = ""
    if done:
        out = (f'<p role="status">{e(t("reset.done"))}</p>' + _facts([
            (t("reset.scope"), f"<code>{e(done['scope'])}</code>"), (t("reset.removed"), _counts(done["removed"])),
            (t("reset.snapshot"), f"<code>{e(done['snapshot'])}</code>"), (t("reset.by"), e(done["actor"])),
            (t("reset.at"), _when(done["at"]))])
            + f"<p>{e(t('reset.undo'))}</p>")
    form = ""
    if scopes:
        picked = scope if any(s["key"] == scope for s in scopes) else ""
        opts = "".join(
            f'<label class="hmc-check"><input type="radio" name="scope" value="{e(s["key"])}"'
            f'{" checked" if s["key"] == picked else ""} required> <span><strong>{e(s.get("label") or s["key"])}</strong>'
            f': {_counts(s["counts"])}'
            + (f'<br><span class="hmc-hint">{e(s["description"])}</span>' if s.get("description") else "")
            + "</span></label>" for s in scopes)
        form = (f'<form method="post" action="/_hmc/registry/{a}/reset">'
                f'<fieldset><legend>{e(t("reset.what"))}</legend>{opts}</fieldset>'
                f"<p>{e(t('reset.first'))}</p>"
                + field(t("reset.type_id"), "confirm", "", hint=t("reset.id_is", app=row["app"]), status=True,
                        autocomplete="off", autocapitalize="none", spellcheck="false", required="required")
                + f'<button class="btn-danger" type="submit">{e(t("reset.button"))}</button></form>')
    elif scopes is not None and not error:
        form = f"<p>{e(t('reset.nothing'))}</p>"
    body = err + out + form
    return body if embedded else layout(t("reset.title", name=row["name"]), body, user, here="registry",
                                        back=f"/_hmc/registry/{a}/backup")


def persons_link(app: str, proposed: int) -> str:
    """The app page's row to its Persons page; the count of people waiting for a decision is on the
    closed row (the fold pattern: a count on a closed summary says whether to open it)."""
    sub = e(t("persons.waiting", n=proposed)) if proposed else ""
    return menuweb.link_row(f"/_hmc/apps/{app}/people", t("persons.link"), sub)


def persons_page(user, row, got: dict | None, household: list, error: str = "", flash: str = "",
                 stale: bool = False) -> str:
    """Persons (contract 2.8, HMC#619): what the app found in its items, as it last answered. One
    fold per state, the proposed ones open; each person has the local name to edit and what
    the admin may decide. Every button is a form that works with JavaScript off."""
    app = e(row["app"])
    base = f'/_hmc/apps/{app}/people'
    names = {h["handle"]: h["display"] for h in household}
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    if got is None:
        return layout(t("persons.title", name=row["name"]), err + f'<p class="hmc-muted">{e(t("persons.unread"))}</p>',
                      user, flash=flash, here="registry", back=f"/_hmc/registry/{app}")
    opts = [("", t("persons.choose"))] + [(h["handle"], f'{h["display"]} ({h["handle"]})') for h in household]
    count = lambda p: f'{p["count"]} {got["label"]}'   # noqa: E731

    def person(i: int, p: dict) -> str:
        pid = quote(p["id"], safe="")
        form = lambda action, inner: (f'<form method="post" action="{base}/{pid}/{action}" class="hmc-inline">{inner}</form>')  # noqa: E731
        bound = (f'<strong>{e(names.get(p["handle"], p["handle"]))}</strong> <code>{e(p["handle"])}</code>'
                 if p["handle"] else e(t("persons.not_in")))
        name = form("name", field(t("persons.name"), "name", p["name"], id_=f"person-{i}-name", maxlength="120", required="required")
                    + f'<button class="btn-quiet" type="submit">{e(t("form.save"))}</button>')
        same = form("same", select_field(t("persons.same_as"), "handle", opts, p["handle"] or "", f"person-{i}-same")
                    + f'<button class="btn-quiet" type="submit">{e(t("persons.same"))}</button>')
        if p["state"] == "proposed":
            buttons = (form("add", f'<button class="btn-primary" type="submit">{e(t("persons.add"))}</button>')
                       + same + form("ignore", f'<button class="btn-quiet" type="submit">{e(t("persons.ignore"))}</button>'))
        elif p["state"] == "bound":
            buttons = same
        else:
            buttons = form("undo", f'<button class="btn-quiet" type="submit">{e(t("persons.undo"))}</button>')
        return (f'<section class="card subsec" id="person-{i}"><p><strong>{e(p["name"])}</strong> '
                f'<span class="hmc-hint">{e(count(p))}</span></p>'
                f'<p class="hmc-hint">{e(t("persons.binding"))}: {bound}</p>{name}{buttons}</section>')

    folds = ""
    for state, title in (("proposed", t("persons.proposed")), ("bound", t("persons.bound")),
                         ("ignored", t("persons.ignored"))):
        rows = [p for p in got["people"] if p["state"] == state]
        if rows:
            folds += fold(title, "".join(person(i, p) for i, p in enumerate(got["people"]) if p["state"] == state),
                          open_=state == "proposed", sub=str(len(rows)))
    note = f'<p class="hmc-hint" data-status>{e(t("persons.stale"))}</p>' if stale else ""
    body = (err + f'<p class="hmc-hint">{e(t("persons.intro", name=row["name"]))}</p>' + note
            + (folds or f'<p class="hmc-muted">{e(t("persons.none"))}</p>'))
    return layout(t("persons.title", name=row["name"]), body, user, flash=flash, here="registry", back=f"/_hmc/registry/{app}")


def central_app(user, row, schema: dict, values: dict, refs: dict, held: dict | None = None,
                error: str = "", flash: str = "", embedded: bool = False, place: str = "",
                checked_by: dict | None = None) -> str:
    """schema: the app's `settings/schema` document. values: its `settings/config` `values`.
    refs: {kind_or_id: [ref rows]}, already resolved per setting by the caller. held: HMC's own
    holdings for this app, {key: row}, which ref a setting uses. The app's own Settings
    (`place` app) start with its name in HMC, saved by the same button."""
    held = held or {}
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    groups: dict[str, list[str]] = {}
    for s in schema.get("settings", []):
        key = s["key"]
        help_text = s.get("help")
        help_html = (f'<p class="hmc-muted hmc-wrap">{_setting_help(help_text)}</p>'
                     if isinstance(help_text, str) and help_text else "")
        saved = (checked_by or {}).get(key) if s["type"] == "bool" else None
        if saved and values.get(key, {}).get("value") is True:
            help_html += f'<p class="hmc-hint" data-status>{e(t("as.checked_by", actor=saved["set_by"], when=_when(saved["set_at"])))}</p>'
        # Schema metadata stays separate from configured values and read-only state.
        row_html = (f'<div data-setting-label="{e(s["label"])}" data-setting-key="{e(key)}" '
                    f'data-setting-description="{e(s.get("description") or s.get("hint") or "")}">'
                    + _setting_row(s, values, refs, held.get(key)) + help_html + '</div>')
        groups.setdefault(s.get("group") or "settings", []).append(row_html)
    # Named groups on the app's page, not folds (HMC#314): an always-open fold only groups, and
    # a group of rows is not a fold to open (hmkit blocks/settings.md).
    folds = "".join(f'<section class="subsec"><h3>{e(g)}</h3>{"".join(rows)}</section>'
                    for g, rows in groups.items())
    name = (field(t("app.name_label"), "label", row["label"] or "",
                  placeholder=json.loads(row["contract"]).get("name") or row["app"]) if place == "app" else "")
    form = (f'<form method="post" action="/_hmc/admin/apps/{e(row["app"])}{"?place=" + e(place) if place else ""}" class="hmc-form">{name}{folds}'
           f'<button class="btn-primary" type="submit">{e(t("form.save"))}</button></form>' if name or folds else
           f'<p class="hmc-muted">{e(t("as.none"))}</p>')
    if embedded:
        return err + form
    title, part_ = (t("bar.settings"), "") if place != "plugins" else (t("app.plugin_settings"), "/plugins")
    return layout(t("app.part", name=row["name"], part=title), err + form, user, flash=flash, here="registry",
                  back=f"/_hmc/registry/{quote(row['app'])}{part_}")


def _setting_help(help_text: str) -> str:
    parts = re.split(r'''(?<![\w:/])\b(https://[^\s<>"'\\\x00-\x1f]+)''', help_text, flags=re.IGNORECASE)
    for i, part in enumerate(parts):
        parts[i] = e(part)
        if i % 2 == 0:
            continue
        url = part.rstrip(".,;:!?)]}")
        try:
            address = urlsplit(url)
            if address.hostname and address.username is None:
                parts[i] = f'<a href="{e(url)}" rel="noopener">{e(url)}</a>{e(part[len(url):])}'
        except ValueError:
            pass
    return "".join(parts)


def _setting_input(s: dict, value) -> str:
    """The control for an app's literal value, by its declared type (contract §6)."""
    key, typ = s["key"], s["type"]
    name, fid = f"value:{key}", f"value-{key}"
    if typ == "bool":
        checked = " checked" if str(value).lower() in ("1", "true", "on", "yes") else ""
        return (f'<input type="hidden" name="checkbox:{e(key)}" value="1">'
                f'<label class="hmc-check"><input type="checkbox" id="{e(fid)}" name="{e(name)}"'
                f' value="true"{checked}> {e(s["label"])}</label>')
    if typ == "enum":
        cur = "" if value is None else str(value)
        labels = s.get("choices_labels") or {}
        opts = [(str(c), labels.get(str(c), str(c))) for c in s.get("choices") or []]
        if cur not in [c for c, _ in opts]:
            opts.insert(0, (cur, cur or t("set.opt.unset")))
        return select_field("", name, opts, cur, fid, title=s["label"])
    shown = "" if value is None else str(value)
    if typ == "int":
        return field("", name, shown, "number", id_=fid, step="1", inputmode="numeric", aria_label=s["label"])
    return field("", name, shown, "url" if typ == "url" else "text", id_=fid, aria_label=s["label"])


def _set_under(anchor: str, where: str, prices: bool = False) -> str:
    """"Set under Settings, Models." with the place a link (Prices under, for the costs row)."""
    link = f'<a href="/_hmc/settings/{anchor}">'
    if prices:
        return th("as.prices_under", link=link, end="</a>", where=e(where))
    return th("as.set_under", link=link, end="</a>", where=e(where))


def _setting_row(s: dict, values: dict, refs: dict, holding=None) -> str:
    key, layer, typ = s["key"], s["layer"], s["type"]
    v = values.get(key, {})
    # HMC's holding decides which ref is selected (HMC#54: a chooser that read anything else
    # showed "literal", looked unsaved, and the next Save released it).
    chosen = holding["ref"] if holding else v.get("ref")
    if layer == "deploy":
        shown = e(t("ref.set")) if v.get("set") else e(v.get("value", ""))
        return (f'<div class="field"><label>{e(s["label"])}</label>'
               f'<p class="hmc-muted">{shown} {e(t("as.deploy"))}</p></div>')
    # No owner test (contract 2.0): HMC is the only store, so every value is HMC's and the page
    # is where it is typed. Until 4.05.0 an `owner: hmc` hid the input and labelled the field
    # "managed by HMC", which since 2.0 was every field of every app: hmbi's calendar and
    # Telegram details and hmarchivist's could not be entered anywhere.
    candidates = refs.get(s.get("ref", ""), [])
    chooser = ""
    if candidates:
        opts = "".join(f'<option value="{e(r["id"])}"{" selected" if chosen == r["id"] else ""}>'
                       f'{e(t("as.central", ref=r["id"]))}</option>' for r in candidates)
        chooser = (f'<select name="mode:{e(key)}" aria-label="{e(t("as.source", label=s["label"]))}">'
                  f'<option value="literal"{" selected" if not chosen else ""}>{e(t("as.literal"))}</option>'
                  f'{opts}</select>')
    if typ == "secret":
        state = t("ref.set") if v.get("set") else t("ref.not_set")
        val_input = field("", f"value:{key}", "", "password", autocomplete="off", placeholder=t("as.keep"),
                          aria_label=s["label"])
        return (f'<div class="field"><label>{e(s["label"])} ({e(state)})</label>{chooser}{val_input}</div>')
    if typ == "purpose":
        # A purpose's value is an object set under Models, never typed here: a text field
        # would send a string and the app refuses it (contract §10). Shown, not edited.
        cur = v.get("value") or {}
        shown = (t("mdl.off") if cur.get("backend") == "none" else
                 f'{cur.get("backend", "")} {cur.get("model") or ""}'.strip() or t("ref.not_set"))
        return (f'<div class="field"><label>{e(s["label"])}</label>'
               f'{chooser}<p class="hmc-hint" data-status>{e(shown)}. {_set_under("models", t("as.models"))}</p></div>')
    if typ == "location":
        # The household's home (contract 1.35): set under Settings, Location, never typed here.
        cur = v.get("value") or {}
        shown = (t("ref.not_set") if cur.get("precision", "none") == "none" else
                 t("as.within", place=cur.get("city") or cur.get("country"), km=f'{cur.get("radius_m", 0) / 1000:g}'))
        return (f'<div class="field"><label>{e(s["label"])}</label>'
               f'{chooser}<p class="hmc-hint" data-status>{e(shown)}. {_set_under("household", t("as.location"))}</p></div>')
    if typ == "costs":
        # The catalogue's costs (contract 1.42): set under Settings, Models, never typed here.
        cur = v.get("value") or {}
        shown = t("as.costs", n=len(cur.get("models") or {}), date=cur.get("as_of", "?")) if cur else t("ref.not_set")
        return (f'<div class="field"><label>{e(s["label"])}</label>'
               f'{chooser}<p class="hmc-hint" data-status>{e(shown)}. {_set_under("models", t("as.models"), prices=True)}</p></div>')
    label = "" if typ == "bool" else f'<label>{e(s["label"])}</label>'
    return f'<div class="field">{label}{chooser}{_setting_input(s, v.get("value"))}</div>'


def oidc_stop(user, message: str) -> str:
    """S7a Part B: where an OIDC sign-in ends when HMC will not send the person back to the
    app. They came from that app, so naming it tells them nothing new; no admin is named."""
    return layout(t("web.signin_stopped"), f"<p>{e(message)}</p>", user=user)


def offline() -> str:
    # data-offline, not the title: hmc.js reloads this page when HMC answers, in any language.
    return layout(t("web.offline"), f"<p data-offline>{e(t('web.offline_lead'))}</p>", back=False)


# --- Operations (S6 Part B, docs/architecture.md B2) ---------------------------------

OP_STATE = ("running", "ok", "rolled_back", "unhealthy", "failed", "stopped")   # ops.state.*


def _tag(image) -> str:
    return image.rpartition(":")[2] if image and ":" in image.rpartition("/")[2] else (image or "")


def _ops_table(rows) -> str:
    # Op first: the API answers a start with this number, and the operator looks it up here.
    if not rows:
        return f'<p class="hmc-muted">{e(t("ops.none"))}</p>'
    items = "".join(
        f"<tr><td>{r['id']}</td><td>{e(time.strftime('%Y-%m-%d %H:%M', time.localtime(r['started'])))}</td>"
        f"<td>{e(r['kind'])}</td><td>{e(_tag(r['from_image']))} → {e(_tag(r['to_image']))}</td>"
        f"<td class=\"st-{e(r['state'])}\">{e(t(f"ops.state.{r['state']}") if r['state'] in OP_STATE else r['state'])}</td>"
        f"<td>{e(r['detail'])}{(' · ' + th('ops.snapshot', code='<code>' + e(r['snapshot']) + '</code>')) if r['snapshot'] else ''}</td>"
        f"<td>{e(r['who'])}</td></tr>" for r in rows)
    head = "".join(f"<th>{e(t(f'ops.th.{k}'))}</th>" for k in ("op", "started", "what", "image", "state", "detail", "who"))
    return (f'<div class="hmc-scroll"><table><thead><tr>{head}</tr></thead><tbody>{items}</tbody></table></div>')


def _move_section(base: str, status: dict, move: dict | None, busy: bool) -> str:
    """Move to rootless for a rootful app, Keep rootless / Move back for a moved one
    (docs/architecture.md). The refusals are the agent's own, read by a dry run, and the
    button stays disabled while any stands: the operator reads why before pressing."""
    dis = " disabled" if busy else ""
    if status.get("moved"):
        keep = (f'<form method="post" action="{base}/finalize" class="hmc-inline">'
                f'<button class="btn-primary" type="submit"{dis}>{e(t("ops.keep_rootless"))}</button></form>'
                if status.get("rootful") is False else "")
        return (f'<h3>{e(t("ops.moved"))}</h3>{keep}<form method="post" action="{base}/unmove" class="hmc-inline">'
                f'<button class="btn-danger" type="submit"{dis}>{e(t("ops.move_back"))}</button></form>')
    if status.get("rootful") is not True or not move or move.get("pinned"):
        return ""
    why = move.get("refusals") or []
    refused = (f'<p class="hmc-error" role="alert">{e(t("ops.refused"))}</p><ul>'
               + "".join(f"<li>{e(x)}</li>" for x in why) + "</ul>") if why else ""
    return (f'<h3>{e(t("ops.move"))}</h3>{refused}'
            f'<form method="post" action="{base}/move" class="hmc-inline">'
            f'<button class="btn-primary" type="submit"{" disabled" if busy or why else ""}>{e(t("ops.move"))}</button></form>')


def _facts(rows) -> str:
    """Label and value rows as the kit's two-column table: what prose used to say in a sentence."""
    body = "".join(f'<tr><th scope="row">{e(k)}</th><td>{v}</td></tr>' for k, v in rows if v)
    return f'<div class="hmc-scroll"><table class="hmc-people hmc-factrows"><tbody>{body}</tbody></table></div>' if body else ""


def _last_ops(rows) -> str:
    return (f'<details class="folditem"><summary>{e(t("ops.last"))}<span class="fold-sub">{len(rows)}</span>'
            f'</summary><div class="fold-body">{_ops_table(rows)}</div></details>')


def ops_fold(app: str, status: dict | None, error: str, rows, tags: list, tags_error: str,
             cfg: dict, busy: bool, open_: bool = False, move: dict | None = None,
             facts=(), lines: list | None = None, limits: tuple | None = None, others: tuple = (),
             own: str = "") -> dict:
    """{"status": the Status and update fold, "redeploy": the Redeploy fold or ""} (docs/architecture.md Part
    B7; HMC#148 made them two sibling folds). `move` is the agent's dry-run of a move to
    rootless (docs/architecture.md), None when there is nothing to offer. `facts` are rows the app
    page adds (mount, upstream), `own` the app's status facts drawn under HMC's (`status_facts`). The fold is a table and one row of buttons, Update and Roll
    back, and Last operations as a sub fold (no prose, and the update's
    explanation is docs/architecture.md's). The agent being unreachable is a line in this fold and
    nothing else: every other part of HMC works without it."""
    a = e(app)
    base = f"/_hmc/ops/{a}"
    known = [(k, f"<code>{e(v)}</code>") for k, v in facts]
    running = f'<p class="hmc-hint" role="status">{e(t("ops.running"))}</p>'
    if status is None and busy and not error:
        return {"status": fold(e(t("ops.status")), _facts(known) + own + f'{running}{_last_ops(rows)}', True,
                               sub=e(t("ops.sub.running"))), "redeploy": ""}
    if status is None:
        return {"status": fold(e(t("ops.status")), f'{_facts(known)}{own}<p class="hmc-error" role="alert">{e(error)}</p>'
                               f'{_last_ops(rows)}', True, sub=e(t("ops.sub.unreachable"))), "redeploy": ""}
    owner = status.get("owner")
    redeploy = ""
    table = known + [(t("ops.unit"), e(status.get("unit") or ""))]
    table += [(c.get("name") or "", e(c.get("state") or "")) for c in status.get("containers") or []]
    if status.get("image"):
        table.append((t("ops.image"), f"<code>{e(status['image'].rpartition('/')[2])}</code>"))
    if owner != "hmc":
        table.insert(0, (t("ops.owner"), e(owner)))
    note = running if busy else ""
    body = ""
    if owner == "hand":
        # Not HMC's to operate: an app is HMC's from its install (App Store) or it runs standalone.
        body = f'<p class="hmc-hint" data-status>{e(t("ops.hand"))}</p>'
    elif owner == "hmc":
        cur, prev = status.get("image"), status.get("previous")
        back = (f'<form method="post" action="{base}/rollback" class="hmc-inline">'
                f'<button class="btn-danger" type="submit"{" disabled" if busy else ""}>{e(t("ops.rollback", tag=_tag(prev)))}</button></form>'
                if prev else "")
        # Check again: an interrupted or failed op stays red on Attention
        # until a later op passes; this one changes nothing and runs the checks again.
        again = (f'<form method="post" action="{base}/check" class="hmc-inline">'
                 f'<button type="submit"{" disabled" if busy else ""}>{e(t("ops.check_again"))}</button></form>')
        from . import ops
        down = ops.backup_down(rows)
        body = f'<div class="hmc-inline hmc-ops-row">{_update(base, cur, tags, tags_error, busy, down, others)}{again}{back}</div>'
        # Apps control (HMC#391): start, stop, restart; the last two hours and the log, each
        # loaded when opened so the page never waits on Prometheus or the journal; limits.
        up = status.get("unit") in ("active", "activating", "reloading")
        body += control_row(base, app, up, busy)
        body += lazy_item(e(t("ops.last_2h")), f"{base}/metrics?fragment=1", f"{base}/metrics",
                          sub=t("ops.last_2h_sub"))
        body += (_log_item(lines) if lines is not None else
                 lazy_item(e(t("ops.logs")), f"{base}/logs?fragment=1", f"{base}/logs",
                           sub=t("ops.last_lines", n=LOG_LINES)))
        if app != "hmc" and cfg.get("manifest"):
            typed, lim_err = limits or (None, "")
            body += limits_item(base, cfg, busy, typed, lim_err, app=app)
        checks = (f'<h3>{e(t("ops.checks"))}</h3><form method="post" action="{base}/settings">'
                  f'{field(t("ops.health_path"), "health_path", cfg["health_path"])}'
                  f'{field(t("ops.deadline"), "deadline_s", str(cfg["deadline_s"]), kind="number", min="10", max="1800")}'
                  f'<button type="submit">{e(t("form.save"))}</button></form>')
        redeploy = fold(e(t("ops.redeploy")), _redeploy(base, app, cur, tags, tags_error, busy, checks)
                        + _move_section(base, status, move, busy)
                        + _uninstall(base, app, busy))
    elif owner == "absent":
        body = (f'<form method="post" action="{base}/deploy">'
                f'<div class="field"><label for="f-manifest">{e(t("ops.manifest"))}</label>'
                f'<textarea id="f-manifest" name="manifest" rows="8" spellcheck="false"></textarea></div>'
                f'<div class="field"><label for="f-secrets">{e(t("ops.secret_values"))}</label>'
                f'<textarea id="f-secrets" name="secrets" rows="3" spellcheck="false" autocomplete="off" '
                f'aria-describedby="f-secrets-hint"></textarea><p class="hmc-hint" id="f-secrets-hint">'
                f'{escape(t("ops.secret_hint"), quote=False)}</p></div>'
                f'<button class="btn-primary" type="submit"{" disabled" if busy else ""}>{e(t("ops.deploy"))}</button></form>')
    sub = (e(status.get("unit") or owner) + (f" · {e(_tag(status.get('image')))}" if status.get("image") else ""))
    return {"status": fold(e(t("ops.status")), f"{_facts(table)}{own}{note}{body}{_last_ops(rows)}", open_, sub=sub),
            "redeploy": redeploy}


# --- Apps control (HMC#391): the Status fold's live part ------------------------------------

def lazy_item(title: str, source: str, fallback: str, sub: str = "") -> str:
    """A subfold (.folditem) filled when opened, as lazy_fold for a section: hmc.js swaps the
    no-script link for a loading line and fetches once."""
    state = f'<span class="fold-sub">{e(sub)}</span>' if sub else ""
    return (f'<details class="folditem hmc-lazy"><summary>{title}{state}</summary>'
            f'<div class="fold-body" data-panel-src="{e(source)}" data-fallback="{e(fallback)}">'
            f'<a class="hmc-lazy__open" href="{e(fallback)}">{th("apps.open", name=title)}</a></div></details>')


SPARK_W, SPARK_H = 240, 40


def sparkline(s: dict, start: int, end: int) -> str:
    """One series as inline SVG, no script: a line over the window, a gap where samples are
    missing (a step of more than two minutes), and nothing drawn at all without samples, so a
    missing value never reads as zero. The scale is the series' own min..max, which the row
    states in words beside it."""
    from . import appcontrol as ac
    pts = s.get("points") or []
    if not pts:
        return ""
    lo, hi = s["min"], s["max"]
    if s["unit"] == "up":
        lo, hi = 0.0, 1.0
    span = (hi - lo) or 1.0
    w = max(end - start, 1)
    runs, cur, last = [], [], None
    for ts, v in pts:
        if last is not None and ts - last > 2 * ac.STEP:
            runs.append(cur)
            cur = []
        x = (ts - start) / w * SPARK_W
        y = SPARK_H - 2 - (v - lo) / span * (SPARK_H - 4)
        cur.append(f"{x:.1f},{y:.1f}")
        last = ts
    runs.append(cur)
    lines = "".join(f'<polyline points="{" ".join(r)}"/>' if len(r) > 1 else
                    f'<circle cx="{r[0].split(",")[0]}" cy="{r[0].split(",")[1]}" r="1.5"/>' for r in runs if r)
    label = t("ops.m.label", title=series_title(s), state=series_text(s), low=series_value(lo, s["unit"]),
              high=series_value(hi, s["unit"]))
    return (f'<svg class="hmc-spark" viewBox="0 0 {SPARK_W} {SPARK_H}" preserveAspectRatio="none" '
            f'role="img" aria-label="{e(label)}" data-state="{e(s["state"])}">{lines}</svg>')


def series_title(s: dict) -> str:
    """HMC's own series by key; an app's declared one (`app1`...) keeps its meaning as written."""
    return t(f"ops.series.{s['key']}") if s["key"] in ("cpu", "memory", "net_rx", "net_tx", "probe", "up") else s["title"]


def series_value(v, unit: str) -> str:
    """appcontrol.show with its words in the request's language; numbers and units as they are."""
    from . import appcontrol as ac
    if v is None:
        return t("ops.m.nodata")
    if unit == "up":
        return t("ops.m.up") if v >= 1 else t("ops.m.down") if v <= 0 else t("ops.m.part_up", n=f"{v * 100:.0f}")
    return ac.show(v, unit)


def series_text(s: dict) -> str:
    """appcontrol.state_text in the request's language: a missing value is said, never drawn."""
    from . import appcontrol as ac
    if s["state"] == "none":
        return t("ops.m.none") + (f" ({s['error']})" if s.get("error") else "")
    say = t("ops.m.stale") if s["state"] == "stale" else t("ops.m.at")
    return say.format(value=series_value(s["latest"], s["unit"]), time=ac.clock(s["at"]))


def metrics_body(app: str, data: dict) -> str:
    """The "Last 2 hours" subfold: a row per series with its newest value and time in words,
    its low and high, and the line. Missing and stale are said, never drawn as zero."""
    from . import appcontrol as ac
    if data["state"] in ("off", "error") and not data["series"]:
        return f'<p class="hmc-muted" role="status">{e(data["detail"])}</p>'
    rows = []
    for s in data["series"]:
        tone = {"ok": "", "stale": ' data-tone="wait"', "none": ' data-tone="bad"'}[s["state"]]
        rng = (f'<span class="hmc-spark__range">{e(t("ops.m.range", low=ac.show(s["min"], s["unit"]), high=ac.show(s["max"], s["unit"])))}'
               f'</span>' if s["points"] and s["unit"] != "up" else "")
        rows.append(f'<li class="hmc-spark__row" data-series="{e(s["key"])}">'
                    f'<span class="hmc-spark__title">{e(series_title(s))}</span>'
                    f'<span class="hmc-spark__value"{tone}>{e(series_text(s))}</span>{rng}'
                    f'{sparkline(s, data["start"], data["end"])}</li>')
    head = (f'<p class="hmc-hint" data-status>{e(t("ops.m.head", start=ac.clock(data["start"]), end=ac.clock(data["end"]), at=time.strftime("%Y-%m-%d %H:%M", time.localtime(data["end"]))))}</p>')
    note = f'<p class="hmc-muted" role="status">{e(data["detail"])}</p>' if data.get("detail") else ""
    return f'{head}{note}<ul class="hmc-spark__list">{"".join(rows)}</ul>'


CONTROL_WORDS = ("stop", "restart")    # the word typed stays English: the server compares it


def control_row(base: str, app: str, running: bool, busy: bool) -> str:
    """Start, Stop and Restart. Stop and Restart ask for their word, as the host's Reboot does
    (host_fold): a typed word works without JavaScript and is what the native menu asks too.
    HMC itself is not stopped from its own page: System > Host has Restart HMC."""
    if app == "hmc":
        link = f'<a href="/_hmc/system/host">{e(t("ops.hmc_restart_link"))}</a>'
        return f'<p class="hmc-hint">{th("ops.hmc_restart", link=link)}</p>'
    dis = " disabled" if busy else ""
    start = (f'<form method="post" action="{base}/start" class="hmc-inline">'
             f'<button type="submit"{dis}>{e(t("ops.start"))}</button></form>' if not running else "")
    out = []
    for verb in CONTROL_WORDS:
        if verb == "stop" and not running:
            continue
        fid = f"f-{verb}-word"
        danger = ' class="btn-danger"' if verb == "stop" else ""
        out.append(f'<form method="post" action="{base}/{verb}" class="hmc-inline hmc-control">'
                   f'<label for="{fid}">{th(f"ops.type_{verb}", word=verb, app=e(app))}</label>'
                   f'<input id="{fid}" name="confirm" required autocomplete="off" autocapitalize="none" '
                   f'spellcheck="false" pattern="{verb}">'
                   f'<button type="submit"{danger}{dis}>{e(t(f"ops.{verb}"))}</button></form>')
    return f'<div class="hmc-controls">{start}{"".join(out)}</div>'


def limits_item(base: str, cfg: dict, busy: bool, typed: dict | None = None, error: str = "",
                app: str = "") -> str:
    """The CPU limit, saved and applied in one step: the same tag redeployed with it, an
    operation with its row (ops.update). Memory is the operator's when typed, else the
    solution size's (HMC#258, app/sizing-grades.txt); the hint names both, so the second number is
    seen. A refusal comes back here with what was typed."""
    from . import sizing
    from . import appcontrol as ac
    m = cfg.get("manifest") or {}
    have = m.get("limits") or {}
    vals = typed if typed is not None else {"memory": sizing.shown(app, None).get("memory", ""),
                                            "cpu": have.get("cpu", "")}
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    dis = " disabled" if busy else ""
    body = (f'{err}<form method="post" action="{base}/limits">'
            f'{field(t("ops.mem_limit"), "memory", vals.get("memory", ""), id_="f-lim-mem", autocapitalize="none", spellcheck="false", hint=t("ops.mem_hint", note=size_note(app)))}'
            f'{field(t("ops.cpu_limit"), "cpu", vals.get("cpu", ""), id_="f-lim-cpu", autocapitalize="none", spellcheck="false", hint=t("ops.cpu_hint"))}'
            f'<p class="hmc-hint">{e(t("ops.apply_hint"))}</p>'
            f'<button class="btn-primary" type="submit"{dis}>{e(t("ops.apply"))}</button></form>')
    have = sizing.shown(app, have) if app else have
    sub = " · ".join(t(f"ops.lim_{k}", v=have[k]) for k in ("memory", "cpu") if have.get(k)) or t("ops.no_limit")
    shown = " open" if error else ""
    return (f'<details class="folditem"{shown}><summary>{e(t("ops.limits"))}<span class="fold-sub">{e(sub)}</span></summary>'
            f'<div class="fold-body">{body}</div></details>')


def size_note(app: str) -> str:
    """sizing.note in the request's language: where the memory comes from."""
    from . import sizing
    g, mine, size = sizing.grade_memory(app, None), sizing.override(app, None), sizing.grade(None)
    if mine:
        return t("ops.size.yours", size=size, value=g or t("ops.size.nothing"))
    return t("ops.size.from", size=size) if g else t("ops.size.none", size=size)


def _update(base: str, cur: str | None, tags: list, tags_error: str, busy: bool, down: bool = False,
            others: tuple = ()) -> str:
    """The normal update, as HMC's own version fold: release tags above the running one, newest
    first, one button (every update went through the Redeploy choice). A
    registry image updates through Image and latest manifest, because the label is the manifest
    the release was built with and the operator's own settings are kept; a local image has no
    label HMC may trust, so Image only. What it does is docs/architecture.md's, so
    the fold is the select and the button, beside Roll back. Redeploy keeps every other choice.

    `down`: the last update stopped because the app could not answer its backup. Only then the
    form offers updating without a snapshot, unticked, so a release that cannot start can be
    replaced by the one that fixes it (hmtrip 2.42.0, 2026-11-30).

    `others`: the product's other instances (HMC#670). The form then offers updating them too,
    unticked, this one first as the canary, the rest stopping at the first that fails."""
    from .selfupdate import tag_key
    if tags_error:
        return f'<p class="hmc-hint" data-status>{e(t("ops.not_listed", error=tags_error))}</p>'
    now = tag_key(_tag(cur) or "")
    up = (sorted((tag for tag in tags if tag_key(tag)[0] == 1 and tag_key(tag) > now), key=tag_key, reverse=True)
          if now[0] == 1 else [])
    if not up:
        why = t("ops.uptodate") if now[0] == 1 else t("ops.not_release")
        return f'<button type="button" disabled>{e(why)}</button>'
    local = (cur or "").startswith("localhost/")
    opts = "".join(f'<option value="{e(tag)}">{e(tag)}</option>' for tag in up)
    return (f'<form method="post" action="{base}/{"update" if local else "refresh"}" class="hmc-inline">'
            f'<label class="sr-only" for="f-up-tag">{e(t("ops.update_to"))}</label><select id="f-up-tag" name="tag">{opts}</select>'
            + (f'<label><input type="checkbox" name="unsaved" value="1"> {e(t("ops.unsaved"))}</label>' if down else '')
            + (f'<label><input type="checkbox" name="every" value="1"> {e(t("ops.every", apps=", ".join(others)))}</label>'
               if others else '')
            + f'<button class="btn-primary" type="submit"{" disabled" if busy else ""}>{e(t("ops.update"))}</button></form>')


def _redeploy(base: str, app: str, cur: str | None, tags: list, tags_error: str, busy: bool,
              checks: str = "") -> str:
    """The Redeploy fold's body (docs/architecture.md): any tag, the checks after a change, then
    Fresh last because it destroys data (HMC#148: a danger action is never first). One tag
    list for the first two, as two submit buttons of one form (formaction: no script). The
    current tag is on offer: a redeploy at the same tag is how saved Deployment settings are
    applied."""
    dis = " disabled" if busy else ""
    if not tags:
        return (f'<p class="hmc-muted">{e(t("ops.no_tag_why", error=tags_error) if tags_error else t("ops.no_tag"))}</p>'
                + checks)
    now = _tag(cur)
    opts = "".join(f'<option value="{e(tag)}"{" selected" if i == 0 else ""}>'
                   f'{e(t("ops.running_tag", tag=tag) if tag == now else tag)}</option>' for i, tag in enumerate(tags))
    local = (cur or "").startswith("localhost/")
    label_dis = " disabled" if busy or local else ""
    return (f'<form method="post" action="{base}/update">'
            f'<div class="field"><label for="f-tag">{e(t("ops.tag"))}</label><select id="f-tag" name="tag">{opts}</select></div>'
            f'<div class="hmc-inline"><button class="btn-primary" type="submit"{dis}>{e(t("ops.image_only"))}</button>'
            f'<button type="submit" formaction="{base}/refresh"{label_dis}>{e(t("ops.image_manifest"))}</button></div>'
            f'</form>{checks}'
            f'<h3>{e(t("ops.fresh"))}</h3>'
            f'<form method="post" action="{base}/reinstall">'
            f'<div class="field"><label for="f-fresh-tag">{e(t("ops.tag"))}</label><select id="f-fresh-tag" name="tag">{opts}</select></div>'
            f'<div class="field"><label><input type="checkbox" role="switch" name="keep_data" value="1" checked> {e(t("ops.data_back"))}</label></div>'
            f'{field(t("ops.type_name"), "confirm", "", id_="f-fresh-confirm", autocomplete="off", autocapitalize="none", spellcheck="false", placeholder=app)}'
            f'<button class="btn-danger" type="submit"{label_dis}>{e(t("ops.fresh_redeploy"))}</button></form>')


def _uninstall(base: str, app: str, busy: bool) -> str:
    """Uninstall, last in the Redeploy fold because it stops the service (S7a Part F). The data
    is kept or moved aside, never deleted; moving an app in is backup, uninstall, install from
    the catalogue, import (docs/operations.md)."""
    dis = " disabled" if busy else ""
    return (f'<h3>{e(t("ops.uninstall"))}</h3>'
            f'<p class="hmc-hint">{e(t("ops.uninstall_hint"))}</p>'
            f'<form method="post" action="{base}/uninstall">'
            f'<fieldset class="hmc-choices"><legend>{e(t("ops.data"))}</legend>'
            f'<label><input type="radio" name="data" value="keep" checked> {e(t("ops.keep"))}</label>'
            f'<label><input type="radio" name="data" value="aside"> {e(t("ops.aside"))}</label>'
            f'<p class="hmc-hint">{e(t("ops.data_hint"))}</p></fieldset>'
            f'{field(t("ops.type_name"), "confirm", "", id_="f-uninstall-confirm", autocomplete="off", autocapitalize="none", spellcheck="false", hint=t("ops.name_is", app=app), status=True)}'
            f'<button class="btn-danger" type="submit"{dis}>{e(t("ops.uninstall"))}</button></form>')


def _show(v) -> str:
    return json.dumps(v, separators=(", ", ": "), ensure_ascii=False)


def release_parts(row: dict) -> tuple[str, str]:
    """One app's row of the updates module (updates.decide): what it is, and why."""
    head = f"{row['decision']}: {row['newest']} is listed" if row.get("newest") else row["decision"]
    stale = f" Stale: this look's listing failed ({row['stale']})." if row.get("stale") else ""
    return (f"{head}, running {row['tag'] or 'no tag'}.",
            f"{row['reason'][:1].upper()}{row['reason'][1:]}.{stale}")


def release_text(row: dict) -> str:
    return " ".join(release_parts(row))


def release_line(row: dict | None) -> str:
    """The Deployment fold's line (docs/architecture.md); "" when the module is off or
    the tick has not looked yet."""
    return f'<p class="hmc-hint" data-status>{th("dep.release", text=e(release_text(row)))}</p>' if row else ""


def host_fold(st, error: str = "") -> str:
    """System › Host (docs/architecture.md Part A): the host's state, then
    one button per action. Reboot and shut down ask for their word; a scheduled action shows
    with Cancel instead of the buttons, since the agent runs one at a time."""
    body = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    title = e(t("host.title"))
    if st is None:
        return f'<div id="host">{fold(title, body or f"<p>{e(t('host.unreachable'))}</p>", open_=True)}</div>'
    body += "<dl class=\"hmc-facts\">" + "".join(
        f"<dt>{e(t(f'host.f.{k}'))}</dt><dd>{e(host_value(st, k))}</dd>" for k, _ in host.FIELDS) + "</dl>"
    if st.get("pending"):
        body += ('<form method="post" action="/_hmc/system/host/cancel" class="hmc-form">'
                 f'<button class="btn-primary" type="submit">{e(t("host.cancel"))}</button></form>')
    else:
        for a, (label, why) in host.ACTIONS.items():
            # The word typed stays the action's English (web.system_host compares it).
            word = (f'<label>{th("host.type", word=e(a), why=e(t(f"host.{a}.why")))} <input name="confirm" required autocomplete="off" '
                    f'autocapitalize="off" spellcheck="false"></label>' if why else "")
            body += (f'<form method="post" action="/_hmc/system/host/{e(a)}" class="hmc-form">{word}'
                     f'<button{" class=\"btn-danger\"" if why else ""} type="submit">{e(t(f"host.{a}"))}</button></form>')
    sub = e(host_when(st["pending"])) if st.get("pending") else e(t("host.up", up=st["values"]["up"]))
    return f'<div id="host">{fold(title, body, open_=bool(error) or bool(st.get("pending")), sub=sub)}</div>'


def host_value(st: dict, k: str) -> str:
    """host.shown's words in the request's language; a size or a span as it is. host.shown keeps
    its English for the native menu's facts and ChatOps."""
    v = st["values"][k]
    if k == "scheduled":
        return host_when(st.get("pending"))
    if v == "unknown":
        return t("host.unknown_value")
    if k in ("mem", "root"):
        m = st["memory"] if k == "mem" else st["disk"]
        free = m["available"] if k == "mem" else m["free"]
        return t("host.free_of", free=host._size(free), total=host._size(m["total"]))
    return v


def host_when(pending) -> str:
    """host.scheduled in the request's language: what is scheduled and when."""
    if not pending:
        return t("host.nothing")
    at = time.strftime("%H:%M:%S", time.localtime(pending["at"])) if pending.get("at") else t("host.soon")
    act = pending["action"]
    return t("host.at", what=t(f"host.done.{act}") if act in host.DONE else act, at=at)


def updates_fold(rows: dict, names: dict, looked: float, auto: dict | None = None,
                 apps: list | None = None, error: str = "") -> str:
    """System › Version and updates: every HMC app's decision, those needing a look first, then
    the automatic updates (autoupdate.py): the window and a switch per app, HMC first."""
    if not looked:
        body = f'<p class="hmc-muted">{e(t("upd.not_looked"))}</p>'
    elif not rows:
        body = f'<p class="hmc-muted">{e(t("upd.no_apps"))}</p>'
    else:
        order = {d: i for i, d in enumerate(("hold", "update", "floating", "current"))}
        items = "".join(
            f'<li><a href="/_hmc/ops/{e(app)}/deployment">{e(names.get(app, app))}</a> '
            f'<span class="hmc-hint">{e(release_parts(r)[0])}</span>'
            f'<details class="hmc-why"><summary>{e(t("upd.why"))}</summary><p>{e(release_parts(r)[1])}</p></details></li>'
            for app, r in sorted(rows.items(), key=lambda x: (order.get(x[1]["decision"], 9), x[0])))
        body = (f'<ul class="hmc-list">{items}</ul><p class="hmc-hint" data-status>'
                f'{th("upd.looked", False, at=e(time.strftime("%Y-%m-%d %H:%M", time.localtime(looked))))}</p>')
    if auto is not None:
        err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
        def block(title, hm):
            ticks = "".join(
                f'<label class="hmc-check"><input type="checkbox" role="switch" name="auto_{e(a)}" value="1"'
                f'{" checked" if auto.get(a) else ""}> {e(n)}</label>' for a, n, h in apps or [] if h is hm)
            return f'<fieldset class="hmc-choices{"" if hm else " hmc-choices--after"}"><legend>{title}</legend>{ticks}</fieldset>' if ticks else ""
        # HMC and the HM apps first, the other makers' products after a line.
        switches = block(e(t("upd.hm_apps")), True) + block(e(t("upd.other_apps")), False)
        body += (f'<h3>{e(t("upd.auto"))}</h3>{err}'
                 f'<p class="hmc-hint">{e(t("upd.auto_hint"))}</p>'
                 '<form method="post" action="/_hmc/system/updates/auto" class="hmc-form">'
                 + field(t("upd.window"), "window", auto.get("window", ""), hint=t("upd.window_hint"),
                         autocomplete="off", spellcheck="false")
                 + switches + f'<button class="btn-primary" type="submit">{e(t("form.save"))}</button></form>')
    due = sum(1 for r in rows.values() if r["decision"] in ("update", "hold"))
    sub = e(t("upd.newer", n=due)) if due else e(t("upd.current"))
    return f'<div id="updates">{fold(e(t("upd.title")), body, open_=bool(error), sub=sub)}</div>'


def deployment_fold(app: str, cfg: dict, yaml_text: str, busy: bool, error: str = "",
                    release: dict | None = None) -> str:
    """Deployment settings (docs/architecture.md): the form, the YAML, what differs from the
    shipped label with a reset per key, and a stopped refresh's choices. Saving never
    redeploys; the Redeploy buttons apply it. `release`: the updates module's row."""
    a = e(app)
    base = f"/_hmc/ops/{a}"
    m = cfg["manifest"] or {}
    dis = " disabled" if busy else ""
    parts = [f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else "", release_line(release)]
    pend = cfg.get("pending")
    if pend:
        def val(c, side):
            return f'<code>{e(_show(c[side]))}</code>' if c[f"has_{side}"] else f'<span class="hmc-muted">{e(t("dep.absent"))}</span>'
        rows = []
        for c in pend["conflicts"]:
            key = e(c["key"])
            # A fieldset per setting, not a table: at phone width the table put the choice
            # column off-screen, behind a sideways scroll (rendered 390 px, 2026-10-08).
            rows.append(f'<fieldset class="hmc-choices"><legend><code>{key}</code></legend>'
                        f'<p>{th("dep.conflict", mine=val(c, "mine"), was=val(c, "was"), tag=e(pend["tag"]), shipped=val(c, "shipped"))}</p>'
                        f'<label><input type="radio" name="choice:{key}" value="mine" checked> {e(t("dep.keep_mine"))}</label> '
                        f'<label><input type="radio" name="choice:{key}" value="shipped"> {e(t("dep.take_shipped"))}</label></fieldset>')
        parts.append(
            f'<h3>{th("dep.waiting", tag=e(pend["tag"]))}</h3>'
            f'<p class="hmc-hint" data-status>{th("dep.waiting_hint")}</p>'
            f'<form method="post" action="{base}/refresh"><input type="hidden" name="tag" value="{e(pend["tag"])}">'
            f'{"".join(rows)}'
            f'<button class="btn-primary" type="submit"{dis}>{th("dep.with_choices")}</button></form>')
    ov = cfg.get("overrides")
    if cfg.get("baseline") is None:
        parts.append(f'<p class="hmc-hint" data-status>{th("dep.no_baseline")}</p>')
    elif not ov:
        src = f'<code>{e(cfg["baseline_from"])}</code>'
        parts.append(f'<p>{th("dep.as_shipped", src=src)}</p>')
    else:
        items = []
        for path, mine in ovr.leaves(ov):
            shipped = ovr.get(cfg["baseline"], path)
            key = ovr.label(path)
            was = t("dep.absent") if shipped is ovr.MISSING else _show(shipped)
            now = t("dep.removed") if mine is None else _show(mine)
            items.append(f'<li><p>{th("dep.changed_item", name=f"<code>{e(key)}</code>", was=f"<code>{e(was)}</code>", now=f"<code>{e(now)}</code>")}</p>'
                         f'<form method="post" action="{base}/manifest/reset" class="hmc-inline">'
                         f'<input type="hidden" name="key" value="{e(key)}">'
                         f'<button class="btn-quiet" type="submit"{dis}>{th("dep.reset")}</button></form></li>')
        src = f'<code>{e(cfg["baseline_from"])}</code>'
        parts.append(f'<p>{th("dep.changed_from", src=src)}</p><ul class="hmc-list hmc-breaks">{"".join(items)}</ul>'
                     f'<form method="post" action="{base}/manifest/reset" class="hmc-inline">'
                     f'<input type="hidden" name="key" value="">'
                     f'<button class="btn-quiet" type="submit"{dis}>{th("dep.reset_all")}</button></form>')
    from . import sizing
    limits = m.get("limits") or {}
    # Memory is the operator's or the solution size's (HMC#258, sizing.set_memory), never the
    # stored manifest's: that keeps the shipped value, which read as the limit the pod runs with.
    mem = sizing.shown(app, None).get("memory", "")
    env = "\n".join(f"{k}={v}" for k, v in sorted((m.get("env") or {}).items()) if not ovr.is_trust(k))
    vols = "".join(f'<li><code>{e(v.get("name"))}</code> at <code>{e(v.get("mount"))}</code></li>'
                   for v in m.get("volumes") or [])
    repo = m.get("image", "").rpartition(":")[0] if ":" in (m.get("image") or "").rpartition("/")[2] else m.get("image", "")
    parts.append(
        f'<form method="post" action="{base}/manifest">'
        f'{field(t("dep.repo"), "repo", repo, autocapitalize="none", spellcheck="false", hint=t("dep.repo_hint"))}'
        f'{field(t("ops.mem_limit"), "memory", mem, autocapitalize="none", spellcheck="false", hint=t("ops.mem_hint", note=size_note(app)))}'
        f'{field(t("ops.cpu_limit"), "cpu", limits.get("cpu", ""), autocapitalize="none", hint=t("dep.cpu_hint"))}'
        f'<div class="field"><label for="f-env">{e(t("dep.env"))}</label>'
        f'<textarea id="f-env" name="env" rows="{min(12, max(3, env.count(chr(10)) + 2))}" spellcheck="false" '
        f'aria-describedby="f-env-hint">{e(env)}</textarea><p class="hmc-hint" id="f-env-hint">{th("dep.env_hint", _quote=False)}</p></div>'
        + (f'<p>{e(t("dep.volumes"))}</p><ul class="hmc-breaks">{vols}</ul>' if vols else "")
        + f'<button type="submit"{dis}>{e(t("form.save"))}</button></form>'
        f'<h3>{e(t("dep.yaml"))}</h3>'
        f'<form method="post" action="{base}/manifest/yaml"><div class="field">'
        f'<label for="f-yaml">{e(t("dep.manifest"))}</label><textarea id="f-yaml" name="yaml" rows="8" spellcheck="false" '
        f'aria-describedby="f-yaml-hint">{e(yaml_text)}</textarea><p class="hmc-hint" id="f-yaml-hint">{th("dep.yaml_hint", _quote=False)}</p></div>'
        f'<button type="submit"{dis}>{e(t("dep.save_yaml"))}</button></form>'
        f'<p class="hmc-hint">{th("dep.no_redeploy")}</p>')
    sub = (t("dep.sub.waiting") if pend else t("dep.sub.no_baseline") if cfg.get("baseline") is None
           else t("dep.sub.changed", n=len(ovr.leaves(ov))) if ov else t("dep.sub.shipped"))
    return fold(e(t("dep.title")), "".join(parts), bool(pend or error), sub=e(sub))


def edge_part(app: str, row, status: str, cf_state: dict | None, busy: bool) -> str:
    """Public name (docs/architecture.md): the app's own hostname through its own tunnel.
    Only for an app HMC owns, and only with a verified Cloudflare token."""
    a = e(app)
    base = f"/_hmc/ops/{a}"
    dis = " disabled" if busy else ""
    if row:
        body = (_facts([(t("edge.host"), f"<b>{e(row['host'])}</b>"), (t("edge.tunnel"), f"<code>hmc-{a}</code>"),
                        (t("edge.status"), e(status))]) +
                f'<form method="post" action="{base}/retire" class="hmc-inline">'
                f'<button class="btn-danger" type="submit"{dis}>{e(t("edge.retire", host=row["host"]))}</button></form>')
        return part(e(t("edge.title")), body)
    if not cf_state:
        link = f'<a href="/_hmc/system">{e(t("view.system"))}</a>'
        return part(e(t("edge.title")), f'<p class="hmc-muted">{th("edge.no_token", link=link)}</p>')
    body = (f'<form method="post" action="{base}/publish">'
            f'{field(t("edge.host"), "host", "", hint=t("edge.host_hint", zone=cf_state["zone"]))}'
            f'<button class="btn-primary" type="submit"{dis}>{e(t("edge.publish"))}</button></form>')
    return part(e(t("edge.title")), body)


LOG_LINES = 50


def _log_item(lines: list[str]) -> str:
    return (f'<details class="folditem"><summary>{e(t("ops.logs"))}<span class="fold-sub">{e(t("ops.last_lines", n=len(lines)))}</span>'
            f'</summary><div class="fold-body">{copy_block(chr(10).join(lines) or t("ops.no_output"))}</div></details>')


def logs_fold(lines: list[str] | None) -> str:
    if lines is None:
        return ""
    return fold(e(t("ops.logs")), copy_block("\n".join(lines) or t("ops.no_output")), sub=e(t("ops.last_lines", n=len(lines))))


def logs_fold_lazy(app: str) -> str:
    """The Logs fold without its lines: hmc.js fetches them when the fold opens. Asking the
    agent for them cost 0.8 s of every first app page view for a fold that is closed
    (2026-10-15). Without JS the link opens them as a page."""
    src = f"/_hmc/ops/{e(app)}/logs"
    return fold(e(t("ops.logs")), f'<div data-logs-src="{src}?fragment=1"><p class="hmc-muted">'
                                  f'<a href="{src}">{e(t("ops.show_lines", n=LOG_LINES))}</a></p></div>',
                sub=e(t("ops.last_lines", n=LOG_LINES)))


def setup_fold(app: str, fields: list[dict] | None, error: str = "", open_: bool = False) -> str:
    """S7a D5a: a CLI-only product's settings, the form its catalogue script describes
    (app/setup.py). Rows and actions post at once; the rest is one Save. The secret is only
    "set" or "not set", and an empty field keeps it."""
    if fields is None:
        return fold(e(t("setup.title")), f'<p class="hmc-error" role="alert">{e(error)}</p>', open_,
                    sub=e(t("setup.unavailable")))
    act = f"/_hmc/ops/{e(app)}/setup"
    top, body, sub = "", "", ""

    def hint(f):
        return f'<p class="hmc-hint">{e(f["hint"])}</p>' if f.get("hint") else ""
    for f in fields:
        n, k, label = e(f["name"]), f["kind"], e(f["label"])
        if k == "list":
            rows = "".join(
                f'<tr><td>{e(i["label"])}</td><td><form method="post" action="{act}">'
                f'<input type="hidden" name="op" value="{e(f["remove"])}">'
                f'<input type="hidden" name="id" value="{e(i["id"])}">'
                f'<button type="submit" class="btn-danger">{e(t("setup.remove"))}</button></form></td></tr>'
                for i in f["items"])
            top += (f'<h3>{label}</h3>' + (f'<div class="hmc-scroll"><table class="hmc-people"><tbody>{rows}'
                                            f'</tbody></table></div>' if rows else
                                            f'<p class="hmc-hint" data-status>{e(f.get("empty") or t("setup.none"))}</p>') + hint(f))
            sub = sub or f'{len(f["items"])} {f["label"].lower()}'
        elif k == "action":
            pat = f' pattern="{e(f["pattern"])}"' if f.get("pattern") else ""
            top += (f'<form method="post" action="{act}"><input type="hidden" name="op" value="{n}">'
                    f'<label>{label}<br><input name="value" required autocomplete="off" inputmode="numeric"'
                    f' aria-label="{e(f["input"])}" placeholder="{e(f["input"])}"{pat}></label> '
                    f'<button type="submit">{e(f["button"])}</button></form>{hint(f)}')
        elif k == "choices":
            boxes = "".join(f'<label class="hmc-check"><input type="checkbox" name="{n}" value="{e(v)}"'
                            f'{" checked" if v in f["value"] else ""}> {e(say)}</label>' for v, say in f["options"])
            body += f'<fieldset><legend>{label}</legend>{boxes}</fieldset>{hint(f)}'
        elif k == "toggle":
            body += (f'<label class="hmc-check"><input type="checkbox" role="switch" name="{n}"'
                     f'{" checked" if f["value"] else ""}> {label}</label>{hint(f)}')
        elif k == "lines":
            body += (f'<label>{label}<br><textarea name="{n}" rows="3" autocomplete="off">'
                     f'{e(chr(10).join(f["value"]))}</textarea></label>{hint(f)}')
        elif k == "secret":
            body += (f'<label>{label} <span class="hmc-muted">{e(t("setup.set") if f["set"] else t("setup.not_set"))}</span><br>'
                     f'<input type="password" name="{n}" autocomplete="off" placeholder='
                     f'"{e(t("setup.keep")) if f["set"] else ""}"></label>{hint(f)}')
    if body:
        body = (f'<form method="post" action="{act}"><input type="hidden" name="op" value="save">'
                f'{body}<p><button type="submit">{e(t("form.save"))}</button></p></form>'
                f'<p class="hmc-hint">{e(t("setup.restarts"))}</p>')
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    return fold(e(t("setup.title")), err + top + body, open_ or bool(error), sub=sub)


_TZ = {"until": 0.0, "tz": None}


def _tz():
    """The household's timezone, read once a minute; None is the container's own (UTC)."""
    if time.monotonic() >= _TZ["until"]:
        try:
            con = db.connect(create=False)
            try:
                _TZ["tz"] = attention._household_tz(con)
            finally:
                con.close()
        except sqlite3.Error:
            _TZ["tz"] = None
        _TZ["until"] = time.monotonic() + 60
    return _TZ["tz"]


def _when(ts) -> str:
    return datetime.datetime.fromtimestamp(ts, _tz()).strftime("%Y-%m-%d %H:%M") if ts else t("time.never")


def backup_facts(s: dict | None) -> dict:
    """The Last backup facts (contract 2.26 `backup/state`): the schedule and how its last copy ended."""
    if not s:
        return {"cron": t("backup.sub.not"), "last": "", "next": ""}
    if s.get("error"):
        return {"cron": s["error"], "last": "", "next": ""}
    last = f'{_when(s.get("last_at"))}, {s.get("last_status") or t("backup.no_run")}'
    if s.get("last_error"):
        last += f'. {s["last_error"]}'
    return {"cron": s.get("cron") or "", "last": last, "next": _when(s.get("next_at"))}


def schedule_yaml(s: dict) -> str:
    """The part of a zerobyte schedule the Change schedule editor holds: cron and retention."""
    import yaml
    ret = {k: v for k, v in (s.get("retention") or {}).items() if v is not None}
    return yaml.safe_dump({"cron": s.get("cron") or "", "retention": ret}, sort_keys=False,
                          default_flow_style=False)


def backup_fold(app: str, b: dict, schedule_error: str = "", typed: str | None = None, title: str = "") -> str:
    """HMC#62 (services.py): one table of what is backed up and when, then the buttons
    (a table, not prose). Change schedule is a fold holding the
    schedule as YAML, Cancel and Save; `typed` and `schedule_error` bring a refused edit back.
    `title`: the app page's "Back up this app" in place of Backup."""
    a = e(app)
    st = b.get("storage") or {}
    rows = [(t(f"backup.{k}"), f"<code>{e(st[k])}</code>") for k in ("data", "config", "snapshots") if st.get(k)]
    if not rows:
        rows.append((t("backup.storage"), th("backup.not_declared")))
    rows.append((t("backup.backed_up"), f"<code>{e(b['host_dir'])}</code>" if b.get("host_dir") else
                 th("backup.manifest_paths", _quote=False)))
    if not b.get("snapshot"):
        rows.append((t("backup.snapshot_first"), th("backup.no_snapshot", code="<code>admin.backup</code>")))
    tail, sub = "", t("backup.sub.describe")
    enroll = b["mode"] == "enroll" and b.get("deployed_by_hmc")
    if enroll and b["enrolled"]:
        s = b.get("schedule") or {}
        sub = (s.get("cron") or t("backup.sub.scheduled")) if not s.get("error") else t("backup.sub.unreachable")
        if s.get("error"):
            rows.append((t("backup.schedule"), f'<span class="hmc-error">{e(s["error"])}</span>'))
        else:
            last = f'{_when(s.get("last_at"))}, {e(s.get("last_status") or t("backup.no_run"))}'
            if s.get("last_error"):
                last += f'<br>{e(s["last_error"])}'
            rows += [(t("backup.schedule"), f'<code>{e(s.get("name") or s.get("schedule"))}</code>'),
                     (t("backup.cron"), f'<code>{e(s.get("cron") or "")}</code>'),
                     (t("backup.last"), last), (t("backup.next"), _when(s.get("next_at")))]
            if b.get("snapshot"):
                note = f', {e(s["hook_note"])}' if s.get("hook_note") else ""
                rows.append((t("backup.snapshot_before"), f'{_when(s.get("hook_at"))}{note}'))
        err = f'<p class="hmc-error" role="alert">{e(schedule_error)}</p>' if schedule_error else ""
        text = typed if typed is not None else schedule_yaml(s)
        edit = ("" if s.get("error") else
                f'<details class="folditem" id="backup-schedule"{" open" if schedule_error else ""}>'
                f'<summary>{e(t("backup.change"))}</summary><div class="fold-body">{err}'
                f'<form method="post" action="/_hmc/registry/{a}/backup/schedule">'
                f'<label class="sr-only" for="f-sched">{e(t("backup.schedule"))}</label>'
                f'<textarea id="f-sched" name="yaml" rows="9" spellcheck="false">{e(text)}</textarea>'
                f'<div class="hmc-inline"><a class="btn" href="/_hmc/ops/{a}/backup">{e(t("backup.cancel"))}</a>'
                f'<button class="btn-primary" type="submit">{e(t("form.save"))}</button></div></form></div></details>')
        run = ("" if s.get("error") else
               f'<form method="post" action="/_hmc/registry/{a}/backup/run" class="hmc-inline">'
               f'<button class="btn-primary" type="submit">{e(t("backup.now"))}</button></form>')
        tail = (run + edit + f'<form method="post" action="/_hmc/registry/{a}/backup">'
                '<input type="hidden" name="enroll" value="0">'
                f'<button type="submit">{e(t("backup.stop"))}</button></form>')
    elif enroll:
        sub = t("backup.sub.not")
        tail = (f'<form method="post" action="/_hmc/registry/{a}/backup">'
                '<input type="hidden" name="enroll" value="1">'
                f'<button class="btn-primary" type="submit">{e(t("backup.start"))}</button></form>')
    why = "" if enroll else f"<p>{e(b['why'])}.</p>"
    return fold(e(title or t("backup.title")), why + _facts(rows) + tail, open_=bool(schedule_error), sub=e(sub))


@concise
def system_monitoring_fold(r: dict, error: str = "") -> str:
    """HMC#62 part 7 (services.py): HMC watched like an app, and the overview and
    infrastructure dashboards that come with it, the overview as Grafana's home."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    title = e(t("mod.monitoring"))
    metrics = f'<code>{e(r.get("metrics"))}</code>'
    if r["mode"] != "enroll":
        body = err + f"<p>{e(r['why'])}.</p>"
        return f'<div id="monitoring">{fold(title, body, sub=e(t("sysmon.describe")))}</div>'
    # a switch that saves as it is flipped; without JavaScript its Save button is there
    body = err + (f'<form method="post" action="/_hmc/system/monitoring" data-autosubmit>'
                  f'<label class="hmc-check"><input type="checkbox" role="switch" name="enroll" value="1"'
                  f'{" checked" if r["enrolled"] else ""}> {e(t("sysmon.switch"))}</label>'
                  f'<noscript><button type="submit">{e(t("form.save"))}</button></noscript></form>')
    if r["enrolled"]:
        links = "".join(f'<a class="btn" href="{e(u)}">{e(name)}</a>' for name, u in r["links"])
        body += (f'<p class="hmc-hint">{th("sysmon.stop_hint", False, house="<code>house</code>")}</p>'
                 + f'<p>{th("sysmon.since", when=_when(r["at"]), detail=e(r["detail"] or ""))} '
                 f'{e(t("sysmon.apps"))}: {r["apps"]}. {e(t("app.metrics"))}: {th("sysmon.lan", url=metrics)}</p>'
                 + (f'<p class="hmc-actions">{links}</p>' if links else ""))
    else:
        body += f'<p class="hmc-hint">{th("sysmon.start_hint", False)}</p>'
    return f'<div id="monitoring">{fold(title, body, open_=bool(error))}</div>'


def system_exceptions_fold(r: dict, error: str = "") -> str:
    """System › Observability › Exceptions (HMC#681, troubleshoot.py): Scan now, then each exception
    caught with Approve (kept to be filed) and Dismiss; the schedule is the next block of the page.
    `r`: spent, last run ("" never), running, items."""
    act = "/_hmc/system/exceptions"
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""

    def btn(action: str, fp: str = "", label: str = "", cls: str = "", disabled: bool = False) -> str:
        c = f' class="{cls}"' if cls else ""
        i = f'<input type="hidden" name="id" value="{e(fp)}">' if fp else ""
        return (f'<form method="post" action="{act}" class="hmc-inline"><input type="hidden" name="action" '
                f'value="{action}">{i}<button type="submit"{c}{" disabled" if disabled else ""}>{label}</button></form>')

    last = t("ts.last", line=r["last"]) if r["last"] else t("ts.last_never")
    body = err + f'<p>{e(t("ts.spent", spent=r["spent"]))} {e(last)}'
    body += (f' {e(t("ts.next", at=_when(r["next"])))}' if r["next"] else "") + '</p>'
    if r["running"]:
        body += f'<p role="status">{e(t("ts.working"))} <a href="{act}">{e(t("ts.refresh"))}</a></p>'
    body += btn("run", label=e(t("ts.run")), disabled=r["running"] or not r["ready"])
    if not r["ready"]:
        body += f'<p class="hmc-hint">{e(r["why"])}</p>'
    labels = {"approve": t("ts.approve"), "dismiss": t("ts.dismiss")}
    rows_ = ""
    for it in r["items"]:
        f = it["facts"]
        acts = "".join(btn(a, it["id"], e(labels[a])) for a in it["actions"])
        detail = "".join(f'<br><strong>{e(label)}</strong> {e(f[k])}'
                         for k, label in (("cause", t("ts.cause")), ("fix", t("ts.fix"))) if f.get(k))
        link = f' <a href="{e(f["issue"])}">{e(t("ts.issue"))}</a>' if f.get("issue") else ""
        meta = ", ".join(x for x in (f["service"], f["state"], t("ts.seen", n=f["seen"]), f.get("severity", ""),
                                     f.get("repo", ""), f.get("cost", "")) if x)
        rows_ += (f'<tr><td><strong>{e(it["title"])}</strong> <span class="hmc-hint">{e(meta)}</span>{link}{detail}'
                  f'{"<br>" + e(f["why"]) if f.get("why") else ""}<div class="hmc-actions">{acts}</div></td></tr>')
    body += (f'<div class="hmc-scroll"><table class="hmc-people"><tbody>{rows_}</tbody></table></div>' if rows_
             else f'<p>{e(t("ts.none"))}</p>')
    return fold(e(t("ts.title")), body, open_=bool(error))


def system_space_fold(v: dict, rows: list, error: str = "", typed=None, set_error: str = "") -> str:
    """HMC#338 (space.py): the disk, what could be freed, and the Space settings. `v` is
    space.view. Closed, the count is how full the root filesystem is. Cleaning is two parts:
    the safe classes (the scheduled job runs only these) and the ones a person must ask for by
    typing the class name, each with the one line of what it costs."""
    from . import space
    act = "/_hmc/system/space"
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    root = next((f for f in v["filesystems"] if f["mount"] == "/"), v["filesystems"][0] if v["filesystems"] else None)
    sub = f"{root['percent']} %" if root else e(t("mdl.not_measured"))
    when = (t("spc.measured", when=_when(v["measured_at"])) + (t("spc.sizes", when=_when(v["sizes_at"])) if v["sizes_at"] else "")
            if v["measured_at"] else t("spc.not_yet"))
    busy = v["running"]
    body = err + (f'<p class="hmc-hint" data-status>{e(v["error"])}</p>' if v["error"] else "")
    # The button's words keep their entities: &nbsp; holds "Measure now" on one line.
    body += (f'<form method="post" action="{act}" class="hmc-inline"><input type="hidden" name="action" value="measure">'
             f'<span>{e(when)}. </span><button type="submit"{" disabled" if busy else ""}>'
             f'{e(t("spc.working")) + "&hellip;" if busy else e(t("spc.measure")).replace(" ", "&nbsp;")}</button></form>')
    if v["filesystems"]:
        rows_ = "".join(
            f'<tr><th scope="row"><code>{e(f["mount"])}</code></th><td>{f["percent"]} %</td>'
            f'<td>{e(t("host.free_of", free=space.fmt_bytes(f["avail"]), total=space.fmt_bytes(f["used"] + f["avail"])))}</td>'
            f'<td><progress class="hmc-space__bar" max="100" value="{f["percent"]}" '
            f'aria-label="{e(t("spc.used", mount=f["mount"]))}">{f["percent"]} %</progress></td></tr>' for f in v["filesystems"])
        body += f'<div class="hmc-scroll"><table class="hmc-people"><tbody>{rows_}</tbody></table></div>'
    if v["stores"]:
        rows_ = "".join(
            f'<tr><th scope="row">{e(st["store"])}</th>'
            + (f'<td>{e(t("spc.images", n=st["images"]))}</td><td>{e(space.fmt_bytes(st["size"]))}</td>'
               f'<td>{e(t("spc.unused_n", size=space.fmt_bytes(st["reclaimable"])))}</td>' if st.get("error") is None
               else f'<td colspan="3">{e(st["error"])}</td>') + '</tr>' for st in v["stores"])
        body += f'<h3>{e(t("spc.stores"))}</h3><div class="hmc-scroll"><table class="hmc-people"><tbody>{rows_}</tbody></table></div>'
    if v["journal"] is not None:
        body += f'<p>{e(t("spc.journal", size=space.fmt_bytes(v["journal"])))}</p>'
    if v["apps"]:
        rows_ = "".join(f'<tr><th scope="row">{e(a["app"])}</th><td>{e(space.fmt_bytes(a["bytes"]))}</td></tr>'
                        for a in v["apps"][:8])
        body += (f'<h3>{e(t("spc.largest"))}</h3><div class="hmc-scroll"><table class="hmc-people"><tbody>{rows_}'
                 '</tbody></table></div>')
    if v["volumes"]:
        rows_ = "".join(f'<tr><th scope="row">{e(x["name"])}</th><td>{e(space.fmt_bytes(x["bytes"]))}</td>'
                        f'<td>{e(t("mdl.in_use") if x["in_use"] else t("spc.unused"))}</td></tr>' for x in v["volumes"])
        body += (f'<h3>{e(t("spc.volumes"))}</h3><div class="hmc-scroll"><table class="hmc-people"><tbody>{rows_}</tbody></table></div>'
                 f'<p class="hmc-hint">{e(t("spc.volumes_hint"))}</p>')

    def clean_form(cls: str, word: str, danger: bool) -> str:
        c = (v["candidates"] or {}).get(cls) or {"count": 0, "bytes": 0}
        head = (f'<p><strong>{e(t(f"spc.label.{cls}"))}</strong>: {e(t("spc.about", n=c["count"], size=space.fmt_bytes(c["bytes"])))} '
                f'{e(t(f"spc.cons.{cls}"))}</p>')
        if not v["candidates"] or not c["count"]:
            return head
        return (head + f'<form method="post" action="{act}" class="hmc-form"><input type="hidden" name="action" value="clean">'
                f'<input type="hidden" name="cls" value="{cls}">'
                + field(t("spc.type", word=word), "confirm", "", id_=f"space-confirm-{cls}", autocomplete="off",
                        autocapitalize="none", spellcheck="false", placeholder=word)
                + f'<button class="{"btn-danger" if danger else "btn-primary"}" type="submit"{" disabled" if busy else ""}>'
                  f'{e(t("spc.clean"))}</button></form>')
    # The word typed stays the class's English (web.system_space compares it).
    body += f'<h3>{e(t("spc.safe"))}</h3>' + "".join(clean_form(c, "clean", False) for c in space.SAFE)
    body += f'<p class="hmc-hint">{e(t("spc.safe_hint"))}</p>'
    body += f'<h3>{e(t("spc.manual"))}</h3>' + "".join(clean_form(c, c, True) for c in space.MANUAL)
    rec = v["last"]
    if rec:
        done = ", ".join(e(t(f"spc.label.{k}") if k in space.LABEL else k) + ": "
                         + e(t("spc.removed", n=c.get("removed", 0), size=space.fmt_bytes(c.get("bytes", 0))))
                         + (e(t("spc.kept_n", n=c["kept_in_use"])) if c.get("kept_in_use") else "")
                         + (e(t("spc.failed_n", n=c["failed"])) if c.get("failed") else "")
                         for k, c in rec["classes"].items())
        last = (f'<p>{th("spc.last", when=_when(rec["at"]), by=e(rec["by"]))} '
                + (f'<span class="hmc-error">{e(rec["error"])}</span>' if rec["error"] else done or e(t("spc.nothing")))
                + (e(t("spc.truncated")) if rec.get("truncated") else "") + ".</p>")
    else:
        last = f'<p>{e(t("spc.last_never"))}</p>'
    body += last
    if v["next"]:
        body += f'<p>{e(t("spc.next", at=_when(v["next"])))}</p>'
    body += operations_fold(rows, typed, set_error, action="/_hmc/system/space/settings", title=t("spc.settings"))
    return f'<div id="space">{fold(e(t("spc.title")), body, open_=bool(error), sub=sub)}</div>'


def system_certificate_fold(v: dict, rows: list, error: str = "", typed=None, set_error: str = "") -> str:
    """HMC#454 (origin.py): the certificate Traefik serves for the origin. Closed, the count is
    the days left. Renew is offered only for hmc-install's self-signed one; a public one says its
    issuer renews it. The trust line says whether the apps' pods can check it."""
    act = "/_hmc/system/certificate"
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    c, left = v["cert"], v["days_left"]
    sub = t("cert.not_checked") if c is None else (t("cert.expired") if left < 0 else t("cert.days", n=int(left)))
    when = t("cert.checked", when=_when(v["checked_at"])) if v["checked_at"] else t("cert.not_yet")
    nb = lambda words: "&nbsp;".join(e(words).rsplit(" ", 1))     # a button's last two words on one line
    body = err + (f'<p class="hmc-hint" data-status>{e(v["error"])}</p>' if v["error"] else "")
    body += (f'<form method="post" action="{act}" class="hmc-inline"><input type="hidden" name="action" value="check">'
             f'<span>{e(when)}. </span><button type="submit">{nb(t("cert.check"))}</button></form>')
    if c:
        kind = (t("cert.public") if v["public"] else t("cert.managed") if v["managed"] else t("cert.other"))
        trust = v["trust"] or {}
        bundle = ("" if not v["managed"] else
                  "<p>" + escape(t("cert.bundle", state=t("cert.bundle_current") if trust.get("current")
                                              else t("cert.bundle_old") if trust.get("present")
                                              else t("cert.bundle_later")), quote=False) + "</p>")
        rows_ = "".join(f'<tr><th scope="row">{e(k)}</th><td>{e(val)}</td></tr>' for k, val in (
            (t("cert.name"), ", ".join(c["names"]) or c["subject"]), (t("cert.issuer"), c["issuer"]),
            (t("cert.expires"), time.strftime("%Y-%m-%d", time.localtime(c["not_after"])) + f' ({sub})')))
        body += (f'<div class="hmc-scroll"><table class="hmc-people"><tbody>{rows_}</tbody></table></div>'
                 f'<p>{e(kind)}</p>' + bundle)
        if v["managed"]:
            body += (f'<form method="post" action="{act}" class="hmc-inline"><input type="hidden" name="action" value="renew">'
                     f'<span>{e(t("cert.renew_hint"))} </span>'
                     f'<button class="btn-primary" type="submit">{nb(t("cert.renew"))}</button></form>')
    if v["renewed"]:
        r = v["renewed"]
        body += (f'<p>{e(t("cert.renewed", when=_when(r["at"]), by=r["by"]))}'
                 + ("" if r["served"] else e(t("cert.old_served"))) + ".</p>")
    if v["managed"]:
        body += operations_fold(rows, typed, set_error, action="/_hmc/system/certificate/settings",
                                title=t("cert.settings"))
    return f'<div id="certificate">{fold(e(t("cert.title")), body, open_=bool(error), sub=e(sub))}</div>'


OFFSITE_LABEL = {"gdrive": "Google Drive", "s3": "S3-compatible", "sftp": "SFTP", "mega": "MEGA"}  # offsite.LABEL


def offsite_section(r: dict, error: str = "") -> tuple[str, bool, str]:
    """HMC#36 (gdrive.py, offsite.py, docs/architecture.md): the off-host copy, a section of the
    Backup fold (System keeps to ten folds, test_nav). A table of schedules against the connected
    targets says which job is copied where (not every job needs it); below it
    one fold per target. No prose: what each target is lives in docs/architecture.md.
    Returns (html, open the fold, summary)."""
    act = "/_hmc/system/offsite"

    def btn(action: str, label: str, cls: str = "", target: str = "") -> str:
        c = f' class="{cls}"' if cls else ""
        tg_ = f'<input type="hidden" name="target" value="{target}">' if target else ""
        return (f'<form method="post" action="{act}" class="hmc-inline"><input type="hidden" name="action" '
                f'value="{action}">{tg_}<button type="submit"{c}>{e(label)}</button></form>')
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    H = f'<h3>{e(t("off.title"))}</h3>'
    if r["mode"] != "enroll":     # the page has said already that nothing copies anything here
        return err, bool(error), ""
    tg = r["targets"]
    on = [k for k in OFFSITE_LABEL if tg[k]["connected"]]
    drive, drive_open, drive_sub = _offsite_drive(r, btn)
    table = ""
    if r["rows"]:
        head = "".join(f"<th>{e(offsite_say(k))}</th>" for k in on)
        body = ""
        for row in r["rows"]:
            cells = ""
            for k in on:
                c = row["cells"][k]
                if not c["on"]:
                    st = e(t("off.not_copied"))
                elif not c["status"]:
                    st = e(t("off.next_run"))
                else:
                    st = f'{_when(c["at"])}, {e(c["status"])}'
                    if c.get("error"):
                        st += f': <span title="{e(c["error"])}">{e(copy_error(c["error"]))}</span>'
                name = f'm-{e(row["sid"])}-{k}'
                cells += (f'<td><label class="hmc-check"><input type="checkbox" name="{name}" value="1"'
                          f'{" checked" if c["on"] else ""} aria-label="{e(t("off.to", name=row["name"], target=offsite_say(k)))}"> '
                          f'<span class="hmc-hint">{st}</span></label></td>')
            size = _size(row["size"]).replace(" ", "&nbsp;") if row.get("size") is not None else "?"
            body += f'<tr><td><code>{e(row["name"])}</code></td><td class="num">{size}</td>{cells}</tr>'
        total = "".join(f'<td class="num">{_size(r["planned"].get(k, 0)).replace(" ", "&nbsp;")}</td>' for k in on)
        table = (f'<form method="post" action="{act}"><input type="hidden" name="action" value="schedules">'
                 f'<div class="hmc-scroll"><table class="hmc-people"><thead><tr><th>{e(t("bk.schedule"))}</th><th>{e(t("off.size"))}</th>'
                 f'{head}</tr></thead><tbody>{body}</tbody><tfoot><tr><th>{e(t("off.ticked"))}</th><td></td>{total}</tr>'
                 '</tfoot></table></div>'
                 f'<button class="btn-primary" type="submit">{e(t("form.save"))}</button></form>')
    elif r.get("error"):
        table = f'<p class="hmc-error">{e(r["error"])}</p>'
    elif on:
        table = f"<p>{e(t('off.no_schedules'))}</p>"
    items = _offsite_item("gdrive", drive, drive_open, drive_sub)
    for k, form in (("s3", _offsite_s3), ("sftp", _offsite_sftp), ("mega", _offsite_mega)):
        st = tg[k]["state"]
        if tg[k]["connected"]:
            body = form(st, r, connected=True)
            if k == "mega":     # offsite.recreate: its credential is HMC's rclone.conf, which stays
                body += btn("recreate", t("off.recreate"), "", k)
            body += btn("disconnect", t("off.disconnect"), "btn-danger", k)
            items += _offsite_item(k, body, False, t("off.connected"))
        else:
            items += _offsite_item(k, form(st, r, connected=False), False, "")
    sub = t("off.copied_to", targets=", ".join(offsite_say(k) for k in on)) if on else drive_sub
    open_ = bool(error) or drive_open
    return f'<div id="offsite">{H}{err}{table}{items}</div>', open_, sub


def copy_error(text: str) -> str:
    """A copy's error in a few words: restic's first line ends in the backend's reason
    ("... failed to create session: Request over quota"); the whole text is the title."""
    first = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    return first.rsplit(": ", 1)[-1][:80] or t("ver.state.failed")


def offsite_say(kind: str) -> str:
    """OFFSITE_LABEL in the request's language; a provider's name stays its own."""
    return t("off.s3") if kind == "s3" else OFFSITE_LABEL[kind]


def _offsite_item(kind: str, body: str, open_: bool, sub: str) -> str:
    s = f'<span class="fold-sub">{e(sub)}</span>' if sub else ""
    return (f'<details class="folditem" id="offsite-{kind}"{" open" if open_ else ""}><summary>'
            f'{e(offsite_say(kind))}{s}</summary><div class="fold-body">{body}</div></details>')


def _offsite_drive(r: dict, btn) -> tuple[str, bool, str]:
    """Google Drive's part: the client form, the device code, or the connection."""
    if not r["available"]:
        return offsite_client_form(), False, t("off.no_client")
    p, st = r["pending"], r["state"]
    if p.get("state") in ("waiting", "finishing"):
        link = f'<a href="{e(p.get("url"))}" target="_blank" rel="noopener">{e(p.get("url"))}</a>'
        body = (f'<p>{th("off.open_enter", link=link)}</p>{copy_block(p["user_code"])}'
                if p["state"] == "waiting" else f'<p>{e(t("off.approved"))}</p>')
        return (body + btn("check", t("off.check"), "btn-primary") + btn("cancel", t("host.cancel")), True,
                t("off.connecting"))
    last = ""
    if p.get("state") == "error":
        last = f'<p class="hmc-error" role="alert">{e(p["error"])}</p>'
    elif p.get("state") == "done":
        last = f'<p><strong>{e(p["note"])}.</strong></p>'
    if st.get("connected_at"):
        folder = f'https://drive.google.com/drive/folders/{st["folder_id"]}'
        body = (_facts(((t("off.account"), e(st.get("email") or "")),
                        (t("off.folder"), f'<a href="{e(folder)}" target="_blank" rel="noopener">{e(FOLDER_NAME)}</a>'),
                        (t("off.connected_at"), _when(st["connected_at"]))))
                + btn("disconnect", t("off.disconnect"), "btn-danger", "gdrive"))
        sub = t("off.connected")
    else:
        c = r.get("client") or {}
        body = (_facts(((t("off.client"), f'<code>{e(c.get("client_id", ""))}</code>'),
                        (t("off.saved"), _when(c["saved_at"]) if c.get("saved_at") else ""),
                        (t("off.folder"), f'<code>{e(FOLDER_NAME)}</code>')))
                + f'<div class="hmc-inline">{btn("connect", t("off.connect_drive"), "btn-primary")}'
                f'{btn("client_remove", t("off.client_remove"))}</div>')
        sub = ""
    return last + body, p.get("state") in ("error", "done"), sub


def _offsite_form(kind: str, fields: str, button: str) -> str:
    return (f'<form method="post" action="/_hmc/system/offsite" class="hmc-form">'
            f'<input type="hidden" name="action" value="connect"><input type="hidden" name="target" value="{kind}">'
            f'{fields}<button class="btn-primary" type="submit">{e(button)}</button></form>')


def _offsite_s3(st: dict, r: dict, connected: bool) -> str:
    if connected:
        return _facts(((t("off.bucket"), f'<code>{e(st["bucket"])}</code>'), (t("off.endpoint"), f'<code>{e(st["endpoint"])}</code>'),
                       (t("off.key_id"), f'<code>{e(st["access_key_id"])}</code>'),
                       (t("off.connected_at"), _when(st["connected_at"]))))
    return _offsite_form("s3", field(t("off.endpoint"), "endpoint", st.get("endpoint", ""), "url", required="required",
                                     autocapitalize="none", spellcheck="false",
                                     placeholder="https://s3.eu-central-003.backblazeb2.com")
                         + field(t("off.bucket"), "bucket", st.get("bucket", ""), required="required",
                                 autocapitalize="none", spellcheck="false")
                         + field(t("off.key_id"), "access_key_id", st.get("access_key_id", ""), required="required",
                                 autocomplete="off", autocapitalize="none", spellcheck="false")
                         + field(t("off.secret_key"), "secret_access_key", "", "password", required="required",
                                 autocomplete="off"),
                         t("off.connect_s3"))


def _offsite_sftp(st: dict, r: dict, connected: bool) -> str:
    key = f'<div class="field"><label>{th("off.hmc_key", False)}</label>{copy_block(r["sftp_public"])}</div>'
    if connected:
        return _facts(((t("off.address"), f'<code>{e(st["user"])}@{e(st["host"])}:{st["port"]}</code>'),
                       (t("off.folder"), f'<code>{e(st["path"])}</code>'),
                       (t("off.host_key"), e(t("off.pinned") if st.get("host_key") else t("off.not_checked"))),
                       (t("off.connected_at"), _when(st["connected_at"])))) + key
    return key + _offsite_form("sftp", field(t("host.title"), "host", st.get("host", ""), required="required",
                                             autocapitalize="none", spellcheck="false",
                                             placeholder="u12345.your-storagebox.de")
                               + field(t("off.port"), "port", str(st.get("port", "") or ""), "number", min="1", max="65535",
                                       placeholder="22")
                               + field(t("off.user"), "user", st.get("user", ""), required="required", autocomplete="off",
                                       autocapitalize="none", spellcheck="false")
                               + field(t("off.folder"), "path", st.get("path", ""), required="required", autocapitalize="none",
                                       spellcheck="false", placeholder="hmc-backup")
                               + f'<div class="field"><label for="f-known_hosts">{e(t("off.host_key"))}</label>'
                               '<textarea id="f-known_hosts" name="known_hosts" rows="2" spellcheck="false" '
                               'autocapitalize="none" aria-describedby="f-known_hosts-hint"></textarea>'
                               '<p class="hmc-hint" id="f-known_hosts-hint"><code>ssh-keyscan -p PORT HOST</code>; '
                               f'{e(t("off.optional_lc"))}</p></div>',
                               t("off.connect_sftp"))


def _offsite_mega(st: dict, r: dict, connected: bool) -> str:
    if connected:
        return _facts(((t("off.account"), f'<code>{e(st["user"])}</code>'), (t("off.folder"), "<code>HMC backup</code>"),
                       (t("off.two_step"), e(t("decl.yes") if st.get("two_step") else t("off.no"))),
                       (t("off.connected_at"), _when(st["connected_at"]))))
    return (_offsite_form("mega", field(t("off.email"), "mega_user", st.get("user", ""), "email", required="required",
                                        autocomplete="off")
                          + field(t("off.password"), "mega_password", "", "password", required="required",
                                  autocomplete="off")
                          + field(t("off.two_step_code"), "mega_code", "", "text", autocomplete="one-time-code",
                                  inputmode="numeric", pattern="[0-9 ]{6,7}", hint=t("off.optional"))
                          + field(t("off.restic"), "restic_password", "", "password", autocomplete="off",
                                  hint=t("off.restic_hint")),
                          t("off.connect_mega")))


FOLDER_NAME = "HMC backup"      # gdrive.FOLDER (pages imports nothing of the app's logic)


def offsite_client_form() -> str:
    """HMC#36, docs/architecture.md: each HMC brings its own Google client, typed here; nothing
    about one deployment ships in the image. The steps sit beside the form because the admin does
    this once, in Google's console, with nobody to ask."""
    # The console's own words (Library, Branding, External, Publish app) stay English in every
    # language: they are what the person finds on Google's page.
    mark = {"link": '<a href="https://console.cloud.google.com/projectcreate" target="_blank" rel="noopener">',
            "end": "</a>", "b": "<strong>", "eb": "</strong>", "c": "<code>", "ec": "</code>"}
    steps = "".join(f"<li>{th(f'off.step{i}', **mark)}</li>" for i in range(1, 6))
    return (f'<details class="folditem"><summary>{e(t("off.howto"))}</summary>'
            f'<div class="fold-body"><ol>{steps}</ol></div></details>'
            '<form method="post" action="/_hmc/system/offsite" class="hmc-form">'
            '<input type="hidden" name="action" value="client_save">'
            + field(t("off.client_id"), "client_id", "", autocomplete="off", autocapitalize="none", spellcheck="false",
                    required="required", placeholder="1234-abc.apps.googleusercontent.com")
            + field(t("off.client_secret"), "client_secret", "", "password", autocomplete="off", required="required")
            + f'<button class="btn-primary" type="submit">{e(t("off.client_save"))}</button></form>')


@concise
def system_house_fold(r: dict, error: str = "") -> str:
    """HMC#232 (house.py): the text model's proposal for the house's own hardware. The fold shows
    the optimal set the model chose, accepted with one button; every proposal, one Accept or Reject
    each, the accepted ones' Remove and a new run sit under Advanced (thirty
    metrics are not a choice to put to a person). Shown only while HMC is monitored: the checks
    live in its Grafana."""
    if not r["enabled"]:
        return ""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    act = "/_hmc/system/house"

    def btn(action: str, cid: int | None, label: str, cls: str = "", disabled: bool = False) -> str:
        c = f' class="{cls}"' if cls else ""
        i = f'<input type="hidden" name="id" value="{cid}">' if cid is not None else ""
        d = " disabled" if disabled else ""
        return (f'<form method="post" action="{act}" class="hmc-inline"><input type="hidden" name="action" '
                f'value="{action}">{i}<button type="submit"{c}{d}>{label}</button></form>')

    def check(c: dict, acts: str) -> str:
        a = c["alert"]
        alert = ""
        if a:
            cond = f'<code class="hmc-wrap">{e(a["condition"])}</code>'
            alert = "<br>" + (th("house.alert_now", after=e(a["for"]), cond=cond) if c.get("fires")
                              else th("house.alert", after=e(a["for"]), cond=cond))
        mark = e(t("house.chosen")) if c.get("pick") and c["state"] == "proposed" else ""
        return (f'<tr><td><strong>{e(c["title"])}</strong> <span class="hmc-hint">{mark}{e(c["kind"])}, '
                f'{e(c["unit"])}, {e(t("house.series", n=c["series"] or 0))}</span><br>{e(c["reason"])}<br>'
                f'<code class="hmc-wrap">{e(c["expr"])}</code>{alert}<div class="hmc-actions">{acts}</div></td></tr>')

    body = err
    if r["running"]:
        refresh = '<a href="/_hmc/system/house">'
        body += f'<p role="status">{th("house.working", line=e(r["line"]), link=refresh, end="</a>")}</p>'
    elif r["line"]:
        body += f'<p>{e(t("house.last", line=r["line"]))}</p>'
    chosen, rest = r["chosen"], len(r["proposed"]) - len(r["chosen"])
    if chosen:
        items = "".join(f'<li><strong>{e(c["title"])}</strong>{e(t("house.with_alert")) if c["alert"] else ""}: '
                        f'{e(c["reason"])}</li>' for c in chosen)
        more = e(t("house.more", n=rest)) if rest else ""
        body += (f'<h3>{e(t("house.proposed"))}</h3><ul>{items}</ul>'
                 + btn("accept-chosen", None, e(t("house.accept_n", n=len(chosen))), "btn-primary", r["running"])
                 + f'<p class="hmc-hint">{e(t("house.board_hint"))}{more}</p>')
    elif r["proposed"] and r["model"]:
        body += (f'<p>{e(t("house.unsorted", n=len(r["proposed"])))}</p>'
                 + btn("choose", None, e(t("house.choose")), "btn-primary", r["running"]))
    if r["accepted"]:
        on = len(r["accepted"]) - len(r["silent"])
        body += f'<p>{e(t("house.on_board", n=on))}</p>'
        if r["silent"]:
            body += f'<p class="hmc-error">{e(t("house.silent", n=len(r["silent"]), names=", ".join(r["silent"])))}</p>'
    ask = ""
    if r["model"]:
        first = not r["proposed"] and not r["accepted"]
        asks = (t("house.asks_fb", model=r["model"], fallback=r["fallback"]) if r["fallback"]
                else t("house.asks", model=r["model"]))
        ask = (btn("ask", None, e(t("house.ask")), "btn-primary" if first else "", r["running"])
               + f'<p class="hmc-hint">{escape(asks, quote=False)}</p>')
    else:
        body += f'<p>{th("house.no_model", code="<code>text.extract</code>")}</p>'
    adv = ""
    for title, rows, acts in ((t("house.proposed"), r["proposed"], lambda c: btn("accept", c["id"], e(t("house.accept")))
                               + btn("reject", c["id"], e(t("house.reject")))),
                              (t("house.accepted"), r["accepted"], lambda c: btn("reject", c["id"], e(t("mdl.remove"))))):
        if not rows:
            continue
        adv += f"<h3>{e(title)}</h3>"
        job, table = None, ""
        for c in rows:
            if c["job"] != job:
                job = c["job"]
                table += f'<tr><th scope="rowgroup">{e(job)}</th></tr>'
            table += check(c, acts(c))
        adv += f'<div class="hmc-scroll"><table class="hmc-people"><tbody>{table}</tbody></table></div>'
    if adv:
        n = len(r["proposed"]) + len(r["accepted"])
        body += (f'<details class="folditem"><summary>{e(t("house.advanced"))}<span class="fold-sub">{e(t("house.n_checks", n=n))}</span></summary>'
                 f'<div class="fold-body">{adv}{ask}</div></details>')
    else:
        body += ask
    sub = e(t("house.sub_working") if r["running"] else t("house.sub_proposed", n=len(chosen)) if chosen
            else t("house.sub_sort", n=len(r["proposed"])) if r["proposed"]
            else t("house.sub_accepted", n=len(r["accepted"])) if r["accepted"] else t("house.sub_none"))
    return f'<div id="house">{fold(e(t("house.title")), body, open_=bool(error) or r["running"], sub=sub)}</div>'


# services' states of an owned schedule (bk.state.*); another word shows as services wrote it.
BACKUP_STATES = ("as owned", "differs", "missing")


@concise
def system_backup_fold(r: dict, offsite: tuple[str, bool, str] = ("", False, "")) -> str:
    """HMC#62 part 6 (services.py): the zerobyte schedules that are not one app's. Owned ones
    with their state, the ones nobody owns with Own or Delete, volumes no schedule uses."""
    title = e(t("bk.title"))
    if r["mode"] != "enroll":
        return fold(title, f"<p>{e(r['why'])}.</p>"
                    + offsite[0], open_=offsite[1], sub=backup_sub(r, offsite[2]))
    if r.get("error"):
        return fold(title, f'<p class="hmc-error">{e(r["error"])}</p>' + offsite[0], open_=offsite[1],
                    sub=backup_sub(r, offsite[2]))
    now = "&nbsp;".join(e(t("bk.now")).rsplit(" ", 1))      # its last two words stay on one line
    act = "/_hmc/system/backup"

    def btn(action: str, ref: str, label: str, cls: str = "") -> str:
        c = f' class="{cls}"' if cls else ""
        return (f'<form method="post" action="{act}" class="hmc-inline"><input type="hidden" name="action" '
                f'value="{action}"><input type="hidden" name="ref" value="{e(ref)}">'
                f'<button type="submit"{c}>{label}</button></form>')

    def cron(c) -> str:      # one line: "30 01 * * *" broke after every field at phone width
        return f'<code>{e(c or "").replace(" ", "&nbsp;")}</code>'

    def paths(p) -> str:
        return ", ".join(f"<code>{e(x)}</code>" for x in p) if p else e(t("bk.whole"))
    body = ""
    if r["owned"]:
        rows = ""
        for o in r["owned"]:
            w = o["want"]
            said = t(f"bk.state.{o['state'].replace(' ', '_')}") if o["state"] in BACKUP_STATES else o["state"]
            state = e(said) + (f' ({e(", ".join(o["differs"]))})' if o.get("differs") else "")
            last = (f'{_when(o.get("last_at"))}, {e(o.get("last_status") or t("bk.no_run"))}'
                    if o["state"] != "missing" else "")
            acts = (btn("run", o["ref"], now) if o["state"] != "missing" else "") \
                + (btn("putback", o["name"], e(t("bk.putback")), "btn-primary") if o["state"] != "as owned" else "") \
                + btn("release", o["name"], e(t("bk.release")))
            rows += (f'<tr><td><code>{e(o["name"])}</code></td><td>{e(o["volume"])}: {paths(w["includePaths"])}'
                     f'<br>{cron(w["cronExpression"])}</td><td>{state}<br>{last}<div>{acts}</div></td></tr>')
        body += (f'<div class="hmc-scroll"><table class="hmc-people"><thead><tr><th>{e(t("bk.schedule"))}</th>'
                 f'<th>{e(t("bk.copies"))}</th><th>{e(t("bk.state_last"))}</th></tr></thead><tbody>{rows}</tbody></table></div>')
    if r["foreign"]:
        rows = ""
        for f in r["foreign"]:
            if f["app"]:
                acts = f'<a href="/_hmc/registry/{e(f["app"])}">{th("bk.app_page", False, app=e(f["app"]))}</a>'
            else:
                acts = (btn("run", f["ref"], now) + btn("own", f["ref"], e(t("bk.own")), "btn-primary")
                        + btn("delete", f["ref"], e(t("bk.delete")), "btn-danger"))
            rows += (f'<tr><td><code>{e(f["name"])}</code></td><td>{e(f["volume"] or "?")}: {paths(f["paths"])}'
                     f'<br>{cron(f["cron"])}</td><td>{e(f["last_status"] or t("bk.no_run"))}'
                     f'{"" if f["enabled"] else e(t("bk.disabled"))}<div>{acts}</div></td></tr>')
        body += (f'<h3>{th("bk.not_hmc", False)}</h3><div class="hmc-scroll"><table class="hmc-people"><thead><tr><th>{e(t("bk.schedule"))}</th>'
                 f'<th>{e(t("bk.copies"))}</th><th>{e(t("bk.last_copy"))}</th></tr></thead><tbody>{rows}</tbody></table></div>')
    if r["volumes"]:
        rows = "".join(f'<tr><td><code>{e(v["name"])}</code></td><td><code>{e(v["path"] or v["backend"])}</code></td>'
                       f'<td>{btn("delete-volume", v["ref"], e(t("bk.delete")), "btn-danger")}</td></tr>' for v in r["volumes"])
        body += (f'<h3>{e(t("bk.unused_volumes"))}</h3><div class="hmc-scroll"><table class="hmc-people"><thead><tr><th>{e(t("bk.volume"))}</th><th>{e(t("bk.path"))}</th><th></th></tr></thead><tbody>'
                 f'{rows}</tbody></table></div>')
    left = len(r["foreign"]) + len(r["volumes"])
    sub = backup_sub(r)
    # the house's own schedules are one list under a fold of their own,
    # beside the off-host copy; no hint lines (docs/architecture.md, "System backups")
    none = f"<p>{e(t('bk.none'))}</p>"
    item = (f'<details class="folditem" id="system-backups"{" open" if left else ""}><summary>{e(t("bk.system"))}'
            f'<span class="fold-sub">{sub}</span></summary><div class="fold-body">'
            f'{body or none}</div></details>')
    return (f'<div id="backup">'
            f'{fold(title, item + offsite[0], open_=bool(left) or offsite[1], sub=backup_sub(r, offsite[2]))}</div>')


def backup_sub(r: dict, copies: str = "") -> str:
    """The Backup row's answer (html): the schedules, then `copies`, where they are copied to."""
    if r["mode"] != "enroll":
        return e(t("sysmon.describe"))
    if r.get("error"):
        return e(t("bk.unavailable"))
    left = len(r["foreign"]) + len(r["volumes"])
    said = t("bk.n_foreign", n=left) if left else t("bk.n_owned", n=len(r["owned"]))
    return e(said) + (f", {copies}" if copies else "")


def backup_slot() -> str:
    """The Backup page before the backup service answered: its content is filled in (hmc.js
    initPanels), over half a second at one call per schedule (HMC#734). No script: a link to it whole."""
    at, title = "/_hmc/system/offsite", e(t("bk.title"))
    return fold(title, slot(at, title, "?whole=1"))


def backup_known(known: dict) -> str:
    """The same from the last background look (offsite.KNOWN), and its time once that is old."""
    from . import offsite
    if not known["at"]:
        return ""
    said = backup_sub(known["system"], offsite_section(known["offsite"])[2])
    old = time.time() - known["at"] > 2 * offsite.WATCH_EVERY
    return said + (", " + e(t("bk.as_of", when=_when(known["at"]))) if old else "")


def monitoring_fold(app: str, m: dict) -> str:
    """HMC#62 (services.py): health, metrics and their meaning, and the Grafana package. In
    enroll mode the table has a Watched column and one Save: an
    unticked Metrics drops the scrape, an unticked series its panels. Health is ticked and
    greyed while the app is monitored; Stop monitoring is the only way to drop it.
    Its title is Metrics: it sits in Observability beside Logs, on both app pages."""
    a = e(app)
    title = e(t("app.metrics"))
    enroll = m.get("mode") == "enroll"
    on = m.get("enrolled")
    off = set(m.get("off") or [])
    own = bool(m.get("dashboard"))

    def box(value: str | None, label: str, locked: bool = False) -> str:
        if not enroll:
            return ""
        if value is None:     # health: on with monitoring, never a choice
            return (f'<td><input type="checkbox" aria-label="{e(t("mon.watched", label=label))}" disabled'
                    f'{" checked" if on else ""}></td>')
        ticked = "" if value in off else " checked"
        if locked:            # the app's own dashboard draws its series: not HMC's to drop
            return (f'<td><input type="hidden" form="mon-{a}" name="on" value="{e(value)}">'
                    f'<input type="checkbox" aria-label="{e(t("mon.watched", label=label))}" disabled checked></td>')
        return (f'<td><input type="checkbox" form="mon-{a}" name="on" value="{e(value)}" '
                f'aria-label="{e(t("mon.watched", label=label))}"{ticked}></td>')

    rows = ""
    if m.get("health"):
        rows += (f'<tr><th scope="row">{e(t("mon.health"))}</th><td><code>{e(m["health"])}</code></td>'
                 f'{box(None, t("mon.health"))}</tr>')
    if m.get("probe"):
        rows += (f'<tr><th scope="row">{e(t("mon.through"))}</th><td><code>{e(m["probe"])}</code></td>'
                 f'{box(None, t("mon.through"))}</tr>')
    rows += (f'<tr><th scope="row">{e(t("app.metrics"))}</th><td><code>{e(m["metrics"])}</code></td>'
             f'{box("metrics", t("app.metrics"))}</tr>'
             if m.get("metrics") else
             f'<tr><th scope="row">{e(t("app.metrics"))}</th>'
             f'<td>{th("mon.not_declared", code="<code>observability</code>")}</td>'
             + ("<td></td>" if enroll else "") + "</tr>")
    for s_ in m.get("series") or []:
        n = s_.get("name")
        rows += (f'<tr><th scope="row"><code>{e(n)}</code></th><td>{e(s_.get("meaning", ""))}</td>'
                 f'{box(n, str(n), locked=own) if isinstance(n, str) else ("<td></td>" if enroll else "")}</tr>')
    head = (f'<thead><tr><th scope="col">{e(t("mon.check"))}</th><th scope="col">{e(t("mon.what"))}</th>'
            f'<th scope="col">{e(t("mon.watched_col"))}</th></tr></thead>' if enroll else "")
    table = f'<div class="hmc-scroll"><table class="hmc-people">{head}<tbody>{rows}</tbody></table></div>'
    if not enroll:
        body = (f"<p>{e(m['why'])}.</p>{table}"
                f'<p><a class="btn" href="/_hmc/registry/{a}/monitoring-package" download>{e(t("mon.package"))}</a></p>')
        return fold(title, body, sub=e(t("mon.sub.describe")))
    save = (f'<form method="post" action="/_hmc/registry/{a}/monitoring/checks" id="mon-{a}" class="hmc-inline">'
            f'<button class="btn-primary" type="submit">{e(t("form.save"))}</button></form>')
    if on:
        dash = (f'<a class="btn" href="{e(m["dashboard_url"])}">{e(t("mon.dashboard"))}</a>' if m.get("dashboard_url") else "")
        stop = (f'<form method="post" action="/_hmc/registry/{a}/monitoring" class="hmc-inline">'
                '<input type="hidden" name="enroll" value="0">'
                f'<button type="submit">{e(t("mon.stop"))}</button></form>')
        n_off = len(off)
        return fold(title, f'{table}<div class="hmc-inline">{save}{dash}{stop}</div>',
                    sub=e(t("mon.sub.off", n=n_off) if n_off else t("mon.sub.watched")))
    start = (f'<form method="post" action="/_hmc/registry/{a}/monitoring" class="hmc-inline">'
             '<input type="hidden" name="enroll" value="1">'
             f'<button class="btn-primary" type="submit">{e(t("mon.start"))}</button></form>')
    return fold(title, f'{table}<div class="hmc-inline">{save}{start}</div>', sub=e(t("mon.sub.not")))


def keys_fold(app: str, a: dict, st: dict, busy: bool) -> str:
    """A catalogue app's break-glass secret and key (S7a D2, keys.py): held or why not, never
    the value. "Create key" runs the entry's step again with the held admin secret."""
    def line(what: str, label: str) -> str:
        r = st.get(what)
        if not r:
            return f"<tr><th scope=\"row\">{label}</th><td>{e(t('keys.none'))}</td></tr>"
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["at"]))
        said = e(t("keys.held") if r["held"] else t("keys.not_held"))
        return (f'<tr><th scope="row">{label}</th><td>{said}, {e(when)}'
                f'{": " + e(r["detail"]) if r["detail"] else ""}</td></tr>')
    rows = ""
    if a.get("admin"):
        ad = a["admin"]
        rows += line("admin", f'{e(t("keys.admin"))}<br><code>{e(ad["user"] or ad["secret"])}</code>')
    if a.get("key"):
        rows += line("key", e(t("keys.key")))
    hint = (f'<p class="hmc-hint">{th("keys.hint", where=e(a["admin"]["where"]))}</p>' if a.get("admin") else "")
    btn = ""
    if a.get("key"):
        dis = " disabled" if busy or not (st.get("admin") or {}).get("held") else ""
        btn = (f'<form method="post" action="/_hmc/ops/{e(app)}/key"><button type="submit"{dis}>'
               f'{e(t("keys.create"))}</button></form><p class="hmc-hint">{th("keys.create_hint", _quote=False)}</p>')
    held = (st.get("key") or {}).get("held") if a.get("key") else (st.get("admin") or {}).get("held")
    return fold(e(t("keys.title")), f'<div class="hmc-scroll"><table class="hmc-people"><tbody>{rows}</tbody></table></div>'
                                    f'{hint}{btn}', sub=e(t("keys.held") if held else t("keys.not_held")))


def secrets_fold(app: str, owner: str, st: dict | None, busy: bool, reveal: bool,
                 declared: list | None = None) -> str:
    """HMC#72: an app's secrets, write-only. Names and when podman last wrote them; a value
    field that is always empty and Set replaces that one name. A hand app's secrets are SOPS
    files in hm (HMC has no git), so it gets the command instead of a form. `declared` is the
    image label's secrets list: an optional one left empty at install gets its own field and
    help, or the operator has to know its name and type it into Create (HMChatOps'
    HMCHATOPS_HMC_TOKEN, 2026-11-08)."""
    a = e(app)
    if owner == "hand":
        return fold(e(t("sec.title")), '<p>' + th("sec.hand", hm="<code>hm</code>",
                                                     sops=f"<code>sops kube/{a}.secret.sops.yaml</code>",
                                                     sync="<code>./sync.sh --deploy</code>") + '</p>',
                    sub=e(t("sec.sub.hand")))
    if st is None or st.get("error"):
        return fold(e(t("sec.title")), f'<p class="hmc-error">{e((st or {}).get("error") or t("sec.unreadable"))}</p>')
    when = e(st.get("secret_at") or t("time.never"))[:19].replace("T", " ")
    dis = " disabled" if busy else ""
    rows = ""
    for n in st.get("names", []):
        secret = (_facts([(t("sec.last"), when)])
                  + f'<form method="post" action="/_hmc/ops/{a}/secret">'
                  f'<input type="hidden" name="name" value="{e(n)}">'
                  + field(t("sec.value"), "value", "", "password", id_=f"sv-{a}-{n}", autocomplete="new-password",
                          placeholder=t("sec.placeholder"))
                  + f'<div class="hmc-inline"><button type="submit"{dis}>{e(t("sec.set"))}</button>'
                  f'<button class="btn-danger" type="submit" name="action" value="delete" formnovalidate{dis}>'
                  f'{e(t("sec.delete", name=n))}</button></div></form>')
        rows += fold(e(n), secret)
    names = set(st.get("names", []))
    for d in declared or []:
        n = d.get("name") if isinstance(d, dict) else None
        if not n or n in names or d.get("generate"):
            continue
        secret = (f'<form method="post" action="/_hmc/ops/{a}/secret">'
                  f'<input type="hidden" name="action" value="create"><input type="hidden" name="name" value="{e(n)}">'
                  + field(t("sec.value"), "value", "", "password", id_=f"sd-{a}-{n}", required="required",
                          autocomplete="new-password", hint=d.get("help") or "")
                  + f'<button class="btn-primary" type="submit"{dis}>{e(t("sec.set"))}</button></form>')
        rows += fold(e(n), secret, sub=e(t("sec.sub.not_set")))
    create = (f'<form method="post" action="/_hmc/ops/{a}/secret">'
              '<input type="hidden" name="action" value="create">'
              + field(t("sec.value"), "value", "", "password", id_=f"new-{a}-secret", autocomplete="new-password",
                      hint=t("sec.generate_hint"))
              + field(t("sec.purpose"), "name", "", id_=f"new-{a}-purpose", required="required", pattern="[A-Z_][A-Z0-9_]{0,63}",
                      placeholder="API_KEY", title=t("sec.purpose_title"))
              + f'<button class="btn-primary" type="submit"{dis}>{e(t("sec.set"))}</button></form>')
    rows += fold(e(t("sec.create")), create)
    # Write-only and restore-on-failure are docs/architecture.md's (tables, not prose)
    hint = ""
    rev = ""
    if reveal:
        opts = "".join(f'<option>{e(n)}</option>' for n in st.get("names", []))
        rev = (f'<h3>{e(t("sec.glass"))}</h3><form method="post" action="/_hmc/ops/{a}/secret/reveal">'
               f'<label>{e(t("sec.value"))} <select name="name">{opts}</select></label> '
               f'<label>{e(t("sec.passphrase"))} <input type="password" name="passphrase" autocomplete="current-password" required></label> '
               f'<label>{e(t("sec.reason"))} <input name="reason" minlength="8" maxlength="200" required></label> '
               f'<button type="submit">{e(t("sec.reveal"))}</button></form>'
               )
    return fold(e(t("sec.title")), rows + rev, sub=e(t("sec.sub.set", n=len(st.get("names", [])))))


def secrets_busy_fold() -> str:
    return fold(e(t("sec.title")), f'<p class="hmc-muted">{e(t("sec.busy"))}</p>', sub=e(t("sec.sub.busy")))


def secret_revealed(user, app: str, name: str, value: str) -> str:
    a = e(app)
    return layout(f"{app}: {name}", f'<p>{e(t("web.reveal_once"))}</p><pre class="hmc-secret"><code>{e(value)}</code></pre>'
                  f'<p><a href="/_hmc/ops/{a}/secrets">{th("web.back_to", app=a)}</a></p>', user, back=f"/_hmc/ops/{a}/secrets")


def _attn_head(i: dict, tag: str = "p", brief: bool = True) -> str:
    """HMC#332: one header for every kind, from the structured fields (contract 1.27), never from
    `text`. An update reads subject, the release offered, the one running, HMC and an app alike.
    Severity is the dot and its accessible word, not a caption."""
    word = e(t("attn.broken") if i["severity"] == "red" else t("attn.new"))
    up = i.get("update")
    # the running release, then the new one; what it brings is in the
    # facts (releasenotes.facts), and a possible break shows on the card itself.
    line = (f'{e(up.get("running") or t("host.unknown_value"))} &rarr; {e(up["tag"])}' if up else e(i.get("reason") or ""))
    brk = next((f["value"] for f in i.get("facts") or [] if f["label"] == "Breaking changes"
                and f["value"] not in ("None noted", "Unknown")), "") if up and brief else ""
    if brk:
        line += f'<br><span class="hmc-attn-item__break">{e(t("attn.breaking", what=brk.splitlines()[0]))}</span>'

    return (f'<{tag} class="hmc-attn-item__head"><span class="hmc-attn__dot" aria-hidden="true"></span>'
            f'<span class="sr-only">{word}: </span><strong>{e(i.get("subject") or i["text"])}</strong>'
            f'<span class="hmc-attn-item__status">{e(i.get("status") or "")}</span></{tag}>'
            + (f'<p class="hmc-attn-item__text">{line}</p>' if line else ""))


def _attn_ack_note(a: dict) -> str:
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(a["at"]))
    why = f': {e(a["reason"])}' if a["reason"] else ""
    did = t("attn.dismissed_by", by=a["by"], when=when) if a.get("dismissed") else t("attn.acked_by", by=a["by"], when=when)
    return f'<p class="hmc-hint" data-status>{e(did)}{why}</p>'


def attention_page(user, items: list[dict], summary: dict, error: str = "", flash: str = "",
                   show_dismissed: bool = False) -> str:
    """HMC#47. Open items worst first, acknowledged ones last and dimmed with who and when. A red
    item's Acknowledge asks for a reason (it goes into the audit); a yellow one is one press.
    HMC#332: every item has the same header and one row of equal buttons, `<Action> Details
    Acknowledge Dismiss`: Update for an open update, else Open (its remedy page); Details changes
    nothing. Dismiss takes the item off the list until it comes back: an
    acknowledged item whose cause never clears otherwise stayed for good."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    gone = len(items) - len(attention.listed(items))
    if not show_dismissed:
        items = attention.listed(items)
    if not items:
        body = f'<p class="hmc-attn-empty">{e(t("attn.empty"))}</p>'
    else:
        rows = []
        for i in items:
            a = i["ack"]
            fid = "".join(c if c.isalnum() else "-" for c in i["key"])
            reason = ack = ""
            if a:
                note = _attn_ack_note(a)
            else:
                note = ""
                if i["severity"] == "red":
                    reason = (f'<label class="sr-only" for="r-{e(fid)}">{e(t("attn.reason"))}</label>'
                              f'<input id="r-{e(fid)}" form="a-{e(fid)}" name="reason" type="text" maxlength="200" '
                              f'required placeholder="{e(t("attn.reason_ph"))}" autocomplete="off" '
                              f'class="hmc-attn-reason">')
                ack = (f'<form method="post" action="/_hmc/attention/ack" id="a-{e(fid)}">'
                       f'<input type="hidden" name="key" value="{e(i["key"])}">'
                       f'<button class="btn" type="submit">{e(t("attn.ack"))}</button></form>')
            # Dismiss shares the item's form and its reason field; an acked item has its own form
            if not attention.dismissed(i):
                ack += (f'<form method="post" action="/_hmc/attention/ack">'
                        f'<input type="hidden" name="key" value="{e(i["key"])}">'
                        f'<input type="hidden" name="dismiss" value="1">'
                        f'<button class="btn" type="submit">{e(t("attn.dismiss"))}</button></form>') if a else (
                        f'<button class="btn" type="submit" form="a-{e(fid)}" name="dismiss" value="1">'
                        f'{e(t("attn.dismiss"))}</button>')
            # an update is done from here; Open is the app page instead
            up = i.get("update")
            give = i.get("give")
            if up and not a:
                act = (f'<form method="post" action="{e(up["action"])}">'
                       f'<input type="hidden" name="tag" value="{e(up["tag"])}">'
                       f'<input type="hidden" name="back" value="attention">'
                       f'<button class="btn" type="submit"{" disabled" if up.get("busy") else ""}>'
                       f'{e(t("attn.updating") if up.get("busy") else t("ops.update"))}</button></form>')
            elif give:   # HMC#511: the fix itself, not a page to find it on
                act = (f'<form method="post" action="{e(give["action"])}">'
                       f'<input type="hidden" name="app" value="{e(give["app"])}">'
                       f'<input type="hidden" name="purpose" value="{e(give["purpose"])}">'
                       f'<button class="btn btn-primary" type="submit">{e(give["label"])}</button></form>')
            else:
                act = f'<a class="btn" href="{e(i["href"])}">{e(t("attn.open_btn"))}</a>'
            det = f'<a class="btn" href="/_hmc/attention/item?key={quote(i["key"], safe="")}">{e(t("attn.details"))}</a>'
            rows.append(
                f'<li class="hmc-attn-item" data-level="{i["severity"]}"{" data-acked" if a else ""}>'
                f'{_attn_head(i)}{note}{reason}'
                f'<div class="hmc-attn-acts">{act}{det}{ack}</div></li>')
        body = f'<ul class="hmc-attn-list">{"".join(rows)}</ul>'
    dismissed = (th("attn.dismissed_n", n=gone, link='<a href="/_hmc/attention?dismissed=1">', end="</a>")
                 if gone and not show_dismissed else "")
    head = (f'<p class="hmc-hint">{th("attn.light", red=summary["red"], yellow=summary["yellow"], acked=summary["acked"])}'
            + dismissed + '. '
            + th("attn.closes", link='<a href="/_hmc/settings">', end="</a>") + '</p>')
    return layout(t("attn.title"), err + head + body, user, flash=flash, here="attention", top=True, live=True)


def _fact_value(f: dict) -> str:
    """A fact's value: a release-notes address as a link, several lines as a list."""
    v = f["value"]
    if f["label"] == "Release notes" and v.startswith("https://"):
        return f'<a href="{e(v)}" rel="noreferrer" target="_blank">{e(v.removeprefix("https://"))}</a>'
    lines = v.splitlines()
    if len(lines) > 1:
        return '<ul class="hmc-facts__list">' + "".join(f"<li>{e(x)}</li>" for x in lines) + "</ul>"
    return e(v)


def attention_item_page(user, i: dict | None) -> str:
    """HMC#332: an item's Details. Facts and context only; nothing here starts or acknowledges."""
    back = f'<p><a class="btn" href="/_hmc/attention">{e(t("attn.back"))}</a></p>'
    if i is None:
        return layout(t("attn.item"), f'<p>{e(t("attn.gone"))}</p>' + back, user, here="attention")
    facts = list(i.get("facts") or [])
    if i["ack"]:
        a = i["ack"]
        facts.append({"label": t("attn.acked"), "value": f'{a["by"]}, '
                      + time.strftime("%Y-%m-%d %H:%M", time.localtime(a["at"]))
                      + (f': {a["reason"]}' if a["reason"] else "")})
    up = i.get("update")
    if up:
        # The header already says both releases, and the sentence is the notification's: each
        # thing once. Release notes is a link, not a URL to read.
        facts = [f for f in facts if f["label"] not in ("Running", "Available")]
    dl = "".join(f'<dt>{e(f["label"])}</dt><dd>{_fact_value(f)}</dd>' for f in facts)
    goes = f'<a href="{e(i["href"])}">{e(i["href"])}</a>'
    # `text` is the notification's sentence; under a header that already says the reason it is
    # the same thing twice, so it shows only when it says more
    said = (i.get("reason") or "").rstrip(".")
    body = (f'<div class="hmc-attn-item hmc-attn-detail" data-level="{i["severity"]}"'
            f'{" data-acked" if i["ack"] else ""}>{_attn_head(i, "h2", brief=False)}</div>'
            + ("" if up or (said and said in i["text"]) else f'<p>{e(i["text"])}</p>') + (f'<dl class="hmc-facts">{dl}</dl>' if dl else "")
            + ("" if up else f'<p class="hmc-hint">{th("attn.goes_to", link=goes)}</p>') + back)
    return layout(t("attn.item"), body, user, here="attention")


# --- Routing (S5 Part D, HMC#10, docs/architecture.md): upload, receipts, search, routing ------------
# Every page here is a plain form (works with JavaScript off). The person confirms every send
# (docs/architecture.md: every MVP flow is sent explicitly); only a ready ruleset copies on its own.

VIA = ("upload", "auto", "ui", "bot", "mail", "ingest")


def via_say(via: str) -> str:
    """How a receipt's file came (`receipt.via.*`); an unknown one as stored."""
    return t(f"receipt.via.{via}") if via in VIA else via


def result_say(result: str) -> str:
    """A receipt's status word (`receipt.result.*`); an unknown one as stored."""
    return t(f"receipt.result.{result}") if result in RESULT_TONE else result
RESULT_TONE = {"delivered": "ok", "added": "ok", "duplicate": "quiet", "undone": "quiet",
               "pending": "wait", "failed": "bad", "refused": "bad", "removed": "quiet"}


def _size(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def _open_href(uri: str) -> str:
    from urllib.parse import quote
    return "/_hmc/open?uri=" + quote(uri, safe="")


# Types a browser draws as an <img> from HMC's own spool. Never SVG: it is a document that runs.
THUMB_MIME = ("image/jpeg", "image/png", "image/gif", "image/webp", "image/avif")


def _thumb(sid: str, mime: str, filename: str) -> str:
    if mime in THUMB_MIME:
        return f'<img class="hmc-mx__img" src="/_hmc/upload/{e(sid)}/thumb" alt="" loading="lazy" decoding="async">'
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else mime.split("/")[-1])[:4].upper()
    return f'<span class="hmc-mx__img hmc-mx__ext" aria-hidden="true">{e(ext)}</span>'


def send_matrix(apps: list[dict], rows: str) -> str:
    """The send table: a line a file with its thumbnail on the left, a
    column an app, a checkbox where it goes. `apps`: [{app, label}]; `rows`: the <tr>s. hmc.js
    builds the same rows while files upload, so both paths are one table and one stylesheet."""
    head = "".join(f'<th scope="col" class="hmc-mx__app" data-app="{e(a["app"])}">'
                   f'<span>{e(a["label"])}</span></th>' for a in apps)
    return (f'<div class="hmc-mx__wrap"><table class="hmc-mx"><thead><tr>'
            f'<th scope="col" class="hmc-mx__file">{e(t("rt.file"))}</th>{head}</tr></thead>'
            f'<tbody>{rows}</tbody></table></div>')


def matrix_row(sp: dict, apps: list[dict], targets: list[dict], preselected: list[dict]) -> str:
    takes = {tg["app"] for tg in targets}
    pre = {p["app"]: p.get("hint") for p in preselected}
    name = e(sp["filename"])
    cells = []
    for a in apps:
        if a["app"] not in takes:
            cells.append('<td class="hmc-mx__cell" data-off><span aria-hidden="true">·</span>'
                         f'<span class="sr-only">{e(t("rt.not_type", app=a["label"]))}</span></td>')
            continue
        box = f'{sp["id"]}|{a["app"]}'
        hint = (f'<input type="hidden" name="hint|{e(box)}" value="{e(pre[a["app"]])}">'
                if pre.get(a["app"]) else "")
        on = " checked" if a["app"] in pre else ""
        cells.append(f'<td class="hmc-mx__cell"><label><input type="checkbox" name="to" value="{e(box)}"{on}'
                     f' aria-label="{e(t("off.to", name=sp["filename"], target=a["label"]))}"></label>{hint}</td>')
    return (f'<tr data-spool="{e(sp["id"])}"><th scope="row" class="hmc-mx__file">'
            f'<input type="hidden" name="spool" value="{e(sp["id"])}"><div class="hmc-mx__f">'
            f'{_thumb(sp["id"], sp["mime"], sp["filename"])}<span class="hmc-mx__name" title="{name}">{name}</span>'
            f'<span class="hmc-mx__state hmc-muted">{_size(sp["size"])}</span></div></th>{"".join(cells)}</tr>')


def upload_page(user, takes: list[dict], limit_mb: int, error: str = "", parts_above: int = 0) -> str:
    """takes: [{app, label, accepts}] this person can send to. The drop zone is a real file
    input posting the whole form, so it works with JavaScript off; with it, hmc.js uploads the
    files one by one, three at a time with a progress bar each, into the send table below."""
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    if not takes:
        return layout(t("bar.upload"), err + f'<div class="card hmc-empty"><p>{e(t("rt.no_takers"))}</p></div>',
                      user, here="upload", top=True)
    who = "".join(f'<li><strong>{e(tk["label"])}</strong> <span class="hmc-muted">{e(", ".join(tk["accepts"]))}</span></li>'
                  for tk in takes)
    apps = e(json.dumps([{"app": tk["app"], "label": tk["label"], "accepts": tk["accepts"]} for tk in takes]))
    body = (f'{err}<form class="hmc-form hmc-up" method="post" action="/_hmc/upload" enctype="multipart/form-data"'
            f' data-apps="{apps}" data-limit="{limit_mb * 1048576}"'
            f'{f" data-parts-above={parts_above}" if parts_above else ""}>'
            f'<label class="hmc-drop" for="up-file"><span class="hmc-drop__say">{e(t("rt.drop"))}</span>'
            f'<input id="up-file" type="file" name="file" multiple required></label>'
            f'<p class="hmc-hint">{e(t("rt.up_hint", mb=limit_mb))}</p>'
            f'<button class="btn-primary" type="submit">{e(t("fm.upload"))}</button></form>'
            f'<div class="hmc-form hmc-gap"><h3>{e(t("rt.who"))}</h3><ul class="hmc-takes">{who}</ul>'
            f'<p><a href="{ACTIVITY}">{e(t("rt.your_receipts"))}</a></p></div>')
    return layout(t("bar.upload"), body, user, here="upload", top=True)


def upload_confirm(user, files: list[dict], refused: list[str] = ()) -> str:
    """files: [{spool: row, targets: [{app, label, hints}], preselected: [{app, hint}]}]. One
    table: a line a file, a column an app; a ticked box is what a workflow preselected.
    Titled Upload, a top-level name, so it has no Back (as when TOP_LEVEL matched the English)."""
    apps: list[dict] = []
    for f in files:
        for tg in f["targets"]:
            if all(a["app"] != tg["app"] for a in apps):
                apps.append({"app": tg["app"], "label": tg["label"]})
    bad = "".join(f'<p class="hmc-error" role="alert">{e(r)}</p>' for r in refused)
    nowhere = [f["spool"]["filename"] for f in files if not f["targets"]]
    if nowhere:
        bad += f'<p class="hmc-muted">{e(t("rt.nowhere", names=", ".join(nowhere)))}</p>'
    if not apps:
        return layout(t("bar.upload"), f'{bad}<p class="hmc-form"><a href="/_hmc/upload">{e(t("rt.again"))}</a></p>',
                      user, back="/_hmc/upload", here="upload", top=True)
    rows = "".join(matrix_row(f["spool"], apps, f["targets"], f["preselected"]) for f in files if f["targets"])
    why = t("rt.ticked") if any(f["preselected"] for f in files) else t("rt.no_rule")
    body = (f'{bad}<form class="hmc-form hmc-wide" method="post" action="/_hmc/upload/send">'
            f'<p class="hmc-hint">{e(why)} {e(t("rt.unticked"))}</p>{send_matrix(apps, rows)}'
            f'<button class="btn-primary" type="submit">{e(t("rt.send"))}</button></form>'
            f'<p class="hmc-form"><a href="/_hmc/upload">{e(t("rt.again"))}</a></p>')
    return layout(t("bar.upload"), body, user, back="/_hmc/upload", here="upload", top=True)


# What each result means for the person, on a receipt's own page (#543).
def result_why(result: str) -> str:
    """The receipt page's sentence on a status (`receipt.say.*`)."""
    return t(f"receipt.say.{result}") if result in RESULT_TONE else ""
OPENABLE = ("delivered", "added", "duplicate")


def receipt_href(r: dict) -> str:
    """The row's title: the exact item when there is one to open, else the receipt's own page.
    Never a guessed route: only a uri the app returned for this delivery (#543)."""
    if r.get("uri") and r["result"] in OPENABLE:
        return _open_href(r["uri"])
    return f"/_hmc/receipts/{int(r['id'])}"


def receipt_item(r: dict, undo: bool = True, back: str = "", now: float | None = None) -> str:
    """`back`: the filtered list a row's action returns to; `now`, given, puts the day before the
    time (Today, Yesterday or the date), for a list that is not one day."""
    tone = RESULT_TONE.get(r["result"], "quiet")
    to = e(r["app"]) + (f' <span class="hmc-muted">{e(t("receipt.as", hint=r["hint"]))}</span>' if r.get("hint") else "")
    when = time.strftime("%H:%M", time.localtime(r["at"]))
    if now is not None:
        when = f"{_day(r['at'], now)} {when}"
    detail = f' <span class="hmc-muted">{e(r["detail"])}</span>' if r.get("detail") else ""
    acts = []
    keep = f'<input type="hidden" name="back" value="{e(back)}">' if back else ""
    if r.get("uri") and r["result"] in OPENABLE:
        acts.append(f'<a class="btn" href="{e(_open_href(r["uri"]))}">{e(t("receipt.open"))}</a>')
    if undo and r.get("uri") and r["result"] in ("delivered", "added"):
        acts.append(f'<form method="post" action="/_hmc/receipts/{int(r["id"])}/undo">{keep}'
                    f'<button class="btn-danger" type="submit">{e(t("receipt.undo", app=r["app"]))}</button></form>')
    if undo and r.get('rule_id') and r['via'] == 'auto' and (r['result'] == 'delivered' or r.get('wrong_error')):
        title = t('receipt.wrong_retry') if r.get('wrong') else t('receipt.wrong')
        acts.append(f'<form method="post" action="/_hmc/receipts/{int(r["id"])}/wrong">{keep}'
                    f'<button type="submit">{e(title)}</button></form>')
    if undo and r.get('rule_id') and r['via'] == 'auto' and r['parent'] and r['result'] in ('undone', 'refused', 'failed'):
        acts.append(f'<form method="post" action="/_hmc/receipts/{int(r["id"])}/again">{keep}'
                    f'<button type="submit">{e(t("receipt.again", app=r["app"]))}</button></form>')
    if r.get('wrong'):
        detail += f' <span>{e(t("receipt.marked_wrong"))}</span>'
        if r.get('wrong_error'):
            detail += f' <span class="hmc-error">{e(r["wrong_error"])}</span>'
    who = f' <span class="hmc-muted">{e(t("receipt.by", name=r["handle"]))}</span>' if r.get("_show_who") else ""
    line = th("receipt.line", to=to, when=e(when), result=f'<b>{e(result_say(r["result"]))}</b>')
    return (f'<li class="card tagged hmc-receipt" data-tone="{tone}">'
            f'<p class="hmc-receipt__file"><a href="{e(receipt_href(r))}"><strong>'
            f'{e(r["filename"] or r.get("label") or r.get("uri") or t("receipt.an_item"))}</strong></a>'
            f' <span class="chip">{e(via_say(r["via"]))}</span></p>'
            f'<p class="hmc-receipt__line">{line}{detail}{who}</p>'
            + (f'<div class="hmc-inline">{"".join(acts)}</div>' if acts else "") + "</li>")


def upload_done(user, rows: list[dict], discarded: int = 0) -> str:
    gone = f'<p class="hmc-muted">{e(t("upload.discarded", n=discarded))}</p>' if discarded else ""
    items = "".join(receipt_item(r) for r in rows)
    body = (f'<div class="hmc-form">{gone}<ul class="hmc-list">{items}</ul>'
            f'<p class="hmc-actions"><a class="btn-primary btn" href="/_hmc/upload">{e(t("upload.more"))}</a>'
            f'<a class="btn" href="{ACTIVITY}">{e(t("upload.all_receipts"))}</a></p></div>')
    return layout(t("upload.sent"), body, user, back="/_hmc/upload", here="upload")


def _day(ts: int, now: float) -> str:
    d = time.strftime("%Y-%m-%d", time.localtime(ts))
    if d == time.strftime("%Y-%m-%d", time.localtime(now)):
        return t("receipts.today")
    if d == time.strftime("%Y-%m-%d", time.localtime(now - 86400)):
        return t("receipts.yesterday")
    return d


# (value, `receipts.st.*` key) of the Status filter
RECEIPT_STATUS = [("", "any"), ("failed,refused", "not_delivered"), ("delivered", "delivered"),
                  ("duplicate", "already"), ("pending", "pending"), ("undone", "undone")]


def receipt_page(user, r: dict, undo: bool = True) -> str:
    """One receipt: what happened and why, the destination when there is one, Undo apart (#543)."""
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["at"]))
    n = lambda i: t("receipt.n", n=i)
    facts = [("file", r["filename"] or t("receipt.none")),
             ("status", f'{result_say(r["result"])}. {result_why(r["result"])}'.strip()),
             ("to", r["app"] + (" " + t("receipt.as", hint=r["hint"]) if r.get("hint") else "")), ("when", when),
             ("how", via_say(r["via"]))]
    facts += [("into", r["into_uri"])] if r.get("into_uri") else []
    facts += [("reason", r["detail"])] if r.get("detail") else []
    facts += [("item", r["label"])] if r.get("label") else []
    facts += [("recovers", n(r["recovers"]))] if r.get("recovers") else []
    facts += [("recovered_by", ", ".join(n(i) for i in r["recovered_by"]))] if r.get("recovered_by") else []
    facts += [("by", r["handle"])] if r.get("_show_who") else []
    dl = "".join(f"<dt>{e(t(f'receipt.f.{k}'))}</dt><dd>{e(v)}</dd>" for k, v in facts)
    acts = []
    if r.get("uri") and r["result"] in OPENABLE:
        acts.append(f'<a class="btn-primary btn" href="{e(_open_href(r["uri"]))}">{e(t("receipt.open"))}</a>')
    if undo and r.get("uri") and r["result"] in ("delivered", "added"):
        acts.append(f'<form method="post" action="/_hmc/receipts/{int(r["id"])}/undo">'
                    f'<button class="btn-danger" type="submit">{e(t("receipt.undo", app=r["app"]))}</button></form>')
    if undo and r.get('rule_id') and r['via'] == 'auto' and r.get('parent') and r['result'] in ('undone', 'refused', 'failed'):
        acts.append(f'<form method="post" action="/_hmc/receipts/{int(r["id"])}/again">'
                    f'<button type="submit">{e(t("receipt.again", app=r["app"]))}</button></form>')
    body = (f'<div class="card tagged hmc-receipt" data-tone="{RESULT_TONE.get(r["result"], "quiet")}">'
            f'<dl class="hmc-facts">{dl}</dl>'
            + (f'<div class="hmc-inline">{"".join(acts)}</div>' if acts else "") + "</div>")
    # A camera's file name is one unbroken word: in the title it would scroll the page sideways.
    return layout(t("receipt.title"), body, user, back=ACTIVITY, here="routing")


# The receipts' time range picker (hmkit blocks/ui.md, "Time range picker"): (value, seconds back
# from now). No range is all time.
RECEIPT_RANGES = [("1h", 3600), ("24h", 86400), ("7d", 7 * 86400), ("30d", 30 * 86400), ("90d", 90 * 86400),
                  ("1y", 365 * 86400)]


def _range_picker(f: dict) -> str:
    """A <details> holding the presets as links and a From/To form, so it opens and applies with
    JavaScript off; every other filter rides along in each link and in hidden fields."""
    keep = {k: v for k, v in f.items() if v and k not in ("range", "from", "to")}
    cur, lo, hi = f.get("range", ""), f.get("from", ""), f.get("to", "")
    if cur:
        label = t(f"receipts.range.{cur}")
    elif lo or hi:
        label = t("receipts.range.span", a=lo or "…", b=hi or "…")
    else:
        label = t("receipts.range.all")

    def link(v: str, say: str) -> str:
        q = urlencode({**keep, **({"range": v} if v else {})})
        on = " aria-current=true" if v == cur and not (lo or hi) else ""
        return f'<a href="{ACTIVITY}{"?" + e(q) if q else ""}"{on}>{e(say)}</a>'
    items = "".join(link(v, t(f"receipts.range.{v}")) for v, _ in RECEIPT_RANGES) + link("", t("receipts.range.all"))
    hidden = "".join(f'<input type="hidden" name="{e(k)}" value="{e(v)}">' for k, v in keep.items())
    custom = (f'<form class="hmc-range__custom" method="get" action="{ACTIVITY}">{hidden}'
              f'<label>{e(t("receipts.range.from"))}<input type="date" name="from" value="{e(lo)}"></label>'
              f'<label>{e(t("receipts.range.to"))}<input type="date" name="to" value="{e(hi)}"></label>'
              f'<button class="btn" type="submit">{e(t("receipts.range.apply"))}</button></form>')
    return (f'<div class="hmc-filter"><span>{e(t("receipts.range"))}</span><details class="hmc-range">'
            f'<summary>{e(label)}</summary><div class="hmc-range__menu">{items}{custom}</div></details></div>')


def receipts_page(user, rows: list[dict], apps: list[str], f: dict, flash: str = "", error: str = "", now: float | None = None,
                  more: str = "", partial: bool = False, found: int | None = None) -> str:
    """Newest first, one flat list of at most a page, then Next. The filters apply as they change
    (hmc.js, data-autosubmit; a Show button only with JavaScript off) and the time range is a picker.
    f: the filters in use; partial: File content's search answered only in part."""
    now = time.time() if now is None else now
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""

    def sel(name, label, opts, cur):
        o = "".join(f'<option value="{e(v)}"{" selected" if v == cur else ""}>{e(say)}</option>' for v, say in opts)
        return f'<label class="hmc-filter"><span>{e(label)}</span><select name="{name}">{o}</select></label>'
    filters = sel("app", t("receipts.app"), [("", t("receipts.every_app"))] + [(a, a) for a in apps], f.get("app", ""))
    filters += sel("via", t("receipts.how"), [("", t("receipts.any_way"))] + [(v, via_say(v)) for v in VIA],
                   f.get("via", ""))
    filters += sel("result", t("receipts.status"), [(v, t(f"receipts.st.{k}")) for v, k in RECEIPT_STATUS], f.get("result", ""))
    filters += (f'<label class="hmc-filter"><span>{e(t("receipts.file_name"))}</span><input type="search" name="q" '
                f'value="{e(f.get("q", ""))}" placeholder="{e(t("receipts.file_hint"))}" maxlength="200"></label>')
    filters += (f'<label class="hmc-filter"><span>{e(t("receipts.content"))}</span><input type="search" name="text" '
                f'value="{e(f.get("text", ""))}" placeholder="{e(t("receipts.content_hint"))}" maxlength="200"></label>')
    filters += "".join(f'<input type="hidden" name="{k}" value="{e(f[k])}">'
                       for k in ("rule", "range", "from", "to") if f.get(k))
    form = (f'<div class="hmc-filters"><form class="hmc-filters__form" method="get" action="{ACTIVITY}" data-autosubmit>'
            f'{filters}<noscript><button class="btn" type="submit">{e(t("receipts.show"))}</button></noscript></form>'
            f'{_range_picker(f)}@@FOUND@@@@ALL@@</div>')
    form = form.replace("@@FOUND@@", "" if found is None else
                        f'<span class="hmc-found" role="status">'
                        f'{e(t("receipts.found_one", n=found) if found == 1 else t("receipts.found", n=found))}</span>')
    back = ACTIVITY + "?" + urlencode({k: v for k, v in f.items() if v}) if any(f.values()) else ""
    rule = f.get("rule", "")
    form = form.replace("@@ALL@@", "" if rule else _copy_all(user, f, rows, back))
    form += _rule_bulk(user, rule, f, rows, back) if rule else ""
    if partial:
        form += f'<p class="hmc-muted" role="status">{e(t("receipts.content_partial"))}</p>'
    if not rows:
        return layout(t("settings.routing"), err + form + f'<p class="hmc-muted">{e(t("receipts.none"))}</p>', user,
                      flash=flash, here="routing", back="/_hmc/settings" if user and user["is_admin"] else False,
                      views=routing_views(user, "activity"))
    nxt = (f'<p class="hmc-actions"><a class="btn" href="{e(more)}">{e(t("receipts.next", n=len(rows)))}</a></p>'
           if more else "")
    items = "".join(receipt_item(r, back=back, now=now) for r in rows)
    return layout(t("settings.routing"), err + form + f'<ul class="hmc-list">{items}</ul>' + nxt, user,
                  flash=flash, here="routing", back="/_hmc/settings" if user and user["is_admin"] else False,
                      views=routing_views(user, "activity"))


def _copy_all(user, f: dict, rows: list[dict], back: str) -> str:
    """Activity's Copy all, at the end of the filter row: for an admin, every rule copy the filters
    match that can be sent again, not only this page, each by the rule that made it."""
    if not (user and user["is_admin"]) or not any(r["via"] == "auto" and r.get("rule_id") and r["result"] in ("undone", "refused", "failed")
                                       for r in rows):
        return ""
    keep = "".join(f'<input type="hidden" name="{k}" value="{e(f.get(k, ""))}">'
                   for k in ("app", "via", "result", "q", "text", "range", "from", "to"))
    return (f'<form class="hmc-filters__end" method="post" action="{ACTIVITY}/again">{keep}'
            f'<input type="hidden" name="back" value="{e(back)}">'
            f'<button class="btn-primary" type="submit">{e(t("receipts.again_all"))}</button></form>')


def _rule_bulk(user, rule: str, f: dict, rows: list[dict], back: str) -> str:
    """One rule's copies (the rule card's links): which rule, and for an admin Copy all again and
    Undo all over every copy the filters match, not only this page."""
    clear = urlencode({k: v for k, v in f.items() if v and k != "rule"})
    head = (f'<p class="hmc-copies">{e(t("receipts.rule", rule=rule))} '
            f'<a href="{ACTIVITY}{"?" + e(clear) if clear else ""}">{e(t("receipts.rule_clear"))}</a></p>')
    if not user["is_admin"]:
        return head
    keep = "".join(f'<input type="hidden" name="{k}" value="{e(f.get(k, ""))}">' for k in ("result", "q", "text", "range", "from", "to"))
    keep += f'<input type="hidden" name="back" value="{e(back)}">'
    acts = []
    if any(r["result"] in ("undone", "refused", "failed") for r in rows):
        acts.append(f'<form method="post" action="/_hmc/routing/rulesets/{e(quote(rule, safe=""))}/again">{keep}'
                    f'<button class="btn-primary" type="submit">{e(t("receipts.again_all"))}</button></form>')
    if any(r["result"] == "delivered" for r in rows):
        acts.append(f'<form method="post" action="/_hmc/routing/rulesets/{e(quote(rule, safe=""))}/undo_shown">{keep}'
                    f'<label><input type="checkbox" name="confirm" value="1" required> {e(t("receipts.undo_sure"))}</label>'
                    f'<button class="btn-danger" type="submit">{e(t("receipts.undo_all"))}</button></form>')
    return head + (f'<div class="hmc-actions">{"".join(acts)}</div>' if acts else "")


def search_shell(user, q: str, asked: int) -> tuple[str, str]:
    """(head, tail): the page up to the results, sent before any app answers, and the rest.
    Each app's section streams in between as it answers (chunked HTML, so the rows appear with
    JavaScript off too); a slow app never holds back the others."""
    box = (f'<form class="hmc-search" method="get" action="/_hmc/search" role="search">'
           f'<input type="search" name="q" value="{e(q)}" aria-label="{e(t("bar.search"))}" '
           f'placeholder="{e(t("bar.search"))}" enterkeyhint="search"{"" if q else " autofocus"}>'
           f'<button class="btn-primary" type="submit">{e(t("rt.search"))}</button></form>')
    note = f'<p class="hmc-muted">{e(t("rt.no_search"))}</p>' if not asked else ""
    head, tail = layout(t("rt.search"), box + note + '<div class="hmc-hits">@@HITS@@</div>', user,
                        here="search", top=True).split("@@HITS@@", 1)
    return head, tail


def search_done(found: int, apps: int) -> str:
    res = t("rt.result_one", n=found) if found == 1 else t("rt.results", n=found)
    src = t("rt.from_one", n=apps) if apps == 1 else t("rt.from_n", n=apps)
    return f'<p class="hmc-muted" role="status">{e(t("rt.found", results=res, apps=src))}</p>'


def search_section(res: dict) -> str:
    rows = res["rows"]
    if res["status"] == "late":
        say = t("rt.late")
    elif res["status"] != "ok":
        say = t("rt.could_not", status=res["status"])
    elif res["partial"]:
        say = t("rt.partial")
    else:
        say = ""
    items = "".join(
        f'<li><a class="hmc-hit" href="{e(_open_href(r["from"].get("uri", "")))}">'
        f'<span class="hmc-hit__label">{e(r["from"].get("label") or r["from"].get("uri"))}</span>'
        + (f'<span class="hmc-hint">{e(r["snippet"])}</span>' if r.get("snippet") else "") + "</a></li>"
        for r in rows)
    note = f' <span class="hmc-muted">{e(say)}</span>' if say else ""
    empty = '' if rows or say else f'<p class="hmc-muted">{e(t("rt.nothing"))}</p>'
    return (f'<section class="hmc-hitgroup"><h2>{e(res["label"])} <span class="fold-n">{len(rows)}</span>{note}</h2>'
            + (f'<ol class="hmc-list">{items}</ol>' if rows else empty) + "</section>")


def routing_settings_fold(n_rules: int, n_sets: int, n_ready: int) -> str:
    """A row that goes straight to Routing (hmkit settings.md "A row whose page is elsewhere is a
    link"): a fold holding only "Open Routing" was two taps and a dead page."""
    n = n_rules + n_sets
    return menuweb.link_row("/_hmc/routing", t("settings.routing"),
                            e(t("settings.rule_one", n=n) if n == 1 else t("settings.rules", n=n)))


def _targets_text(ts: list[dict]) -> str:
    return ", ".join(t["app"] + (f":{t['hint']}" if t.get("hint") else "") for t in ts)


def _workflow_form(rows: list[dict], show: int, error: str = "") -> str:
    """One upload rule's form. The endpoint saves the whole ordered list, so every other rule
    rides along hidden; `show == len(rows) - 1` is the empty row that adds one."""
    keys = ("label", "mime", "filename", "camera", "sender", "targets")
    out = []
    for i, w in enumerate(rows):
        if i != show:
            out.append("".join(f'<input type="hidden" name="w{i}_{k}" value="{e(w.get(k) or "")}">' for k in keys)
                       + (f'<input type="hidden" name="w{i}_enabled" value="1">' if w.get("enabled") else ""))
            continue
        new = i == len(rows) - 1
        out.append(
            field(t("cert.name"), f"w{i}_label", w.get("label") or "", id_=f"w{i}-label")
            + field(t("rt.type"), f"w{i}_mime", w.get("mime") or "", id_=f"w{i}-mime",
                    hint="image/*, application/pdf", autocapitalize="off")
            + field(t("rt.filename"), f"w{i}_filename", w.get("filename") or "", id_=f"w{i}-filename",
                    hint="^IMG_, \\.pdf$", autocapitalize="off", spellcheck="false")
            + field(t("rt.camera"), f"w{i}_camera", w.get("camera") or "", id_=f"w{i}-camera", hint=t("rt.camera_hint"))
            + field(t("rt.sender"), f"w{i}_sender", w.get("sender") or "", id_=f"w{i}-sender",
                    hint=t("rt.sender_hint"), autocapitalize="off")
            + field(t("rt.send_to"), f"w{i}_targets", w.get("targets") or "", id_=f"w{i}-targets",
                    hint=t("rt.send_to_hint"), autocapitalize="off", spellcheck="false")
            + f'<label class="hmc-check"><input type="checkbox" role="switch" name="w{i}_enabled" value="1"'
              f'{" checked" if w.get("enabled") else ""}> {e(t("set.opt.on"))}</label>'
            + ("" if new else f'<label class="hmc-check"><input type="checkbox" role="switch" name="w{i}_drop" '
                              f'value="1"> {e(t("rt.remove_rule"))}</label>'))
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    return (err + f'<form method="post" action="/_hmc/routing/workflows"><input type="hidden" name="n" value="{len(rows)}">'
            f'<input type="hidden" name="show" value="{show}">'
            + "".join(out) + f'<button class="btn-primary" type="submit">{e(t("rt.add_rule") if show == len(rows) - 1 else t("rt.save_rule"))}'
            '</button></form>')


def panel_path(pid: str) -> str:
    """A rule's page, built from its panel id: `routing-upload-0` is `/_hmc/routing/upload/0`,
    `routing-rule-art` is `/_hmc/routing/rule/art` (hmkit blocks/settings.md "A menu node is a page")."""
    kind, _, key = pid[len("routing-"):].partition("-")
    return f"/_hmc/routing/{kind}/{quote(key, safe='')}"


def _readiness_html(rs: dict) -> str:
    m = rs.get("readiness")
    if not m:
        return f'<p>{e(t("rt.not_measured"))}</p>'
    when = time.strftime("%d.%m.%Y", time.localtime(m.get("measured_at") or 0))
    est = "".join(f'<tr><td>{e(x.get("name"))}</td><td class="num">{x.get("precision", 0):.3f}</td>'
                  f'<td class="num">{x.get("recall", 0):.3f}</td><td class="num">{int(x.get("n", 0))}</td></tr>'
                  for x in m.get("estimates") or [])
    reason = f'<p>{e(m["stale"])}</p>' if m.get("stale") else ''
    return (reason + f'<p>{e(t("rt.threshold"))} <b class="num">{e(rs["threshold"])}</b> · {when} · '
            f'{e(m.get("method"))} · {e(m.get("model"))}</p>'
            f'<div class="hmc-scroll"><table><thead><tr><th>{e(t("rt.estimate"))}</th><th>{e(t("rt.precision"))}</th>'
            f'<th>{e(t("rt.recall"))}</th><th>{e(t("rt.items"))}</th></tr></thead><tbody>{est}</tbody></table></div>')


def _ruleset_form(rs: dict | None, sources: list[str], targets: list[str], typed: dict | None = None) -> str:
    v = typed or rs or {}
    new = rs is None

    def opts(vals, cur):
        return "".join(f'<option value="{e(x)}"{" selected" if x == cur else ""}>{e(x)}</option>' for x in vals)
    rid = v.get("id", "")
    ident = (field(t("rt.id"), "id", rid, id_="rs-new-id", hint=t("rt.id_hint"), autocapitalize="off",
                   spellcheck="false", required="required") if new
             else f'<input type="hidden" name="id" value="{e(rid)}">')
    fid = "new" if new else rid
    prompts = "\n".join(v.get("prompts") or []) if isinstance(v.get("prompts"), list) else (v.get("prompts") or "")
    examples = v.get("examples") or []
    ex_text = "\n".join(examples) if isinstance(examples, list) else examples
    links = "".join(f'<li><a href="{e(_open_href(u))}">{e(u)}</a></li>' for u in (examples if isinstance(examples, list) else []))
    head = (f'<h3>{e(v.get("label") or rid)}</h3>' if not new else f'<h3>{e(t("rt.new_rule"))}</h3>')
    return (f'<form class="card hmc-ruleset" method="post" action="/_hmc/routing/rulesets">{head}'
            + ("" if new else _readiness_html(rs)) + ident
            + field(t("cert.name"), "label", v.get("label") or "", id_=f"rs-{fid}-label")
            + f'<div class="field"><label for="rs-{fid}-source">{e(t("rt.scored_in"))}</label><select id="rs-{fid}-source" name="source">'
              f'{opts(sources, v.get("source"))}</select></div>'
            + f'<div class="field"><label for="rs-{fid}-target">{e(t("rt.copied_to"))}</label><select id="rs-{fid}-target" name="target">'
              f'{opts(targets, v.get("target"))}</select></div>'
            + field(t("rt.label"), "hint", v.get("hint") or "", id_=f"rs-{fid}-hint", autocapitalize="off", spellcheck="false",
                    hint=t("rt.label_hint"))
            + f'<div class="field"><label for="rs-{fid}-prompts">{e(t("rt.prompts"))}</label><textarea id="rs-{fid}-prompts" '
              f'name="prompts" rows="3" aria-describedby="rs-{fid}-prompts-hint">{e(prompts)}</textarea>'
              f'<p class="hmc-hint" id="rs-{fid}-prompts-hint">{e(t("rt.per_line"))}</p></div>'
            + f'<div class="field"><label for="rs-{fid}-examples">{e(t("rt.examples"))}</label><textarea id="rs-{fid}-examples" '
              f'name="examples" rows="2" aria-describedby="rs-{fid}-examples-hint">{e(ex_text)}</textarea>'
              f'<p class="hmc-hint" id="rs-{fid}-examples-hint">{e(t("rt.examples_hint"))}</p>'
              + (f'<ul class="hmc-takes">{links}</ul>' if links else "") + '</div>'
            + field(t("rt.coupling"), "coupling", v.get("coupling") or "", id_=f"rs-{fid}-coupling",
                    hint=t("rt.coupling_hint"), autocapitalize="off")
            + ('<input type="hidden" name="enabled" value="1">' if v.get("enabled", 1) else '')
            + f'<button class="btn-primary" type="submit">{e(t("rt.add_rule") if new else t("rt.save_rule"))}</button></form>')


JOB_STATES = ("succeeded", "failed", "cancelled")


def job_label(job) -> str:
    """What a job is doing, in words. A queued one does nothing yet: it says when it is planned,
    or that it waits for its turn, and has no bar (a bar reads as running)."""
    if job['state'] == 'queued':
        at = job.get('not_before')
        return t("job.planned", at=_when(at)) if at and at > time.time() else t("job.waiting")
    if job['state'] in JOB_STATES:
        return t(f"job.state.{job['state']}")
    p = job['progress']      # a running job's phase is the job's own text
    return p['phase'] + (f" {p['completed']} / {p['total']}" if p.get('total') is not None else '')


def _job_html(job):
    if not job:
        return ''
    jid = e(job['id'])
    progress = job['progress']
    active = job['state'] in ('queued', 'running')
    value = (f' max="{max(1, progress["total"])}" value="{progress["completed"]}"'
             if progress.get('total') is not None else '')
    bar = f'<progress aria-label="{e(t("job.progress"))}"{value}></progress>' if job['state'] == 'running' else ''
    cancel = (f'<form method="post" action="/_hmc/jobs/{jid}/cancel"><button type="submit">{e(t("host.cancel"))}</button></form>'
              if active else '')
    error = f'<p class="hmc-error">{e(job["error"])}</p>' if job.get('error') else ''
    data = f' data-job="{jid}"' if active else ''
    from . import tasks       # tasks draws with this module
    refresh = tasks.page(job['kind'])
    return (f'<div class="hmc-job"{data} aria-live="polite"><p data-job-label>{e(job_label(job))}</p>'
            f'{bar}{error}{cancel}<a href="{e(refresh)}">{e(t("job.refresh"))}</a></div>')


def _copies_html(rs):
    """The rule's copies now, each count a link to the receipts behind it (Copy again, Undo)."""
    c = rs.get('copies') or {}
    base = {"rule": rs['id']}
    say = {"delivered": lambda n: t("rt.copies_in", n=n, app=rs["target"]), "pending": lambda n: t("rt.copies_pending", n=n),
           "undone": lambda n: t("rt.copies_undone", n=n), "not_copied": lambda n: t("rt.copies_not", n=n)}
    links = [f'<a href="{ACTIVITY}?{e(urlencode({**base, "result": res}))}">{e(say[k](c[k]))}</a>'
             for k, res in (("delivered", "delivered,duplicate"), ("pending", "pending"),
                            ("undone", "undone"), ("not_copied", "failed,refused")) if c.get(k)]
    return f'<p class="hmc-copies">{e(t("rt.copies_now"))} {" · ".join(links)}</p>' if links else ''


def _backfill_html(job, rs=None):
    """Copy existing's last run: the job as a measurement's, how a finished run ended, and the
    rule's copies now."""
    copies = _copies_html(rs) if rs else ''
    if not job:
        return copies
    r = job.get('result') or {}
    done = ''
    if job['state'] == 'succeeded' and r:
        n = lambda k: int(r.get(k, 0))
        done = '<p>' + th("rt.backfill_done", copied=f'<b class="num">{n("copied")}</b>', had=n("had"),
                          left=n("failed") + n("skipped"), unread=n("unread")) + '</p>'
    return f'<h4>{e(t("rt.backfill"))}</h4>{_job_html(job)}{done}{copies}'


def _rule_card(rs: dict) -> str:
    rid = e(rs['id'])
    rows = ''.join(f'<li class="hmc-row"><span>{e(r.get("label") or r.get("filename") or t("rt.item"))}</span> '
                   f'<a href="{e(_open_href(r["uri"]))}">{e(t("attn.open_btn"))}</a></li>' for r in rs.get('preview', []))
    preview = f'<ul class="hmc-list">{rows}</ul>' if rows else f'<p class="hmc-muted">{e(t("rt.no_preview"))}</p>'
    progress = rs.get('progress') or routing.readiness_progress(rs)
    state = rs.get('state', 'Trying')
    m = rs.get('readiness') or {}
    job = rs.get('job')
    active = job and job['state'] in ('queued', 'running')
    hidden = f'<input type="hidden" name="revision" value="{rs.get("revision", 1)}">'
    def control(action, title, extra='', primary=False):
        cls = ' class="btn-primary"' if primary else ''
        return (f'<form method="post" action="/_hmc/routing/rulesets/{rid}/{action}">{hidden}{extra}'
                f'<button{cls} type="submit">{e(title)}</button></form>')
    w = wording_say(rs)
    measure_title = (t("task.retry") if job and job['state'] in ('failed', 'cancelled')
                     else t("rt.measure_again") if m else t("rt.measure"))
    actions = '' if active else control('measure', measure_title, primary=not rs.get('ready'))
    if state != 'Stopped':
        actions += control('stop', t("rt.stop"))
    num = lambda v: f'<b class="num">{int(v)}</b>'
    review = ''
    if rs.get('ready') and not m.get('stale'):
        review = (f'<p>{e(t("rt.threshold"))} <b class="num">{e(rs["threshold"])}</b>'
                  f' · {e(t("rt.recall"))} <b class="num">{m.get("recall", 0):.1%}</b></p>'
                  f'<p>{th("rt.would_of", would=e(w["would"]), n=num(m.get("would_copy", 0)), of=num(m.get("source_count", 0)))}</p>')
        if state == 'Trying':
            actions += control('start', w['start'],
                               f'<input type="hidden" name="measurement" value="{e(m.get("job_id", ""))}">', True)
    backfill = rs.get('backfill')
    if state == 'Live' and rs.get('ready') and not routing.is_label_rule(rs) and not (backfill and backfill['state'] in ('queued', 'running')):
        actions += control('backfill', t("rt.backfill"))
    labels = rs.get('labels') or {}
    if labels.get('sample'):
        review += (f'<p><a href="/_hmc/routing/rulesets/{rid}/label">{e(t("rt.label_sample"))}</a> '
                   f'<span class="num">{labels["answered"]} / {labels["sample"]}</span></p>')
    return (f'<section class="hmc-ruleset"><p>{e(routing.route_text(rs))} · <b>{e(rstate_say(state))}</b></p>'
            f'<p>{e(t("rt.readiness"))} <strong class="num">{e(progress_say(progress))}</strong></p>{review}'
            f'<h4>{e(w["goes"])}</h4>{preview}{_job_html(job)}{_backfill_html(backfill, rs)}'
            f'<div class="hmc-actions">{actions}</div></section>')


def _kind_card(rs: dict) -> str:
    """A kind rule (contract 2.4, set in its source app): its source, kind, target and state as
    text, never a form, and only the controls that act on HMC's side of it: Start copying while
    Trying (no measurement), Stop or Start, Copy existing while Live. A Trying rule lists what it
    would copy, from its `route.kind` audit."""
    rid, state = e(rs['id']), rs.get('state', 'Trying')
    hidden = f'<input type="hidden" name="revision" value="{rs.get("revision", 1)}">'
    def control(action, title, primary=False):
        cls = ' class="btn-primary"' if primary else ''
        return (f'<form method="post" action="/_hmc/routing/rulesets/{rid}/{action}">{hidden}'
                f'<button{cls} type="submit">{e(title)}</button></form>')
    actions = ''
    if state == 'Trying':
        actions += control('start', t("rt.w.start_copy"), True)
    if state == 'Stopped':
        actions += control('resume', t("rt.w.start_copy"))
    else:
        actions += control('stop', t("rt.stop"))
    backfill = rs.get('backfill')
    if state == 'Live' and not (backfill and backfill['state'] in ('queued', 'running')):
        actions += control('backfill', t("rt.backfill"))
    would = ''
    if state == 'Trying':
        rows = ''.join(f'<li class="hmc-row"><span>{e(r.get("label") or r.get("filename") or t("rt.item"))}</span> '
                       f'<a href="{e(_open_href(r["uri"]))}">{e(t("attn.open_btn"))}</a></li>' for r in rs.get('preview', []))
        would = (f'<h4>{e(t("rt.kind_would", n=int(rs.get("would", 0))))}</h4>'
                 + (f'<ul class="hmc-list">{rows}</ul>' if rows else f'<p class="hmc-muted">{e(t("rt.kind_none"))}</p>'))
    return (f'<section class="hmc-ruleset hmc-kindrule">'
            f'<p>{e(t("rt.kind_source"))} <b>{e(rs["source"])}</b> · {e(t("rt.kind_kind"))} <b>{e(rs["kind"])}</b>'
            f' · {e(t("rt.kind_target"))} <b>{e(rs["target"])}</b> · <b>{e(rstate_say(state))}</b></p>'
            f'<p class="hmc-muted">{e(t("rt.kind_set_in", app=rs["source"]))}</p>'
            f'{would}{_backfill_html(backfill, rs)}<div class="hmc-actions">{actions}</div></section>')


def label_page(user, rs: dict, sample: list[dict], item: dict | None, seen: dict | None, minimum: int) -> str:
    """One unanswered sample item at a time, a picture when its app gives one, two buttons.
    A plain POST form each, so it works without JavaScript; answered items stay changeable."""
    rid = e(rs["id"])
    answered = [s for s in sample if s["belongs"] is not None]
    w = wording_say(rs)
    yes, no = w["yes"], w["no"]
    def answer(uri, belongs, title, primary=False):
        cls = ' class="btn-primary"' if primary else ''
        return (f'<form method="post" action="/_hmc/routing/rulesets/{rid}/label">'
                f'<input type="hidden" name="uri" value="{e(uri)}"><input type="hidden" name="belongs" '
                f'value="{1 if belongs else 0}"><button{cls} type="submit">{e(title)}</button></form>')
    count = f'<span class="num">{len(answered)} / {len(sample)}</span>'
    head = f'<p>{th("rt.ask_head", ask=e(w["ask"]), n=count, minimum=minimum)}</p>'
    if item:
        label = (seen or {}).get("label") or item.get("label") or t("rt.item")
        pic = (f'<img class="hmc-label__img" src="{e(seen["thumb"])}" alt="{e(label)}">'
               if seen and seen.get("thumb") else f'<p class="hmc-muted">{e(t("rt.no_picture"))}</p>')
        body = (f'<section class="card hmc-label">{pic}<p>{e(label)} '
                f'<a href="{e(_open_href(item["uri"]))}" target="_blank" rel="noopener">{e(t("attn.open_btn"))}</a></p>'
                f'<div class="hmc-actions">{answer(item["uri"], True, yes, True)}{answer(item["uri"], False, no)}</div>'
                '</section>')
    else:
        body = (f'<p>{e(t("rt.all_answered"))}</p>' if sample else
                f'<p class="hmc-muted">{e(t("rt.no_sample"))}</p>')
    rows = "".join(
        f'<li class="hmc-row"><span>{e(s.get("label") or t("rt.item"))}</span> <b>{e(yes if s["belongs"] else no)}</b> '
        f'{answer(s["uri"], not s["belongs"], t("fm.change"))}</li>' for s in answered)
    done = (f'<details><summary>{e(t("rt.answered"))} <span class="num">{len(answered)}</span></summary>'
            f'<ul class="hmc-list">{rows}</ul></details>') if answered else ''
    return layout(t("rt.label_title", name=rs["label"]), head + body + done, user, back=panel_path("routing-rule-" + rid))


# A copy rule's states (routing's words, kept for the API and the menu): rr.state.*.
RULE_STATES = ("Live", "Trying", "Stopped")


def rstate_say(state: str) -> str:
    return t(f"rt.state.{state.lower()}") if state in RULE_STATES else state


def progress_say(progress: str) -> str:
    """routing.readiness_progress in the request's language; a percentage as it is."""
    return {"Not measured": t("rt.not_measured"), "Check again": t("rt.check_again")}.get(progress, progress)


def wording_say(rs: dict) -> dict:
    """routing.wording in the request's language: the words a rule's controls use. A label rule
    says labelling, since nothing is copied. routing.wording keeps its English for the menu."""
    hint = rs.get("hint") or ""
    if routing.is_label_rule(rs):
        return {"start": t("rt.w.start_label"), "would": t("rt.w.would_label"), "doing": t("rt.w.doing_label"),
                "goes": t("rt.w.goes_label", hint=hint).rstrip(),
                "yes": hint.capitalize() if hint else t("rt.w.yes"), "no": t("rt.w.not", hint=hint or t("rt.w.it")),
                "ask": t("rt.w.ask_label", source=rs["source"], hint=hint or t("rt.w.it"))}
    return {"start": t("rt.w.start_copy"), "would": t("rt.w.would_copy"), "doing": t("rt.w.doing_copy"),
            "goes": t("rt.w.goes", target=rs["target"]), "yes": t("rt.w.belongs", target=rs["target"]),
            "no": t("rt.w.does_not"), "ask": t("rt.w.ask", source=rs["source"], target=rs["target"])}


def _upload_when(conds: dict) -> str:
    parts = [conds.get("mime"), conds.get("filename") and t("rt.when_name", v=conds["filename"]),
             conds.get("camera") and t("rt.when_camera", v=conds["camera"]),
             conds.get("sender") and t("rt.when_from", v=conds["sender"])]
    return " · ".join(p for p in parts if p) or t("rt.any_upload")


def routing_page(user, wf: list[dict], rulesets: list[dict], sources: list[str], targets: list[str],
                 ingest_apps: list[dict], limits: str, flash: str = "",
                 wf_typed: list[dict] | None = None, wf_error: str = "", rs_typed: dict | None = None,
                 rs_error: str = "", rd_typed: str = "", rd_error: str = "",
                 limits_error: bool = False, undo_results=None, panel: str = "") -> str:
    """HMC#516 (docs/architecture.md): one board, From → Rule → To, and each rule's own page
    (`panel_path`). `panel` is the panel id of the page asked for: that page, None for an id no rule
    has. Every element is a step of one of four journeys (hmkit blocks/ui.md)."""
    links: list[dict] = []
    node = lambda nid, name, sub="", accept="", extra="": (
        f'<div class="rb-node" data-node="{e(nid)}"' + (f' data-accept="{e(accept)}"' if accept else "") + '>'
        f'<span class="rb-name">{name}</span>' + (f'<span class="rb-sub">{sub}</span>' if sub else "") + extra
        + (f'<button type="button" class="rb-knob" aria-label="{e(t("rt.link", name=nid.split(":", 1)[1]))}"></button>' if accept else "")
        + '</div>')

    # From: the apps whose documents a copy rule reads. Uploads have no row (
    # "misleading"): an upload rule's own line says what it takes.
    froms = [node(f"s:{a}", e(a), e(t("rt.documents")), accept="r:") for a in sources]

    # Rule: upload rules, then copy rules.
    rows = wf_typed if wf_typed is not None else [{**w, "targets": _targets_text(w["targets"])} for w in wf]
    rows = rows + [{"label": "", "mime": "", "filename": "", "camera": "", "sender": "", "targets": "", "enabled": 1}]
    rules = []
    pan: dict[str, tuple[str, str]] = {}      # panel id -> (title, body): a page each
    typed_new = rs_typed if rs_typed and not any(r["id"] == rs_typed.get("id") for r in rulesets) else None
    rs_err = f'<p class="hmc-error" role="alert">{e(rs_error)}</p>' if rs_error else ""
    for i, w in enumerate(rows[:-1]):
        nid = f"w:{i}"
        picks = [tg.split(":", 1)[0].strip() for tg in (w.get("targets") or "").split(",") if tg.strip()]
        for app in picks:
            links.append({"from": nid, "to": f"a:{app}", "tone": "person" if w.get("enabled") else "off"})
        off = "" if w.get("enabled") else f' <span class="hmc-muted">{e(t("mdl.w.off"))}</span>'
        name = w.get("label") or t("rt.rule_n", n=i + 1)
        rules.append(node(nid, f'<a href="{panel_path(f"routing-upload-{i}")}">{e(name)}</a>{off}',
                          e(_upload_when(w)), accept="a:", extra=f'<span class="rb-to">{e(t("rt.to", apps=", ".join(picks)))}</span>'))
        pan[f"routing-upload-{i}"] = (name, _workflow_form(rows, i, wf_error))
    pan["routing-upload-new"] = (t("rt.add_upload"), _workflow_form(rows, len(rows) - 1))
    tone = {"Live": "person", "Trying": "trying", "Stopped": "off"}
    for r in rulesets:
        nid, st = f"r:{r['id']}", r.get("state", "Trying")
        links.append({"from": f"s:{r['source']}", "to": nid, "tone": tone.get(st, "trying")})
        links.append({"from": nid, "to": f"a:{r['target']}", "tone": tone.get(st, "trying")})
        light = {"Live": "ok", "Trying": "warn", "Stopped": "off"}.get(st, "warn")
        kinded = routing.is_kind_rule(r)
        # A kind rule's row names the kind only: its wire already says where it goes.
        shown = r["kind"].capitalize() if kinded else r["label"]
        rules.append(node(nid, f'<a href="{e(panel_path("routing-rule-" + r["id"]))}">{e(shown)}</a>',
                          f'<span class="rb-light" data-tone="{light}">{e(rstate_say(st))}</span> '
                          + ('' if kinded else e(progress_say(r.get("progress") or routing.readiness_progress(r)))),
                          accept="" if kinded else "a:",       # a kind rule is linked in its source app, never on this board
                          extra=f'<span class="rb-to">{e(t("rt.from_to", source=r["source"], target=r["target"]))}</span>'))
        typed = rs_typed if rs_typed and rs_typed.get("id") == r["id"] else None
        undo = (f'<form method="post" action="/_hmc/routing/rulesets/{e(r["id"])}/undo" class="rb-undo">'
                f'<label>{e(t("rt.type_undo"))} <input name="confirm" required autocomplete="off"></label>'
                f'<button class="btn-danger" type="submit">{e(t("rt.undo_copies"))}</button></form>')
        if kinded:
            pan[f"routing-rule-{r['id']}"] = (r["label"], _kind_card(r) + fold(e(t("rt.undo")), undo))
            continue
        failed = r.get("job") and r["job"]["state"] == "failed" and r["job"]["payload"]["revision"] == r.get("revision")
        pan[f"routing-rule-{r['id']}"] = (
            r["label"], _rule_card(r) + (f'<p class="hmc-error">{e(r["job"]["error"])}</p>' if failed else "")
            + fold(e(t("fm.change")), (rs_err if typed else "") + _ruleset_form(r, sources, targets, typed),
                   open_=bool(typed))
            + fold(e(t("rt.undo")), undo))
    if sources:
        pan["routing-rule-new"] = (t("rt.add_copy"), (rs_err if typed_new else "")
                                   + _ruleset_form(None, sources, targets, typed_new))
    adds = (f'<p class="rb-add"><a class="btn" href="{panel_path("routing-upload-new")}">{e(t("rt.add_upload"))}</a>'
            + (f' <a class="btn" href="{panel_path("routing-rule-new")}">{e(t("rt.add_copy"))}</a>' if sources else "")
            + f' <a class="btn" href="/_hmc/admin/tasks/check">{e(t("task.kind.check"))}</a></p>')

    # To: the apps that take files, and what they take.
    tos = [node(f"a:{a['app']}", e(a["app"]), e(", ".join(a["accepts"]) or t("rt.any_type"))) for a in ingest_apps]

    import json as _json
    no_takers = f"<p class=hmc-muted>{e(t('rt.no_files'))}</p>"
    board = (f'<section class="rb" id="board" data-board data-action="/_hmc/routing/link" data-filter="{e(t("rt.filter"))}" '
             f'data-links="{e(_json.dumps(links))}"><svg class="rb-wires" aria-hidden="true"></svg>'
             f'<div class="rb-col"><h2>{e(t("rt.col_from"))}</h2>{"".join(froms)}</div>'
             f'<div class="rb-col"><h2>{e(t("rt.col_rule"))}</h2>{"".join(rules) or chr(10)}{adds}</div>'
             f'<div class="rb-col"><h2>{e(t("rt.col_to"))}</h2>{"".join(tos) or no_takers}</div>'
             '</section>')
    undo_report = '' if undo_results is None else '<ul>' + ''.join(
        f'<li>{e(t("task.receipt", n=r["receipt"]))}: {e(r["result"])} (HTTP {r["status"]})</li>' for r in undo_results) + '</ul>'

    # Below: the limits, and a failed measurement's import. Pending uploads and Event feeds went
    #: no journey on this page acts on either.
    below = ""
    below += limits
    failures = [r for r in rulesets if r.get('job') and r['job']['state'] == 'failed'
                and r['job']['payload']['revision'] == r.get('revision') and r.get('state') == 'Trying']
    if failures or rd_error:
        rd_err = f'<p class="hmc-error" role="alert">{e(rd_error)}</p>' if rd_error else ""
        below += fold(e(t("rt.fallback")), rd_err
                      + f'<p>{e(t("rt.record_hint"))}</p>'
                      '<form method="post" action="/_hmc/routing/readiness" enctype="multipart/form-data">'
                      f'<div class="field"><label for="rd-json">{e(t("rt.record"))}</label><textarea id="rd-json" name="record" rows="5" '
                      f'spellcheck="false">{e(rd_typed)}</textarea></div>'
                      f'<div class="field"><label for="rd-file">{e(t("rt.or_file"))}</label><input id="rd-file" type="file" '
                      'name="file" accept="application/json,.json"></div>'
                      f'<button class="btn-primary" type="submit">{e(t("rt.import"))}</button></form>', open_=bool(rd_error))
    if panel:
        # a rule's page: its form or card, Back to the board; a failed action's error, and an undo's
        # receipts, sit on the page of the rule they came from
        if panel not in pan:
            return None
        title, inner = pan[panel]
        return layout(title, (rs_err if not rs_typed else "") + undo_report + f'<div class="rb-page">{inner}</div>',
                      user, flash=flash, here="routing", back="/_hmc/routing")
    body = (rs_err if not rs_typed else "") + undo_report + board + below
    return layout(t("settings.routing"), body, user, flash=flash, here="routing", back="/_hmc/settings", board=True,
                  views=routing_views(user, "rules"))


# --- Files (HMC#33, docs/architecture.md) -------------------------------------------------------


def _files_href(root: str, path: str = "") -> str:
    from urllib.parse import urlencode
    return "/_hmc/files?" + urlencode({"root": root, **({"path": path} if path else {})})


def files_page(user, roots: list[dict], listing: dict | None, error: str = "", flash: str = "") -> str:
    """Files: the roots, or one folder of one root with its entries and the forms that act on them."""
    import time as _t
    from urllib.parse import urlencode
    err = f'<p class="hmc-error" role="alert">{e(error)}</p>' if error else ""
    if listing is None:
        items = "".join(f'<li><a href="{e(_files_href(r["name"]))}">{e(r["name"])}</a> '
                        f'<span class="hmc-hint"><code>{e(r["path"])}</code></span></li>' for r in roots)
        body = f'<ul class="hmc-breaks">{items}</ul>' if roots else f'<p class="hmc-muted">{e(t("fm.no_roots"))}</p>'
        return layout(t("sys.files"), err + body, user, flash=flash, here="system", back="/_hmc/system")
    root, path = listing["root"], listing["path"]
    crumbs = [f'<a href="/_hmc/files">{e(t("settings.files"))}</a>', f'<a href="{e(_files_href(root))}">{e(root)}</a>']
    acc = []
    for seg in [x for x in path.split("/") if x]:
        acc.append(seg)
        crumbs.append(f'<a href="{e(_files_href(root, "/".join(acc)))}">{e(seg)}</a>')
    head = (f'<p class="hmc-crumbs">{" / ".join(crumbs)}</p>'
            f'<p class="hmc-hint hmc-breaks" data-status><code>{e(listing["host_path"])}</code>'
            f'{" " + th("fm.readonly", False).replace(chr(39), "&#39;") if listing["readonly"] else ""}</p>')
    hidden = (f'<input type="hidden" name="root" value="{e(root)}">'
              f'<input type="hidden" name="path" value="{e(path)}">')

    def form(action: str, inner: str, label: str, cls: str = "btn", target: str = "", multipart: bool = False) -> str:
        enc = ' enctype="multipart/form-data"' if multipart else ""
        tg = f'<input type="hidden" name="target" value="{e(target)}">' if target else ""
        return (f'<form method="post" action="/_hmc/files"{enc} class="hmc-inline">{hidden}{tg}'
                f'<input type="hidden" name="action" value="{action}">{inner}'
                f'<button type="submit" class="{cls}">{e(label)}</button></form>')
    add = ""
    if not listing["readonly"]:
        add = fold(e(t("fm.add")), form("upload", '<input type="file" name="file" multiple required> '
                                        f'<label><input type="checkbox" name="overwrite" value="1"> {e(t("fm.replace"))}</label> ',
                                        t("fm.upload"), multipart=True)
                   + "<br>" + form("mkdir", f'<input name="name" placeholder="{e(t("fm.folder_ph"))}" required '
                                   'autocomplete="off" autocapitalize="off" spellcheck="false"> ', t("fm.mkdir")))
    rows = []
    for x in listing["entries"]:
        full = "/".join(p for p in (path, x["name"]) if p)
        if x["type"] == "dir":
            name = f'<a href="{e(_files_href(root, full))}">{e(x["name"])}/</a>'
        elif x["type"] == "file":
            name = (f'<a href="/_hmc/files/download?{e(urlencode({"root": root, "path": full}))}" '
                    f'download>{e(x["name"])}</a>')
        elif x["type"] == "link":
            name = f'{e(x["name"])} <span class="hmc-hint">&rarr; {e(x.get("target", ""))}</span>'
        else:
            name = e(x["name"])
        size = "" if x["type"] == "dir" else _size(x["size"]) + " · "
        when = _t.strftime("%Y-%m-%d %H:%M", _t.localtime(x["mtime"]))
        meta = (f'<br><span class="hmc-hint">{e(size)}<code>{e(x["mode"])}</code> · {e(x["owner"])} '
                f'{x["uid"]}:{x["gid"]} · {e(when)}</span>')
        acts = ""
        if not listing["readonly"]:
            inp = 'autocomplete="off" autocapitalize="off" spellcheck="false"'
            acts = (form("rename", f'<input name="to" value="{e(full)}" aria-label="{e(t("fm.new_path"))}" {inp}> ',
                         t("fm.rename"), target=x["name"])
                    + (form("chmod", f'<input name="mode" value="{e(x["mode"][1:])}" aria-label="{e(t("fm.mode"))}" '
                                     f'inputmode="numeric" {inp}> ', t("fm.mode"), target=x["name"])
                       if x["type"] in ("file", "dir") else "")
                    + form("chown", f'<input name="uid" value="{x["uid"]}" aria-label="uid" inputmode="numeric" '
                                    f'{inp}><input name="gid" value="{x["gid"]}" aria-label="gid" '
                                    f'inputmode="numeric" {inp}> ', t("fm.owner"), target=x["name"])
                    + form("delete", "", t("bk.delete"), cls="btn-danger", target=x["name"]))
            acts = f'<details><summary>{e(t("fm.change"))}</summary><div class="hmc-files-acts">{acts}</div></details>'
        rows.append(f'<tr><td class="hmc-wrap">{name}{meta}{acts}</td></tr>')
    table = (f'<div class="hmc-scroll"><table class="hmc-files"><tbody>{"".join(rows)}</tbody></table></div>'
             if rows else f'<p class="hmc-muted">{e(t("fm.empty"))}</p>')
    more = (f'<p class="hmc-hint" data-status>{e(t("fm.first_n", n=len(rows)))}</p>' if listing["truncated"] else "")
    note = f'<p class="hmc-hint">{th("fm.note", False)}</p>'
    return layout(t("sys.files"), err + head + add + table + more + note, user, flash=flash, here="system",
                  back="/_hmc/system")
