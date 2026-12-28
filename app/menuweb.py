"""HMC's own Settings and System pages, drawn from the hm-menu/1 tree `menu.py` builds (HMC#616).

One structure: the tree the native clients and the menu search read is the page's order, its
`section` captions the page's groups, its ids the nodes' paths. One renderer: a node whose web
body is richer than its kind (the Models grid, the Routing board's row, API tokens) is drawn by
the fold the caller registers under its id; a `link` node with nothing registered is a row to its
page. A node the web draws inside another node's fold is registered as "" and its fold inside
carries its id (`tagged`), so the page and the tree still name the same nodes.

A node is a page (hmkit blocks/settings.md): `/_hmc/<node id>` draws the registered fold as a
page, its summary the title and its body the content, and the section page (`/_hmc/settings`,
`/_hmc/system`) is a list of rows, one per node, each a link to its page. A fold inside a node's
fold that is a node of its own is a row there, to its own page, or open there under its heading
(`block`, when a row would only be one more tap); a fold with `data-page` is a
page below its node (`/_hmc/<node id>/<data-page>`) that the node's own content links to; any
other fold expands a detail in place and stays one.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from html import escape as e, unescape

from . import pages

# A node drawn as part of a sibling's page, where that page may have no block for it: the host policy
# passphrase beside the recovery code, Automatic updates inside Updates and the exception scan schedule.
# Its path answers with the sibling's page.
WITHIN = {"system/policy-passphrase": "system/recovery", "system/updates-auto": "system/updates",
          "system/exceptions-schedule": "system/exceptions"}

# The nodes whose forms post to an address that is not their own (HMC#734): the answer to a POST
# draws these pages only. `/_hmc/<node id>` needs no line. test_menu_pages holds every form to it.
POSTS = {
    "/_hmc/system/backup": ("system/offsite",),
    "/_hmc/admin/hmc": ("system/version",),
    "/_hmc/admin/settings": ("system/operations",),
    "/_hmc/admin/cloudflare": ("system/cloudflare",),
    "/_hmc/admin/policy": ("system/policy",),
    "/_hmc/admin/policy/passphrase": ("system/recovery",),
    "/_hmc/admin/tasks": ("system/loadtests",),
    "/_hmc/admin/recovery": ("system/recovery",),
    "/_hmc/admin/api-tokens": ("system/tokens",),
    "/_hmc/admin/tvs": ("system/tvs",),
    "/_hmc/admin/location": ("settings/household",),
    "/_hmc/admin/refs": ("settings/household", "settings/ai-tokens"),
    "/_hmc/admin/ai-tokens": ("settings/ai-tokens",),
    "/_hmc/admin/models": ("settings/models",),
    "/_hmc/admin/sizing": ("settings/models",),
    "/_hmc/admin/alarms": ("settings/alarms",),
    "/_hmc/admin/push": ("settings/alarms",),
}


@dataclass
class Section:
    """A node's page, drawn only when it is shown (HMC#734). `state` gives the row its answer
    without the page, for one whose page is slow; None takes the page's own summary."""
    title: str                              # html
    draw: Callable[[], str]
    state: Callable[[], str] | None = None  # html

    def row(self) -> str:
        return self.draw() if self.state is None else pages.fold(self.title, "", sub=self.state())


@dataclass
class Inside:
    """A node drawn inside another registered node's page."""
    node: str


class Redirect(Exception):
    """A saved POST (or a node that is only a link) answers with a redirect: web.py turns it into
    a 303 to `url`, carrying `flash` as the next page's message."""

    def __init__(self, url: str, flash: str = ""):
        super().__init__(url)
        self.url, self.flash = url, flash


def path(ident: str) -> str:
    """The node's page: one node, one path, built from its id."""
    return f"/_hmc/{ident}"


def link_row(href: str, title: str, sub: str = "", node: str = "", anchor: str = "") -> str:
    """A row that opens another page (the kit's `a.foldlink`). `sub` is escaped HTML for the row's
    answer."""
    data = f' data-node="{e(node)}"' if node else ""
    data += f' id="{e(anchor)}"' if anchor else ""
    sub_html = f'<span class="fold-sub">{sub}</span>' if sub else ""
    return f'<a class="foldsec foldlink"{data} href="{e(href)}">{e(title)}{sub_html}</a>'


