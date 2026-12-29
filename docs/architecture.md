# HMC architecture

Served to agents as the MCP resource `hmc://architecture`. The first part is what an agent
operating HMC needs; the design follows.

## What HMC is

HMC runs a household's self-hosted apps on one or more hosts. It is the only control plane: a
person works in its web UI or the phone app, a machine through its ops API, an agent through
its MCP server. All three reach the same operations, and every change is in the audit log.

- **HMC** (this server) decides. It holds every app's manifest, Secrets, settings and history.
- **hmc-agent** acts. A root service on each host with a fixed list of verbs (status, deploy,
  restart, logs, snapshot and so on). HMC asks it; nothing else does.
- **Apps** are Podman pods. Each app authenticates every route itself; HMC signs people in and
  hands apps a token. An app declares its settings, health path and keys in a document HMC reads.

## How an operation runs

1. A call starts an operation (`update_app`, `restart_app`, `check_app`) and returns its id.
2. One operation per app at a time; a second is refused until the first ends.
3. Poll `get_operation` until its state is final.
4. Update takes a snapshot first. A pod that does not start by its deadline is rolled back
   automatically. A pod that starts but fails health raises an alarm and is **not** rolled back:
   the new image may have migrated data. The snapshot is kept for a restore an administrator chooses; it is not applied.
   An app that does not answer cannot snapshot; the operator may then update without one
   (`"unsaved": true`), so a broken release can still be replaced.

## What an agent may and may not do

- The token's scopes decide the tools listed: `apps.read`, `apps.update`, `apps.restart`,
  `host.read`, `audit.read`.
- Not tools: stop, uninstall, reinstall, rollback, move, host reboot or shutdown, Secrets,
  manifest and limit writes. They need the operator's confirmation in HMC. Ask the operator.
- No shell, no host path, no direct file edit. If a task needs one, it is a gap in HMC: report it.

## Reading state

- `list_apps`, `get_app`: image, tag, state, health.
- `available_updates`: newer tags per app. Update to a tag listed there.
- `app_logs`, `app_metrics`, `disk_space`, `host_status`: diagnosis.
- `audit`: who did what, including this agent (its actor is `token:<name>`).

## Context

- **People** use HMC's web pages, the apps mounted under its origin, and the phone apps, whose one
  endpoint is HMC.
- **Apps** (HM apps and third-party products) run as Podman pods under the `hmapps` user, each
  mounted at `/<app>/` on HMC's origin behind Traefik. Each authenticates every route itself.
- **hmc-agent**, a root service on the host, is the only thing that changes the host, through a
  closed list of verbs.
- **Outside**: the container registry, Cloudflare (tunnel and DNS), off-host backup targets
  (Google Drive and others), model providers, Telegram for alarms.

## Building blocks

