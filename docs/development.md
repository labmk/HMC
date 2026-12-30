# Developing HMC

## Run from source

Without the agent and without a host to manage:

```sh
pip install --require-hashes -r requirements.lock
HMC_ORIGIN=http://127.0.0.1:8144 HMC_INSECURE_COOKIE=1 HMC_DATA=./data \
  uvicorn app.web:app --port 8144
```

`HMC_ORIGIN` must be the address people type: every token HMC signs is issued for it.

## Tests

```sh
pip install pytest pytest-xdist httpx && python3 -m pytest -q -n auto
```

- `tests/test_routes.py` walks every route: off the allowlist, an unknown person is refused.
- `tests/browser/menu_inplace_acceptance.py`, against `HMC_FIXTURE_MENU=1 tests/browser/menu_fixture.py`:
  a menu row's action and filter links never reload the page and keep the row where it was on screen.
  On a system without WebKit, run it in the Playwright container (`mcr.microsoft.com/playwright/python`, host network).
- `tests/browser/gaps_acceptance.py` starts the fixture itself, follows every menu page and measures the
  buttons: 16 px under a field, table or text, 8 px between two.
- `tests/browser/look_acceptance.py` starts the fixture itself and opens every menu page on a phone, a
  dark phone and a desktop: how the menus are cut (depth, a page or caption for one thing, Back, dead
  rows) and how a page looks (one heading scale, room around headings, text and target sizes). Its
  docstring is the list of rules; `--shots DIR` keeps the pictures. Run it before a PR that adds a
  menu row, a page or a style. An exemption is an entry with its reason in `EXEMPT`.
- Secret tests search the database, its WAL, the audit and captured logs for the test value.
- `tests/load/` holds the load run.

## The catalogue

`catalogue/*.yaml`: one reviewed file per third-party product. An entry is written from what the
product documents or what runs, never guessed, and changes by PR. `app/catalogue.py` loads and
checks them; `tests/test_catalogue.py` runs every manifest through the agent's `validate`. Fields:
`product`, `title`, `summary`, `tile`, `icon`, `frame` (the tile opens the product under HMC's bar;
only for one that lets its origin frame it), `deploy`, `signin` (`oidc`, `header`, `own`, `none`;
`oidc` takes `pkce: false` only for a product that cannot send PKCE),
`people`, `cannot`, `blocked_by`, and `apps` (name, health, path, port, notes, manifest, admin,
admin_page, mounts). App names are letters and digits only. `icon` names a drawing.

A new app or product brings two drawings, `app/static/icon-sketchy-<name>.svg` and
`icon-brushy-<name>.svg` (rules: hmkit `design/webapp.md` §3).

`admin_page` is `{public}` (the app on HMC's origin), `{lan}` / `{lans}` (its own port on HMC's LAN
address) or `{own}` (its own hostname, `hm<app>` in the zone), then a path. A product whose sign-in
is bound to a hostname over https takes `{own}`: its Secure cookie never reaches a `{lan}` link.

`mounts` (`app/mounts.py`, the Files entry) is for a rootful app whose person lists further host
folders: `file` (one `<name> <folder>` per line) and `config` (carrying a `# hmc:sources` block)
are among its `files`, `under` is the container folder each folder appears below, and `roots`
are the host folders they may lie below, shipped to the agent as a root grant
(`agent/grants.json`, `host.<app>.roots`). The agent refuses a path that is not an existing
directory strictly below a root, and every system folder whatever the root says. HMC reads the
list only at an update (`ops.update`), plans the manifest with the agent, writes the sources, then
applies. A starter file's `{origin}` is filled with HMC's own address.


## Adding an MCP tool

One row in `mcp.TOOLS` naming an existing ops route and its scope, and a test in
`tests/test_mcp.py`. A new route first; no logic in the MCP layer.

## Sizing rows

A new app needs a row in `app/sizing-grades.txt` (memory and storage for S, M, L) before it can be
installed; `tests/test_sizing.py` checks the format.

## CI

`.github/workflows/`: the suite on a pull request and on main, then the image
`ghcr.io/labmk/hmc:v<VERSION without dots>` with the installer inside. The image workflow builds on native amd64 and arm64 runners and publishes
a single index after both images are ready. Each image keeps its own release labels. A previously
published tag is accepted only when both images come from the same commit. Run **Clean Debian
install** from the Actions page with the published tag to install and open HMC, HMTree and HMTrip
in a fresh Debian virtual machine on each architecture.
Without hardware acceleration, the ARM guest emulates a Cortex-A72. On setup failure, the check
reports health directly and through Traefik, plus the service status and bounded container logs.
App Store checks allow more time in the emulated ARM guest and report deployment progress.

## Release

Move `VERSION` on every change, add one line to `CHANGELOG.md`. The image tag is the version
without dots.

## README screenshot

The HMC demo setup uses English and creates fictional member accounts. It uses the public App
Store catalogue and starts without example documents. On ARM, demo setup skips apps whose newest
release has no ARM image.

In the app's test environment, install Playwright and its Chromium. With HMKit checked out beside
this repository, run `python3 ../hmkit/tools/readme_shot.py docs/fixtures/readme.py` to replace
`docs/images/main.png` using the local English fixture.