_FIRST = re.compile(r"(<(?:details|a)\b)([^>]*\bclass=\"foldsec[^>]*)>")


def tagged(html: str, node: str) -> str:
    """The first fold of `html`, inside any wrapper, named by `node` (data-node, and the anchor a
    `link` node's href names) unless it names a node already."""
    m = _FIRST.search(html)
    if not m or "data-node=" in m[2]:
        return html
    extra = f' data-node="{e(node)}"' + ("" if re.search(r'\bid="', m[2]) else f' id="{e(pages.menu_anchor(node))}"')
    return html[:m.start()] + m[1] + m[2] + extra + ">" + html[m.end():]


def block(html: str, node: str) -> str:
    """The one fold of `html` open on the page that holds it, under its heading. The node's own
    address answers with that page, so an old link still lands on it."""
    if not html:
        return ""
    start, end, _ = spans(html)[0]
    _, summary, inner = parts(html[start:end])
    name = _ANSWER.split(summary)[0]
    return (html[:start] + f'<section class="hmc-block" data-node="{e(node)}" id="{e(pages.menu_anchor(node))}">'
            f'<h2>{name}</h2>{inner}</section>' + html[end:])


# --- reading the registered folds ---------------------------------------------------------------

_TOKEN = re.compile(r"<details\b([^>]*)>|</details>")
_SUMMARY = re.compile(r"<summary\b[^>]*>(.*?)</summary>", re.S)
_ANSWER = re.compile(r'<span class="fold-(?:sub|n)\b')
_BODY = '<div class="fold-body">'
_BLOCK = re.compile(r'<section class="hmc-block" data-node="([^"]*)"')


def spans(html: str) -> list:
    """The top-level <details> of `html` as (start, end, attributes): a fold holds folds, so the
    nesting is counted, not matched."""
    out, depth, start, attrs = [], 0, 0, ""
    for m in _TOKEN.finditer(html):
        if m[0] == "</details>":
            depth -= 1
            if depth == 0:
                out.append((start, m.end(), attrs))
        else:
            if depth == 0:
                start, attrs = m.start(), m[1]
            depth += 1
    return out


def _attr(name: str, attrs: str) -> str:
    m = re.search(rf'\b{name}="([^"]*)"', attrs)
    return unescape(m[1]) if m else ""


def _is_open(attrs: str) -> bool:
    return "open" in re.sub(r'="[^"]*"', "", attrs).split()


def parts(fold: str) -> tuple:
    """(attributes, summary html, body html) of one `<details>` fold the way pages.fold writes it."""
    head = re.match(r"<details\b([^>]*)>", fold)
    inner = fold[head.end():-len("</details>")]
    s = _SUMMARY.match(inner)
    rest = (inner[s.end():] if s else inner).strip()
    if rest.startswith(_BODY) and rest.endswith("</div>"):
        rest = rest[len(_BODY):-len("</div>")]
    return head[1], (s[1] if s else ""), rest


def body(html: str) -> str:
    """The content of the one fold in `html`, inside any wrapper: a page's body without the page."""
    start, end, _ = spans(html)[0]
    return parts(html[start:end])[2]