| Part | Does |
|---|---|
| `app/web.py`, `pages.py` | HTTP surface and server-rendered pages under `/_hmc/` |
| `accounts.py`, `passkeys.py`, `tokens.py`, `oidc.py`, `appsignin.py` | People, sign-in, `hm-access/1` tokens, OIDC for third-party apps, the native apps' hand-off |
| `registry.py`, `catalogue.py`, `declare.py`, `ops.py`, `overrides.py` | The apps HMC knows, the catalogue, their manifests and operations |
| `iconset.py` | App icons in the person's style: both drawings of every app, in `app/static/icon-<style>-<drawing>.svg` |
| `agent.py`, `agent/hmc_agent.py` | The host agent and HMC's client of it |
| `images.py` | What each app's image says of itself (its labels), read from the registry without a pull and kept; an app's page shows kept labels and releases and asks no registry |
| `appstate.py`, `settings.py`, `central.py`, `vault.py` | What each app pulls: settings, people, central refs, sealed secrets |
| `appmenu.py`, `menu.py` | Each app's menu nodes and HMC's own |
| `menuweb.py` | Settings and System on the web, drawn from `menu.py`'s tree: a node is a page at `/_hmc/<node id>` (Back, its content, its children as rows), the section's captions group the rows, each node's richer web fold is registered under its id and drawn only when that page is shown (the list draws rows, and a row never asks another service: it says the last look), a form's answer is the page that draws the form, a fold with no native screen is a `link` node to it |
| `routing.py`, `measure.py`, `jobs.py` | Upload routing, rulesets, Measure and the job worker |
| `inflow.py`, `inflowfiles.py` | The inflow run: throwaway instances (`inflow_apps`, not the registry), its feeders, figures and verdict; its synthetic files. The agent marks an instance's folder and deletes data only where it finds the mark; `load.sample` reads the cgroups |
| `backup.py`, `offsite.py`, `gdrive.py`, `restore.py` | Snapshots, backups, off-host copies, restore |
| `away.py` | Apps a restored HMC knows and the new host does not run: what the operator had set for each, until its install puts it back with its data |
| `attention.py`, `badges.py`, `metrics.py`, `services.py` | The light, app badges, metrics, monitored services, the Loki data source |
| `troubleshoot.py` | Exceptions: caught from Loki, reports through the AI gateway, approve, dismiss, file |
| `edge.py`, `hosttunnel.py`, `webaccess.py`, `cloudflare.py`, `origin.py` | Names, certificates, the tunnel, who may reach an app |
| `autoupdate.py`, `updates.py`, `selfupdate.py` | Automatic and manual updates, HMC's own |
| `sizing.py`, `space.py` | Memory per app from the grade table (`app/sizing-grades.txt`); disk |
| `apitokens.py`, `mcp.py`, `auditlog.py` | The ops API, the MCP server, the audit trail |
| `tasktokens.py`, `syncboard.py`, `profile.py`, `instances.py` | Task tokens for apps working after the person left; phone sync boards; profile facts; a person's instance of a product |
| `lastread.py` | Several apps read at once for a feed that may not wait: a late one gives its last answer, and its call goes on for the next request |
| `widgets.py`, `wallpaper.py`, `devices.py`, `webos.py` | Cards from every app per surface, wallpaper images, screens paired by a code with a `room`-only token, TVs HMC installs HMTv on over developer mode |
| `radio.py` | The alarm on the household's HMRadio, read from and written to the radio over the LAN; HMC keeps only its address |
| `install/` | `hmc-setup` and `hmc-install` for a new host |

## Data and storage

- `HMC_DATA` (`/data/hmc`): `hmc.sqlite`, the Ed25519 signing key (generated at first start, never
  exported, 0600), audit files (`audit/*.jsonl`, append-only), snapshots.
- Central secrets are AES-256-GCM ciphertext in `refs.secret_enc`, keyed by `HMC_SECRETS_KEY` from
  outside the data directory; without it only a fingerprint is kept.
- Each app's data lives under `<root>/data/<app>`, owned by the app's uid; HMC holds its manifest,
  settings, secrets and history, not its data.

## Identity

- Sign-in happens at HMC only. `hm_access` is an Ed25519 JWT, 15 minutes, `Path=/`, HttpOnly,
  Secure, SameSite=Lax, identity only (`sub`) plus the `apps` claim with each app's level.
  `hm_refresh` has `Path=/_hmc/`, so no app ever receives the long-lived credential.
- Each app verifies the token locally with HMC's public key, so HMC being briefly down does not
  stop signed-in people. Disabling a person stops refresh; the worst case is 15 minutes.
- HMC's own token (`sub: "hmc"`) is the governor for an app's menu, backup and feeds;
  `X-HM-Actor` names the person HMC acts for and is never authority.
- Passkeys use the household's apex domain as RP ID, so a host move under it keeps them.
- Forward-auth is used only for a third-party app whose only sign-in is a trusted header, on that
  app's router, with `Cookie` stripped.

## One origin

