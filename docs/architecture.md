# HMC architecture

HMC serves this guide to agents as the MCP resource `hmc://architecture`. The first
sections cover the control plane and how to use it.

## What HMC is

HMC manages the self-hosted apps on a household server. People use its web interface
or native phone apps. Programs use the operations API or the MCP server. All three
reach the same operations, and each change records an actor in the audit log.

HMC decides what should run and stores the manifests, settings, secrets and operation
history. The privileged `hmc-agent` service changes the host through a fixed set of
verbs. Apps run as Podman pods and authenticate requests with their own copy of HMC's
public key.

## How an operation runs

1. Call a tool such as `update_app`, `restart_app` or `check_app` to obtain an operation ID.
2. Poll `get_operation` until the operation finishes. Each app runs one operation at a time.

An update snapshots the app before replacing its pod. HMC rolls back a pod that misses
its start deadline. If the pod starts and then fails its health check, HMC raises an
alarm and keeps the snapshot for administrator-directed recovery. The new image may
already have migrated its data. When an unresponsive app cannot take a snapshot, an
administrator can explicitly allow an update without one (`"unsaved": true`).

## What an agent may and may not do

A token's scopes control which tools appear. App and host operations use
`apps.read`, `apps.update`, `apps.restart`, `host.read` and `audit.read`.
Ask an administrator to stop, uninstall, reinstall, roll back or move an app, change
host power, or edit secrets, manifests or limits. Report operations that would need a
shell, a host path or a direct file edit as gaps.

## Reading state

- Use `list_apps` and `get_app` for image tags, state and health.
- Use `available_updates` to pick a tag listed for the app.
- Use `app_logs`, `app_metrics`, `disk_space` and `host_status` for diagnosis.
- Use `audit` for recorded actions. A token's actor is `token:<name>`.

## Context

Traefik serves HMC at `/_hmc/` and apps at `/<app>/` on the same origin. Phone clients
connect to HMC. Cloudflare, the image registry, off-site backup destinations, model
providers and Telegram connect at the edge of the system.

## Building blocks

| Service | Home in the source |
|---|---|
| Web pages, account and sign-in | `web.py`, `pages.py`, `accounts.py`, `passkeys.py`, `tokens.py`, `oidc.py`, `appsignin.py` |
| App catalogue, deployment and host agent | `registry.py`, `catalogue.py`, `declare.py`, `ops.py`, `overrides.py`, `agent.py`, `agent/hmc_agent.py` |
| App settings, access and menu | `appstate.py`, `settings.py`, `central.py`, `vault.py`, `menu.py`, `appmenu.py`, `menuweb.py` |
| Uploads, rules and jobs | `routing.py`, `measure.py`, `backfill.py`, `jobs.py`, `inflow.py` |
| Backups and recovery | `backup.py`, `offsite.py`, `gdrive.py`, `restore.py`, `away.py` |
| Names, certificates and external access | `edge.py`, `hosttunnel.py`, `webaccess.py`, `cloudflare.py`, `origin.py` |
| Attention, logs and metrics | `attention.py`, `badges.py`, `metrics.py`, `services.py`, `troubleshoot.py` |
| API tokens, MCP and audit | `apitokens.py`, `mcp.py`, `auditlog.py` |
| Widgets, wallpaper, device pairing and radio | `widgets.py`, `wallpaper.py`, `devices.py`, `webos.py`, `radio.py` |

Server modules live under `app/`. `install/` provides `hmc-setup` and `hmc-install`.
See [development](development.md) for source setup and checks.

## Data and storage

`HMC_DATA` contains the SQLite database, Ed25519 signing key, append-only audit files
and snapshots. Central secret values are sealed with `HMC_SECRETS_KEY`, supplied
outside the data directory. Each app owns its separate directory at `<root>/data/<app>`.

## Identity

HMC signs people in. Its short-lived `hm_access` cookie reaches app paths and carries
the identity and each app's access level. The long-lived `hm_refresh` cookie stays
under `/_hmc/`. Apps verify the access token locally, so an HMC restart does not
interrupt existing access. Disabling an account stops refresh. An existing access
token can remain valid until its 15-minute expiry.

HMC uses its own governor token for app menus, backups and feeds. `X-HM-Actor`
identifies the person on whose behalf HMC acts. The token grants the authority.
Passkeys use the household's apex domain as their relying party ID. A third-party
app that signs in from a trusted header uses forward-auth on its router, with
cookies stripped.

## One origin

HMC and its apps share one installable web app and one browser trust boundary.
Admission checks enforce base-path serving, a strict Content Security Policy,
app-prefixed browser storage, narrowly scoped service workers and authentication
on app routes. The catalogue can explicitly frame a product that lacks navigation
back to HMC. The service worker checks HMC health before replacing a slow navigation
with an offline page.

## Settings and apps

Apps declare settings and administration menus through the contract. HMC renders
those menus and stores settings, and each app reads its values through app state
with its own app key. Central references share household values such as language
and time zone. Access, settings, data, routes and backups are kept per installed
instance. The instance records which product supplies its images.

App pages read remote menu details when that section opens. The admin search index
uses stored labels and remembered app menus, so listing results does not wait for app
calls or expose setting values. See [settings menu development](development.md#settings-menus-and-search).

### Model gateway

HMC owns provider credentials and sends requests on behalf of apps. An app names a
purpose such as text extraction, and may declare which papers it reads (`ai.reads`).
HMC selects the configured model, or on Automatic the cheapest one that passed the model
test for those papers, and can move up
that purpose's ladder when an answer is unusable or the provider fails. It records
model usage and estimated cost without storing prompt and output text. Local
inference uses a bounded queue per engine address. See [model request handling](development.md#model-requests)
and [AI administration](admin.md#artificial-intelligence).

## Routing

Upload rules first match explicit types or senders. A source can score its own items
against a measured rule when automatic routing is enabled. Below the threshold the
person chooses the destination. HMC resolves the person's allowed instance and calls
the target's ingest endpoint as that person. The receipt ledger stores hashes and
URIs. Apps hold the content and handle undo. HMC also mediates cross-app references
and puts deadlines on searches across apps.

Rules based on a kind declared by an app can be tried before they are enabled to copy.
Backfill and retry reuse receipt and permission checks to avoid duplicate live copies.
See [routing and receipt development](development.md#routing-and-receipts) for events,
retries and the board.

### Push to phones

Push tracks each Attention occurrence and its deliveries separately from Telegram.
A device registration is tied to the person's login epoch, so revoking sessions
revokes push. The APNs key is write-only and belongs to the Apple team that signs
the client. See [push delivery](operations.md#push-delivery).

## Updates and operations

Apps carry a versioned manifest, and installed instances update using their product's
tags. For a batch, HMC checks the first instance before continuing. Missing generated
secrets are created before start. A missing administrator-supplied secret stops the
update. The sizing grade provides the default memory allocation.
See [automatic updates](operations.md#updates) and [backup and restore](operations.md#backup-and-restore).

## Demo

The first administrator enables demo mode at setup. Demo accounts are enforced at
sign-in, and restore refuses demo snapshots and demo targets. The host resets demo
data because HMC cannot replace its own open database. A schedule file and a status
file pass validated data between them. See [demo operation](operations.md#demo).

## Quality rules

- Each app authenticates its own routes because a public app path may bypass HMC.
- Secrets stay out of pages, logs, audit records and database plaintext.
- Unauthorised admin pages return 404. Unsafe methods require a same-host `Origin` or `Referer`.
- Release checks test a fresh installation. Restore drills compare data and access grants
  after recovery on a fresh machine.