def _plain(html: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", "", _ANSWER.split(html)[0]))).strip()


@dataclass
class Unit:
    """One page: a node's, or a `data-page` fold's below it."""
    id: str
    title: str                 # plain text, the page's heading
    summary: str = ""          # html: the title and its answer, the row's text
    body: str = ""             # html: the page's content, nested nodes already rows
    parent: str | None = None  # the page Back goes to; None is the section's page
    open: bool = False         # the fold, and every fold above it, was drawn open
    row: str = ""              # a node that is only a link: its row
    href: str = ""             # and where it goes


def row_of(u: Unit) -> str:
    """The node's row on its parent's page: its summary, its answer, an arrow."""
    if u.row:
        return u.row
    return (f'<a class="foldsec foldlink" data-node="{e(u.id)}" id="{e(pages.menu_anchor(u.id))}" '
            f'href="{e(path(u.id))}">{u.summary}</a>')


def units(nodes: list, web: dict) -> tuple:
    """(every page by id, the section page's order). The registry `web` is the one source: a node's
    page is the fold registered under its id, or the fold carrying its id inside another's."""
    ids = {n["id"]: n for n in nodes}
    out: dict = {}
    top: list = []

    def make(ident: str, fold: str, parent, chain: bool) -> Unit:
        attrs, summary, body = parts(fold)
        u = Unit(ident, _plain(summary), summary, parent=parent, open=chain and _is_open(attrs))
        out[ident] = u
        u.body = draw(body, ident, u.open)
        for held in _BLOCK.findall(u.body):
            out.setdefault(unescape(held), u)
        return u

    def draw(html: str, here: str, chain: bool) -> str:
        """`html` with each nested node a row and each `data-page` fold taken out for its own page."""
        parts_out, pos = [], 0
        for s, t, attrs in spans(html):
            parts_out.append(html[pos:s])
            pos = t
            frag = html[s:t]
            node, page = _attr("data-node", attrs), _attr("data-page", attrs)
            if node and node != here and node in ids and node not in out:
                parts_out.append(row_of(make(node, frag, here, chain)))
            elif page:
                make(f"{here}/{page}", frag, here, True)
            else:
                head = re.match(r"<details\b[^>]*>", frag)
                inner = frag[head.end():-len("</details>")]
                parts_out.append(head[0] + draw(inner, here, chain and _is_open(attrs)) + "</details>")
        parts_out.append(html[pos:])
        return "".join(parts_out)

    for n in nodes:
        ident = n["id"]
        if ident in out:                                    # already a page inside its container's
            continue
        html = web.get(ident)
        title = pages.menu_text(n.get("title")) or ident
        if html is None and n.get("kind") == "link":
            out[ident] = Unit(ident, title, href=n["href"], row=link_row(n["href"], title, node=ident))
        elif html:
            html = tagged(html, ident)
            found = spans(html)
            if not found:                                   # a row to a page elsewhere (Routing, Diagnostics)
                m = re.search(r'href="([^"]*)"', html)
                out[ident] = Unit(ident, title, href=unescape(m[1]) if m else "", row=html)
            elif len(found) == 1 and not re.sub(r"</?div\b[^>]*>", "", html[:found[0][0]] + html[found[0][1]:]).strip():
                make(ident, html[found[0][0]:found[0][1]], None, True)
            else:                                           # several folds make one page (Household)
                u = Unit(ident, title, e(title), open=any(_is_open(a) for _, _, a in found))
                out[ident] = u
                u.body = draw(html, ident, True)
        if ident in out:
            top.append(ident)
    for alias, home in WITHIN.items():
        if alias in ids and alias not in out and home in out:
            out[alias] = out[home]
    return out, top


# --- the pages ----------------------------------------------------------------------------------

def rows(pg: dict, top: list, nodes: list) -> str:
    """The section page: one row per node, consecutive nodes with one caption are one group (a card)."""
    caption_of = {n["id"]: pages.menu_text(n.get("section")) if n.get("section") else None for n in nodes}
    out, run, caption = [], [], None

    def flush():
        if run:
            out.append(pages.group(caption, "".join(run)) if caption else "".join(run))
    for ident in top:
        cap = caption_of[ident]
        if cap != caption:
            flush()
            run, caption = [], cap
        run.append(row_of(pg[ident]))
    flush()
    return "".join(out)


def menu_folds(nodes: list, web: dict) -> str:
    return rows(*units(nodes, web), nodes)


def home(node: str, web: dict) -> str | None:
    """The registered page `node` is on: its own, its container's, or for a page below a node
    (`settings/models/<page>`) that node's."""
    while node:
        node = WITHIN.get(node, node)
        got = web.get(node)
        if isinstance(got, Inside):
            node = got.node
        elif got:
            return node
        else:
            node = node.rpartition("/")[0]
    return None


def homes(posted: str, web: dict) -> set:
    """The registered pages a POST to `posted` may answer with; every one for an address nobody named."""
    at = posted
    while at and at not in POSTS:
        at = at.rpartition("/")[0]
    found = {home(n, web) for n in (POSTS[at] if at else [posted.removeprefix("/_hmc/")])} - {None}
    return found or {k for k, v in web.items() if isinstance(v, Section)}


def drawn(web: dict, which) -> dict:
    """The registry as html for `units`: the pages in `which` drawn, any other section left out."""
    return {k: (_draw(k, v) if k in which else "") if isinstance(v, Section) else
            "" if isinstance(v, Inside) else v for k, v in web.items()}


def _draw(ident: str, section: Section) -> str:
    return section.draw()


def answer(section: str, user, nodes: list, web: dict, node: str | None = None, plain: bool = False,
           flash: str = "", error: str = "") -> str | None:
    """The page for a request on Settings or System: `node` is the page asked for (None: the
    section's own, a list of rows; None back: no such node). After a POST the node is the one that
    answers it (`target`): a refusal is its page with the error and what was typed, a save (`plain`)
    a redirect to it with the flash, so the person stays where they acted. Only the pages the
    answer needs are drawn; the list draws rows."""
    pg: dict = {}
    if node is None and pages.METHOD.get() == "POST":
        pg, _ = units(nodes, drawn(web, homes(pages.PATH.get(), web)))
        node = target(pg, pages.PATH.get(), plain)
        if plain and flash:
            raise Redirect(path(node) if node else f"/_hmc/{section}", flash)
    elif node:
        pg, _ = units(nodes, drawn(web, {home(node, web)}))
    if node:
        u = pg.get(node)
        if u is None:
            return None
        if u.href:
            raise Redirect(u.href)
        return pages.node_page(user, section, u.title, u.body, back_of(pg, u, section), flash, error)
    draw = pages.settings_page if section == "settings" else pages.system_page
    listed = {k: v.row() if isinstance(v, Section) else "" if isinstance(v, Inside) else v for k, v in web.items()}
    return draw(user, menu_folds(nodes, listed), flash=flash, error=error)


def _alert(u: Unit) -> bool:
    return 'role="alert"' in u.body


def _actions(u: Unit) -> list:
    return [unescape(a) for a in re.findall(r'\b(?:form)?action="([^"]*)"', u.body)]


def _near(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a.split("/"), b.split("/")):
        if x != y:
            break
        n += 1
    return n


def _depth(pg: dict, u: Unit) -> int:
    n = 0
    while u.parent:
        u, n = pg[u.parent], n + 1
    return n


def target(pg: dict, posted: str, plain: bool) -> str | None:
    """The page a POST acted on, read from the pages it would redraw: the page whose form posts to
    the request's path, else (a refusal, or something shown once such as a new token) the open page
    holding the error. `plain` is a bare save: a path that several unrelated pages post to has no
    page of its own and the answer is on the section's. A path no form names still belongs to the page whose forms
    share its first three segments (a removed row's form is gone from the redraw)."""
    ranked, seen = [], set()
    for u in pg.values():
        if id(u) in seen or u.row:
            continue
        seen.add(id(u))
        acts = _actions(u)
        ranked.append((u, posted in acts, max((_near(posted, a) for a in acts), default=0),
                       u.open and _alert(u), u.open, _depth(pg, u)))
    exact = [r for r in ranked if r[1]]
    if len(exact) == 1 or (exact and not plain):
        return max(exact, key=lambda r: (r[3], r[4], r[5]))[0].id
    if exact:                       # several pages post here (every model's price form): their node
        owners = {r[0].parent for r in exact}
        return owners.pop() if len(owners) == 1 else None
    shown = [r for r in ranked if r[4]]
    if shown and not plain:
        return max(shown, key=lambda r: (r[3], r[5]))[0].id
    near = sorted((r for r in ranked if r[2] >= 3), key=lambda r: -r[2])
    return near[0][0].id if near and (len(near) == 1 or near[0][2] > near[1][2]) else None


def back_of(pg: dict, u: Unit, section: str) -> str:
    return path(u.parent) if u.parent else f"/_hmc/{section}"