Every app is served at `/<app>/` on HMC's origin: one installable PWA, one cookie domain, links not
iframes. One origin is one trust domain, so an app is admitted only when contract-check and
mount-check pass: base-path serving, a strict CSP with no inline script, storage keys prefixed
`<app>:`, never clearing the whole origin, a service worker scoped to its base, no unauthenticated
route beyond health, version, contract and static shell. The one frame: a catalogue product that draws
no way back (`frame: true`, Files) opens at `/_hmc/open/<app>`, HMC's bar over a same-origin iframe.

HMC's service worker shows the offline page for a navigation only when HMC's health route does not
answer either: a page slower than the 4 s deadline (one waiting on an app) still arrives.

## Settings and apps

- **An instance** is one HM product installed again under its own name (`catalogue.install_one`
  with `app`). Everything HMC keeps per app is keyed by the instance: data, uid, Secrets, port,
  route, snapshot, backup, access, audit. `apps.product` records the product (NULL: the app is its
  own), read through `catalogue.product_of`; `GET apps` and the scrape snippet carry it as `product`,
  while `job` stays the app name. The display name is `apps.label`, defaulting to the contract's
  name plus a label from the instance name. An app whose own code names its product instead of its
  base path is not instance-clean and fails enroll. An instance name follows `registry.APP_NAME`
  (no `-`), the same rule as every app's. Updates run per instance with the product's tags; the
  update fold's "every instance" (`ops.every`) and the automatic batch take a product's instances
  one after another, the page's app (or the product's own name) first as the canary, and the first
  one not ending `ok` leaves the rest on their image.
- **Routing per person** (`instances`, table `instance_choice`): a rule's `target`, a workflow's
  target, `routing.default_app` and the photo library name an app, read as its product. At send
  time `instances.resolve` picks the person's instance of it among those they reach: the only one,
  else their choice on Account (web card, or the `account/routing` form over
  `GET`/`PUT /_hmc/api/account/routing`), else the one they administer, else the named one, else
  the first by name. `routing.person_target` adds "takes uploads" and "not the source". Kind and
  scored rules, Copy existing, Copy again, preselection and `targets: auto` all resolve this way;
  `_auto_allowed` compares products, not names. A kind link to a product waits until any instance
  takes uploads. `syncboard.photo_app(con, handle)` is the person's photo instance, and each photo
  instance's app state carries only the boards of the people it serves.
- **Send to** (`sendto`, table `sends`): a person names items of one instance by uri (the
  `/_hmc/send/new?uri=` page an app links to, or `POST /_hmc/api/sends`) and another instance of
  the product that takes uploads. Each uri is checked through the source's `resolve` as the
  sender; HMC keeps uris and labels, never bytes. The recipients are the target's admins, else
  everyone granted on it, each with a yellow Attention item of their own (`send:<id>/<handle>`).
  The first to accept takes the copies: each item is checked again as the sender, fetched from
  the source's `file` route and sent to the target as the recipient (`via='send'`), under a
  receipt that hangs from the source item's. A sender who is a recipient takes them in at once.
  Up to `sendto.MAX` items per send, synchronous within the request. One way, a copy, no link.
  An app declaring `file` finds its targets in App state `siblings` (contract 2.24), so it links
  to Send to only where another instance exists.
- **An instance request** (`instreq`, table `instance_requests`): a person asks on Account (web
  form, or the `account/instances` menu resource over `GET`/`POST /_hmc/api/account/instances`),
  validated like an install. Each open one is a yellow Attention item `instance:<id>` linking the
  product page with `?request=<id>`, which fills the install form and offers Refuse. Installing
  from it moves the request `open` → `approved` (back to `open` when the install does not start);
  `catalogue.install_one` grants the asker `admin` and marks it `done`.
- **The display name reaches the app** (contract 2.23) as `<PREFIX>_DISPLAY_NAME`, a house
  variable like the base path (`overrides.TRUST`): the typed display name, or for an instance the
  product's title plus its label. A refresh keeps it (`ops._baseline`); a rename rewrites it in
  the stored manifest (`catalogue.display_env`), applied at the next update or restart.

