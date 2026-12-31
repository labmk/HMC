# Running HMC

Details for the person who runs the server. The step-by-step tasks are in [start.md](start.md) and
[admin.md](admin.md).

## Install

For Apple silicon, see [VM setup, startup and recovery](apple-silicon.md).

As root on the host:

```sh
export HMC_IMAGE=<registry>/<repo>:<tag>  # fills in the setup's image page
podman run --rm $HMC_IMAGE tar -C /app/install -c . | tar -x   # hmc-setup and hmc-install
python3 hmc-setup                        # one page per answer, on this terminal
python3 hmc-setup --answers answers.json # the same answers from a file
```

`hmc-setup` asks where HMC will be reached and where data lives, checks the host, installs, then
walks through the first administrator, the recovery code and an optional import of an earlier
installation's declarations. It leaves:

- two unprivileged users, `hmc` for HMC and `hmapps` for the apps;
- HMC as a rootless container on the loopback port, pinned by digest;
- `hmc-agent`, the root service that alone changes the host, through a closed list of verbs;
- Traefik in front, with a self-signed certificate that HMC renews and every app trusts.

Access is one of two:

- **local**: devices on this network open HMC; the name must resolve to the host there.
- **cloudflare**: only the internet opens it. The installer makes a tunnel, its DNS record and a
  connector on the host, and closes ports 80 and 443 in firewalld; another firewall is closed by
  hand. No port is opened on the router.

Cloudflare access needs a name in a Cloudflare zone and a user API token with Account, Cloudflare
Tunnel, Edit; Zone, DNS, Edit; Zone, Zone, Read. The token is checked before anything changes, used
for that run and not kept; a repair run needs none. A name that already has a DNS record is refused.
The tunnel is named `hmc-install-<host>`. `python3 -m app.hosttunnel remove <host>` in the image,
with the token in `HMC_CF_TOKEN`, deletes it and its record. A second run with the other access
switches the host; a new origin signs everyone out, and passkeys are made again.

`hmc-install --image <image> --origin https://hmc.example.lan` is the non-interactive half;
`--dry-run` prints each action. A second run repairs and changes nothing else.

It installs what the host lacks (Podman, Python, curl, OpenSSL) with the host's own package
manager, and stops when that brings a Podman older than 5. Where firewalld runs, it opens ports 80
and 443 in the default zone; any other firewall is opened by hand.

Releases are test-installed on openSUSE Leap 16, Fedora, Rocky Linux 10, Debian 13 and Ubuntu
26.04. A private registry needs a read token; a public image is pulled without one.

## Demo

`hmc-install --demo`, or **demo** in `hmc-setup` (`"demo": true` in an answers file), makes a demo:
one administrator `admin`, the people `demo1` and `demo2` with a public password, every HM app, no
module and no AI engine. It needs a host without HMC, and it is for good: no flag, button or restore
turns a demo into a production HMC or back.

`hmc-demo-reset`, a root script with a timer of its own, puts the host back to the kept start state:

- It covers the data, the configuration, the units, Podman's secrets and the agent's files.
- Images stay. The tunnel stays up; HMC, Traefik and the apps stop meanwhile.
- The start state is kept in `<root>/demo`, once by itself after the setup's apps are installed. It
  takes as much disk space as the data; without room the keep is refused and System, Demo says so.
- The schedule, the administrator's own passphrase and the household's timezone outlive a reset.
- A reset cut short by a power loss is done again within a minute.

`hmc-install` with another image or address resets the demo first and keeps the result. An update
made in HMC is gone after the next reset unless the state is kept. By hand, when HMC does not
answer: `hmc-demo-reset reset`, and `journalctl -u hmc-demo-reset` says what went wrong.

## Sizing

The household picks a grade in System, Space, Solution size:

| Grade | People | Photos and videos | Documents and trips | Host |
|---|---|---|---|---|
| S | up to 4 | up to 10 000 | up to 1 000 | 4 cores, 16 GB, 250 GB |
| M | up to 8 | up to 50 000 | up to 5 000 | 6 cores, 64 GB, 1 TB |
| L | up to 12 | up to 200 000 | up to 20 000 | 8 cores, 128 GB, 4 TB |

- The grade names one memory limit and one storage size per app container, from
  `app/sizing-grades.txt`, written into the manifest at every install, update and refresh. A limit
  in an app's own manifest does not reach the pod.
- The operator's number wins: a memory typed in an app's Limits is kept per app and sent instead,
  and the field shows the grade's beside it. For: the household meets the exception first.
- An app without a row and without a typed memory is refused at install, update and refresh.
- Storage cannot be bounded on a bind mount; it is checked, not enforced.
- A memory peak at the limit is page cache; the kernel's OOM log is the signal a limit is too small.
- `tools/sizing-check [--grade S|M|L]` on the host compares every running container with its limit
  and data directory; exit 1 lists the gaps.

## Backup and restore

- HMC backs up every app on its schedule: the app's snapshot first (`admin.backup`), then the app's
  directory; HMC's own database and key in the same way. Off-site copies require a configured destination and a selection of backups.
- Restore puts an app's directory back before its first start; a copy another host made can be
  opened and an app installed with its data on a new host.
- The recovery code and restore page work before any administrator exists.

## Monitoring

- **Attention** lists problems that need review. Health probes, metrics and dashboards per app, host and container
  exporters, alarms to a Telegram chat.
- Agent drift or an unreachable agent is reported only when two checks in a row agree: a
  self-update starts the new HMC before it installs the agent's files.
- **Load run** (System, Load tests) and **Run check** (Routing) are durable jobs on the Measure
  worker. Load run asks for the test account's username and passphrase and starts now or at a time
  (00:00 by default, so it is over before the inflow run); a waiting run holds up no other job. The
  passphrase must sign that person in, and is kept sealed, one person's at a time. Run check uses a test person and generated files and cleans up through the apps.
- **Inflow run** (System, Load tests) loads the whole site and names the bottleneck. It installs a
  throwaway instance of each app it can feed (`<app>load`, the live app's image and limits, its own
  data), feeds them synthetic files at a busy evening's rate, then at three times that, waits for the
  queues, and removes the instances with their data, also when it fails or is cancelled.
  - It starts now or at a time (01:00 by default) and has its own worker, so nothing waits for it;
    only the jobs that measure the host do. A start missed by more than half an hour is not made up.
    Started at night, it feeds nothing after 05:00. Full is about 3 hours, Short about 10 minutes.
  - Local models only, one rung: the gateway gives an instance no cloud provider, whatever the
    settings say, and the run fails if a cloud call was made.
  - It refuses to start without the local models, or without free memory for every instance's limit.
  - Budgets: no out-of-memory kill; no pod's use without file cache above 85 % of its limit; the
    slowest model at 2 tokens a second; the text model read from disk at most twice; at most 5 % of a
    model's calls failed, the commonest reason named; every item of the normal rate read in
    10 minutes; live pages and pictures within Load run's p95; CPU pressure under 50 %. The first
    one broken is the bottleneck. A figure the host does not give (pressure needs `psi=1` at boot)
    is shown as not measured, not as passed.
  - The live site is read as the test person `hmobile-test`; without that person the page budgets are not measured.

## Updates

Automatic updates take minor and patch releases of every app and HMC inside a time window, each
opted out by a switch. HMC rolls back a pod that misses its start deadline. If it starts
and then fails its health check, HMC raises an alarm and retains the snapshot for a restore.
HMC's own update goes through the agent.
Images come from the repository each one names. To move HMC to another: add its address to the agent's
Registries, then HMC's own entry, Image repository. The version stays; updates and the App Store's HM
apps follow the new address. An app moves in its Deployment settings, then Update at the same version.
A catalogue entry may name the newest release `line` a product is supported on: the install page
preselects from it and no update above it is offered, while every listed version can be chosen.
An entry with `latest: true` (zerobyte) takes every newer release automatically, a major or a 0.x minor too.
The catalogue's own tested versions follow what runs here ([development](development.md#the-catalogue)).