- An app declares its settings in its contract document; HMC renders them, stores the values in
  `app_values`, and the app pulls them from `app/state` with its own app key. One owner per setting. `household` lists every enabled person; an app declaring `birth_date` in `profile` gets it on each entry (`appstate.household`).
- The web form escapes declared help and links HTTPS addresses in it. A saved checked box shows
  the actor and time from `app_values` on the administrator's page.
- A value may be a reference to a central entry (time zone, language, theme, home), so a value
  changed once reaches every app that holds it.
- A cloud provider's key is one central entry per provider (`llm/openai`, `llm/anthropic`,
  `llm/gemini`, `central.PROVIDER_REF`), and no app holds one (contract 2.21, `central.withheld`):
  a setting naming one stays unset and is not drawn, and a holding left from before is released at
  start. The gateway calls with the keys.
  A cloud model is added only when its provider's key lists it (`modelreview.LISTS`).
  The catalogue review proposes Ollama, OpenAI and Claude models, a cloud one only from what its
  key lists; Gemini models come from the model feed or by hand.
- New models come from the providers' own lists (`modelnew.py`), daily and from Check for new
  models: a newer version in a line the catalogue knows, or a new line of the current generation,
  with its line's functions and no price until the feed or a person gives one. A tier's preset
  takes the newest model of its line.
- By purpose is one form with one Save (`POST /_hmc/admin/models`): the household's functions and,
  per app, the functions it declares, as cells that wrap to the window.
- An app reading through the gateway takes whatever backend HMC chooses: for its text and image
  functions the providers it lists are ignored (`appstate.GATEWAY_BACKENDS`), since HMC calls them.
- HMC's own requests (house checks, place prices, the catalogue review) read `text.extract` as an
  app does: By purpose has an HMC row (`models.HMC`, `models.own`) whose own choice wins over the
  household's. A cloud model of any provider whose key is held answers them (`house.cloud`); a
  local one is asked first with OpenAI as its fallback. The review needs a cloud model: HMC's own,
  else OpenAI's strongest held one.
- The AI gateway (`aigate`, contract 2.19, ladder 2.20, embeddings 2.21): an app declaring `ai.gateway` posts its AI calls to
  `/_hmc/ai/run` with its app key. HMC resolves the purpose as App state hands it to that app,
  attaches the provider's key, retries a 429 or 5xx once, waits up to 600 s and answers 422 for an
  empty, cut or non-JSON answer. Every call is one `ai_call` row (never the prompt or the output),
  costed from the catalogue's price, or watts times the kWh price for a local model; rows older
  than 400 days are summed into `ai_month`. Settings › AI tokens draws them under Spend per month.
  A row keeps why its call failed (truncated) and the tokens the provider's prompt cache read or
  wrote, at the catalogue's cache price where it has one, else the input price. A Claude model
  that takes an effort is asked at `medium`: thinking counts against the output limit.
- The local engine has one line per address (`ailane`), since Ollama answers one request at a time
  and holds few models. One chat runs at a time, on the loaded model; another model goes first
  after 8 chats or when its oldest request waited 5 minutes, and a chat's end holds the line for
  3 seconds so an app reading page after page keeps its model. An embedding runs beside a chat only
  while that chat uses the text model. The text model (`text.extract`'s) stays loaded as the engine
  is set to; every other local model is asked for with `keep_alive` 10 minutes, so it leaves first.
  - A request waits 45 s in line, then gets 503 `busy` with `Retry-After` (contract 2.31); a repeat
    within 2 minutes keeps its place. Busy is no attempt: no row, no rung, no job state.
  - The 600 s count from the model's start; the row keeps the line's time apart (`wait_ms`), so
    `ms` and the cost are the model's. A local request that ran out of time is not sent twice.
  - The gateway's calls have 64 threads of their own, so a full line slows no page.
- The spend profile (`aiprofile`) reads those rows into yellow Attention items, their thresholds
  constants beside it: `ai-escalation:<app>/<purpose>` (most jobs of a week needed a higher
  rung), `ai-waste:<backend>` (a fifth of the month's cost bought answers nobody used),
  `ai-loop:<app>/<job>` (one job asked more than ten times in an hour; clears after a quiet hour)
  and `ai-forecast:<backend>` (the week's pace passes the `ai_limit` before the month ends; the
  same figure stands under the month's bars).
  `/_hmc/ai/embed` turns up to 64 texts into unit vectors on the `embed.text` purpose's Ollama or
  OpenAI model: one row at rung `basic`, no ladder, 413 when a text is past the model's context.
- The ladder (`ladder`, contract 2.20): `basic` is the purpose's value; `advanced` and `best` are
  `ai_rung` rows, the household's (scope "") and an app's own. A request climbs within itself
  while an answer is unusable or the provider fails; `rung: next` starts above the job's highest
  rung, kept in `ai_job` with the models used for 30 days; a named rung restarts the job. A rung
  is skipped when empty, a cloud model on a local-only purpose, without a key, a model the job
  already used, or its provider at the `ai_limit` for the calendar month (an attention item).
  Attention's money items are summed from `ai_call` at most once a minute (`attention._spend_items`),
  since every page's bar counts them.
  A tier writes its preset ladder: above basic, the first provider whose key is held
  (Anthropic, OpenAI, Google); a household with a tier and no ladder gets it once at start.
- An app keeps Account and its working screens only; its administration is menu nodes HMC draws.
- An app's page is captioned cards, the menu's `section` (contract 2.9): "Run by HMC" over HMC's
  sections (Status and update, Deployment settings, Secrets, Web access, Backup, Observability,
  Redeploy; one without content is left out), then "Plugins" over the app's `place: plugins` nodes
  and the Plugin settings of an app declaring such items (contract 2.12: a plugin is the app's),
  then the app's name over its own top-level nodes (`menu.sections`). The web draws the same list
  (`apppage.py`) as rows, each part a page at `/_hmc/registry/<app>/<part>`, or
  `/_hmc/ops/<app>/<part>` for an app HMC runs but has not enrolled; only the part being drawn
  asks the app for its nodes, a refused form answers on its own part, and the app's plugins are
  one row under its name. A `facts` node `place`d in status has no page: HMC draws its facts and
  buttons inside Status and update, continuing its table. The contract check is that page's last
  sub fold, open only when it failed. Another node placed in status or observability joins that
  section; a plugins node keeps its `plugins/menu/…` id and the rest their `app/…` ids, as search
  links to them. A client without `section` draws the same rows uncaptioned.
- The cog's search reads one index, `/_hmc/search/index` (`searchindex.py`): label, trail, address
  and hint of every admin page and field, in the reader's language, administrators only and never a
  value. No page is drawn and nobody is asked: HMC's pages are a table of catalogue keys, an app's
  settings come from its stored contract, its nodes from the last menu HMC read. `searchindex.tick`
  reads a menu once per version of the app, so a restart does not leave its fields out. An address
  ends in `#hmc-find=<label>`, which `settings-search.js` opens. A label added to a page is added to
  the table; `tests/test_search_index.py` compares the two.
- An app's plugins are one Plugins row among its own rows; its page (`pages.plugin_rows`) draws
  the `state` facts node on the card, read while the page renders; every other plugin is a row to its
  page. A plugin group's page (`web._menu_node_html`) draws every child at once, each a captioned
  part in its own `data-menu-node` (`pages.plugin_part`), none fetched after load. A wrapper
  group with the id `plugins` is drawn as its children.
- A `set` input with `tree` (contract 2.16, `pages._tree_set`) draws its path choices as a tree,
  folded to its top level; ticking a node ticks what is under it as well (hmc.js), each left
  editable, since a tick is its node alone (2.17). With JavaScript off every level shows.
- A `facts` or `resource` node may carry `commands`: node-level actions, an item action whose path
  names no `{id}`. The web draws them as a row of buttons (`hmc-commands`) under a facts node's
  values and above a resource's list, each posting to the node with `?command=<id>`; a native client
  posts to the rewritten path, which the proxy forwards because the menu names it. A command with a
  form or a confirm asks first, as an item action does. One saying `open` (contract 2.13) is drawn
  as its form under the values, its label on the submit button; the node's plain commands sit
  beside that button, each posting its own command (`formaction`). A command answering `once` posts as
  a full page, so the value is shown on HMC's own page, never swapped into a fold.
- A `secret` input of an app's form carries the hold-to-show eye; it never holds a stored value.
- A `link` node opens a page HMC serves, by `href` under `/_hmc/`: System lists File manager, Audit
  and Diagnostic reports this way. In an app's menu (contract 2.10) its `href` is relative and names
  the app's own page, resolved against the app's `base_path`. A client that does not know `link`
  leaves the row out.
- A `resource` is a table (`pages.menu_rows`, contract 2.10): one row per item, facts as columns,
  actions at the row's end. An action of one `string` input and no confirm is drawn inline, its
  input in the fact's column, prefilled with the fact, posted by its button through `form=`; an
  item's `actions` limits what its row offers and its `note` is a second line. `filters` are links
  above the list; the node's page passes `?filter=<id>` to the list read and keeps it on each post.
- With JavaScript, a node's posts and filter links answer in place (`hmc.js`), in its fold and on
  its own page (`data-menu-node`): the answer's node replaces the old one, the scroll stays, and a
  success's status line is announced but drawn as `sr-only` so the rows do not move.
- A `facts` node's `children` (contract 2.10) are drawn in its fold after its values and commands,
  each under a rule and its title; `_menu_node_html` reads them with the node, and a child's id
  (a post from its row) draws the parent again, keeping the filter.
- An app's node is a row on the app's page (`pages.app_menu_rows`, an `a.foldlink` carrying
  `id="menu-<node id>"`, slashes as dashes) to a page of its own: a group's at
  `/_hmc/apps/<app>/menu/<id>`, its children as rows, any other node's at
  `/_hmc/registry/<app>/menu/<id>`, where its forms post and the answer is the same page. The other
  node kind's path redirects, so a node has one path. Back goes to the parent group
  (`appmenu.parent`), else the app's page. An app's own `link` node is a row to the app's page.
- An app declaring `attention` (contract 2.14, spec §11) is read on each tick with the governor's
  token (`attention.refresh_waiting`); each entry is a yellow `waiting:<app>/<id>` item linked to the
  node's page (`/_hmc/registry/<app>/menu/<node>`). A failed or malformed read keeps the app's last good list.
- `layout(live=True)` (Settings, System, an app's page, Attention) makes hmc.js read the page again
  every 30 s and on becoming visible: the page and every loaded panel are fetched, then `<main>` is
  replaced in one step, keeping its scroll.
  It skips while a field has focus or an edit, a dialog or board menu is open, a load is busy, or
  the page is a refused POST's answer; any failed read leaves the page as it is.

## Routing

The board (`/_hmc/routing`) keeps its picture: columns, wires, the order and the filter. A rule is a
page of its own, built from its id: `/_hmc/routing/rule/<id>` (`/new` adds one) and
`/_hmc/routing/upload/<n>` (`/new` adds one), server-rendered with Back to the board
(`pages.panel_path`). A row's name and the Add buttons are plain links to them; nothing opens over
the board. A refused POST answers on the page of the rule it came from, with the error and the typed
values; a saved one redirects to that page. `board.js` and `board.css` are the kit's, byte for byte.

One upload point. Rules first (type, sender), then the source app's `classify` against editable
rulesets; below a threshold a person chooses. Delivery is through each target's `ingest`, as the
person. The receipt ledger keeps content hash to URIs, never the bytes; undo deletes through the
app. An app's own uploads post receipt events. Cross-app references are resolved by HMC
(`resolve`), never app to app. Search fans out with a deadline per app.

- An item the source has not read yet (`classify` answers 409 `no_vectors`) waits in
  `route_wait`: the tick scores its receipt again 1, 2, 4 ... up to 30 minutes apart for 24
  hours, then drops it with the audit `route.wait_expired`. A score, or a copy by a rule, ends
  the wait.
- A measurement scores its stress pool (every other `classify` app) with the source's basis. An
  app on another embedding model answers 409 `basis_model_mismatch` and is left out; with none
  left on the same model the measurement fails and says so.
- Copy existing is the `backfill` job of a Live copy rule. It pages the source's `classify all`
  with the rule's measured basis as a measurement does, and for each item at or above the
  threshold with no live copy by the rule (by address or bytes) and no Wrong mark, fetches the
  bytes from the source's `file` and delivers them one at a time as the person who pressed it.
  Each copy hangs from a receipt for the source item (an `added` one, kept if the item has one),
  carrying the rule and measurement like any rule copy, so Wrong and Undo apply to it. One
  backfill per rule; the rule leaving Live, or being measured again, ends it; items the source
  has not read are left for the next run.
- Copy again sends a rule copy that is not in its target (undone, refused, failed) once more:
  `backfill.copy_again` fetches the item its parent receipt names and sends it under that
  parent, as the person the copy was made for, unless the item already has a live copy. Copy
  all again is the same backfill job with `receipts` in its payload (`backfill.again_ids`: the
  newest such copy per source item among the filtered list, at most 2000; the time range included).
  Receipts are Routing's Activity view (`/_hmc/routing/activity`; `/_hmc/receipts` redirects there
  with its query), switched from the rule board by `pages.routing_views` (hmkit `ui/views.css`).
  A member's `/_hmc/routing` is Activity with their own receipts and no switcher; an admin's
  Activity is everyone's, with who on each row. It is one list, newest first, 200 a page with a `before` cursor; its time range
  is `range` (`pages.RECEIPT_RANGES`, back from now) or `from`/`to` days (`web._receipt_window`),
  passed to `routing.receipts` as `window`. Receipts take a
  `rule` filter, and the rule card links its counts there (`routing.rule_copies`).

- A kind rule (contract 2.4) is a `rulesets` row with `kind` set, made by the source app and
  never by a person: no prompts, threshold or measurement, `ready()` always true, id
  `k-<kind>-<target>` cut to 32 characters with a digit on a collision, hint the kind when the
  target's `ingest.hints` names it. Its label is "<Kind> to <target>"; its row on the Rules map
  names the kind only, since its wire shows the target. An upload HMC delivered meets these
  rules when the app's own `added` event names its kind (`_kind_event`), since the app reads it later;
  a rule's own copy never does. Each events poll first reads the source's `kinds`
  (`sync_kinds`): a `route` pair without a rule makes one in Trying (audit `ruleset.kind.add`),
  a rule whose pair is gone is deleted with its label rows while its receipts stay (audit
  `ruleset.kind.remove`); an invalid or failed answer changes nothing. After each read, and when
  a person starts or stops one, `send_kind_states` posts every kind rule of the source and its
  state to `<kinds>` (contract 2.5), only to a source that declares 2.5, so the app draws the
  link as Trying, Live or Stopped. On an `added` event
  with `kind` that routes (`ui`, `bot`, `mail`) `kind_route` runs the source's rules of that
  kind apart from `auto_route`, which never sees them: Trying audits `route.kind` as a
  would-copy (the Routing card lists it) and copies nothing; Live fetches the bytes from `file`
  and sends them with `measurement_id` null, under the same Wrong marks, reachability and
  `_auto_allowed` checks, which for a kind rule need the Live state alone. Start copying is
  Trying to Live with the revision check only; a Wrong pause or a resume returns the rule to
  Trying without a job. Copy existing pages `GET <kinds>?kind=` instead of `classify all`,
  validated by `kind_items_errors`, needs no basis, and copies each item as above.

- The people an app found (contract 2.8 `people`): each events poll also reads the app's `people`
  (`persons.read`, an app that declares it without `events` is read too) and keeps the last
  answer whole in `app_people` (`app`, `label`, the JSON list, `at`); a failed or invalid answer
  keeps the last one, an app that stops declaring it loses its row. `/_hmc/apps/<app>/people`
  (admin) reads again as it opens and draws one row per person; each button is a POST that calls
  `persons.act` and then `PUT <people>/<id>` as the governor, as `send_kind_states` posts to
  `<kinds>`. **Add** creates a household person without sign-in (`accounts.create`, `sign_in`
  false, display the name) with a handle folded from it (ASCII, lowercase, `[a-z0-9]`, a letter
  first, a number on a clash) and sends `{handle}`; **Same as** sends `{handle}` and, when the
  app did not merge, `{name}` set to the household display; **Not a person** and **Undo** send
  `{state}`; the inline edit sends `{name}`. HMC never sends a handle it did not bind, so a
  household rename leaves the binding. Each is audited as the admin (`people.add`, `people.same`,
  `people.ignore`, `people.undo`, `people.name`). A proposed person is a yellow Attention item
  `people:<app>` derived from the table, so it clears with the last decision and goes to
  Telegram as any item does. The app's section in the menu has a `link` node Persons whose `sub`
  reads `registry/<app>/people/count`. The `people` of App state (who may open the app) is
  another thing: it lists access, this lists the names the app found.

### Push to phones

`app/push.py` (contract 2.35) runs a pass of its own every 30 seconds, because the attention tick runs
every five minutes. What HMC polls (health, an app's waiting approvals) is still found by that tick.
An occurrence is tracked in `push_items` and each delivery in `push_sent`, apart from Telegram's
`attention_notify`. An item away for under 15 minutes is the same occurrence: some reads start empty
at a restart. A registration keeps the person's `epoch`, so whatever ends their sessions ends their
push. The Apple key is write-only in `DATA/keys/push-apns.json`; Apple speaks HTTP/2 only, hence
`httpx[http2]`. The key serves apps of its own Apple team, so another household's HMC cannot push to
this app without a relay.

## Updates and operations

- One operation per app at a time. Update snapshots first; a pod that does not start is rolled
  back; one that starts but fails health raises an alarm and is not rolled back.
- A new tag that declares a `generate: true` secret the deployment lacks gets it created before
  the new image starts; a lacking typed secret refuses the update before anything is applied.
- Memory per app is the grade's row in `app/sizing-grades.txt` unless the operator typed one; an
  app without either is refused.
- Every HMC operation is a button; there is no CLI and no hand-edited file.

## Demo

- The `demo.instance` row in the settings decides that an HMC is a demo. The first admin writes it
  when the installer set `HMC_DEMO`; the variable alone changes nothing afterwards.
- Accounts are fixed in `accounts.py`, not on the pages, so every way in is covered. A demo's
  snapshot is refused by restore, and nothing is restored into one.
- HMC cannot replace its own database, so the host does the reset. They share two files in HMC's
  data directory: `demo.json` (schedule, a request, the admin's passphrase hash) from HMC,
  `demo-state.json` (what ran, how it ended) from the host.
- The host reads HMC's file as data from a container: no link is followed, every value is checked,
  none names a path or a command.
- `app/demo.py` loads the script for its schedule, so the time shown is the time kept.

## Quality rules

- The app authenticates every route itself; the WAN path does not pass HMC.
- A secret is never in a page, a log, an audit line or the database in clear.
- Unauthorised admin pages answer 404, not 403.
- CSRF: unsafe methods need a same-host `Origin` or `Referer`.
- Releases are test-installed on each supported distribution.
- A drill proves the restore on a new machine: a fresh VM gets the newest snapshot, then each
  app from its off-host copy, and rows and grants are compared. The VM reaches the registries and that copy only.