## Agents and the ops API

- Tokens (System, API tokens) carry scopes: `apps.read`, `apps.update`, `apps.restart`,
  `host.read`, `audit.read`, `agents`, `readings`. A token's actor in the audit is `token:<name>`.
- **MCP**: `https://<hmc>/_hmc/mcp`, Streamable HTTP, `Authorization: Bearer <token>`. Each tool is
  one ops route called back over loopback with the caller's token, so it is authorised and audited
  like the API; `tools/list` shows only what the scopes allow. Stop, uninstall, rollback, host
  power, secrets and manifest writes are not tools.
- **Readings** (contract 2.32): an agent reads an app's waiting documents in place of metered model
  calls. The scope `readings` shows the documents' content and opens nothing else, so give it a token
  of its own and revoke it after the import. Files given to the agent go in with `hand_in_document`
  (contract 2.33) and never reach the app's models. For files uploaded to the app instead, first set the
  app to the agent in its App settings, else its own models read too. To connect the agent (Claude Code here):
  `claude mcp add --transport http hmc-readings https://<hmc>/_hmc/mcp --header "Authorization: Bearer <token>"`.
  A token on a command line stays in the shell's history; start the line with a space.
- **Agent sessions**: `GET /_hmc/api/ops/agents`, `POST .../agents/<provider>/start|stop`, scope
  `agents`. HMC relays to a backend socket on hosts that have one; a host without answers
  `available: false`.

## Logs and audit

**Logs (Loki)** in the App Store keeps every container's and host service's log lines for 30
days. Its collector, Grafana Alloy, reads the host journal (podman's `journald` log driver, every
pod rootful or rootless) and sends it to Loki over OTLP; an app that speaks OTLP itself posts to
the collector on port 4318. While HMC is monitored, Grafana gets a `Logs (HMC)` data source; Explore
filters by `service_name`, the container or unit name. Podman's healthcheck units are dropped at
the collector. Loki detects a line's level from its text, since podman marks all of stderr as an
error.

**Exceptions** (System › Observability, `troubleshoot.py`) reads new exceptions from that Loki through
Grafana's data source proxy, so it needs Monitoring enrolled and Logs installed. Each new fault is
one `text.ask` call through the AI gateway (job `troubleshoot:<fingerprint>`, metered as any other),
under `troubleshoot.run_max` per scan and `troubleshoot.month_cap` per month in the household
currency; the cap can be passed by the one call that crosses it. Log lines are scrubbed of
credentials before they leave HMC; set `text.ask` local only to keep them in the house. A scan
never files: a person approves a report, and filing an approved one is the API's
`system/troubleshoot/reports/<id>/file` with a Forgejo token set by `PUT system/troubleshoot/forge`,
kept sealed; it goes to the repository whose image the service runs, or HMC's own as set there.

Every change is an audit event in `audit/*.jsonl` (0600 in a 0700 directory) and the database;
the audit API needs `audit.read`. Secrets appear as fingerprints only.

Every response carries `Server-Timing: app;dur=<ms>`, HMC's own time for it. A request that takes
2 s or more is a `hmc: slow request <method> <path> <seconds> s <request id>` line in HMC's log;
the query is never logged. An app's `app/state` long poll counts only the time it was not held.

A restart that fails waits up to 90 s for the unit's own `Restart=on-failure` before the operation
fails; a failure names podman's reason (an old container that did not stop, a pod still present).

## Push delivery

HMC's push worker runs independently of the slower Attention poll. The database
tracks occurrences in `push_items` and deliveries in `push_sent`. A brief absence of
an Attention item during restart keeps the same occurrence. Registration follows
the person's login epoch. The private APNs key is stored in
`DATA/keys/push-apns.json` and delivers only to apps signed by its Apple team.
