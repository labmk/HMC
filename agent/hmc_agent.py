#!/usr/bin/env python3
"""hmc-agent: the root host service HMC drives the host through (docs/architecture.md).

Runs as root, listens on a unix socket, executes ONLY the verbs in VERBS.
  in:  {"verb": "apply", "app": "hmtrip", ...}      one JSON line per connection
  out: {"ok": true, "out": ...} | {"ok": false, "error": "..."}

The trust boundary is this file, not HMC (T2): HMC is an internet-facing web
app, so everything it sends is treated as hostile input. That is why HMC
declares an app manifest and the agent renders the YAML itself (a host path or
a privilege has no field to travel in), why the allowlist is a root-owned file
only `policy_set` writes, behind a passphrase HMC never keeps (docs/architecture.md), and why an app whose files the agent did not write is never
touched (an app is the agent's from its install; nothing changes an owner afterwards).

Python stdlib only: it runs on the host, outside every container.
"""
import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import os
import pwd
import re
import shutil
import socket
import stat
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from driver.registry import architecture

CONFIG = Path(os.environ.get("HMC_AGENT_CONFIG", "/etc/hmc-agent/agent.json"))
ALLOW = Path(os.environ.get("HMC_AGENT_ALLOW", "/etc/hmc-agent/allow.json"))
# S7a D4a: what HMC's own catalogue needs from the allowlist ships with
# the agent, root-owned beside this file and replaced with it from the same image digest, so a
# fresh host deploys the catalogue with no hand edit. Same trust as the agent code; HMC's
# passphrase cannot write it.
GRANTS = Path(os.environ.get("HMC_AGENT_GRANTS", HERE / "grants.json"))
POLICY_KEY = Path(os.environ.get("HMC_AGENT_POLICY_KEY", "/etc/hmc-agent/policy.key"))
SOCK = "/run/hmc-agent/agent.sock"

APP_NAME = re.compile(r"^[a-z][a-z0-9]{1,23}$")   # registry.APP_NAME, same rule
THROWAWAY = re.compile(r"^[a-z][a-z0-9]{1,19}load$")   # an inflow run's instance (app/inflow.py)
ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
IMAGE = re.compile(r"^[a-z0-9][a-z0-9._/:-]{0,199}(@sha256:[0-9a-f]{64})?$")
MOUNT = re.compile(r"^/[A-Za-z0-9._/-]{0,127}$")
HOSTNAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")
PREFIX = re.compile(r"^/[a-z0-9][a-z0-9_-]{0,63}$")
# The trusted header an adapter app reads its user from (S7a Part C). X- only: a standard
# header (Authorization, Cookie, Host) is never one HMC may set on a request.
AUTH_HEADER = re.compile(r"^X-[A-Za-z0-9][A-Za-z0-9-]{0,61}$")
LAYOUT = ("data", "config", "snapshots")      # fs.ensure always makes these (§14)
# Any further directory an app declares (hmtrip's `storage`). Still only a name
# under <root>/data/<app>/, never a path. `tmpfs-<n>` is the agent's own name for
# a memory volume, so an app may not claim it. `shared-<n>` is the agent's name for a
# shared folder (G18), so an app may not claim that either: a volume named like one
# would be read as a shared mount by the converter. `host-<n>` and `dev-<n>` are its names
# for a granted host path and device (S7a D4).
VOLUME_NAME = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
RESERVED_VOLUME = re.compile(r"^(tmpfs-[0-9]+|postgres|shared-.*|host-[0-9]+|dev-[0-9]+|hmc-trust)$")
DEVICE = re.compile(r"^/dev/[a-z0-9][a-z0-9/_-]{0,63}$")
SIDECAR_RESERVED = ("app", "postgres", "tunnel")   # container names the pod already uses
PG_VERSION = re.compile(r"^1[3-9]$")          # a postgres major; the image tag is exactly that
PG_UID = 999                                   # the postgres user in the official image
PG_ENV = ("PGHOST", "PGPORT", "PGUSER", "PGDATABASE")   # set by the agent for resources.postgres
LIMIT_MEMORY = re.compile(r"^[0-9]{1,5}(Mi|Gi)$")
LIMIT_CPU = re.compile(r"^[0-9]{1,5}m$")
IMAGE_REPO = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,199}$")
IMAGE_TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
TAGS_MAX = 50
LOG_MAX = 200
# Written as the first line of every file the agent owns. A file without it was
# written by someone else (today: the hm repo) and is refused, not overwritten.
MARKER = "# hmc-agent: managed"

DEFAULT_CONFIG = {
    "root": "/",                       # §14 <root>
    "peer_uids": [],                   # host uids allowed to call (HMC's container uid)
    "rootless_user": "hmapps",         # D1
    "traefik_dir": "/cnfg/pods/traefik/dynamic",
    "upstream": "127.0.0.1",           # where Traefik reaches a pod's host port
    "hmc_user": "hmc",                 # the user HMC itself runs rootless under (S8 Part D)
    "hmc_port": 8144,                  # HMC's allocation (hmkit guardrails §2b), on `upstream`
    "install_env": "/etc/hmc-install.env",  # hmc-install's answers; a green update moves IMAGE
    "files": {"data": "data"},         # HMC#33: Files roots, name -> path under <root>; edited here only
    "agent_sessions": "/run/hmagents/hmagents.sock",  # docs/operations.md; absent: no sessions here
}
DEFAULT_ALLOW = {"registries": ["localhost/"], "rootful": [], "host_network": [],
                 "host": {}, "middlewares": [], "postgres_image": None,
                 "cloudflared_image": "docker.io/cloudflare/cloudflared:latest"}


def allowed(app, names):
    """An app is on a per-app list when named or when the list holds "*" (
    editing allow.json for every new app was the cost; "*" trades the T2 limit for that)."""
    return "*" in names or app in names


class Refused(ValueError):
    """A request the agent will not carry out. The message goes back to HMC."""


def load(path, default):
    try:
        with open(path) as f:
            return {**default, **json.load(f)}
    except FileNotFoundError:
        return dict(default)


GRANT_LISTS = ("registries", "rootful", "host_network")


def shipped():
    """The grants this release ships (agent/grants.json): the three lists and `host`, nothing
    else. A missing file is no grant (an agent older than D4a never had one)."""
    try:
        with open(GRANTS) as f:
            g = json.load(f)
    except FileNotFoundError:
        return {"host": {}, **{k: [] for k in GRANT_LISTS}}
    return {"host": dict(g.get("host") or {}), **{k: list(g.get(k) or []) for k in GRANT_LISTS}}


def _rooted(host: dict, root: str) -> dict:
    """Host grants with `{root}` in a path filled with the agent's <root>: zerobyte's repository
    and restore directories live under the same <root>/data as the apps it backs up, which is /
    on homesrv and /srv/hm on an hmc-install host (docs/architecture.md: the throwaway VM's
    zerobyte mounted /data/restore while the apps were under /srv/hm/data)."""
    r = str(root).rstrip("/")
    return {app: ({**g, "paths": {k.replace("{root}", r): v for k, v in g["paths"].items()},
                   **({"roots": {k.replace("{root}", r): v for k, v in g["roots"].items()}}
                      if isinstance(g.get("roots"), dict) else {})}
                  if isinstance(g, dict) and isinstance(g.get("paths"), dict) else g)
            for app, g in host.items()}


def effective(allow, root="/"):
    """allow.json plus what the release ships. Lists are a union; a host grant the file names
    for the same app replaces the shipped one (a house whose override moves a path grants it as
    root). The file can widen what ships, never narrow it: removing a shipped grant is a release."""
    g = shipped()
    out = {**allow, **{k: list(dict.fromkeys([*allow.get(k, []), *g[k]])) for k in GRANT_LISTS}}
    out["host"] = _rooted({**g["host"], **(allow.get("host") or {})}, root)
    return out


# ------------------------------------------------------------ manifest
MANIFEST_KEYS = {"image", "ports", "env", "secrets", "volumes", "readonly_root", "tmpfs",
                 "probe", "limits", "run_as", "network", "rootful", "resources", "sidecars",
                 "shared", "capabilities", "args", "host", "host_names"}
# Where a rootless pod reaches the host: pasta maps this address to it (podman's own
# host.containers.internal). The host's LAN address is the pasta namespace's own inside the
# pod, so only ports the same user publishes answer there; Traefik and HMC do not.
ROOTLESS_HOST_GATEWAY = "169.254.1.2"
PROTOCOLS = ("tcp", "udp", "both")
# A8: what an LSIO or forgejo entrypoint needs to chown its data and drop
# to its user. Nothing else can be added; rootless they act only inside hmapps's subuid range.
CAPABILITIES = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID")
# S7a D4: what zerobyte needs to read the whole host and FUSE-mount snapshots (read any file,
# keep setuid bits and file caps on restore, mount); SYS_RAWIO is a disk exporter's SATA SMART
# read (HMC#315). Only a per-app host grant in allow.json
# admits them; nothing outside these two lists can be added at all.
HOST_CAPABILITIES = ("DAC_READ_SEARCH", "FSETID", "SETFCAP", "SYS_ADMIN", "SYS_RAWIO")
# A connector token is base64 of a small JSON object; nothing else is passed on.
TUNNEL_TOKEN = re.compile(r"^[A-Za-z0-9+/=_-]{32,4096}$")
APP_KEY = re.compile(r"^hma_[A-Za-z0-9_-]{43}$")              # contract 1.65 §4 App state
APP_KEY_ENV = re.compile(r"^[A-Z][A-Z0-9_]{0,62}_HMC_APP_KEY$")
PROBE_DEFAULTS = {"initial_delay": 10, "period": 30, "timeout": 10, "failures": 3}


def _int(v, lo, hi, what):
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise Refused(f"{what} must be an integer {lo}..{hi}")
    return v


def _probe(probe, what):
    """The probe's shape, defaults filled in; None stays None. The app's probe and a
    sidecar's are the same shape, so one reader."""
    if probe is None:
        return None
    # An exec probe runs inside the unprivileged container, so it grants
    # nothing the image does not already have.
    if (not isinstance(probe, dict) or "exec" not in probe
            or set(probe) - {"exec", *PROBE_DEFAULTS}):
        raise Refused(f"{what}: {{exec, initial_delay, period, timeout, failures}}")
    cmd = probe["exec"]
    if (not isinstance(cmd, list) or not 1 <= len(cmd) <= 8
            or not all(isinstance(a, str) and 1 <= len(a) <= 256 for a in cmd)):
        raise Refused(f"{what}.exec: 1 to 8 strings of at most 256 characters")
    return {"exec": list(cmd),
            "initial_delay": _int(probe.get("initial_delay", PROBE_DEFAULTS["initial_delay"]),
                                  0, 3600, f"{what}.initial_delay"),
            "period": _int(probe.get("period", PROBE_DEFAULTS["period"]),
                           1, 3600, f"{what}.period"),
            "timeout": _int(probe.get("timeout", PROBE_DEFAULTS["timeout"]),
                            1, 300, f"{what}.timeout"),
            "failures": _int(probe.get("failures", PROBE_DEFAULTS["failures"]),
                             1, 20, f"{what}.failures")}


def _sidecars(raw, volume_names):
    """At most 2 more containers of the app's image: same env, secret, security
    context and mounts, only the command (and an own probe) differ. A worker that
    shares the app's data is the case (hmbi's poller); anything that needs its own
    image, port or limit is a separate app."""
    if not isinstance(raw, list) or len(raw) > 2:
        raise Refused("sidecars: at most 2")
    out, seen = [], set()
    for s in raw:
        if (not isinstance(s, dict) or set(s) - {"name", "command", "probe", "readonly"}
                or not {"name", "command"} <= set(s)):
            raise Refused("sidecars: each is {name, command, probe?, readonly?}")
        name = s["name"]
        if (not isinstance(name, str) or not VOLUME_NAME.match(name)
                or name in SIDECAR_RESERVED or name in seen):
            raise Refused("sidecars: name is [a-z][a-z0-9-]{0,23}, distinct, "
                          "never app, postgres or tunnel")
        seen.add(name)
        cmd = s["command"]
        if (not isinstance(cmd, list) or not 1 <= len(cmd) <= 16
                or not all(isinstance(a, str) and 1 <= len(a) <= 256 for a in cmd)):
            raise Refused("sidecars.command: 1 to 16 strings of at most 256 characters")
        ro = s.get("readonly", [])
        if (not isinstance(ro, list) or not all(isinstance(n, str) for n in ro)
                or len(set(ro)) != len(ro) or not set(ro) <= volume_names):
            raise Refused("sidecars.readonly: distinct names from volumes")
        out.append({"name": name, "command": list(cmd),
                    "probe": _probe(s.get("probe"), "sidecars.probe"), "readonly": list(ro)})
    return out


def _shared(raw):
    """Folders other apps also read, under <root>/data/shared/<name>, mounted read
    only (G18). Read only is the whole grant: a subuid-mapped app cannot own a
    directory three apps read, so the folder is the operator's and world-readable."""
    if not isinstance(raw, list) or len(raw) > 4:
        raise Refused("shared: at most 4")
    out, seen = [], set()
    for s in raw:
        if (not isinstance(s, dict) or set(s) != {"name", "mount", "readonly"}
                or not isinstance(s["name"], str) or not VOLUME_NAME.match(s["name"])
                or s["name"] in seen
                or not isinstance(s["mount"], str) or not MOUNT.match(s["mount"])
                or ".." in s["mount"].split("/")):
            raise Refused("shared: each is {name: [a-z][a-z0-9-]{0,23}, mount: /path, "
                          "readonly: true}, a name once")
        if s["readonly"] is not True:
            raise Refused("shared.readonly must be true: a shared folder is never written")
        seen.add(s["name"])
        out.append({"name": s["name"], "mount": s["mount"], "readonly": True})
    return out


def validate(app, m, allow):
    """Return the manifest with defaults filled in, or raise Refused.

    Mirrors manifest.schema.json (tests/test_agent.py keeps the two in step) and
    adds what a schema cannot say: the allowlist checks of Part A5."""
    if not isinstance(m, dict):
        raise Refused("manifest must be an object")
    extra = set(m) - MANIFEST_KEYS
    if extra:
        raise Refused(f"unknown manifest field(s): {', '.join(sorted(extra))}")
    image = m.get("image")
    if not isinstance(image, str) or not IMAGE.match(image):
        raise Refused("image: not a valid reference")
    if not any(image.startswith(p) for p in allow["registries"]):
        raise Refused(f"image: registry not in the allowlist ({image})")
    rootful = m.get("rootful", False)
    if not isinstance(rootful, bool):
        raise Refused("rootful must be true or false")
    if rootful and not allowed(app, allow["rootful"]):
        raise Refused(f"rootful: {app} is not on the operator's allowlist")
    network = m.get("network", "bridge")
    if network not in ("bridge", "host"):
        raise Refused("network must be bridge or host")
    if network == "host" and not allowed(app, allow["host_network"]):
        raise Refused(f"network host: {app} is not on the operator's allowlist")
    ports = m.get("ports", [])
    if not isinstance(ports, list) or len(ports) > 8:
        raise Refused("ports: at most 8")
    out_ports = []
    for p in ports:
        if (not isinstance(p, dict) or not {"container", "host"} <= set(p)
                or set(p) - {"container", "host", "protocol"}):
            raise Refused("ports: each is {container, host, protocol?}")
        host = _int(p["host"], 1, 65535, "ports.host")
        if host < 1025 and not rootful:
            raise Refused("ports.host below 1025 needs a rootful (allowlisted) app")
        proto = p.get("protocol", "tcp")
        if proto not in PROTOCOLS:
            raise Refused("ports.protocol must be tcp, udp or both")
        out_ports.append({"container": _int(p["container"], 1, 65535, "ports.container"),
                          "host": host, "protocol": proto})
    # One host port and protocol twice is a pod that will not start; `both` is the two.
    bound = [(p["host"], t) for p in out_ports
             for t in (("tcp", "udp") if p["protocol"] == "both" else (p["protocol"],))]
    if len(set(bound)) != len(bound):
        raise Refused("ports: a host port is used twice for the same protocol")
    env = m.get("env", {})
    if not isinstance(env, dict) or len(env) > 64:
        raise Refused("env: an object of at most 64 names")
    for k, v in env.items():
        if not ENV_NAME.match(k) or not isinstance(v, str) or len(v) > 4096:
            raise Refused(f"env: bad entry {k!r}")
    secrets = m.get("secrets", [])
    if (not isinstance(secrets, list) or len(secrets) > 32
            or not all(isinstance(s, str) and ENV_NAME.match(s) for s in secrets)
            or len(set(secrets)) != len(secrets)):
        raise Refused("secrets: a list of distinct env names")
    if set(secrets) & set(env):
        raise Refused("secrets: a name is both a plain env and a secret")
    vols = m.get("volumes", [])
    if not isinstance(vols, list) or len(vols) > 6:
        raise Refused("volumes: at most 6")
    seen, mounts = set(), set()
    for v in vols:
        if (not isinstance(v, dict) or set(v) != {"name", "mount"}
                or not isinstance(v["name"], str) or not VOLUME_NAME.match(v["name"])
                or RESERVED_VOLUME.match(v["name"]) or v["name"] in seen
                or not isinstance(v["mount"], str) or not MOUNT.match(v["mount"])
                or ".." in v["mount"].split("/")):
            raise Refused("volumes: each is {name: [a-z][a-z0-9-]{0,23}, mount: /path}, "
                          "a name once, never tmpfs-<n>")
        seen.add(v["name"])
        mounts.add(v["mount"])
    shared = _shared(m.get("shared", []))
    mounts.update(sh["mount"] for sh in shared)
    sidecars = _sidecars(m.get("sidecars", []), seen)
    readonly_root = m.get("readonly_root", False)
    if not isinstance(readonly_root, bool):
        raise Refused("readonly_root must be true or false")
    tmpfs = m.get("tmpfs", [])
    if not isinstance(tmpfs, list) or len(tmpfs) > 2:
        raise Refused("tmpfs: at most 2")
    for t in tmpfs:
        if (not isinstance(t, dict) or set(t) != {"mount", "size_mb"}
                or not isinstance(t["mount"], str) or not MOUNT.match(t["mount"])
                or ".." in t["mount"].split("/")):
            raise Refused("tmpfs: each is {mount: /path, size_mb: 1..4096}")
        _int(t["size_mb"], 1, 4096, "tmpfs.size_mb")
        mounts.add(t["mount"])
    # Two mounts on one path is a pod that will not start; refuse it here.
    if len(mounts) != len(vols) + len(shared) + len(tmpfs):
        raise Refused("volumes/shared/tmpfs: a mount path is used twice")
    probe = _probe(m.get("probe"), "probe")
    limits = m.get("limits", {})
    if (not isinstance(limits, dict) or set(limits) - {"memory", "cpu"}
            or ("memory" in limits and not (isinstance(limits["memory"], str)
                                            and LIMIT_MEMORY.match(limits["memory"])))
            or ("cpu" in limits and not (isinstance(limits["cpu"], str)
                                         and LIMIT_CPU.match(limits["cpu"])))):
        raise Refused("limits: {memory: 64Mi|1Gi, cpu: 500m}")
    # G19: podman ignores emptyDir.sizeLimit, so the container's memory limit is the
    # only bound on what a tmpfs can take; without one a tmpfs is an unbounded RAM sink.
    if tmpfs and "memory" not in limits:
        raise Refused("tmpfs: needs limits.memory (podman ignores the tmpfs size, "
                      "the memory limit is the only bound on it)")
    host, grant = _host(app, m.get("host"), allow, rootful)
    run_as = m.get("run_as")
    if run_as is not None:
        # HMC#231: the podman socket belongs to the store's user, which a rootless pod sees as
        # uid 0 (hmapps itself, nothing more); the image's own user gets permission denied
        low = 0 if host.get("podman_socket") and not rootful else 1
        # A rootful pod's uid is the host's own, not a place in a subuid range: an app that writes
        # into another app's rootless tree (FileBrowser into Resilio's) must be that app's host uid.
        _int(run_as, low, 2**31 - 1 if rootful else 65535, "run_as")
    mounts.update(h["mount"] for h in host["paths"])
    mounts.update(host["devices"])
    if host.get("podman_socket"):
        mounts.add(SOCKET_MOUNT)
    if len(mounts) != (len(vols) + len(shared) + len(tmpfs) + len(host["paths"]) + len(host["devices"])
                       + bool(host.get("podman_socket"))):
        raise Refused("host: a mount path is used twice")
    caps = m.get("capabilities", [])
    if (not isinstance(caps, list) or len(set(caps)) != len(caps)
            or any(c not in CAPABILITIES + HOST_CAPABILITIES for c in caps)):
        raise Refused(f"capabilities: distinct names from {', '.join(CAPABILITIES)}"
                      f" (and {', '.join(HOST_CAPABILITIES)} with a host grant)")
    beyond = [c for c in caps if c in HOST_CAPABILITIES and c not in grant.get("capabilities", [])]
    if beyond:
        raise Refused(f"capabilities: {', '.join(beyond)} for {app} is not in the operator's host grant")
    # S7a Part A: a third-party image is configured by its arguments (Prometheus's listen
    # address and remote-write receiver). They replace the image's CMD, never its ENTRYPOINT,
    # so they grant nothing the image does not already run.
    args = m.get("args", [])
    if (not isinstance(args, list) or len(args) > 16
            or any(not isinstance(a, str) or not 1 <= len(a) <= 256 for a in args)):
        raise Refused("args: at most 16 strings of 1 to 256 characters")
    # S7a Part F (ward, 2026-10-11): Vaultwarden asks HMC's public name for the OIDC discovery,
    # which must match the issuer, so no other address will do; from a rootless bridge pod
    # that name reached nothing (ROOTLESS_HOST_GATEWAY). These names resolve to the host,
    # where Traefik answers them. Only where the pod is: an alias points at this host.
    names = m.get("host_names", [])
    if (not isinstance(names, list) or len(names) > 4
            or any(not isinstance(n, str) or not HOSTNAME.match(n) for n in names)):
        raise Refused("host_names: at most 4 DNS names")
    if names and network == "host":
        raise Refused("host_names: a host-network pod resolves names as the host does")
    res = m.get("resources")
    if res is not None and (not isinstance(res, dict) or set(res) - {"postgres", "tunnel", "hmc_key"}):
        raise Refused("resources: only postgres, tunnel and hmc_key")
    res = res or {}
    postgres = _postgres(app, res.get("postgres"), allow, env, secrets, network)
    tunnel = _tunnel(res.get("tunnel"), allow)
    hmc_key = _hmc_key(res.get("hmc_key"), env)
    resources = {k: v for k, v in (("postgres", postgres), ("tunnel", tunnel), ("hmc_key", hmc_key)) if v}
    return {"image": image, "ports": out_ports, "env": dict(env), "secrets": list(secrets),
            "volumes": [dict(v) for v in vols], "readonly_root": readonly_root,
            "tmpfs": [dict(t) for t in tmpfs], "shared": shared,
            "sidecars": sidecars, "probe": probe, "limits": dict(limits),
            "run_as": run_as, "network": network, "rootful": rootful,
            "capabilities": [c for c in CAPABILITIES + HOST_CAPABILITIES if c in caps],
            "resources": resources, "args": list(args), "host": host, "host_names": list(names)}


def _host(app, raw, allow, rootful):
    """S7a D4: host paths and devices, each exactly as the operator's per-app grant in
    allow.json names it (`host.<app>`). Returns the filled value and the grant. No "*": the
    wildcard of 1.09.0 answered the cost of editing the file per new app, and a host root is not
    something every new app should get. Rootful only, as the one app that needs it is."""
    grant = (allow.get("host") or {}).get(app) or {}
    if raw is None:
        return {"paths": [], "devices": []}, grant
    if not isinstance(raw, dict) or set(raw) - {"paths", "devices", "podman_socket"}:
        raise Refused("host: {paths, devices, podman_socket}")
    sock = raw.get("podman_socket", False)
    if not isinstance(sock, bool):
        raise Refused("host.podman_socket must be true or false")
    if not raw.get("paths") and not raw.get("devices") and not sock:
        return {"paths": [], "devices": []}, grant    # what validate itself fills in
    if not grant:
        raise Refused(f"host: {app} has no host grant on the operator's allowlist")
    # HMC#231: the podman API of the store the app runs in, for a container exporter. It is that
    # store's whole podman (hmapps's for a rootless app, root's for a rootful one), so it is a
    # host grant like the host root, and the only one a rootless app may hold: it gives no more
    # than the user the app already runs as.
    if sock and grant.get("podman_socket") is not True:
        raise Refused(f"host.podman_socket: not in {app}'s host grant")
    if not raw.get("paths") and not raw.get("devices"):
        return {"paths": [], "devices": [], "podman_socket": True}, grant
    if not rootful:
        raise Refused("host: only a rootful app gets host paths or devices")
    paths, devices = raw.get("paths", []), raw.get("devices", [])
    if not isinstance(paths, list) or len(paths) > 6:
        raise Refused("host.paths: at most 6")
    out = []
    for h in paths:
        if (not isinstance(h, dict) or set(h) != {"path", "mount", "readonly"}
                or not isinstance(h["path"], str) or not MOUNT.match(h["path"])
                or ".." in h["path"].split("/") or not isinstance(h["mount"], str)
                or not MOUNT.match(h["mount"]) or ".." in h["mount"].split("/")
                or not isinstance(h["readonly"], bool)):
            raise Refused("host.paths: each is {path: /host/path, mount: /path, readonly: bool}")
        mode = (grant.get("paths") or {}).get(h["path"]) or _under_root(app, h["path"], grant)
        if mode not in ("ro", "rw"):
            raise Refused(f"host.paths: {h['path']} is not in {app}'s host grant")
        if mode == "ro" and not h["readonly"]:
            raise Refused(f"host.paths: {h['path']} is granted read-only")
        out.append(dict(h))
    if (not isinstance(devices, list) or len(devices) > 2 or len(set(devices)) != len(devices)
            or not all(isinstance(d, str) and DEVICE.match(d) and ".." not in d.split("/")
                       for d in devices)):
        raise Refused("host.devices: at most 2 distinct /dev/... paths")
    stray = [d for d in devices if d not in (grant.get("devices") or [])]
    if stray:
        raise Refused(f"host.devices: {', '.join(stray)} is not in {app}'s host grant")
    return {"paths": out, "devices": list(devices), **({"podman_socket": True} if sock else {})}, grant


# Paths no root grant reaches, whatever `roots` says. For: a grant root written wide by mistake
# (or an operator's allow.json) must not hand out the host's own system and secret directories.
HOST_DENY = ("/", "/etc", "/root", "/cnfg", "/proc", "/sys", "/dev", "/run", "/boot", "/var", "/usr",
             "/bin", "/sbin", "/lib", "/lib64", "/opt", "/home")


def _under_root(app, path, grant):
    """The mode of a root grant (`host.<app>.roots`: {folder: ro|rw}) that holds `path` strictly
    below it, or None. An app whose folder list a person edits (HMC's FileBrowser mounts) cannot
    name each path in the grant; the path must be a directory that exists now, normalised, and
    never one of HOST_DENY or below it. For: the grant stays reviewed by root, the paths do not."""
    norm = os.path.normpath(path)
    if norm != path.rstrip("/") or any(norm == d or (d != "/" and norm.startswith(d + "/")) for d in HOST_DENY):
        return None
    for root, mode in (grant.get("roots") or {}).items():
        if norm.startswith(root.rstrip("/") + "/"):
            if not os.path.isdir(norm):
                raise Refused(f"host.paths: {path} is not a directory on this host")
            return mode
    return None


SOCKET_MOUNT = "/run/podman/podman.sock"


def podman_socket(cfg, rootful):
    """The host path of the podman API socket of the store an app runs in."""
    if rootful:
        return SOCKET_MOUNT
    user = cfg.get("rootless_user") or DEFAULT_CONFIG["rootless_user"]
    try:
        return f"/run/user/{pwd.getpwnam(user).pw_uid}/podman/podman.sock"
    except KeyError:
        raise Refused(f"host.podman_socket: no user {user} on this host") from None


# HMC#454 (docs/architecture.md): an app calls HMC at its origin through host_names, which
# lands on the host's Traefik. On an install without a public certificate that serves
# hmc-install's self-signed origin.crt, which no image trusts, so every app-to-HMC call failed
# CERTIFICATE_VERIFY_FAILED (testbox, 2026-11-15). Such a pod gets a bundle of the host's CAs plus
# origin.crt, in a directory, so a renewal's rename reaches running pods with no restart.
TRUST_MOUNT = "/etc/hmc-trust"
TRUST_ENV = ("CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE")
SYSTEM_CAS = ("/etc/ssl/ca-bundle.pem", "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt")
ORIGIN_DAYS = 825        # hmc-install's: the longest a client accepts a certificate for
ORIGIN_PORT = 443
RENEW_WAIT = 20          # seconds for Traefik to serve a renewed certificate


def origin_paths(cfg):
    """hmc-install's certificate and key, beside Traefik's dynamic directory."""
    certs = Path(cfg["traefik_dir"]).parent / "certs"
    return certs / "origin.crt", certs / "origin.key"


def trust_dir(cfg):
    # under data/: hmc-install's SELinux module labels it container_file_t, which a pod may read
    return data_dir(cfg, "hmc-trust")


def _decode(pem: bytes) -> dict:
    """subject, issuer, names, expiry and fingerprint of one PEM certificate. The stdlib decoder
    takes a file, and CI's image has no openssl command."""
    import ssl
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".pem") as f:
        f.write(pem)
        f.flush()
        d = ssl._ssl._test_decode_cert(f.name)
    flat = lambda rdns: ", ".join(f"{k}={v}" for rdn in rdns for k, v in rdn)
    return {"subject": flat(d.get("subject", ())), "issuer": flat(d.get("issuer", ())),
            "self_signed": d.get("subject") == d.get("issuer"),
            "names": [v for k, v in d.get("subjectAltName", ()) if k == "DNS"],
            "not_after": int(ssl.cert_time_to_seconds(d["notAfter"])),
            "sha256": hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem.decode())).hexdigest()}


def origin_own(cfg):
    """origin.crt's facts, or None where hmc-install wrote none (homesrv: a public wildcard)."""
    crt, _ = origin_paths(cfg)
    try:
        return _decode(crt.read_bytes())
    except (FileNotFoundError, ValueError, OSError):
        return None


def origin_managed(cfg):
    own = origin_own(cfg)
    return bool(own and own["self_signed"])


def _served(cfg, host):
    """The certificate Traefik serves for `host`, and whether it verifies against the host's CAs."""
    import ssl
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    with socket.create_connection((cfg["upstream"], ORIGIN_PORT), timeout=10) as s, \
            ctx.wrap_socket(s, server_hostname=host) as t:
        der = t.getpeercert(binary_form=True)
    out = _decode(ssl.DER_cert_to_PEM_cert(der).encode())
    try:
        with socket.create_connection((cfg["upstream"], ORIGIN_PORT), timeout=10) as s, \
                ssl.create_default_context().wrap_socket(s, server_hostname=host):
            out["public"] = True
    except ssl.SSLError:
        out["public"] = False
    return out


def trust_write(cfg):
    """The bundle: the host's CAs, then origin.crt. Rewritten only when it differs."""
    import ssl
    crt, _ = origin_paths(cfg)
    vp = ssl.get_default_verify_paths()
    system = next((Path(p) for p in (vp.cafile, vp.openssl_cafile, *SYSTEM_CAS) if p and Path(p).is_file()), None)
    if system is None:
        raise Refused("no system CA bundle on this host")
    text = (system.read_text().rstrip("\n") + "\n\n# hmc-agent: HMC's origin certificate (self-signed)\n"
            + crt.read_text().strip() + "\n")
    path = trust_dir(cfg) / "ca.pem"
    if not path.exists() or path.read_text() != text:
        _write(path, text)
    os.chmod(path.parent, 0o755)
    return path


def _trust_ensure(cfg, m):
    """Before a pod file is written: the directory its render mounts must exist."""
    if m.get("host_names") and origin_managed(cfg):
        trust_write(cfg)


def _postgres(app, pg, allow, env, secrets, network):
    """resources.postgres (S6 Part D): a postgres container in the app's own pod,
    data under <root>/data/<app>/postgres. The image repo is the operator's
    (allow.json `postgres_image`), the manifest picks only the major."""
    if pg is None:
        return None
    if not isinstance(pg, dict) or "shared" in pg:
        raise Refused("resources.postgres.shared: reserved, not in S6")
    if set(pg) - {"version", "image"} or not isinstance(pg.get("version"), str) \
            or not PG_VERSION.match(pg["version"]):
        raise Refused("resources.postgres: {version: \"17\"}, a major from 13 to 19")
    if not allow.get("postgres_image"):
        raise Refused("resources.postgres: no postgres_image on the operator's allowlist")
    image = f"{allow['postgres_image']}:{pg['version']}"
    # `image` is only ever the agent's own output read back (rollback re-validates
    # previous.json), so it must still be what today's allowlist gives.
    if pg.get("image", image) != image:
        raise Refused("resources.postgres.image: not the allowlisted postgres image")
    if network == "host":
        raise Refused("resources.postgres: not with network host (5432 would be the host's)")
    if "PGPASSWORD" not in secrets:
        raise Refused("resources.postgres: declare PGPASSWORD in secrets; HMC generates it")
    clash = [k for k in PG_ENV if k in env]
    if clash:
        raise Refused(f"env: {', '.join(clash)} are set by resources.postgres")
    return {"version": pg["version"], "image": image}


def _tunnel(t, allow):
    """resources.tunnel (S6 Part E): a cloudflared connector in the app's pod.
    HMC creates the tunnel and its DNS over the Cloudflare API; the agent only
    runs the connector. The image defaults to cloudflared:latest so a connector
    update needs no HMC release and no allowlist edit;
    podman kube play pulls a :latest image again on every start. An operator who wants a
    fixed version sets cloudflared_image in allow.json."""
    if t is None:
        return None
    if not isinstance(t, dict) or set(t) - {"image"}:
        raise Refused("resources.tunnel: {} (HMC sends the token as tunnel_token)")
    image = allow.get("cloudflared_image")
    if not image:
        raise Refused("resources.tunnel: cloudflared_image is empty on the operator's allowlist")
    if t.get("image", image) != image:
        raise Refused("resources.tunnel.image: not the allowlisted cloudflared image")
    return {"image": image}


def _hmc_key(k, env):
    """resources.hmc_key (contract 1.65 §4 App state): the env name the app reads its HMC app key
    from. The value arrives as the apply request's `app_key` and lives in its own secret
    <app>-hmc, so HMC can mint a new one at every Update without resending <app>-secret, whose
    values it does not hold."""
    if k is None:
        return None
    if not isinstance(k, dict) or set(k) != {"env"} or not isinstance(k["env"], str) \
            or not APP_KEY_ENV.match(k["env"]):
        raise Refused("resources.hmc_key: {env: \"<PREFIX>_HMC_APP_KEY\"} (HMC sends the key as app_key)")
    if k["env"] in env:
        raise Refused(f"resources.hmc_key: {k['env']} is also in env")
    return {"env": k["env"]}


# ------------------------------------------------------------ rendering
def _scalar(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    return json.dumps(v)        # a JSON string is a valid, fully quoted YAML scalar


def to_yaml(obj, indent=0):
    """Block YAML for dicts, lists and scalars. Every string is quoted, so no
    value HMC sends can be read back as YAML syntax."""
    pad = "  " * indent
    lines = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{k}:")
                lines.append(to_yaml(v, indent + 1))
            elif isinstance(v, (dict, list)):
                lines.append(f"{pad}{k}: {'{}' if isinstance(v, dict) else '[]'}")
            else:
                lines.append(f"{pad}{k}: {_scalar(v)}")
    else:
        for v in obj:
            if isinstance(v, dict) and v:
                inner = to_yaml(v, indent + 1).split("\n")
                lines.append(f"{pad}- {inner[0].lstrip()}")
                lines.extend(inner[1:])
            else:
                lines.append(f"{pad}- {_scalar(v)}")
    return "\n".join(lines)


def data_dir(cfg, app, name=None):
    p = Path(cfg["root"]) / "data" / app
    return p / name if name else p


def shared_dir(cfg, name):
    """A shared folder (G18) is not any app's: the operator makes it, the agent only reads it."""
    return Path(cfg["root"]) / "data" / "shared" / name


def kube_path(cfg, app, rootful=True):
    """Rootful (and every hand app): cnfg/pods/kube, as hm lays it out. Rootless:
    cnfg/apps/kube, because `kube play` runs as the rootless user and must read it,
    and cnfg/pods is closed to others (it holds other pods' keys). Root-owned
    either way: root never writes into a directory the rootless user owns."""
    return Path(cfg["root"]) / ("cnfg/pods/kube" if rootful else "cnfg/apps/kube") / f"{app}.yaml"


def state_dir(cfg, app):
    return Path(cfg["root"]) / "cnfg/pods/hmc-agent" / app


def secret_name(app):
    return f"{app}-secret"


def prev_secret_name(app):
    # The value secret.set replaced, for secret.restore when the app does not start (HMC#72).
    return f"{app}-secret-prev"


def tunnel_secret_name(app):
    # Its own secret: HMC holds no app secret value, so adding a tunnel to a
    # running app must not need <app>-secret resent.
    return f"{app}-tunnel"


def hmc_key_secret_name(app):
    # Its own secret, like the tunnel's: a new key at every Update needs no <app>-secret resent.
    return f"{app}-hmc"


def _liveness(p):
    return {"exec": {"command": p["exec"]}, "initialDelaySeconds": p["initial_delay"],
            "periodSeconds": p["period"], "timeoutSeconds": p["timeout"],
            "failureThreshold": p["failures"]}


def render(cfg, app, m):
    """The kube YAML for one validated manifest."""
    # `app`, not the app's name: every pod's main container is called the same.
    c = {"name": "app", "image": m["image"]}
    # .get: a current.json written before 1.37.0 has no key, and move renders from it
    if m.get("args"):
        c["args"] = list(m["args"])
    env = dict(m["env"])
    if m["resources"].get("postgres"):
        # Same pod, so localhost; PGPASSWORD reaches the app through the Secret.
        env.update(PGHOST="127.0.0.1", PGPORT="5432", PGUSER=app, PGDATABASE=app)
    # HMC#454: only where hmc-install's self-signed certificate is the origin's, so a host with a
    # public one (homesrv) renders as before; the manifest's own value wins
    trust = bool(m.get("host_names")) and origin_managed(cfg)
    if trust:
        for k in TRUST_ENV:
            env.setdefault(k, f"{TRUST_MOUNT}/ca.pem")
    if env:
        c["env"] = [{"name": k, "value": v} for k, v in sorted(env.items())]
    if m["resources"].get("hmc_key"):
        n = m["resources"]["hmc_key"]["env"]
        c.setdefault("env", []).append({"name": n, "valueFrom": {"secretKeyRef": {
            "name": hmc_key_secret_name(app), "key": n}}})
    if m["secrets"]:
        c["envFrom"] = [{"secretRef": {"name": secret_name(app)}}]
    sc = {"allowPrivilegeEscalation": False}
    if m["readonly_root"]:
        sc["readOnlyRootFilesystem"] = True
    sc["capabilities"] = {"drop": ["ALL"]}
    # .get: a current.json written before 1.16.0 has no key, and move renders from it
    if m.get("capabilities"):
        sc["capabilities"]["add"] = list(m["capabilities"])
    if m["run_as"] is not None:
        sc = {"runAsUser": m["run_as"], "runAsGroup": m["run_as"], **sc}
    # .get: as host below. Under SELinux a container_t process may not connect to the store's
    # socket and dies "permission denied" with no AVC logged; spc_t is podman's own answer for
    # a container that holds the podman API (docs/architecture.md, 2026-11-08)
    if (m.get("host") or {}).get("podman_socket"):
        sc["seLinuxOptions"] = {"type": "spc_t"}
    c["securityContext"] = sc
    if m["ports"]:
        c["ports"] = []
        for p in m["ports"]:
            # tcp stays without the key, so a pod rendered before `protocol` existed is
            # byte for byte the same; `both` is the two entries kube needs.
            for proto in {"tcp": [None], "udp": ["UDP"], "both": ["TCP", "UDP"]}[p["protocol"]]:
                c["ports"].append({"containerPort": p["container"], "hostPort": p["host"],
                                   **({"protocol": proto} if proto else {})})
    mem = [{"name": f"tmpfs-{i}", "mount": t["mount"], "size_mb": t["size_mb"]}
           for i, t in enumerate(m["tmpfs"], 1)]
    shared = [{"name": f"shared-{s['name']}", "mount": s["mount"], "shared": s["name"]}
              for s in m["shared"]]
    # S7a D4, .get: a current.json written before 1.43.0 has no key
    host = m.get("host") or {"paths": [], "devices": []}
    hostp = [{"name": f"host-{i}", "mount": h["mount"], "path": h["path"], "ro": h["readonly"]}
             for i, h in enumerate(host["paths"], 1)]
    devs = [{"name": f"dev-{i}", "mount": d, "path": d} for i, d in enumerate(host["devices"], 1)]
    sock = ([{"name": "podman-socket", "mount": SOCKET_MOUNT, "path": podman_socket(cfg, m["rootful"])}]
            if host.get("podman_socket") else [])
    trustv = [{"name": "hmc-trust", "mount": TRUST_MOUNT, "path": str(trust_dir(cfg)), "ro": True}] if trust else []
    # every shared mount is readOnly: the folder is the operator's, never an app's
    mounts = [{"name": v["name"], "mountPath": v["mount"],
               **({"readOnly": True} if "shared" in v or v.get("ro") else {})}
              for v in m["volumes"] + shared + mem + hostp + devs + sock + trustv]
    if mounts:
        c["volumeMounts"] = mounts
    if m["probe"]:
        c["livenessProbe"] = _liveness(m["probe"])
    if m["limits"]:
        c["resources"] = {"limits": {k: m["limits"][k] for k in ("memory", "cpu")
                                     if k in m["limits"]}}
    # restartPolicy, the app/hm-stack labels and enableServiceLinks are stated, never left
    # to podman's defaults.
    spec = {"restartPolicy": "Always", "enableServiceLinks": False}
    if m["network"] == "host":
        spec["hostNetwork"] = True
    if m.get("host_names"):
        spec["hostAliases"] = [{"ip": cfg["upstream"] if m["rootful"] else ROOTLESS_HOST_GATEWAY,
                                "hostnames": list(m["host_names"])}]
    spec["containers"] = [c]
    if mounts:
        spec["volumes"] = [{"name": v["name"],
                            "hostPath": {"path": str(data_dir(cfg, app, v["name"])),
                                         "type": "Directory"}} for v in m["volumes"]]
        spec["volumes"] += [{"name": v["name"],
                             "hostPath": {"path": str(shared_dir(cfg, v["shared"])),
                                          "type": "Directory"}} for v in shared]
        spec["volumes"] += [{"name": v["name"],
                             "emptyDir": {"medium": "Memory", "sizeLimit": f"{v['size_mb']}Mi"}}
                            for v in mem]
        spec["volumes"] += [{"name": v["name"], "hostPath": {"path": v["path"], "type": "Directory"}}
                            for v in hostp]
        # podman checks the type: a disk (/dev/sda) is a block device, FUSE and an NVMe
        # controller are character devices (HMC#315: the disk was refused as "not a character
        # device" at start)
        spec["volumes"] += [{"name": v["name"], "hostPath": {"path": v["path"], "type": (
            "BlockDevice" if Path(v["path"]).is_block_device() else "CharDevice")}}
                            for v in devs]
        spec["volumes"] += [{"name": v["name"], "hostPath": {"path": v["path"], "type": "Socket"}}
                            for v in sock]
        spec["volumes"] += [{"name": v["name"], "hostPath": {"path": v["path"], "type": "Directory"}}
                            for v in trustv]
    for sc_ in m["sidecars"]:
        # the app's own image, env, secret, security context and mounts: a worker,
        # not a second app. readOnly only where the manifest says (and on shared).
        side = {"name": sc_["name"], "image": c["image"], "command": sc_["command"]}
        for k in ("env", "envFrom", "securityContext"):
            if k in c:
                side[k] = c[k]
        if sc_["probe"]:
            side["livenessProbe"] = _liveness(sc_["probe"])
        if mounts:
            side["volumeMounts"] = [{**vm, "readOnly": True} if vm["name"] in sc_["readonly"] else vm
                                    for vm in mounts]
        spec["containers"].append(side)
    if m["resources"].get("postgres"):
        spec["containers"].append(render_postgres(app, m["resources"]["postgres"]))
        spec.setdefault("volumes", []).append(
            {"name": "postgres", "hostPath": {"path": str(data_dir(cfg, app, "postgres")),
                                              "type": "Directory"}})
    if m["resources"].get("tunnel"):
        spec["containers"].append(render_tunnel(app, m["resources"]["tunnel"]))
    pod = {"apiVersion": "v1", "kind": "Pod",
           "metadata": {"name": app, "labels": {"app": app, "hm-stack": app}}, "spec": spec}
    return (f"{MARKER}. Rendered from HMC's app manifest; change it in HMC, not here.\n"
            + to_yaml(pod) + "\n")


def render_postgres(app, pg):
    """The database container. It runs as the image's postgres uid from the
    start, so the entrypoint needs no capability to chown; PGDATA is a
    subdirectory because initdb wants an empty directory it can make 0700, and
    an explicit PGDATA is what postgres 18's image asks for as well."""
    return {"name": "postgres", "image": pg["image"],
            "env": [{"name": "PGDATA", "value": "/var/lib/postgresql/data/pgdata"},
                    {"name": "POSTGRES_DB", "value": app},
                    {"name": "POSTGRES_PASSWORD",
                     "valueFrom": {"secretKeyRef": {"name": secret_name(app), "key": "PGPASSWORD"}}},
                    {"name": "POSTGRES_USER", "value": app}],
            "securityContext": {"runAsUser": PG_UID, "runAsGroup": PG_UID,
                                "allowPrivilegeEscalation": False,
                                "capabilities": {"drop": ["ALL"]}},
            "volumeMounts": [{"name": "postgres", "mountPath": "/var/lib/postgresql/data"}],
            "livenessProbe": {"exec": {"command": ["pg_isready", "-U", app, "-d", app]},
                              "initialDelaySeconds": 30, "periodSeconds": 30,
                              "timeoutSeconds": 5, "failureThreshold": 3}}


def render_tunnel(app, t):
    """The connector. It only dials out to Cloudflare and reaches the app on
    localhost (same pod), so it needs no port and no capability."""
    return {"name": "cloudflared", "image": t["image"],
            "args": ["tunnel", "--no-autoupdate", "run"],
            "env": [{"name": "TUNNEL_TOKEN", "valueFrom": {"secretKeyRef": {
                "name": tunnel_secret_name(app), "key": "TUNNEL_TOKEN"}}}],
            "securityContext": {"allowPrivilegeEscalation": False,
                                "capabilities": {"drop": ["ALL"]}}}


# Restart=on-failure: a kube unit's start can lose a race at boot (systemd "result 'protocol'",
# testbox VM 2026-10-09, 1 boot in 2) and, with no restart, stays down until someone acts.
UNIT_SERVICE = "[Service]\nRestart=on-failure\nRestartSec=10\n\n"


def render_unit(cfg, app, rootful):
    return (f"{MARKER}\n[Unit]\nDescription={app} (deployed by HMC through hmc-agent)\n\n"
            f"[Kube]\nYaml={kube_path(cfg, app, rootful)}\n\n{UNIT_SERVICE}[Install]\nWantedBy=default.target\n")


def render_router(cfg, app, host, prefix, port, middlewares, auth_header=None):
    rule = f"Host(`{host}`)" + (f" && PathPrefix(`{prefix}`)" if prefix else "")
    # Not `hmc-<app>`: hm's hand-kept routers.yml already uses that name, and a
    # name defined in two files is dropped by Traefik (both copies), which is an
    # outage. A distinct name lets both run until the hand entry is removed.
    name = f"hmc-agent-{app}"
    router = {"rule": rule, "entryPoints": ["websecure"], "service": name, "tls": {}}
    mws, defs = list(middlewares), {}
    if auth_header:
        # S7a Part C: scoped forwardAuth, this app's router only (solution §7 keeps it off full
        # apps). HMC answers 200 with the user in `auth_header`, which replaces any copy the
        # client sent; only the Cookie goes to HMC. The second middleware then empties Cookie,
        # so HMC's session never reaches the backend. Both are defined here, not allowlisted:
        # the agent writes them, HMC only names the header.
        defs[f"{name}-auth"] = {"forwardAuth": {
            "address": f"http://{cfg['upstream']}:{cfg['hmc_port']}/_hmc/auth/verify/{app}",
            "authRequestHeaders": ["Cookie", "Accept"],
            "authResponseHeaders": [auth_header, "X-Remote-Groups"]}}
        defs[f"{name}-nocookie"] = {"headers": {"customRequestHeaders": {"Cookie": ""}}}
        mws += [f"{name}-auth", f"{name}-nocookie"]
    if mws:
        router["middlewares"] = mws
    if prefix:
        router["priority"] = 100
    http = {"routers": {name: router}}
    if defs:
        http["middlewares"] = defs
    http["services"] = {name: {"loadBalancer": {"servers": [
        {"url": f"http://{cfg['upstream']}:{port}"}]}}}
    return f"{MARKER}. Router for {app}; removed at unenroll.\n" + to_yaml({"http": http}) + "\n"


# ------------------------------------------------------------ state
def _owned(path):
    """The file exists and its first line is the agent's marker."""
    try:
        with open(path) as f:
            return f.readline().startswith(MARKER)
    except FileNotFoundError:
        return False


def owner(cfg, drv, app):
    """hmc, hand or absent. hand = a file exists that the agent did not write."""
    files = [kube_path(cfg, app), kube_path(cfg, app, False)] + drv.unit_paths(app)
    present = [p for p in files if Path(p).exists()]
    if not present:
        return "absent"
    return "hmc" if all(_owned(p) for p in present) else "hand"


def _write(path, text, mode=0o644):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "wb" if isinstance(text, bytes) else "w") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


# ------------------------------------------------------------ verbs
def need_app(req):
    app = req.get("app")
    if not isinstance(app, str) or not APP_NAME.match(app):
        raise Refused("app: not a valid app name")
    return app


def need_owned(cfg, drv, app):
    o = owner(cfg, drv, app)
    if o == "hand":
        raise Refused(f"{app} is hand-managed (its files are not the agent's); install it from the App Store instead")
    return o


def v_status(cfg, allow, drv, req):
    app = need_app(req)
    cur = _read_json(state_dir(cfg, app) / "current.json")
    prev = _read_json(state_dir(cfg, app) / "previous.json")
    # rootful and moved are what the page's Move to rootless fold reads: moved = a
    # rootful copy exists, so Keep rootless and Move back are on offer.
    return {"app": app, "owner": owner(cfg, drv, app),
            "image": cur and cur["image"], "previous": prev and prev["image"],
            "rootful": cur["rootful"] if cur else None,
            "moved": (state_dir(cfg, app) / "rootful" / "meta.json").exists(),
            **drv.status(app, cur["rootful"] if cur else Path(drv.unit_paths(app)[0]).exists(),
                         **({'metrics': True, **({'user': cfg.get('hmc_user','hmc')} if app=='hmc' else {})}
                            if req.get('metrics') is True else {}))}


# --- HMC#72: one secret value, write-only from HMC ------------------------------------
# HMC holds no app secret value (central.py). It replaces one name's value in <app>-secret,
# the rest carried over from what podman holds; the value travels in this request only and
# never enters the journal (SENT_ONLY). A hand app's secrets are SOPS files in hm (need_owned
# refuses), and HMC's own are not the agent's at all.

SECRET_MAX = 65536


def _secret_target(cfg, drv, req, named=True, allow_empty=False):
    app = need_app(req)
    if app == "hmc":
        raise Refused("hmc: HMC's own secrets are kept in hm's SOPS Secret, not changed here")
    need_owned(cfg, drv, app)
    cur = _read_json(state_dir(cfg, app) / "current.json")
    if not cur or (not allow_empty and not cur.get("secrets")):
        raise Refused(f"{app}: its manifest declares no secrets")
    name = req.get("name")
    if named and (not isinstance(name, str) or name not in cur["secrets"]):
        raise Refused("name: not one of the manifest's secrets (adding a name is a manifest change)")
    return app, cur, name


def v_secret_status(cfg, allow, drv, req):
    """Names and when podman last wrote the secret, so a change made by hand shows."""
    app, cur, _ = _secret_target(cfg, drv, req, named=False, allow_empty=True)
    return {"app": app, "names": sorted(cur["secrets"]),
            "secret_at": drv.secret_updated(app, cur["rootful"], secret_name(app)),
            "prev": drv.secret_updated(app, cur["rootful"], prev_secret_name(app)) is not None}


def v_secret_set(cfg, allow, drv, req):
    action = req.get("action", "set")
    if action not in ("set", "create", "delete"):
        raise Refused("action: set, create or delete")
    app, cur, name = _secret_target(cfg, drv, req, named=action != "create", allow_empty=action == "create")
    value = req.get("value")
    if action != "delete" and (not isinstance(value, str) or not value or len(value) > SECRET_MAX or "\x00" in value):
        raise Refused("value: a non-empty string")
    if not isinstance(name, str) or not ENV_NAME.fullmatch(name):
        raise Refused("name: an uppercase environment variable")
    if action == "create" and name in cur["secrets"]:
        raise Refused("name: already exists; use Set in its fold")
    held = drv.get_secret(app, cur["rootful"], secret_name(app))
    if held is None and cur["secrets"]:
        raise Refused(f"{app}: podman holds no {secret_name(app)}")
    held = held or {}
    names = list(cur["secrets"])
    changed = dict(held)
    if action == "delete":
        names.remove(name)
        changed.pop(name, None)
    else:
        changed[name] = value
        if action == "create":
            names.append(name)
    manifest = validate(app, {**cur, "secrets": names}, allow)
    st = state_dir(cfg, app)
    drv.put_secret(app, cur["rootful"], prev_secret_name(app), held)
    _write(st / "secret-previous.json", json.dumps(cur), 0o600)
    try:
        drv.put_secret(app, cur["rootful"], secret_name(app), changed)
        _apply(cfg, allow, drv, app, manifest, None, keep_secret=True, cur=cur)
        _write(st / "current.json", json.dumps(manifest), 0o600)
    except Exception:
        # Restore both declaration and values after a driver/apply failure. The
        # secret snapshot stays available for an explicit recovery if this fails.
        drv.put_secret(app, cur["rootful"], secret_name(app), held)
        _apply(cfg, allow, drv, app, cur, None, keep_secret=True, cur=cur)
        raise
    return {"app": app, "name": name, "names": names,
            "secret_at": drv.secret_updated(app, cur["rootful"], secret_name(app))}


def v_secret_restore(cfg, allow, drv, req):
    app, cur, _ = _secret_target(cfg, drv, req, named=False, allow_empty=True)
    prev = drv.get_secret(app, cur["rootful"], prev_secret_name(app))
    if prev is None:
        raise Refused(f"{app}: no previous secret value is kept")
    st = state_dir(cfg, app)
    manifest = _read_json(st / "secret-previous.json") or cur
    drv.put_secret(app, cur["rootful"], secret_name(app), prev)
    _apply(cfg, allow, drv, app, manifest, None, keep_secret=True, cur=cur)
    _write(st / "current.json", json.dumps(manifest), 0o600)
    drv.remove_secret(app, cur["rootful"], prev_secret_name(app))
    return {"app": app, "secret_at": drv.secret_updated(app, cur["rootful"], secret_name(app))}


def v_secret_reveal(cfg, allow, drv, req):
    """Break the glass in HMC: the one value, for HMC to show once. HMC gates it (off by
    default, re-authentication, a reason, an alarm); the agent's part is the same refusals."""
    app, cur, name = _secret_target(cfg, drv, req)
    held = drv.get_secret(app, cur["rootful"], secret_name(app))
    if held is None or name not in held:
        raise Refused(f"{app}: podman holds no value for {name}")
    return {"app": app, "name": name, "value": held[name]}


def v_plan(cfg, allow, drv, req):
    app = need_app(req)
    m = validate(app, req.get("manifest"), allow)
    path = kube_path(cfg, app)
    old = path.read_text() if path.exists() else ""
    new = render(cfg, app, m)
    return {"app": app, "owner": owner(cfg, drv, app), "changed": old != new, "yaml": new}


def _user_name(uid):
    try:
        return f"{pwd.getpwuid(uid).pw_name} (uid {uid})"
    except KeyError:
        return f"uid {uid}"


def throwaway(cfg, app):
    """The marker of an inflow run's instance (HMC#507): written by the fs.ensure that made its
    folder, and the only thing that lets `remove` delete data."""
    return state_dir(cfg, app) / "throwaway.json"


def _mark_throwaway(cfg, app):
    if not THROWAWAY.match(app):
        raise Refused("throwaway: only for an app named <app>load")
    if data_dir(cfg, app).exists() or state_dir(cfg, app).exists():
        raise Refused(f"{app} is already here: a throwaway app starts with no data and no state")
    state_dir(cfg, app).mkdir(parents=True, mode=0o700)
    throwaway(cfg, app).write_text(json.dumps({"at": int(time.time())}))


def v_fs_ensure(cfg, allow, drv, req):
    app = need_app(req)
    m = validate(app, req.get("manifest"), allow)
    if req.get("throwaway") is True:
        _mark_throwaway(cfg, app)
    uid = drv.host_uid(m["run_as"] or 0, m["rootful"])
    made = []
    base = data_dir(cfg, app)
    # Existing directories are left exactly as they are: a restore (§14) may
    # have put data there first, and its ownership is the restore's to set.
    # Unless another user owns the folder: the old hand runner's /data/ci (hmci, 0750)
    # was kept, the rootless user could not open it, and the unit failed with
    # "faccessat ... permission denied" after HMC had written everything (2026-11-09).
    # Only a folder the rootless user cannot search is refused: every app moved from a
    # rootful pod keeps its old uid on the base folder (hmfoto 10172, 0755) with subuid-owned
    # volumes inside, and the bare owner test refused all four hmedia refreshes to 6.35.0.
    if (base.exists() and drv.foreign_owner(base.stat().st_uid, m["rootful"])
            and not base.stat().st_mode & stat.S_IXOTH):
        raise Refused(f"{base} belongs to {_user_name(base.stat().st_uid)}, not to this app's "
                      f"user: move it aside or take the app over first")
    names = list(LAYOUT) + [v["name"] for v in m["volumes"] if v["name"] not in LAYOUT]
    for d in [base] + [base / n for n in names]:
        if not d.exists():
            d.mkdir(parents=True, mode=0o750)
            if d == base:
                # o+x without o+r: rootless podman reaches each volume as the rootless
                # user, which is not the app's subuid; 0750 here stopped hmtree's move.
                os.chmod(d, 0o751)
            if os.geteuid() == 0:
                os.chown(d, uid, uid)
            if d != base:
                made.append(d.name)
    if m["resources"].get("postgres"):
        d = base / "postgres"
        if not d.exists():
            d.mkdir(mode=0o700)
            if os.geteuid() == 0:
                pg = drv.host_uid(PG_UID, m["rootful"])
                os.chown(d, pg, pg)
            made.append(d.name)
    return {"app": app, "path": str(base), "created": made, "uid": uid}


def _need_layout(cfg, app, m):
    names = [v["name"] for v in m["volumes"]] + (["postgres"] if m["resources"].get("postgres") else [])
    missing = [n for n in names if not data_dir(cfg, app, n).is_dir()]
    if missing:
        raise Refused(f"layout missing ({', '.join(missing)}): run fs.ensure first")
    # fs.ensure never makes these: a shared folder is the operator's, world-readable,
    # and an agent that created or chowned one could hand an app write access to it.
    gone = [s["name"] for s in m["shared"] if not shared_dir(cfg, s["name"]).is_dir()]
    if gone:
        raise Refused(f"shared folder missing ({', '.join(gone)}): the operator creates "
                      f"<root>/data/shared/<name>, the agent never does")
    # S7a D4: a granted host path is the operator's; the agent never creates one either.
    host = m.get("host") or {"paths": [], "devices": []}
    gone = [h["path"] for h in host["paths"] if not Path(h["path"]).is_dir()]
    # a disk is a block device (/dev/sda), FUSE and an NVMe controller character ones (HMC#315)
    gone += [d for d in host["devices"] if not (Path(d).is_char_device() or Path(d).is_block_device())]
    if host.get("podman_socket"):
        sock = podman_socket(cfg, m["rootful"])
        if not Path(sock).is_socket():
            gone.append(f"{sock}: enable podman.socket for that user")
    if gone:
        raise Refused(f"host path or device missing ({', '.join(gone)})")


def _apply(cfg, allow, drv, app, m, secrets, keep_secret=False, tunnel_token=None, cur=None, app_key=None):
    _need_layout(cfg, app, m)
    had_tunnel = bool(cur and (cur.get("resources") or {}).get("tunnel"))
    had_key = bool(cur and (cur.get("resources") or {}).get("hmc_key"))
    if m["resources"].get("hmc_key"):
        if app_key is None and not had_key:
            raise Refused("resources.hmc_key: send app_key (no app key is held)")
        if app_key is not None and (not isinstance(app_key, str) or not APP_KEY.match(app_key)):
            raise Refused("app_key: not an HMC app key")
    elif app_key is not None:
        raise Refused("app_key: the manifest has no resources.hmc_key")
    if m["resources"].get("tunnel"):
        if tunnel_token is None and not had_tunnel:
            raise Refused("resources.tunnel: send tunnel_token (no connector token is held)")
        if tunnel_token is not None and (not isinstance(tunnel_token, str)
                                         or not TUNNEL_TOKEN.match(tunnel_token)):
            raise Refused("tunnel_token: not a connector token")
    elif tunnel_token is not None:
        raise Refused("tunnel_token: the manifest has no resources.tunnel")
    if m["secrets"] and not keep_secret:
        if not isinstance(secrets, dict) or set(secrets) != set(m["secrets"]) \
                or not all(isinstance(v, str) for v in secrets.values()):
            raise Refused("secrets: send exactly the declared names with string values")
        drv.put_secret(app, m["rootful"], secret_name(app), secrets)
    if tunnel_token is not None:
        drv.put_secret(app, m["rootful"], tunnel_secret_name(app), {"TUNNEL_TOKEN": tunnel_token})
    if app_key is not None:
        drv.put_secret(app, m["rootful"], hmc_key_secret_name(app), {m["resources"]["hmc_key"]["env"]: app_key})
    _trust_ensure(cfg, m)
    _write(kube_path(cfg, app, m["rootful"]), render(cfg, app, m))
    drv.install_unit(app, m["rootful"], render_unit(cfg, app, m["rootful"]))
    drv.restart(app, m["rootful"])
    if had_tunnel and not m["resources"].get("tunnel"):
        drv.remove_secret(app, m["rootful"], tunnel_secret_name(app))
    if had_key and not m["resources"].get("hmc_key"):
        drv.remove_secret(app, m["rootful"], hmc_key_secret_name(app))


def v_apply(cfg, allow, drv, req):
    app = need_app(req)
    m = validate(app, req.get("manifest"), allow)
    need_owned(cfg, drv, app)
    st = state_dir(cfg, app)
    cur = _read_json(st / "current.json")
    if cur and cur["rootful"] != m["rootful"]:
        raise Refused("rootful cannot change in an apply; that is a move (S6b)")
    # An image update (Part B2) keeps the secret podman already holds: HMC never
    # stores a value, so it has none to resend. Only the same names can be kept.
    keep = req.get("keep_secret") is True
    if keep and (not cur or sorted(cur["secrets"]) != sorted(m["secrets"])):
        raise Refused("keep_secret: only an update that keeps the current secret names")
    _apply(cfg, allow, drv, app, m, req.get("secrets"), keep_secret=keep,
           tunnel_token=req.get("tunnel_token"), cur=cur, app_key=req.get("app_key"))
    if cur and cur != m:
        _write(st / "previous.json", json.dumps(cur, indent=1), 0o600)
    _write(st / "current.json", json.dumps(m, indent=1), 0o600)
    return {"app": app, "image": m["image"], "previous": cur and cur["image"]}


def v_rollback(cfg, allow, drv, req):
    """Re-apply the previous manifest. Image and declaration only: the secret
    stays the current one, and data is never touched (§15, Part B3)."""
    app = need_app(req)
    need_owned(cfg, drv, app)
    st = state_dir(cfg, app)
    prev, cur = _read_json(st / "previous.json"), _read_json(st / "current.json")
    if not prev:
        raise Refused(f"{app} has no previous manifest to roll back to")
    m = validate(app, prev, allow)      # the allowlist may have shrunk since
    if m["resources"].get("tunnel") and not ((cur or {}).get("resources") or {}).get("tunnel"):
        # The connector token went with the tunnel; HMC publishes again instead.
        raise Refused(f"{app}: the previous manifest has a tunnel the current one dropped")
    if m["resources"].get("hmc_key") and not ((cur or {}).get("resources") or {}).get("hmc_key"):
        raise Refused(f"{app}: the previous manifest has an HMC app key the current one dropped")
    _apply(cfg, allow, drv, app, m, None, keep_secret=True, cur=cur)
    _write(st / "previous.json", json.dumps(cur, indent=1), 0o600)
    _write(st / "current.json", json.dumps(m, indent=1), 0o600)
    return {"app": app, "image": m["image"], "previous": cur and cur["image"]}


def v_pull(cfg, allow, drv, req):
    app = need_app(req)
    cur = _read_json(state_dir(cfg, app) / "current.json") or {}
    image = req.get("image")
    rootful = req.get("rootful", cur.get("rootful", False))
    # The image check is validate's own, run on a manifest made of just the image.
    validate(app, {"image": image, "rootful": rootful}, allow)
    if image.startswith("localhost/"):
        # Built on this host: there is no registry to pull from, and podman
        # would only fail trying. The update goes straight to apply.
        return {"app": app, "image": image, "skipped": True}
    return {"app": app, "image": image, "id": drv.pull(image, rootful)}


def v_restart(cfg, allow, drv, req):
    app = need_app(req)
    if need_owned(cfg, drv, app) == "absent":
        raise Refused(f"{app} is not deployed")
    cur = _read_json(state_dir(cfg, app) / "current.json") or {}
    drv.restart(app, cur.get("rootful", False))
    return {"app": app, "restarted": True}


def v_stop(cfg, allow, drv, req):
    """Stop the unit and nothing else (docs/architecture.md: ChatOps' /stop). The app
    stays deployed; `restart` starts it again. A boot starts it too: a stop is for now, not an
    uninstall."""
    app = need_app(req)
    if need_owned(cfg, drv, app) == "absent":
        raise Refused(f"{app} is not deployed")
    cur = _read_json(state_dir(cfg, app) / "current.json") or {}
    drv.stop(app, cur.get("rootful", False))
    return {"app": app, "stopped": True}


def v_logs(cfg, allow, drv, req):
    app = need_app(req)
    if need_owned(cfg, drv, app) == "absent":
        raise Refused(f"{app} is not deployed")
    lines = req.get("lines", 50)
    if not isinstance(lines, int) or isinstance(lines, bool) or lines < 1:
        raise Refused("lines must be a positive integer")
    cur = _read_json(state_dir(cfg, app) / "current.json") or {}
    rootful = cur.get("rootful", False)
    text = drv.logs(app, rootful, min(lines, LOG_MAX))
    return {"app": app, "lines": _unsecret(drv, app, rootful, text).splitlines()[-LOG_MAX:]}


LOG_SECRET_MIN = 8      # a shorter value matches ordinary words


def _unsecret(drv, app, rootful, text):
    """The app's own secret values blanked out of its log (step 3 Part C). A log reaches
    ChatOps and then Telegram, and the agent is the one side that holds the values: hm's root
    hmctl did this from the deployed Secrets, and the HMChatOps pod can read none of them. An
    app with no secret the agent wrote (a hand app) keeps its log as it is."""
    try:
        held = drv.get_secret(app, rootful, secret_name(app)) or {}
    except drv.Failed:
        held = {}
    for v in sorted({v for v in held.values() if isinstance(v, str) and len(v) >= LOG_SECRET_MIN},
                    key=len, reverse=True):
        text = text.replace(v, REDACTED)
    return text


RUN_ARGV_MAX = 16
RUN_TEXT_MAX = 64 * 1024     # the argv together, the stdin, and the stdout returned
RUN_TIMEOUT = 60
RUN_ERR_TAIL = 300


def v_run(cfg, allow, drv, req):
    """S7a D5a: one command in a one-off container made from the app's CURRENT manifest:
    its image, run_as, its own data volumes, its tmpfs, its read-only root and network
    mode, and nothing else (no secrets, shared folders, host paths, devices or
    capabilities). It adds no power: HMC can already set the manifest's args and deploy
    it. It exists because a CLI-only product (tvblock) needs its setup run when it is
    not running at all, which is when `exec` cannot reach it. The stdin carries what a
    person typed (an API key), so it is SENT_ONLY and never hashed into the audit."""
    app = need_app(req)
    if need_owned(cfg, drv, app) == "absent":
        raise Refused(f"{app} is not deployed")
    cur = _read_json(state_dir(cfg, app) / "current.json")
    if not cur:
        raise Refused(f"{app} has no current manifest")
    argv, stdin = req.get("argv"), req.get("stdin", "")
    if (not isinstance(argv, list) or not 1 <= len(argv) <= RUN_ARGV_MAX
            or not all(isinstance(a, str) and "\0" not in a for a in argv)
            or sum(len(a) for a in argv) > RUN_TEXT_MAX):
        raise Refused(f"argv: 1 to {RUN_ARGV_MAX} strings, {RUN_TEXT_MAX} characters in all")
    if not isinstance(stdin, str) or len(stdin) > RUN_TEXT_MAX:
        raise Refused(f"stdin: text, at most {RUN_TEXT_MAX} characters")
    rootful = cur.get("rootful", False)
    args = ["--security-opt", "no-new-privileges", "--cap-drop", "all",
            "--entrypoint", argv[0]]
    if cur.get("network") == "host":
        args += ["--network", "host"]
    if cur.get("run_as") is not None:
        args += ["--user", str(cur["run_as"])]
    if cur.get("readonly_root"):
        args += ["--read-only"]
    for t in cur.get("tmpfs", []):
        args += ["--tmpfs", f"{t['mount']}:size={t['size_mb']}m"]
    for v in cur.get("volumes", []):
        args += ["-v", f"{data_dir(cfg, app, v['name'])}:{v['mount']}"]
    code, out, err = drv.run_once(args + [cur["image"]] + argv[1:], rootful, stdin, RUN_TIMEOUT)
    return {"app": app, "exit": code, "stdout": out[:RUN_TEXT_MAX],
            "stderr": err.strip()[-RUN_ERR_TAIL:]}


# What a log line shows where a secret value stood (_scrub_log).
REDACTED = "REDACTED"


# ------------------------------------------------------------ move (docs/architecture.md)
# rootful -> rootless, reversibly: the rootful files are copied to <state>/rootful/ first
# and unmove puts them back. The agent holds no secret
# value, so the Secret travels store to store inside the driver.
def _move_images(m):
    """Every image a rootless pod of this app pulls: the app's (its sidecars share it),
    then postgres and cloudflared."""
    return [m["image"]] + [r["image"] for r in
                           (m["resources"].get("postgres"), m["resources"].get("tunnel")) if r]


MOVE_STEPS = [
    "copy the images into the rootless store",
    "stop the rootful unit and keep a copy of its files",
    "hand the data directories to the rootless user",
    "copy the secrets and write the rootless kube file and unit",
    "start it rootless",
]


def _move_check(cfg, allow, drv, app):
    """Everything a move can be refused for before it touches anything: raises Refused for
    a hard stop, returns (why, m, images) where why lists every soft refusal at once."""
    st = state_dir(cfg, app)
    if (st / "rootful").exists():
        raise Refused(f"{app} has a rootful copy already; unmove or finalize it first")
    if need_owned(cfg, drv, app) == "absent":
        raise Refused(f"{app} is not deployed")
    cur = _read_json(st / "current.json")
    if not cur:
        raise Refused(f"{app} has no current manifest")
    if not cur["rootful"]:
        raise Refused(f"{app} is already rootless")
    # `app in`, not allowed(): "*" lets every app be rootful if asked, it must not also
    # pin every app there, or no app could ever move while the live policy holds "*".
    if app in allow["rootful"]:
        raise Refused(f"{app} is named on the operator's rootful list; it stays rootful")
    # The same manifest, asked for as rootless: the allowlist and the port rule apply again.
    m = validate(app, {**cur, "rootful": False}, allow)
    images = _move_images(m)
    why = []
    start = drv.unprivileged_port_start()
    low = sorted({p["host"] for p in m["ports"] if p["host"] <= start})
    if low:
        why.append(f"host port {', '.join(map(str, low))} is not above {start} "
                   f"(ip_unprivileged_port_start)")
    if m["network"] == "host":
        why.append("network host cannot be rootless")
    if not drv.has_subuid():
        why.append("the rootless user has no subuid range")
    if not drv.has_linger():
        why.append("the rootless user has no linger (its units would stop at logout)")
    need = 2 * sum(drv.image_size(i) for i in images)
    free = drv.rootless_free_bytes()
    if free < need:
        why.append(f"free disk under the rootless store is {free} bytes, "
                   f"2 x the image size is {need}")
    return why, m, images


def _owner_uids(drv, path, m):
    """The container uids whose files move. With run_as, that uid alone. Without it the
    image starts as root and drops to a uid of its own choosing (LSIO PUID, forgejo
    USER_UID), so every owner found is the app's: rootful, container uid = host uid.
    Only uid = gid pairs are mapped (`chown --from=n:n`); a mixed pair is refused.
    Refused too: a named ACL entry, which keeps a rootful host uid that the rootless
    pod never has, and with run_as a file owned by anyone but run_as or root, which
    stays behind unmapped (tvblock, 2026-10-06: data owned 10002, read by 10010
    through an ACL; the move ran and rolled back on "Permission denied")."""
    acl = drv.acl_paths(path)
    if acl:
        raise Refused(f"{path}: {len(acl)} path(s) carry a named ACL entry (e.g. {acl[0]}); "
                      f"own the files by the app's uid and remove the ACL (setfacl -R -b)")
    pairs = drv.owners(path)
    if m["run_as"]:
        foreign = sorted(p for p in pairs if p not in ((m["run_as"],) * 2, (0, 0)))
        if foreign:
            raise Refused(f"{path}: owned by {', '.join(f'{u}:{g}' for u, g in foreign)}, "
                          f"not run_as {m['run_as']}; those files would stay unmapped")
        return [m["run_as"]]
    mixed = sorted(p for p in pairs if p[0] != p[1])
    if mixed:
        raise Refused(f"{path}: owner uid and gid differ ({', '.join(f'{u}:{g}' for u, g in mixed)})")
    return sorted({u for u, _ in pairs})


def _need_search(cfg, drv, paths):
    """Rootless podman opens each hostPath as the rootless user itself, before any
    mapping, so every directory from <root>/data down to the volume's parent must
    be searchable by it: other-x, or owned by it (the volume itself is not: hmtrip's
    is 0750 under a subuid and runs). hmtree's /data/hmtree was 0750 owned
    by its rootful uid; the move stopped the app and the start failed with
    "faccessat /data/hmtree/data: permission denied" (op 33, rolled back)."""
    own = drv.host_uid(0, False)
    top = Path(cfg["root"]) / "data"
    shut = []
    for p in paths:
        for d in p.parents:         # the volume itself is reached, not searched
            st = d.stat()
            if not (st.st_mode & stat.S_IXOTH or st.st_uid == own) and str(d) not in shut:
                shut.append(str(d))
            if d == top:
                break
    if shut:
        raise Refused(f"not searchable by the rootless user: {', '.join(shut)} "
                      f"(chmod o+x, which lists nothing)")


def _move_prepare(cfg, drv, app, m):
    """The checks that need the layout: -> (mapping, kube path, unit path, secrets)."""
    _need_layout(cfg, app, m)
    # Every uid is mapped before anything stops: a uid outside the subuid range
    # fails here, not with the app down and half its files chowned.
    dirs = [(data_dir(cfg, app, v["name"]), _owner_uids(drv, data_dir(cfg, app, v["name"]), m))
            for v in m["volumes"]]
    _need_search(cfg, drv, [p for p, _ in dirs])
    if m["resources"].get("postgres"):
        dirs.append((data_dir(cfg, app, "postgres"), [PG_UID]))
    mapping = [{"path": str(p), "from": drv.host_uid(u, True), "to": drv.host_uid(u, False)}
               for p, us in dirs for u in us]
    # A later pass must not pick up what an earlier one just moved (--from=to).
    if {e["to"] for e in mapping} & {e["from"] for e in mapping}:
        raise Refused(f"{app}: a volume holds files already owned by a rootless uid")
    kp = kube_path(cfg, app)
    unit = Path(drv.unit_paths(app)[0])
    if not kp.exists() or not unit.exists():
        raise Refused(f"{app}: its rootful kube file or unit is missing")
    secrets = ([secret_name(app)] if m["secrets"] else []) + \
              ([tunnel_secret_name(app)] if m["resources"].get("tunnel") else []) + \
              ([hmc_key_secret_name(app)] if m["resources"].get("hmc_key") else [])
    return mapping, kp, unit, secrets


def v_move(cfg, allow, drv, req):
    """`dry_run: true` runs the checks only and answers {refusals, steps}: the page shows
    them before it enables the button, so the operator reads why before pressing."""
    app = need_app(req)
    dry = req.get("dry_run", False)
    if not isinstance(dry, bool):
        raise Refused("dry_run: must be true or false")
    st = state_dir(cfg, app)
    if dry:
        try:
            why, m, _ = _move_check(cfg, allow, drv, app)
            if not why:
                _move_prepare(cfg, drv, app, m)
        except Refused as e:
            why = [str(e)]
        except drv.Failed as e:
            why = [f"host: {e}"]
        # pinned: named on the operator's rootful list, which the page answers with no
        # section at all rather than a refusal the operator cannot act on from there
        return {"app": app, "dry_run": True, "refusals": why, "steps": MOVE_STEPS,
                "pinned": app in allow["rootful"]}
    why, m, images = _move_check(cfg, allow, drv, app)
    if why:
        raise Refused(f"{app} cannot move: " + "; ".join(why))
    cur = _read_json(st / "current.json")
    mapping, kp, unit, secrets = _move_prepare(cfg, drv, app, m)
    for i in images:                    # before the stop: a failed copy costs no downtime
        drv.copy_image(i)
    rd = st / "rootful"
    rd.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(rd, 0o700)
    mode = stat.S_IMODE(kp.stat().st_mode)
    _write(rd / "kube.yaml", kp.read_bytes(), 0o600)    # 0600: the copy of a file the app reads
    _write(rd / "unit.kube", unit.read_text(), 0o600)
    # meta last: a copy without it is a half-made one, and unmove refuses it
    _write(rd / "meta.json", json.dumps({"mode": mode, "mapping": mapping, "images": images,
                                         "secrets": secrets, "current": cur}), 0o600)
    drv.remove_unit(app, True)          # stops the pod, then drops the unit
    kp.unlink()
    for e in mapping:                   # only files the app uid owns: --from=n:n
        drv.chown(e["path"], e["from"], e["to"])
    for name in secrets:
        drv.copy_secret(app, name)
    _trust_ensure(cfg, m)
    _write(kube_path(cfg, app, False), render(cfg, app, m))
    drv.install_unit(app, False, render_unit(cfg, app, False))
    drv.restart(app, False)
    (st / "previous.json").unlink(missing_ok=True)      # it is the rootful manifest; rollback must not revive that
    _write(st / "current.json", json.dumps(m, indent=1), 0o600)
    return {"app": app, "moved": True, "image": m["image"], "chowned": len(mapping)}


def _need_rootful_copy(st, app):
    rd = st / "rootful"
    meta = _read_json(rd / "meta.json")
    if not meta or not (rd / "kube.yaml").exists() or not (rd / "unit.kube").exists():
        raise Refused(f"{app} has no rootful copy")
    return rd, meta


def v_unmove(cfg, allow, drv, req):
    app = need_app(req)
    need_owned(cfg, drv, app)       # not "absent"-checked: a move that stopped half way has no unit
    st = state_dir(cfg, app)
    rd, meta = _need_rootful_copy(st, app)
    drv.remove_unit(app, False)
    kube_path(cfg, app, False).unlink(missing_ok=True)
    for name in meta["secrets"]:
        drv.remove_secret(app, False, name)
    for e in reversed(meta["mapping"]):  # --from=mapped: files the app made since stay the app's
        drv.chown(e["path"], e["to"], e["from"])
    _write(kube_path(cfg, app), (rd / "kube.yaml").read_bytes(), meta["mode"])
    drv.install_unit(app, True, (rd / "unit.kube").read_text())
    drv.restart(app, True)
    # Only after the rootful files are back and running: a failed restart leaves
    # the copy in place so unmove can be tried again.
    (st / "previous.json").unlink(missing_ok=True)
    _write(st / "current.json", json.dumps(meta["current"], indent=1), 0o600)
    shutil.rmtree(rd)
    return {"app": app, "unmoved": True}


def v_finalize(cfg, allow, drv, req):
    """Keep the app rootless for good: the rootful copy, its image and its Secret go.
    After this unmove has nothing to restore from."""
    app = need_app(req)
    need_owned(cfg, drv, app)
    st = state_dir(cfg, app)
    rd, meta = _need_rootful_copy(st, app)
    cur = _read_json(st / "current.json") or {}
    if cur.get("rootful", True):
        # A move that stopped half way leaves the copy as the only way back.
        raise Refused(f"{app} is not running rootless; unmove it or move it again")
    for i in meta["images"]:
        drv.remove_image(i, True)       # in use by another rootful app: podman keeps it
    for name in meta["secrets"]:
        drv.remove_secret(app, True, name)
    shutil.rmtree(rd)
    return {"app": app, "finalized": True}


def tag_shape(tag: str) -> str:
    """A tag with every digit run as one mark: `v3.15.0` and `v3.16.1` share a shape,
    `v3.16.1-rc.0`, `main` and `latest` do not."""
    return re.sub(r"\d+", "#", tag)


def _version_key(tag: str) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", tag))


def v_tags(cfg, allow, drv, req):
    repo, rootful, like = req.get("repo"), req.get("rootful", False), req.get("like")
    if (not isinstance(repo, str) or not IMAGE_REPO.match(repo) or ".." in repo
            or not any(repo.startswith(p) for p in allow["registries"])):
        raise Refused("repo: not a valid repository under the registry allowlist")
    if not isinstance(rootful, bool):
        raise Refused("rootful must be true or false")
    if like is not None and (not isinstance(like, str) or not IMAGE_TAG.match(like)):
        raise Refused("like: a tag")
    if not repo.startswith("localhost/"):
        # A registry repository is listed as the apps user, with that user's registry login, the
        # same way `catalogue` and `deploy_label` reach it: the forge answers an anonymous listing
        # 401, so HMC listing it itself offered no tag and hid Redeploy (2026-10-08).
        try:
            found = {t for t in drv.remote_tags(cfg["rootless_user"], repo) if IMAGE_TAG.match(t)}
        except drv.Failed as e:
            raise Refused(f"registry: {str(e)[:200]}")
        if like:
            # A third-party product's releases (catalogue page): the tags
            # shaped as the entry's pin, compared as numbers, so 13.3.0 is above 9.5.0 and the
            # rc, nightly and variant tags of the same repository are not offered.
            shape = tag_shape(like)
            same = [t for t in found if tag_shape(t) == shape]
            return {"repo": repo, "tags": sorted(same, key=_version_key, reverse=True)[:TAGS_MAX]}
        return {"repo": repo, "tags": sorted(found, key=_tag_key, reverse=True)[:TAGS_MAX]}
    tags = []
    for t in drv.image_tags(repo, rootful):     # newest first, as the driver lists them
        if IMAGE_TAG.match(t) and t not in tags:
            tags.append(t)
    return {"repo": repo, "tags": tags[:TAGS_MAX]}


def router_path(cfg, app):
    return Path(cfg["traefik_dir"]) / f"hmc-{app}.yml"


def web_access_path(cfg, resource):
    if not isinstance(resource, str) or not APP_NAME.fullmatch(resource):
        raise Refused("resource: an existing web resource identifier")
    return Path(cfg["traefik_dir"]) / f"hmc-access-{resource}.yml"


def web_access_ranges(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 64:
        raise Refused("source_ranges: between one and 64 IPv4 or IPv6 CIDRs")
    out = []
    for value in values:
        if not isinstance(value, str) or len(value) > 64 or '/' not in value:
            raise Refused("source_ranges: each entry must be an IPv4 or IPv6 CIDR")
        try:
            network = str(ipaddress.ip_network(value, strict=True))
        except ValueError:
            raise Refused("source_ranges: invalid CIDR or nonzero host bits") from None
        if network not in out:
            out.append(network)
    return out


def web_access_text(resource, ranges):
    # JSON is YAML; no host YAML dependency or client-supplied Traefik structure.
    return MARKER + '\n' + json.dumps({'http': {'middlewares': {
        f'hmc-access-{resource}': {'ipAllowList': {'sourceRange': ranges}}
    }}}, indent=2) + '\n'


def web_access_read(cfg, resource):
    path = web_access_path(cfg, resource)
    if path.is_symlink() or not _owned(path):
        raise Refused("resource: no adopted web policy")
    raw = path.read_bytes()
    if len(raw) > 16384:
        raise Refused("resource: policy too large")
    try:
        doc = json.loads(raw.decode().split('\n', 1)[1])
        ranges = web_access_ranges(doc['http']['middlewares'][f'hmc-access-{resource}']['ipAllowList']['sourceRange'])
        expected = json.loads(web_access_text(resource, ranges).split('\n', 1)[1])
        if doc != expected:
            raise ValueError()
    except (ValueError, KeyError, TypeError, IndexError):
        raise Refused("resource: unsupported web policy; repair on host") from None
    return {'resource': resource, 'source_ranges': ranges,
            'revision': hashlib.sha256(raw).hexdigest()}


def v_web_access_list(cfg, allow, drv, req):
    rows = []
    for path in sorted(Path(cfg['traefik_dir']).glob('hmc-access-*.yml')):
        if len(rows) >= 256:
            raise Refused("too many web resources")
        resource = path.name[len('hmc-access-'):-4]
        rows.append(web_access_read(cfg, resource))
    return {'resources': rows}


def v_web_access_set(cfg, allow, drv, req):
    resource = req.get('resource')
    current = web_access_read(cfg, resource)
    if req.get('revision') != current['revision']:
        raise Refused("policy changed; reload before saving")
    ranges = web_access_ranges(req.get('source_ranges'))
    path = web_access_path(cfg, resource)
    if ranges != current['source_ranges']:
        backup = state_dir(cfg, 'hmc') / 'web-access' / f'{resource}.previous'
        _write(backup, path.read_text())
        _write(path, web_access_text(resource, ranges))
    return {**web_access_read(cfg, resource), 'state': 'written'}


def _adoption_restore(cfg, transaction):
    directory = Path(cfg['traefik_dir'])
    for name, item in transaction.items():
        if not re.fullmatch(r'[A-Za-z0-9_.-]+\.(?:yml|yaml|json)', name):
            raise Refused('Adoption recovery record is invalid.')
        path = directory / name
        if path.is_symlink():
            raise Refused('Adoption recovery found a symlink; operator repair required.')
        current = path.read_text() if path.exists() else None
        if current not in (item['old'], item['new']):
            raise Refused('Configuration changed outside adoption; operator recovery required.')
    for name, item in transaction.items():
        path = directory / name
        if item['old'] is None:
            path.unlink(missing_ok=True)
        else:
            _write(path, item['old'], item['mode'])


def v_web_access_adopt(cfg, allow, drv, req):
    from driver import webaccess as wa
    if set(req) - {'verb', 'apply', 'revision'} or type(req.get('apply', False)) is not bool:
        raise Refused('Adoption accepts only preview or revision-checked Apply.')
    backup = state_dir(cfg, 'hmc') / 'web-access-adoption'
    pending = backup / 'pending.json'
    recovered = pending.exists()
    if recovered:
        _adoption_restore(cfg, json.loads(pending.read_text()))
        pending.unlink()
    try:
        revision, edits, original, changed = wa.plan(Path(cfg['traefik_dir']))
    except (ValueError, TypeError, KeyError, OSError, AttributeError):
        raise Refused('Existing rules are ambiguous or use unsupported syntax. No files changed; recovery is available after this failure.') from None
    if not req.get('apply'):
        return {'revision': revision, 'edits': edits, 'state': 'preview', 'recovered': recovered}
    if recovered or req.get('revision') != revision:
        raise Refused('Rules changed or an interrupted adoption was restored; preview again.')
    if not changed:
        return {'revision': revision, 'edits': [], 'state': 'unchanged'}
    directory = Path(cfg['traefik_dir'])
    transaction = {name: {'old': original.get(name), 'new': text,
                         'mode': stat.S_IMODE((directory/name).stat().st_mode) if name in original else 0o644}
                   for name, text in changed.items()}
    _write(backup / 'previous.json', json.dumps(transaction), 0o600)
    _write(pending, json.dumps(transaction), 0o600)
    try:
        if wa.files(directory) != original:
            raise Refused('Rules changed; preview again.')
        for name in sorted(changed, key=lambda n: (not n.startswith('hmc-access-'), n)):
            path = directory/name
            if path.is_symlink() or (path.read_text() if path.exists() else None) != original.get(name):
                raise Refused('Rules changed while applying; restore required.')
            _write(path, changed[name], transaction[name]['mode'])
        if not drv.web_access_health():
            raise Refused('Traefik health check failed.')
    except Exception:
        _adoption_restore(cfg, transaction)
        pending.unlink()
        raise Refused('Adoption failed; previous rules restored. Preview and retry, or use the recovery fallback.') from None
    pending.unlink()
    return {'revision': wa.plan(directory)[0], 'edits': edits, 'state': 'applied'}


def v_bootstrap_status(cfg, allow, drv, req):
    if set(req) != {'verb'}:
        raise Refused('Bootstrap status accepts no paths or arguments.')
    paths = {'hmc_agent.py': HERE/'hmc_agent.py', 'VERSION': HERE/'VERSION',
             'hmc-agent.service': Path(cfg['root'])/'etc/systemd/system/hmc-agent.service'}
    paths.update({'driver/'+p.name: p for p in (HERE/'driver').glob('*.py')})
    hashes = {}
    for name, path in paths.items():
        try:
            hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            hashes[name] = None
    return {'files': hashes}


def v_router_put(cfg, allow, drv, req):
    app = need_app(req)
    host, prefix, port = req.get("host"), req.get("prefix"), req.get("port")
    mws = req.get("middlewares", [])
    auth_header = req.get("auth_header")
    if not isinstance(host, str) or not HOSTNAME.match(host):
        raise Refused("host: not a hostname")
    if prefix is not None and (not isinstance(prefix, str) or not PREFIX.match(prefix)):
        raise Refused("prefix: one path segment, /name")
    _int(port, 1025, 65535, "port")
    if not isinstance(mws, list) or not all(isinstance(x, str) and x in allow["middlewares"]
                                            for x in mws):
        raise Refused("middlewares: only names on the operator's allowlist")
    if auth_header is not None:
        if not isinstance(auth_header, str) or not AUTH_HEADER.match(auth_header) \
                or auth_header.lower() == "x-remote-groups":
            raise Refused("auth_header: an X- header name")
        if not prefix:
            raise Refused("auth_header: only on a prefix router of the HMC origin")
    path = router_path(cfg, app)
    if path.exists() and not _owned(path):
        raise Refused(f"{path.name} exists and is not the agent's")
    # An adopted resource keeps its own setting across updates and re-enrollment.
    policy = web_access_path(cfg, app)
    defaults = cfg.get('web_access_defaults')
    if not policy.exists() and defaults is not None:
        _write(policy, web_access_text(app, web_access_ranges(defaults)))
    if policy.exists():
        web_access_read(cfg, app)  # refuse a corrupt policy before changing the router
        mws = [f'hmc-access-{app}'] + [m for m in mws if m not in {'intranet', 'intranet@file'}]
    _write(path, render_router(cfg, app, host, prefix, port, mws, auth_header))
    return {"app": app, "file": path.name, "auth": bool(auth_header)}


def v_router_delete(cfg, allow, drv, req):
    app = need_app(req)
    path = router_path(cfg, app)
    if not path.exists():
        return {"app": app, "removed": False}
    if not _owned(path):
        raise Refused(f"{path.name} is not the agent's")
    path.unlink()
    return {"app": app, "removed": True}


# HMC#62 part 4: Prometheus file_sd targets, one file per app in each of two directories that
# hm's prometheus.yml reads with the jobs `hmc-scrape` and `hmc-probe`. Prometheus re-reads
# file_sd on its own, so nothing restarts. The scrape target keeps `job` and `instance` both the
# app's name, so the rules written for the hand jobs keep matching.
METRICS_PATH = re.compile(r"^/(?!.*(^|/)\.\.(/|$))[A-Za-z0-9._~/-]{0,200}$")
PROBE_URL = re.compile(r"^https?://[a-z0-9.-]+(:[0-9]{2,5})?/(?!.*(^|/)\.\.(/|$))[A-Za-z0-9._~/-]{0,200}$")
INSTANCE = re.compile(r"^[a-z0-9][a-z0-9.:-]{0,120}(/[a-z0-9][a-z0-9_-]{0,63})?$")


def monitor_path(cfg, kind, app):
    return data_dir(cfg, "prometheus", "config") / "hmc" / kind / f"{app}.yml"


def _monitor_write(path, groups):
    if path.exists() and not _owned(path):
        raise Refused(f"{path.name} exists and is not the agent's")
    # JSON is YAML; Prometheus reads either from a .yml file_sd file.
    _write(path, f"{MARKER}\n{json.dumps(groups, indent=1)}\n")


def _monitor_drop(path):
    if not path.exists():
        return False
    if not _owned(path):
        raise Refused(f"{path.name} is not the agent's")
    path.unlink()
    return True


def v_monitor_put(cfg, allow, drv, req):
    """The app's scrape and probe targets, as a whole: a part left out is removed."""
    app = need_app(req)
    scrape, probe = req.get("scrape"), req.get("probe")
    if scrape is None and probe is None:
        raise Refused("scrape or probe: at least one")
    if scrape is not None:
        if not isinstance(scrape, dict) or set(scrape) - {"port", "path"}:
            raise Refused("scrape: {port, path}")
        _int(scrape.get("port"), 1025, 65535, "scrape.port")
        if not isinstance(scrape.get("path"), str) or not METRICS_PATH.match(scrape["path"]):
            raise Refused("scrape.path: an absolute path, no ..")
    if probe is not None:
        if not isinstance(probe, dict) or set(probe) - {"url", "instance"}:
            raise Refused("probe: {url, instance}")
        if not isinstance(probe.get("url"), str) or not PROBE_URL.match(probe["url"]):
            raise Refused("probe.url: an http(s) URL with a plain path")
        if not isinstance(probe.get("instance"), str) or not INSTANCE.match(probe["instance"]):
            raise Refused("probe.instance: host[/name]")
    sp, pp = monitor_path(cfg, "scrape", app), monitor_path(cfg, "probe", app)
    for path in (sp, pp):       # refuse before writing either, so a refusal changes nothing
        if path.exists() and not _owned(path):
            raise Refused(f"{path.name} exists and is not the agent's")
    if scrape is not None:
        _monitor_write(sp, [{"targets": [f"{cfg['upstream']}:{scrape['port']}"],
                             "labels": {"job": app, "instance": app, "__metrics_path__": scrape["path"]}}])
    else:
        _monitor_drop(sp)
    if probe is not None:
        _monitor_write(pp, [{"targets": [probe["url"]], "labels": {"instance": probe["instance"], "app": app}}])
    else:
        _monitor_drop(pp)
    return {"app": app, "scrape": scrape is not None, "probe": probe is not None}


def v_monitor_delete(cfg, allow, drv, req):
    app = need_app(req)
    sp, pp = monitor_path(cfg, "scrape", app), monitor_path(cfg, "probe", app)
    for path in (sp, pp):
        if path.exists() and not _owned(path):
            raise Refused(f"{path.name} is not the agent's")
    return {"app": app, "removed": [_monitor_drop(sp), _monitor_drop(pp)].count(True)}


def removed_dir(cfg):
    """Where `remove` puts an app's agent state (S7a Part F): beside the live states, named with a
    dot, which no app name can start with. A state kept there can hold Secret values,
    so this stays root-only and is never deleted by a verb: it is the record a migration reads."""
    return Path(cfg["root"]) / "cnfg/pods/hmc-agent" / ".removed"


def v_remove(cfg, allow, drv, req):
    """Uninstall an app the agent runs (S7a Part F): stop it, remove its unit, kube file and
    secrets, and move its state to removed_dir. Data under
    <root>/data/<app> is kept (`data`: "keep", the default) or moved aside to wiped_dir
    ("aside"), never deleted: no verb may delete an app's data (§14, a restore may need it).
    `data: "delete"` is for an app fs.ensure made as a throwaway (HMC#507) and refused for any
    other: its data and its state, with the generated secrets, go for good, also when its deploy
    never got as far as a unit. `confirm` must repeat the app's name, as for wipe."""
    app = need_app(req)
    if app == "hmc":
        raise Refused("hmc is two containers and stays hand-managed")
    if req.get("confirm") != app:
        raise Refused("confirm: repeat the app's name")
    how = req.get("data", "keep")
    if how not in ("keep", "aside", "delete"):
        raise Refused("data: keep or aside")
    if how == "delete" and not throwaway(cfg, app).is_file():
        raise Refused(f"{app} is not a throwaway app: its data is kept or moved aside")
    if need_owned(cfg, drv, app) == "absent" and how != "delete":
        raise Refused(f"{app} is not deployed")
    st = state_dir(cfg, app)
    if (st / "rootful").exists():
        raise Refused(f"{app} was moved; unmove or finalize it first")
    cur = _read_json(st / "current.json") or {}
    # HMC#315: a first deploy that failed wrote no current.json; its kube file says where it
    # went, and a rootless default left a rootful unit behind that restarted on its own
    rootful = cur.get("rootful", kube_path(cfg, app, True).exists())
    drv.remove_unit(app, rootful)
    kube_path(cfg, app, rootful).unlink(missing_ok=True)
    # HMC#231: a scrape or probe target of an app that is gone is a target down forever
    for kind in ("scrape", "probe"):
        path = monitor_path(cfg, kind, app)
        if path.exists() and _owned(path):
            path.unlink()
    # router_delete keeps the access policy for a re-enrollment; an app that is gone has none,
    # and a hand router still naming the middleware should fail loudly (hmart, 2026-11-14)
    policy = web_access_path(cfg, app)
    if policy.exists() and _owned(policy):
        policy.unlink()
    if cur.get("secrets"):
        drv.remove_secret(app, rootful, secret_name(app))
    if (cur.get("resources") or {}).get("tunnel"):
        drv.remove_secret(app, rootful, tunnel_secret_name(app))
    if (cur.get("resources") or {}).get("hmc_key"):
        drv.remove_secret(app, rootful, hmc_key_secret_name(app))
    if how == "delete":
        # the marker goes last: a delete that stops half way can be asked for again
        if data_dir(cfg, app).exists():
            shutil.rmtree(data_dir(cfg, app))
        for p in [p for p in st.iterdir() if p.name != throwaway(cfg, app).name]:
            shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()
        shutil.rmtree(st)
        return {"app": app, "removed": True, "state_kept": None, "data_kept": None, "data_moved": False}
    kept = None
    if st.exists():
        base = removed_dir(cfg)
        base.mkdir(mode=0o700, exist_ok=True)
        os.chmod(base, 0o700)
        kept = base / f"{app}-{int(time.time())}"
        os.rename(st, kept)
    src, moved = data_dir(cfg, app), None
    if how == "aside" and src.exists():
        wiped_dir(cfg).mkdir(mode=0o700, exist_ok=True)
        moved = wiped_dir(cfg) / f"{app}-{int(time.time())}"
        os.rename(src, moved)
    return {"app": app, "removed": True, "state_kept": kept and str(kept),
            "data_kept": str(moved or data_dir(cfg, app)), "data_moved": bool(moved)}

def wiped_dir(cfg):
    """Where `wipe` puts an app's data: under <root>/data, so the move is a rename on the same
    filesystem, and named with a dot, which no app name (APP_NAME) can start with."""
    return Path(cfg["root"]) / "data" / ".wiped"


def _tally(d: Path) -> tuple[int, int]:
    """(entries, bytes of regular files) under d, links not followed: what a copy must match."""
    n = size = 0
    for root, dirs, files in os.walk(d):
        for f in files + [x for x in dirs if os.path.islink(os.path.join(root, x))]:
            n += 1
            st = os.lstat(os.path.join(root, f))
            if stat.S_ISREG(st.st_mode):
                size += st.st_size
        n += len([x for x in dirs if not os.path.islink(os.path.join(root, x))])
    return n, size


def _copy_back(src: Path, dst: Path) -> dict:
    """Put a moved-aside data directory back as a copy (docs/architecture.md): `cp -a` keeps owner,
    mode, times and links, which an app's subuid ownership needs, and leaves `dst` as it was when
    the app stopped. A copy that fails or does not match is removed and the original renamed back,
    so the app is never left on half its data."""
    import subprocess
    try:
        r = subprocess.run(["cp", "-a", "--reflink=auto", "--", str(dst), str(src)],
                           capture_output=True, text=True, timeout=7200)
        bad = r.stderr.strip()[:200] if r.returncode else ""
        if not bad and _tally(src) != _tally(dst):
            bad = "the copy does not match the original (entries or bytes)"
    except (OSError, subprocess.TimeoutExpired) as e:
        bad = str(e)[:200]
    if bad:
        shutil.rmtree(src, ignore_errors=True)
        os.rename(dst, src)
        raise Refused(f"data back: {bad}; the original is back in place, the app is stopped")
    n, size = _tally(src)
    return {"entries": n, "bytes": size}


def v_wipe(cfg, allow, drv, req):
    """The first half of a fresh redeploy (docs/architecture.md): stop the app and move
    <root>/data/<app> aside to <root>/data/.wiped/<app>-<epoch>. Moved, not deleted: v_remove's
    rule stands, no verb deletes app data, so a hostile HMC that calls this costs disk, not data,
    and the operator can put the directory back. The next fs.ensure + apply (HMC's reinstall)
    makes an empty layout and a new secret. `confirm` must repeat the app's name: the page asked
    the operator to type it, and the agent refuses a call that did not carry it.
    `keep_data` (docs/architecture.md, HMC#145) copies the moved-aside directory back before the first
    start; the moved one stays as the untouched original."""
    app = need_app(req)
    if app == "hmc":
        raise Refused("hmc is two containers and stays hand-managed")
    if req.get("confirm") != app:
        raise Refused("confirm: repeat the app's name")
    keep = req.get("keep_data", False)
    if not isinstance(keep, bool):
        raise Refused("keep_data: true or false")
    if need_owned(cfg, drv, app) == "absent":
        raise Refused(f"{app} is not deployed")
    st = state_dir(cfg, app)
    if (st / "rootful").exists():
        raise Refused(f"{app} was moved; unmove or finalize it first")
    cur = _read_json(st / "current.json")
    if not cur:
        raise Refused(f"{app}: no current manifest")
    drv.remove_unit(app, cur["rootful"])
    src, dst = data_dir(cfg, app), None
    if src.exists():
        base = wiped_dir(cfg)
        base.mkdir(mode=0o700, exist_ok=True)
        dst = base / f"{app}-{int(time.time())}"
        os.rename(src, dst)
        if keep:
            try:
                n = _copy_back(src, dst)
            except Refused:
                # The original is back at its path: start the app as it was, not left down.
                drv.install_unit(app, cur["rootful"], render_unit(cfg, app, cur["rootful"]))
                drv.restart(app, cur["rootful"])
                raise
            return {"app": app, "stopped": True, "moved_to": str(dst), "copied_back": n}
    return {"app": app, "stopped": True, "moved_to": dst and str(dst)}


def restore_dir(cfg):
    """zerobyte's writable restore mount (catalogue/zerobyte.yaml): where a restore from a copy
    lands before `seed` moves it into an app's data directory (docs/architecture.md)."""
    return Path(cfg["root"]) / "data" / "restore"


def _reown(top: Path, old: tuple, new: tuple) -> int:
    """Every path under `top` (itself included, links not followed) owned by `old` gets `new`.
    Returns how many paths had another owner and were left as they are."""
    paths = [str(top)] + ([os.path.join(r, n) for r, ds, fs in os.walk(top) for n in ds + fs]
                          if top.is_dir() and not top.is_symlink() else [])
    other = 0
    for p in paths:
        st = os.lstat(p)
        if (st.st_uid, st.st_gid) != old:
            other += 1
        elif old != new:
            os.lchown(p, *new)
    return other


def v_seed(cfg, allow, drv, req):
    """The data of a copy another host made, put in an app's data directory before its first
    start (docs/architecture.md). Runs between fs.ensure and apply: the layout fs.ensure made
    names the owners this host gives each directory, and the restored entries are re-owned to
    match by name, since the old host's uids (a rootless subuid range) mean nothing here. A
    directory that holds anything but that empty layout is refused: seed never writes over data."""
    app = need_app(req)
    if app == "hmc":
        raise Refused("hmc restores its own state (restore.py)")
    m = validate(app, req.get("manifest"), allow)
    name = req.get("source")
    if not isinstance(name, str) or not re.fullmatch(rf"hmc-{re.escape(app)}-[0-9]{{1,12}}", name):
        raise Refused(f"source: hmc-{app}-<epoch>, a directory in the restore area")
    if _read_json(state_dir(cfg, app) / "current.json"):
        raise Refused(f"{app} is deployed; seed is for a first start only")
    src, dst = restore_dir(cfg) / name, data_dir(cfg, app)
    if src.is_symlink() or not src.is_dir():
        raise Refused(f"{name}: not a directory in the restore area")
    if dst.is_symlink() or not dst.is_dir():
        raise Refused(f"{app}: no data directory; fs.ensure first")
    for root, dirs, files in os.walk(dst):
        if files or any(os.path.islink(os.path.join(root, d)) for d in dirs):
            raise Refused(f"{dst} holds data already; seed never writes over it")
    if src.stat().st_dev != dst.stat().st_dev:
        raise Refused(f"{src} and {dst} are on different filesystems; a rename cannot move it")
    base = dst.stat()
    moved, other = [], 0
    for e in sorted(src.iterdir(), key=lambda p: p.name):
        old = (e.lstat().st_uid, e.lstat().st_gid)
        here = dst / e.name
        own = here.stat() if here.is_dir() and not here.is_symlink() else base
        if os.geteuid() == 0:
            other += _reown(e, old, (own.st_uid, own.st_gid))
        if here.is_dir() and not here.is_symlink():
            shutil.rmtree(here)         # empty: checked above
        os.rename(e, here)
        moved.append(e.name)
    src.rmdir()
    n, size = _tally(dst)
    return {"app": app, "moved": moved, "entries": n, "bytes": size, "other_owner": other}


# ------------------------------------------------------------ policy (docs/architecture.md)
# allow.json is the agent's limit against a compromised HMC (T2). The UI may change it only with
# a passphrase the agent checks and HMC never keeps, so a stolen HMC session or a hostile HMC
# cannot widen what the host runs; it can only replay what an admin typed while typing it.

SCRYPT = dict(n=2 ** 14, r=8, p=1, dklen=32)
PASSPHRASE_MIN = 12
FAIL_MAX, FAIL_WINDOW, LOCKOUT = 5, 600, 600
MIDDLEWARE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._-]{0,63}$")
_fails: list[float] = []
_locked_until = 0.0
clock = time.monotonic          # tests move it


def _key():
    try:
        with open(POLICY_KEY) as f:
            k = json.load(f)
        return k if isinstance(k, dict) and {"salt", "hash"} <= set(k) else None
    except (FileNotFoundError, ValueError):
        return None


def _hash(passphrase, salt):
    return hashlib.scrypt(passphrase.encode(), salt=salt, **SCRYPT)


def _set_passphrase(passphrase):
    if not isinstance(passphrase, str) or len(passphrase) < PASSPHRASE_MIN:
        raise Refused(f"the passphrase needs at least {PASSPHRASE_MIN} characters")
    salt = os.urandom(16)
    _write(POLICY_KEY, json.dumps({"salt": base64.b64encode(salt).decode(),
                                   "hash": base64.b64encode(_hash(passphrase, salt)).decode(),
                                   "at": int(time.time())}) + "\n", 0o600)


def _check_passphrase(passphrase):
    """Refuse unless `passphrase` matches the stored hash. Five wrong tries in ten minutes lock
    every try out for ten minutes: the hash is slow, but HMC is the caller and HMC is what T2
    assumes compromised, so the agent bounds the guessing itself. The count is in memory; an
    agent restart clears it, and only root can restart the agent."""
    global _locked_until
    now = clock()
    if now < _locked_until:
        raise Refused(f"too many wrong passphrases; try again in {int(_locked_until - now) // 60 + 1} min")
    k = _key()
    got = _hash(passphrase, base64.b64decode(k["salt"])) if isinstance(passphrase, str) else b""
    if hmac.compare_digest(got, base64.b64decode(k["hash"])):
        _fails.clear()
        return
    _fails[:] = [t for t in _fails if now - t < FAIL_WINDOW] + [now]
    if len(_fails) >= FAIL_MAX:
        _fails.clear()
        _locked_until = now + LOCKOUT
    raise Refused("wrong passphrase")


def check_policy(p):
    """A whole allow.json, the same keys as DEFAULT_ALLOW and nothing else. Returns it cleaned.
    `host` (S7a D4) may be sent back as read but is never taken from the request: v_policy_set
    keeps the file's. A host grant (the host root, a device, SYS_ADMIN) is edited as root in the
    file only, because the passphrase is typed into HMC, and an HMC that is compromised at that
    moment would otherwise be able to grant itself the whole host."""
    keys = set(DEFAULT_ALLOW) - {"host"}
    if not isinstance(p, dict) or set(p) - {"host"} != keys:
        raise Refused(f"policy: exactly the keys {', '.join(sorted(keys))}")
    out = {}
    for key, rule, what in (("registries", IMAGE_REPO, "a registry prefix"),
                            ("rootful", APP_NAME, "an app name or *"),
                            ("host_network", APP_NAME, "an app name or *"),
                            ("middlewares", MIDDLEWARE, "a Traefik middleware name")):
        v = p[key]
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise Refused(f"policy.{key}: a list of strings")
        clean = []
        for x in (x.strip() for x in v):
            ok = (x == "*" and key in ("rootful", "host_network")) or bool(rule.match(x))
            if key == "registries":
                ok = ok and x.endswith("/")
            if not ok:
                raise Refused(f"policy.{key}: {x!r} is not {what}"
                              + (" ending in /" if key == "registries" else ""))
            if x not in clean:
                clean.append(x)
        out[key] = clean
    for key in ("postgres_image", "cloudflared_image"):
        v = p[key]
        if v in (None, ""):
            out[key] = None
            continue
        if not isinstance(v, str) or not IMAGE.match(v.strip()):
            raise Refused(f"policy.{key}: a full image reference or empty")
        v = v.strip()
        # The agent appends the major to postgres_image, so it must not carry a tag of its own.
        if key == "postgres_image" and ("@" in v or ":" in v.rsplit("/", 1)[-1]):
            raise Refused("policy.postgres_image: the repository only; the agent adds the major as the tag")
        out[key] = v
    return out


def v_policy(cfg, allow, drv, req):
    return {"policy": load(ALLOW, DEFAULT_ALLOW), "shipped": shipped(),
            "passphrase_set": _key() is not None}


def v_policy_set(cfg, allow, drv, req):
    """Replace allow.json whole. No passphrase stored yet: this one becomes it (trust on first
    use; the operator sets it before anyone else can reach the page)."""
    new = check_policy(req.get("policy"))
    if _key() is None:
        _set_passphrase(req.get("passphrase"))
    else:
        _check_passphrase(req.get("passphrase"))
    old = load(ALLOW, DEFAULT_ALLOW)
    new["host"] = old.get("host") or {}
    if ALLOW.exists():
        shutil.copy2(ALLOW, ALLOW.with_name(ALLOW.name + ".prev"))
    _write(ALLOW, json.dumps(new, indent=2) + "\n", 0o644)
    return {"policy": new, "changed": sorted(k for k in new if new[k] != old.get(k))}


def v_policy_passphrase(cfg, allow, drv, req):
    if _key() is None:
        raise Refused("no passphrase set yet; the first policy save sets it")
    _check_passphrase(req.get("passphrase"))
    _set_passphrase(req.get("new_passphrase"))
    return {"changed": True}


# ------------------------------------------------------------ HMC's own update (S8 Part D)
# HMC asks; the agent does it, in a transient systemd unit (`--self-update`), because the
# update restarts HMC (which drops the request) and then the agent itself (which would kill a
# thread). The unit outlives both. State is one JSON file HMC reads back through hmc_status.
#
# Order, and why: pull as the hmc user and pin by digest -> pull as root and stage the agent
# files from the SAME image -> rewrite only the hmc container's image line in hmc.yaml (the
# previous file kept 0600: it holds the secrets key) -> restart HMC -> wait for /_hmc/version to
# name the new version and /_hmc/healthz 200, HMC_WAIT seconds -> green: install the staged
# agent files, restart the agent; red: restore the previous hmc.yaml, restart, report. The agent
# files go in AFTER green, not first (docs/architecture.md said first): an agent restarting mid-update
# would end the process that has to roll back, and the old agent serves the new HMC's verbs
# for the few seconds in between (verbs are added, never changed, within a major).

HMC_WAIT = 90            # docs/architecture.md: green within 90 s or roll back
HMC_POLL = 3
UPDATE_STALE = 900       # a "running" state older than this is a dead unit, not a running one
HMC_IMAGE_LINE = re.compile(r"""^(\s*(?:-\s+)?image:\s*)(["']?)([^\s"'#]+)\2\s*(#.*)?$""")


def self_dir(cfg):
    return Path(cfg["root"]) / "cnfg/pods/hmc-agent/_self"


def hmc_kube(cfg):
    return Path(cfg["root"]) / "cnfg/apps/kube/hmc.yaml"


def image_repo(image):
    image = image.split("@", 1)[0]
    head, _, last = image.rpartition("/")
    return f"{head}/{last.split(':', 1)[0]}" if head else last.split(":", 1)[0]


def _hmc_line(text):
    """(line index, image) of the one container image whose repository is .../hmc. A
    sidecar (homesrv's cloudflared) is left alone; none or two is a refusal, not a guess."""
    found = []
    for i, line in enumerate(text.splitlines()):
        m = HMC_IMAGE_LINE.match(line)
        if m and image_repo(m.group(3)).rsplit("/", 1)[-1] == "hmc":
            found.append((i, m.group(3)))
    if len(found) != 1:
        raise Refused(f"hmc.yaml names {len(found)} hmc images, expected exactly one")
    return found[0]


def set_install_image(cfg, image):
    """hmc-install's answers name the image a repair run installs. Left at the install-time tag,
    `hmc-install` after a self-update put the old image back over a database the newer one had
    migrated (testbox build, 2026-10-09). No file: not installed by hmc-install, nothing to do."""
    p = Path(cfg.get("install_env") or "/etc/hmc-install.env")
    try:
        text = p.read_text()
    except FileNotFoundError:
        return
    lines = [f"IMAGE={image}" if ln.startswith("IMAGE=") else ln for ln in text.splitlines()]
    if not any(ln.startswith("IMAGE=") for ln in lines):
        lines.append(f"IMAGE={image}")
    _write(p, "\n".join(lines) + "\n", stat.S_IMODE(p.stat().st_mode))


def set_hmc_image(text, image):
    i, _ = _hmc_line(text)
    lines = text.splitlines(keepends=True)
    m = HMC_IMAGE_LINE.match(lines[i].rstrip("\n"))
    lines[i] = f"{m.group(1)}{image}" + (f"  {m.group(4)}" if m.group(4) else "") + "\n"
    return "".join(lines)


# HMC#472: HMC's own limits. The installer and homesrv write the hmc container's resources as one
# flow line, `resources: { limits: { memory: "1Gi", cpu: "500m" } }`; that line is rewritten
# whole, the sidecar's left alone. Any other shape is refused, not guessed at.
HMC_RESOURCES_LINE = re.compile(r"^(\s*)resources:\s*\{\s*limits:\s*\{([^}]*)\}\s*\}\s*(#.*)?$")
HMC_LIMIT_ITEM = re.compile(r"""^\s*(memory|cpu)\s*:\s*["']?([^"'\s,]+)["']?\s*$""")


def _hmc_resources(text):
    """(line index, {memory, cpu}) of the hmc container's resources line: searched inside the
    list item that holds the hmc image, so the cloudflared sidecar's line is never taken."""
    i, _ = _hmc_line(text)
    lines = text.splitlines()
    indent = lambda s: len(s) - len(s.lstrip())
    item = lambda j: lines[j].lstrip().startswith("- ") and (j == i or indent(lines[j]) < indent(lines[i]))
    start = next((j for j in range(i, -1, -1) if item(j)), None)
    if start is None:
        raise Refused("hmc.yaml: the hmc container is not a list item")
    dash = indent(lines[start])
    end = next((j for j in range(start + 1, len(lines)) if lines[j].strip() and not lines[j].lstrip().startswith("#")
                and indent(lines[j]) <= dash), len(lines))
    for j in range(start, end):
        m = HMC_RESOURCES_LINE.match(lines[j])
        if m:
            got = {}
            for item in m.group(2).split(","):
                if item.strip():
                    k = HMC_LIMIT_ITEM.match(item)
                    if not k:
                        raise Refused(f"hmc.yaml: cannot read the hmc container's limit {item.strip()!r}")
                    got[k.group(1)] = k.group(2)
            return j, got
        if lines[j].strip().startswith("resources:"):
            break
    raise Refused('hmc.yaml: the hmc container has no one-line `resources: { limits: { ... } }`; '
                  "change it by hand")


def hmc_limits(text):
    return _hmc_resources(text)[1]


def set_hmc_limits(text, limits):
    j, _ = _hmc_resources(text)
    lines = text.splitlines(keepends=True)
    m = HMC_RESOURCES_LINE.match(lines[j].rstrip("\n"))
    inner = ", ".join(f'{k}: "{limits[k]}"' for k in ("memory", "cpu") if limits.get(k))
    lines[j] = (f"{m.group(1)}resources: {{ limits: {{ {inner} }} }}" + (f"  {m.group(3)}" if m.group(3) else "")
                + "\n")
    return "".join(lines)


def hmc_port(text):
    """Where HMC answers on this host: the published hostPort (hmc-install), else uvicorn's
    --port for a host-network pod (homesrv's hand-written hmc.yaml has no hostPort), else 8144."""
    m = re.search(r"hostPort:\s*(\d{2,5})", text) or re.search(r"""["']--port["']\s*,\s*["'](\d{2,5})["']""", text)
    return int(m.group(1)) if m else 8144


def _update_state(cfg):
    return _read_json(self_dir(cfg) / "update.json")


def _put_state(cfg, st, **kw):
    st = {**st, **kw, "updated": int(time.time())}
    _write(self_dir(cfg) / "update.json", json.dumps(st, indent=1) + "\n", 0o644)
    return st


def _running(st, now=None):
    return bool(st) and st.get("state") not in ("ok", "rolled_back", "failed") and \
        (now or time.time()) - st.get("updated", 0) < UPDATE_STALE


def _tag_key(t):
    m = re.fullmatch(r"v(\d+)", t)
    return (1, int(m.group(1)), t) if m else (0, 0, t)


# S8b Part C (HMC#53): what sizing needs to propose an AI tier. Read-only, no argument; the
# paths are module values so a test points them at a fake /proc and /sys.
PROC_MEMINFO = Path("/proc/meminfo")
SYS_DRM = Path("/sys/class/drm")
GPU_VENDORS = {"0x8086": "intel", "0x10de": "nvidia", "0x1002": "amd"}


SYS_POWERCAP = Path("/sys/class/powercap")


def v_host_power(cfg, allow, drv, req):
    """The RAPL energy counters of each CPU package (docs/architecture.md): HMC reads them
    before and after timing a local model and turns the difference into watts. Only the
    top-level zones (intel-rapl:N); core, uncore and dram are parts of their package and would
    count twice. energy_uj is root-only since the Platypus fix, so the agent reads it. A host
    without RAPL answers an empty list, and HMC falls back to the declared figure."""
    out = []
    try:
        zones = sorted(SYS_POWERCAP.glob("intel-rapl:*"))
    except OSError:
        zones = []
    for z in zones:
        if z.name.count(":") != 1:
            continue
        try:
            out.append({"zone": z.name, "name": (z / "name").read_text().strip(),
                        "energy_uj": int((z / "energy_uj").read_text()),
                        "max_uj": int((z / "max_energy_range_uj").read_text())})
        except (OSError, ValueError):
            continue
    return {"domains": out}


OOM_WINDOW_MAX = 7 * 86400
_OOM_KILL = re.compile(r"oom-kill:.*?task_memcg=(?P<memcg>[^,]*),task=(?P<task>[^,]*),pid=(?P<pid>\d+)")
_OOM_RSS = re.compile(r"Killed process (?P<pid>\d+) .*?anon-rss:(?P<rss>\d+)kB")
_LIBPOD = re.compile(r"libpod-(?P<id>[0-9a-f]{64})\.scope")
_USER_SLICE = re.compile(r"/user-(?P<uid>\d+)\.slice/")


def oom_kills(drv, since):
    """The kernel's OOM kills since `since`, each named: [{at, task, pid, rss, container, pod,
    store, by_hand}]. A kill outside any container has container None (a host process). `by_hand`
    is a container in no pod and of no systemd unit: somebody's `podman run`. The kernel names
    the cgroup, not the container, so the id in `libpod-<id>.scope` is looked up in the store the
    slice belongs to (machine.slice: rootful, user-<uid>.slice: that user's), else in podman's
    journald events, which outlive a container an update replaced."""
    kills, rss = [], {}
    for at, msg in drv.kernel_oom(since):
        m = _OOM_KILL.search(msg)
        if m:
            kills.append({"at": int(at), "task": m["task"], "pid": int(m["pid"]), "memcg": m["memcg"]})
            continue
        m = _OOM_RSS.search(msg)
        if m:
            rss[int(m["pid"])] = int(m["rss"]) * 1024
    stores = {}
    out = []
    for k in kills:
        lib = _LIBPOD.search(k["memcg"])
        user = _USER_SLICE.search(k["memcg"])
        uid = int(user["uid"]) if user else None
        name = pod = None
        by_hand = False
        if lib:
            if uid not in stores:
                try:
                    stores[uid] = drv.container_names(uid)
                except drv.Failed:
                    stores[uid] = {}
            got = stores[uid].get(lib["id"]) or drv.container_journal(lib["id"])
            by_hand = bool(got) and not any(got[1:])     # an unknown container stays reported
            name, pod = got[:2] if got else (lib["id"][:12], "")
        out.append({"at": k["at"], "task": k["task"], "pid": k["pid"], "rss": rss.get(k["pid"]),
                    "container": name, "pod": pod or None, "by_hand": by_hand,
                    "store": None if not lib else ("rootful" if uid is None else f"uid {uid}")})
    return out


CGROUPS = Path("/sys/fs/cgroup")
PROC_STAT = Path("/proc/stat")
PROC_PRESSURE = Path("/proc/pressure")


def _text(path):
    try:
        return path.read_text()
    except OSError:
        return ""


def _numbers(path):
    """A cgroup file of `name value` lines (cpu.stat, memory.events)."""
    out = {}
    for line in _text(path).splitlines():
        k, _, v = line.partition(" ")
        if v.strip().isdigit():
            out[k] = int(v)
    return out


def _bytes(path):
    v = _text(path).strip()
    return int(v) if v.isdigit() else None      # "max", or no such file in this kernel


def _pressure():
    """`some` and `full` avg60 per resource, or None: a kernel booted without `psi=1` where that
    is the default (SUSE) has no /proc/pressure."""
    out = {}
    for res in ("cpu", "memory", "io"):
        for line in _text(PROC_PRESSURE / res).splitlines():
            m = re.match(r"(some|full) .*avg60=([0-9.]+)", line)
            if m:
                out.setdefault(res, {})[m[1]] = float(m[2])
    return out or None


def _container_cgroups():
    """Every running container's cgroup folder: [(id, uid or None, path)]. A scope's own children
    are not searched, and a folder that goes meanwhile is skipped."""
    out = []
    for base, dirs, _ in os.walk(CGROUPS, onerror=lambda e: None):
        for d in list(dirs):
            lib = _LIBPOD.fullmatch(d)
            if lib:
                dirs.remove(d)
                path = Path(base) / d
                user = _USER_SLICE.search(str(path) + "/")
                out.append((lib["id"], int(user["uid"]) if user else None, path))
    return out


def v_load_sample(cfg, allow, drv, req):
    """Read-only: one sample for an inflow run (HMC#507). The host's load, CPU ticks and pressure,
    and per container of the pods asked for: memory peak, use and limit, OOM kills and CPU time
    (`used` is the use without the file cache the kernel gives back first, which fills any limit),
    from the kernel's own files, so a sample every 10 s costs no `podman stats`."""
    apps = req.get("apps")
    if not isinstance(apps, list) or not apps or len(apps) > 40 or not all(
            isinstance(a, str) and APP_NAME.match(a) for a in apps):
        raise Refused("apps: 1 to 40 app names")
    names, rows = {}, []
    for cid, uid, path in _container_cgroups():
        if uid not in names:
            try:
                names[uid] = drv.container_names(uid)
            except drv.Failed:
                names[uid] = {}
        name, pod = names[uid].get(cid, ("", ""))[:2]
        app = pod if pod in apps else next((a for a in apps if name == a or name.startswith(a + "-")), None)
        if not app:
            continue
        cpu = _numbers(path / "cpu.stat")
        rows.append({"app": app, "container": name, "id": cid[:12],
                     "peak": _bytes(path / "memory.peak"), "current": _bytes(path / "memory.current"),
                     "used": max(0, (_bytes(path / "memory.current") or 0)
                                 - _numbers(path / "memory.stat").get("inactive_file", 0)),
                     "limit": _bytes(path / "memory.max"),
                     "oom": _numbers(path / "memory.events").get("oom_kill", 0),
                     "cpu_us": cpu.get("usage_usec"), "throttled_us": cpu.get("throttled_usec"),
                     "periods": cpu.get("nr_periods"), "throttled": cpu.get("nr_throttled")})
    stat_ = _text(PROC_STAT).split("\n", 1)[0].split()[1:9]
    ticks = [int(v) for v in stat_ if v.isdigit()]
    load = _text(PROC_LOADAVG).split()[:3]
    return {"at": int(time.time()), "load": [float(v) for v in load], "cores": os.cpu_count(),
            "ticks": {"total": sum(ticks), "idle": sum(ticks[3:5])} if len(ticks) == 8 else None,
            "pressure": _pressure(), "containers": rows}


def v_oom_kills(cfg, allow, drv, req):
    """Read-only: the OOM kills of the last `seconds` (default a day, at most a week), every
    store and the host, for HMC's attention light (a kill restarts a pod quietly otherwise)."""
    seconds = req.get("seconds", 86400)
    if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds < 1:
        raise Refused("seconds must be a positive integer")
    since = int(time.time()) - min(seconds, OOM_WINDOW_MAX)
    return {"since": since, "kills": oom_kills(drv, since)}


def v_host_facts(cfg, allow, drv, req):
    """RAM total and available (bytes, from /proc/meminfo), cores, and the GPUs the kernel
    shows as DRM cards, by vendor. An Intel card is reported as what it is: homesrv's UHD 630
    is a GPU to the kernel and no use to a model (HMC#53), so the reading is left to HMC."""
    mem = {}
    try:
        for line in PROC_MEMINFO.read_text().splitlines():
            k, _, v = line.partition(":")
            if k in ("MemTotal", "MemAvailable"):
                mem[k] = int(v.split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    gpus = []
    try:
        for card in sorted(SYS_DRM.glob("card[0-9]*")):
            if "-" in card.name:
                continue
            try:
                vendor = (card / "device" / "vendor").read_text().strip()
            except OSError:
                continue
            gpus.append(GPU_VENDORS.get(vendor, vendor))
    except OSError:
        pass
    return {"mem_total": mem.get("MemTotal"), "mem_available": mem.get("MemAvailable"),
            "cores": os.cpu_count(), "gpus": gpus}


# HOST SECRET READS (HMC#295). hm's auditd rules (hm/audit/99-hm-secret.rules) log every read
# of the host's secret files by a logged-in person under the key `hm-secret`. HMC cannot read the
# audit log from its rootless container, so the agent hands the records over: who (the login
# uid's name), which file, which program, when, and whether the open succeeded. Never a value:
# the record holds none, and the agent passes on only these fields. HMC sends back the last
# record it stored (`after`, "<epoch>:<serial>"), so a record is handed over once and a failed
# write in HMC is asked for again rather than lost.
SECRET_KEY = "hm-secret"
SECRET_READS_MAX = 500          # per call; the next pass continues after the last one
SECRET_READS_BACK = 7 * 86400   # a first look starts a week back, not at the dawn of the log
_AUDIT_RE = re.compile(r"^type=(\w+) msg=audit\((\d+)\.(\d+):(\d+)\): (.*)$")
_FIELD_RE = re.compile(r'(\w+)=("[^"]*"|\S+)')


def _ausearch(start: float) -> str:
    """Raw `hm-secret` records since `start` (epoch). Under LC_ALL=C ausearch reads the date
    as `%x`, a two-digit year: "10/23/2026" is refused as "Error parsing start date", and the
    exit code is 1, the same as "<no matches>" (2.01.0 returned nothing on homesrv)."""
    import subprocess
    when = time.strftime("%m/%d/%y %H:%M:%S", time.localtime(start))
    try:
        r = subprocess.run(["ausearch", "-k", SECRET_KEY, "--raw", "-ts", *when.split()],
                           capture_output=True, text=True, timeout=60,
                           env={"LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused(f"ausearch: {e}")
    if r.returncode not in (0, 1) or "rror" in r.stderr:      # 1 is "<no matches>", or a refusal
        raise Refused(f"ausearch exited {r.returncode}: {r.stderr.strip()[:120]}")
    return r.stdout


def _audit_text(v: str) -> str:
    """An audit value: "quoted", or hex when it held a space or a quote."""
    if v.startswith('"'):
        return v.strip('"')
    try:
        return bytes.fromhex(v).decode("utf-8", "replace")
    except ValueError:
        return v


NO_LOGIN = ("nologin", "false")


def _person(auid: str) -> str | None:
    """The login uid's name, or None for a service account. The rules match auid >= 1000, and a
    rootless pod's account (hmapps, nologin) carries its lingering session's auid: on homesrv
    Vaultwarden's health check read its config.json every minute as hmapps (2026-10-30). Those
    are pod reads, which the rules mean to leave out, so an account with no login shell is."""
    try:
        pw = pwd.getpwuid(int(auid))
    except (KeyError, ValueError):
        return f"uid {auid}"
    return None if pw.pw_shell.rsplit("/", 1)[-1] in NO_LOGIN else pw.pw_name


def secret_reads(raw: str, after: tuple[int, int] = (0, 0), limit: int = SECRET_READS_MAX):
    """(events, last): one event per audit record (SYSCALL + its PATHs) newer than `after`,
    oldest first, and the newest record looked at, kept or not, so the cursor moves past a
    service account's reads instead of searching them again every pass."""
    recs: dict = {}
    for line in raw.splitlines():
        m = _AUDIT_RE.match(line)
        if not m:
            continue
        typ, sec, serial = m.group(1), int(m.group(2)), int(m.group(4))
        if (sec, serial) <= after:
            continue
        fields = dict(_FIELD_RE.findall(m.group(5)))
        r = recs.setdefault((sec, serial), {"at": sec, "serial": serial, "files": []})
        if typ == "SYSCALL":
            r["auid"] = fields.get("auid", "")
            r["comm"] = _audit_text(fields.get("comm", ""))
            r["success"] = fields.get("success") == "yes"
        elif typ == "PATH" and fields.get("nametype") in ("NORMAL", None) and "name" in fields:
            r["files"].append(_audit_text(fields["name"]))
    out, last = [], after
    for key in sorted(recs):
        r = recs[key]
        last = key
        who = _person(r.get("auid", "")) if "auid" in r else None
        if who is None or not r["files"]:
            continue
        out.append({"at": r["at"], "serial": r["serial"], "file": r["files"][0], "user": who,
                    "auid": r["auid"], "comm": r["comm"], "success": r["success"]})
        if len(out) >= limit:
            break
    return out, last


def v_host_secret_reads(cfg, allow, drv, req):
    """The `hm-secret` audit records after `after` ("<epoch>:<serial>"), at most 500."""
    after = (0, 0)
    if req.get("after"):
        try:
            a, _, b = str(req["after"]).partition(":")
            after = (int(a), int(b or 0))
        except ValueError:
            raise Refused("after: <epoch>:<serial>")
    start = max(after[0], time.time() - SECRET_READS_BACK)
    events, last = secret_reads(_ausearch(start), after)
    return {"events": events, "last": f"{last[0]}:{last[1]}", "more": len(events) >= SECRET_READS_MAX}


def v_hmc_status(cfg, allow, drv, req):
    """What HMC shows on its own update fold: the image it runs, the newer tags the registry
    has (listed with the hmc user's pull credentials), the agent's version, the last update."""
    try:
        text = hmc_kube(cfg).read_text()
    except FileNotFoundError:
        raise Refused("no hmc.yaml: this HMC was not installed by hmc-install")
    _, image = _hmc_line(text)
    repo = image_repo(image)
    out = {"image": image, "repo": repo, "update": _update_state(cfg), "tags": [], "tags_error": None}
    try:
        out["limits"] = hmc_limits(text)
    except Refused as e:
        out["limits"], out["limits_error"] = None, str(e)
    try:
        out["agent_version"] = (HERE / "VERSION").read_text().strip()
    except OSError:
        out["agent_version"] = None
    if repo.startswith("localhost/"):
        out["tags_error"] = "built on this host: there is no registry to update from"
    else:
        try:
            tags = {t for t in drv.remote_tags(cfg["hmc_user"], repo) if IMAGE_TAG.match(t)}
            out["tags"] = sorted(tags, key=_tag_key, reverse=True)[:TAGS_MAX]
        except drv.Failed as e:
            out["tags_error"] = str(e)[:200]
    return out


CATALOGUE_MAX = 16
DEPLOY_LABEL = "hm.deploy"
CHANGES_LABEL = "hm.changes"


def _catalogue_prefix(cfg, allow):
    """Our apps are siblings of HMC's own repository: .../<owner>/hmc -> .../<owner>/<app>."""
    try:
        text = hmc_kube(cfg).read_text()
    except FileNotFoundError:
        raise Refused("no hmc.yaml: this HMC was not installed by hmc-install")
    _, image = _hmc_line(text)
    prefix = image_repo(image).rpartition("/")[0] + "/"
    if prefix.startswith("localhost/") or not any(prefix.startswith(p) for p in allow["registries"]):
        raise Refused("HMC is not running from an allowlisted registry: there is no catalogue")
    return prefix


def v_catalogue(cfg, allow, drv, req):
    """S8 Part C2: the newest tags of each of our apps, listed as the apps user (the store
    they will run from, with that user's registry entry). A repository with no tags or no
    access is an error on its row, not a refusal of the page."""
    names = req.get("names")
    if (not isinstance(names, list) or not 1 <= len(names) <= CATALOGUE_MAX
            or not all(isinstance(n, str) and APP_NAME.match(n) for n in names)
            or len(set(names)) != len(names)):
        raise Refused(f"names: 1 to {CATALOGUE_MAX} distinct app names")
    prefix = _catalogue_prefix(cfg, allow)
    user = cfg["rootless_user"]
    arm = architecture() == "arm64"

    def releases(n):
        repo = prefix + n
        row = {"repo": repo, "tags": [], "error": None}
        try:
            tags = {t for t in drv.remote_tags(user, repo) if IMAGE_TAG.match(t)}
            latest = sorted(tags, key=_tag_key, reverse=True)[:5]
            if arm and latest:
                # The App Store installs the newest release. Check its platform before any pull.
                drv.image_labels(user, f"{repo}:{latest[0]}")
            row["tags"] = latest
        except drv.Failed as e:
            row["error"] = str(e)[:200]
        return n, row

    if arm and len(names) > 1:
        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = dict(pool.map(releases, names))
    else:
        rows = dict(map(releases, names))
    return {"prefix": prefix, "apps": rows}


def v_deploy_label(cfg, allow, drv, req):
    """S8 Part C2: one of our images' hm.deploy label (contract 1.4 §9) unparsed, read from its
    registry with the apps user's login. Nothing is pulled, so it is a read and holds no lock
    (HMC#735). HMC validates it: the agent only says what the image carries, and the deploy that
    follows is validated here again as a manifest."""
    image = req.get("image")
    if not isinstance(image, str) or not IMAGE.match(image) or "@" in image:
        raise Refused("image: repo:tag")
    if image.startswith("localhost/") or not any(image.startswith(p) for p in allow["registries"]):
        raise Refused(f"image: registry not in the allowlist ({image})")
    user = cfg["rootless_user"]
    try:
        digest, labels = drv.image_labels(user, image)
    except drv.Failed as e:
        raise Refused(f"{image}: {str(e)[:200]}")
    # hm.changes (contract §9, 2026-11-10): the changelog the image carries, which HMC shows as
    # what an update brings. Unparsed here too.
    return {"image": image, "digest": digest, "label": (labels or {}).get(DEPLOY_LABEL),
            "changes": (labels or {}).get(CHANGES_LABEL)}


def v_hmc_update(cfg, allow, drv, req):
    tag = req.get("tag")
    if not isinstance(tag, str) or not IMAGE_TAG.match(tag):
        raise Refused("tag: not a valid image tag")
    text = hmc_kube(cfg).read_text() if hmc_kube(cfg).exists() else None
    if text is None:
        raise Refused("no hmc.yaml: this HMC was not installed by hmc-install")
    _, image = _hmc_line(text)
    repo = image_repo(image)
    if req.get("repo") is not None:         # HMC moves to another repository, its later updates come from there
        repo = req["repo"]
        if not isinstance(repo, str) or not IMAGE_REPO.match(repo) or repo.rsplit("/", 1)[-1] != "hmc":
            raise Refused("repo: host/path/hmc, no tag")
    if repo.startswith("localhost/") or not any(repo.startswith(p) for p in allow["registries"]):
        raise Refused(f"{repo} is not under the registry allowlist")
    if _running(_update_state(cfg)):
        raise Refused("an update of HMC is already running")
    to = f"{repo}:{tag}"
    if image == to or image.startswith(f"{to}@"):
        raise Refused(f"HMC already runs {to}")
    who = req.get("by") if isinstance(req.get("by"), str) else "-"
    st = _put_state(cfg, {"state": "started", "from": image, "to": to, "by": who[:64],
                          "at": int(time.time()), "detail": ""})
    drv.spawn_self_update()
    return st


def _wait_hmc(port, version, wait=None, poll=None, fetch=None):
    """True once /_hmc/version names `version` and /_hmc/healthz answers 200."""
    import urllib.request
    fetch = fetch or (lambda url: urllib.request.urlopen(url, timeout=5).read().decode())
    end = time.monotonic() + (HMC_WAIT if wait is None else wait)
    while True:
        try:
            got = json.loads(fetch(f"http://127.0.0.1:{port}/_hmc/version")).get("version")
            if version in ("", got):                                   # "": any version (rollback)
                fetch(f"http://127.0.0.1:{port}/_hmc/healthz")
                return True
        except Exception:
            pass
        if time.monotonic() >= end:
            return False
        time.sleep(HMC_POLL if poll is None else poll)


def self_update(cfg, allow, drv, wait=None, poll=None, fetch=None):
    """The transient unit's body. Every outcome ends in a state HMC can show."""
    st = _update_state(cfg) or {}
    if st.get("state") != "started":
        return st
    if st.get("kind") == "limits":
        return _self_limits(cfg, drv, st, wait, poll, fetch)
    user, kube = cfg["hmc_user"], hmc_kube(cfg)
    try:
        st = _put_state(cfg, st, state="pulling")
        digest = drv.pull_as(user, st["to"])
        pinned = f"{image_repo(st['to'])}@{digest}"
        stage = self_dir(cfg) / "agent.new"
        shutil.rmtree(stage, ignore_errors=True)
        drv.extract_agent(st["to"], stage)          # root's store, same tag: same digest checked below
        version = (stage / "VERSION").read_text().strip()
        if (stage / "IMAGE").read_text().strip() != digest:
            raise drv.Failed("root's pull and hmc's pull resolved to different digests")
        old = kube.read_text()
        _write(self_dir(cfg) / "hmc.yaml.prev", old, 0o600)
        mode, uid, gid = (lambda s: (stat.S_IMODE(s.st_mode), s.st_uid, s.st_gid))(kube.stat())
        _write(kube, set_hmc_image(old, pinned), mode)
        os.chown(kube, uid, gid)
        st = _put_state(cfg, st, state="restarting", pinned=pinned, version=version)
        drv.restart_hmc(user)
    except (drv.Failed, Refused, OSError, KeyError) as e:
        return _put_state(cfg, st, state="failed", detail=f"before the restart, nothing changed: {e}"[:300])
    port = hmc_port(old)
    if _wait_hmc(port, version, wait, poll, fetch):
        note = ""
        try:
            set_install_image(cfg, st["to"])
        except OSError as e:
            note = f"; hmc-install.env not updated, a repair run would go back: {e}"
        try:
            drv.install_agent(stage, HERE)
        except (drv.Failed, OSError) as e:
            return _put_state(cfg, st, state="ok", detail=f"HMC {version} runs; agent files not updated: {e}{note}"[:300])
        st = _put_state(cfg, st, state="ok", detail=f"HMC {version} runs; agent updated{note}"[:300])
        drv.restart_agent()
        return st
    shutil.rmtree(stage, ignore_errors=True)
    return _roll_back(cfg, drv, st, kube, old, version, "image", wait, poll, fetch)


def _roll_back(cfg, drv, st, kube, old, what, kept, wait, poll, fetch):
    """The previous hmc.yaml back, HMC restarted on it, and the state that says how it went."""
    s = kube.stat()
    try:
        _write(kube, old, stat.S_IMODE(s.st_mode))
        os.chown(kube, s.st_uid, s.st_gid)
        drv.restart_hmc(cfg["hmc_user"])
        back = _wait_hmc(hmc_port(old), "", wait, poll, fetch)
    except (drv.Failed, OSError) as e:
        return _put_state(cfg, st, state="failed", detail=f"{what} not healthy and the rollback failed: {e}"[:300])
    if not back:
        return _put_state(cfg, st, state="failed",
                          detail=f"{what} not healthy in {HMC_WAIT} s; the previous {kept} is back but not healthy either")
    return _put_state(cfg, st, state="rolled_back", detail=f"{what} not healthy in {HMC_WAIT} s; the previous {kept} runs")


def limits_text(lim):
    return ", ".join(f"{k} {lim[k]}" for k in ("memory", "cpu") if (lim or {}).get(k)) or "no limit"


def v_hmc_limits(cfg, allow, drv, req):
    """HMC#472: HMC's own limits, applied as its update is (the same transient unit, health
    check and rollback), because HMC cannot restart itself and watch the result. HMC sends the
    grade's memory (app/sizing-grades.txt) and the CPU the operator typed; the agent checks both with
    the patterns every app's limits pass."""
    lim = req.get("limits")
    if (not isinstance(lim, dict) or set(lim) - {"memory", "cpu"} or not isinstance(lim.get("memory"), str)
            or not LIMIT_MEMORY.match(lim["memory"])
            or not isinstance(lim.get("cpu", ""), str) or (lim.get("cpu") and not LIMIT_CPU.match(lim["cpu"]))):
        raise Refused("limits: {memory: <n>Mi|Gi, cpu: <n>m or empty}")
    lim = {k: lim[k] for k in ("memory", "cpu") if lim.get(k)}
    kube = hmc_kube(cfg)
    if not kube.exists():
        raise Refused("no hmc.yaml: this HMC was not installed by hmc-install")
    cur = hmc_limits(kube.read_text())
    if cur == lim:
        raise Refused(f"HMC already runs with {limits_text(lim)}")
    if _running(_update_state(cfg)):
        raise Refused("an update of HMC is already running")
    who = req.get("by") if isinstance(req.get("by"), str) else "-"
    st = _put_state(cfg, {"state": "started", "kind": "limits", "limits": lim, "from": limits_text(cur),
                          "to": limits_text(lim), "by": who[:64], "at": int(time.time()), "detail": ""})
    drv.spawn_self_update()
    return st


def v_hmc_logs(cfg, allow, drv, req):
    """HMC#472: HMC's own container log, which `logs` refuses (hmc.yaml is not the agent's
    file). HMC masks it as it masks every app's (appcontrol.masked)."""
    lines = req.get("lines", 50)
    if not isinstance(lines, int) or isinstance(lines, bool) or lines < 1:
        raise Refused("lines must be a positive integer")
    if not hmc_kube(cfg).exists():
        raise Refused("no hmc.yaml: this HMC was not installed by hmc-install")
    return {"app": "hmc", "lines": drv.hmc_logs(cfg["hmc_user"], min(lines, LOG_MAX)).splitlines()[-LOG_MAX:]}


def _self_limits(cfg, drv, st, wait, poll, fetch):
    """The transient unit's body for a limits change: no pull, no agent files, one line of
    hmc.yaml; green is HMC answering healthz again within HMC_WAIT."""
    kube = hmc_kube(cfg)
    try:
        old = kube.read_text()
        new = set_hmc_limits(old, st["limits"])
        _write(self_dir(cfg) / "hmc.yaml.prev", old, 0o600)
        s = kube.stat()
        _write(kube, new, stat.S_IMODE(s.st_mode))
        os.chown(kube, s.st_uid, s.st_gid)
        st = _put_state(cfg, st, state="restarting")
        drv.restart_hmc(cfg["hmc_user"])
    except (drv.Failed, Refused, OSError, KeyError) as e:
        return _put_state(cfg, st, state="failed", detail=f"before the restart, nothing changed: {e}"[:300])
    if _wait_hmc(hmc_port(old), "", wait, poll, fetch):
        return _put_state(cfg, st, state="ok", detail=f"HMC runs with {st['to']}"[:300])
    return _roll_back(cfg, drv, st, kube, old, st["to"], "limits", wait, poll, fetch)


# ------------------------------------------------------------ Files (HMC#33, docs/architecture.md)
# The roots are a host grant: agent.json only, never a request. Every path segment is opened
# with O_NOFOLLOW from the root's descriptor, so a symlink an app planted inside its own data
# never turns a root write into a write somewhere else. Nothing here follows a link.

FILES_CHUNK = 4 << 20             # raw bytes per files.read/files.write; base64 fits REQUEST_MAX
FILES_LIST_MAX = 2000
FILES_PART = ".hmc-part"
FILES_ROOT = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
FILES_MODE = re.compile(r"^0?[0-7]{3}$")     # 0 to 0777: no setuid, setgid or sticky bit
FILES_READONLY = ("data/hmc",)    # HMC's database and keys change through HMC
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def files_roots(cfg):
    roots = cfg.get("files") if isinstance(cfg.get("files"), dict) else DEFAULT_CONFIG["files"]
    return {k: Path(cfg["root"]) / str(v).strip("/") for k, v in roots.items() if FILES_ROOT.match(k)}


def _fsegs(path):
    if not isinstance(path, str) or len(path) > 4096 or "\x00" in path:
        raise Refused("files: a path is text under 4096 characters")
    segs = [x for x in path.split("/") if x]
    for x in segs:
        if x in (".", "..") or len(x.encode()) > 255:
            raise Refused(f"files: {x[:40]!r} is not a name")
    return segs


def _froot(cfg, req):
    roots = files_roots(cfg)
    name = req.get("root")
    if name not in roots:
        raise Refused(f"files: no root {str(name)[:30]!r}; the roots are {', '.join(sorted(roots)) or 'none'}")
    return name, roots[name]


def _fopen_dir(base, segs):
    """A descriptor of base/segs, every segment opened without following a link."""
    try:
        fd = os.open(base, _DIR)
    except OSError as e:
        raise Refused(f"files: the root is not there ({e.strerror})") from None
    done = []
    try:
        for x in segs:
            nfd = os.open(x, _DIR, dir_fd=fd)
            os.close(fd)
            fd = nfd
            done.append(x)
    except OSError as e:
        try:     # O_DIRECTORY|O_NOFOLLOW on a link answers ENOTDIR: say which it was
            link = stat.S_ISLNK(os.stat(segs[len(done)], dir_fd=fd, follow_symlinks=False).st_mode)
        except OSError:
            link = False
        os.close(fd)
        why = "a link, not followed" if link or e.errno == 40 else e.strerror
        raise Refused(f"files: {'/'.join(segs[:len(done) + 1])[:200]}: {why}") from None
    return fd


def _fparent(cfg, req, key="path", write=True):
    """(dir fd of the parent, last name, logical path) for a request's path; the root itself
    is never a target."""
    name, base = _froot(cfg, req)
    segs = _fsegs(req.get(key, ""))
    if not segs:
        raise Refused("files: name a file or folder inside the root")
    logical = "/".join([str(Path(base).relative_to(cfg["root"]))] + segs)
    if write and any(logical == ro or logical.startswith(ro + "/") for ro in FILES_READONLY):
        raise Refused(f"files: {logical} is HMC's own state, read-only here")
    return _fopen_dir(base, segs[:-1]), segs[-1], logical


def _fentry(dfd, name):
    st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    kind = ("dir" if stat.S_ISDIR(st.st_mode) else "file" if stat.S_ISREG(st.st_mode)
            else "link" if stat.S_ISLNK(st.st_mode) else "other")
    out = {"name": name, "type": kind, "size": st.st_size, "mode": f"{stat.S_IMODE(st.st_mode):04o}",
           "uid": st.st_uid, "gid": st.st_gid, "mtime": int(st.st_mtime)}
    try:
        out["owner"] = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        out["owner"] = str(st.st_uid)
    if kind == "link":
        out["target"] = os.readlink(name, dir_fd=dfd)[:300]
    return out


def v_files_list(cfg, allow, drv, req):
    if not req.get("root"):
        return {"roots": [{"name": k, "path": str(v)} for k, v in sorted(files_roots(cfg).items())]}
    name, base = _froot(cfg, req)
    segs = _fsegs(req.get("path", ""))
    fd = _fopen_dir(base, segs)
    try:
        names = sorted(os.listdir(fd))
        out = []
        for n in names[:FILES_LIST_MAX]:
            try:
                out.append(_fentry(fd, n))
            except OSError:
                continue              # gone between the listing and the look
        out.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
        logical = "/".join([str(Path(base).relative_to(cfg["root"]))] + segs)
        return {"root": name, "path": "/".join(segs), "host_path": str(Path(base, *segs)), "entries": out,
                "truncated": len(names) > FILES_LIST_MAX,
                "readonly": any(logical == ro or logical.startswith(ro + "/") for ro in FILES_READONLY)}
    finally:
        os.close(fd)


def v_files_read(cfg, allow, drv, req):
    dfd, name, _ = _fparent(cfg, req, write=False)
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
        except OSError as e:
            raise Refused(f"files: {name[:80]}: {'a link, not followed' if e.errno == 40 else e.strerror}") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise Refused(f"files: {name[:80]} is not a file")
            off = _int(req.get("offset", 0), 0, st.st_size, "offset")
            data = os.pread(fd, FILES_CHUNK, off)
            return {"size": st.st_size, "offset": off, "data": base64.b64encode(data).decode(),
                    "eof": off + len(data) >= st.st_size}
        finally:
            os.close(fd)
    finally:
        os.close(dfd)


def _fowner(dfd):
    st = os.fstat(dfd)
    return st.st_uid, st.st_gid


def v_files_write(cfg, allow, drv, req):
    """One chunk of an upload. offset 0 starts the part file over; each next chunk starts where
    the part ends; final renames it into place."""
    dfd, name, _ = _fparent(cfg, req)
    part = f".{name}{FILES_PART}"
    if len(part.encode()) > 255:
        raise Refused("files: the name is too long")
    try:
        try:
            data = base64.b64decode(req.get("data") or "", validate=True)
        except (binascii.Error, ValueError, TypeError):
            raise Refused("files: data is not base64") from None
        if len(data) > FILES_CHUNK:
            raise Refused(f"files: a chunk is at most {FILES_CHUNK} bytes")
        off = _int(req.get("offset", 0), 0, 1 << 50, "offset")
        flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            if off == 0:
                # A fresh part, never one already there: whoever can write the folder could have
                # left a hard link to another file under that name, which the fchown would hit.
                try:
                    os.unlink(part, dir_fd=dfd)
                except FileNotFoundError:
                    pass
                flags |= os.O_CREAT | os.O_EXCL
            fd = os.open(part, flags, 0o600, dir_fd=dfd)
        except OSError as e:
            raise Refused(f"files: {name[:80]}: {e.strerror}") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size != off:
                raise Refused(f"files: the upload of {name[:80]} is at {st.st_size} bytes, not {off}; start again")
            if off == 0:
                os.fchown(fd, *_fowner(dfd))
            os.pwrite(fd, data, off)
            size = off + len(data)
            if not req.get("final"):
                return {"name": name, "size": size, "done": False}
            try:
                cur = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                cur = None
            if cur is not None and not (req.get("overwrite") and stat.S_ISREG(cur.st_mode)):
                os.unlink(part, dir_fd=dfd)
                raise Refused(f"files: {name[:80]} exists" + ("" if stat.S_ISREG(cur.st_mode) else
                                                              " and is not a file"))
            if cur is not None:
                os.fchown(fd, cur.st_uid, cur.st_gid)
                os.fchmod(fd, stat.S_IMODE(cur.st_mode) & 0o777)
            else:
                os.fchmod(fd, 0o644)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(part, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        return {"name": name, "size": size, "done": True, "replaced": cur is not None}
    finally:
        os.close(dfd)


def v_files_mkdir(cfg, allow, drv, req):
    dfd, name, logical = _fparent(cfg, req)
    try:
        try:
            os.mkdir(name, 0o755, dir_fd=dfd)
        except OSError as e:
            raise Refused(f"files: {name[:80]}: {e.strerror}") from None
        os.chown(name, *_fowner(dfd), dir_fd=dfd, follow_symlinks=False)
        return {"made": logical}
    finally:
        os.close(dfd)


def v_files_rename(cfg, allow, drv, req):
    """Rename or move within one root, never over an existing name."""
    sfd, sname, src = _fparent(cfg, req)
    try:
        dfd, dname, dst = _fparent(cfg, req, key="to")
        try:
            try:
                os.stat(dname, dir_fd=dfd, follow_symlinks=False)
                raise Refused(f"files: {dst} exists")
            except FileNotFoundError:
                pass
            try:
                os.rename(sname, dname, src_dir_fd=sfd, dst_dir_fd=dfd)
            except OSError as e:
                raise Refused(f"files: {src} to {dst}: {e.strerror}") from None
            return {"from": src, "to": dst}
        finally:
            os.close(dfd)
    finally:
        os.close(sfd)


def v_files_delete(cfg, allow, drv, req):
    """A file, a link (not what it points at) or an empty folder."""
    dfd, name, logical = _fparent(cfg, req)
    try:
        try:
            st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                os.rmdir(name, dir_fd=dfd)
            else:
                os.unlink(name, dir_fd=dfd)
        except OSError as e:
            why = "not empty; delete what is inside first" if e.errno == 39 else e.strerror
            raise Refused(f"files: {logical}: {why}") from None
        return {"deleted": logical, "type": "dir" if stat.S_ISDIR(st.st_mode) else "file"}
    finally:
        os.close(dfd)


def _one_name(st, logical):
    """A file with a second hard link may be one outside every root: not changed from here."""
    if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
        raise Refused(f"files: {logical} has {st.st_nlink} names (hard links); not changed here")


def v_files_chmod(cfg, allow, drv, req):
    mode = str(req.get("mode", ""))
    if not FILES_MODE.match(mode):
        raise Refused("files: mode is three octal digits, 000 to 777")
    dfd, name, logical = _fparent(cfg, req)
    try:
        try:
            st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                raise Refused(f"files: {logical} is not a file or folder")
            _one_name(st, logical)
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
        except OSError as e:
            raise Refused(f"files: {logical}: {e.strerror}") from None
        try:
            if (os.fstat(fd).st_ino, os.fstat(fd).st_dev) != (st.st_ino, st.st_dev):
                raise Refused(f"files: {logical} changed while it was opened")
            os.fchmod(fd, int(mode, 8))
        finally:
            os.close(fd)
        return {"path": logical, "mode": f"{int(mode, 8):04o}"}
    finally:
        os.close(dfd)


def v_files_chown(cfg, allow, drv, req):
    uid = _int(req.get("uid"), 0, 4294967294, "uid")
    gid = _int(req.get("gid"), 0, 4294967294, "gid")
    dfd, name, logical = _fparent(cfg, req)
    try:
        try:
            _one_name(os.stat(name, dir_fd=dfd, follow_symlinks=False), logical)
            os.chown(name, uid, gid, dir_fd=dfd, follow_symlinks=False)
        except OSError as e:
            raise Refused(f"files: {logical}: {e.strerror}") from None
        return {"path": logical, "uid": uid, "gid": gid}
    finally:
        os.close(dfd)


# SPACE (HMC#338): what the disk holds, and the cleaning that is safe to do without asking. The
# agent classifies at the moment of the call, from its own view of the host (containers, the
# images' ages, the state it recorded for each app). HMC names classes and thresholds, never an
# image id, so a stale page or a forged request cannot point at something in use. podman's
# `rmi` runs without --force: an image a container uses refuses, whatever the classification.
# The first three are safe: the job may run them unattended. The other two are not (they throw
# away something a person may want back), so only a person asking for them by name can: the verb
# refuses them unless the request says manual, and HMC's job never sets it.
SAFE_CLASSES = ("dangling", "old_images", "journal")
MANUAL_CLASSES = ("unused_images", "stopped_containers")
SPACE_CLASSES = SAFE_CLASSES + MANUAL_CLASSES
STOPPED_STATES = ("exited", "stopped", "created", "configured")
SPACE_STORES = (("root", True), ("rootless", False))
SPACE_DU_BUDGET = 60            # seconds for every `du` of one report together; a slow dir reads null
SPACE_CLEAN_BUDGET = 840        # under HMC's 900 s wait: a long clean stops here and the next run goes on
SPACE_DEFAULTS = {"image_days": 14, "keep_tags": 2, "journal_max": "1G"}
JOURNAL_MAX = re.compile(r"^([1-9][0-9]{0,5})([MG])$")


def _space_int(req, key, lo, hi):
    v = req.get(key, SPACE_DEFAULTS[key])
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise Refused(f"{key}: a whole number {lo} to {hi}")
    return v


def _space_params(req):
    """(image_days, keep_tags, journal_max, journal_max in bytes), HMC's settings or the defaults."""
    days, keep = _space_int(req, "image_days", 1, 365), _space_int(req, "keep_tags", 1, 20)
    jmax = req.get("journal_max", SPACE_DEFAULTS["journal_max"])
    m = JOURNAL_MAX.match(jmax) if isinstance(jmax, str) else None
    if not m:
        raise Refused("journal_max: <n>M or <n>G")
    return days, keep, jmax, int(m.group(1)) << (20 if m.group(2) == "M" else 30)


def _tag_repo(tag):
    """localhost/hmtree:v1234 -> localhost/hmtree (a colon before the last slash is a port)."""
    base, _, last = tag.rpartition("/")
    last = last.partition(":")[0]
    return f"{base}/{last}" if base else last


def _space_protected(cfg, drv):
    """The images each app's recorded state names (current and the rollback target), and every
    image a quadlet unit names. A stopped pod has no container, so 'no container uses it' alone
    would sweep the image of an app that is only switched off, and a localhost/ build cannot be
    pulled back. Refs are tags or digest refs (HMC itself is pinned by digest)."""
    out = set()
    try:
        out |= drv.unit_images()
    except (OSError, drv.Failed):
        pass
    base = Path(cfg["root"]) / "cnfg/pods/hmc-agent"
    try:
        apps = [d for d in base.iterdir() if d.is_dir() and not d.name.startswith(".")]
    except OSError:
        return out
    for d in apps:
        for f in ("current.json", "previous.json"):
            try:
                img = (_read_json(d / f) or {}).get("image")
            except (OSError, ValueError):
                img = None
            if isinstance(img, str):
                out.add(img)
    return out


def space_classify(images, days, keep, protected, now):
    """{"dangling": [image], "old_images": [image]} from one store's images (the driver's
    dicts). Nothing a container uses is in either. The newest `keep` images of each repository
    stay whatever their age, counted over the repository's whole list, in-use ones included:
    an image holding two tags is one image, not two of the newest."""
    free = [i for i in images if not i["in_use"]]
    byrepo = {}
    for i in images:
        for repo in {_tag_repo(t) for t in i["tags"]}:
            byrepo.setdefault(repo, []).append(i)
    keepers = set()
    for group in byrepo.values():
        keepers.update(i["id"] for i in sorted(group, key=lambda i: (-i["created"], i["id"]))[:keep])
    cutoff = now - days * 86400
    return {"dangling": [i for i in free if not i["tags"]],
            "old_images": [i for i in free if i["tags"] and i["id"] not in keepers
                           and i["created"] < cutoff
                           and not protected & (set(i["tags"]) | set(i.get("digests") or ()))]}


def space_stopped(cfg, drv, containers):
    """The stopped containers that are nobody's: not running, not a pod's infra container, and
    not part of a systemd unit or of an app the agent knows. A unit's pod is recreated by its
    restart, so its stopped container is often a unit about to start."""
    out = []
    for c in containers:
        if c["state"] not in STOPPED_STATES or c["infra"] or c["unit"]:
            continue
        if c["pod"] and owner(cfg, drv, c["pod"]) != "absent":
            continue
        out.append(c)
    return out


def _space_estimate(group, df, free):
    """Bytes a class would free. An image's Size counts its shared layers, so the sum over a
    store runs several times past the disk (homesrv: 305 GB listed, 52 GB held); the sum is scaled
    by what podman itself reports reclaimable for the unused images of that store."""
    raw, unused = sum(i["size"] for i in group), sum(i["size"] for i in free)
    ratio = min(1.0, df["reclaimable"] / unused) if unused else 0.0
    return int(raw * ratio)


def _space_mounts(cfg):
    root = Path(cfg["root"])
    paths = [root, root / "data"]
    paths += [root / str(m).lstrip("/") for m in cfg.get("space_mounts", ["/data/backups"])]
    seen, out = set(), []
    for p in paths:
        try:
            st = os.stat(p)
            vfs = os.statvfs(p)
        except OSError:
            continue                # absent (a backups mount not attached) is skipped
        if st.st_dev in seen:
            continue
        seen.add(st.st_dev)
        rel = p.relative_to(root).as_posix()
        out.append({"mount": "/" if rel == "." else "/" + rel,
                    "size": vfs.f_blocks * vfs.f_frsize, "used": (vfs.f_blocks - vfs.f_bfree) * vfs.f_frsize,
                    "avail": vfs.f_bavail * vfs.f_frsize})
    return out


def v_space_report(cfg, allow, drv, req):
    """Filesystems, each podman store, per-app and per-volume bytes, the journal, and what each
    cleanable class would free now. Read-only; the `du` calls share SPACE_DU_BUDGET seconds.
    `sizes: false` skips them (apps and volumes come back without bytes): the hourly look that
    feeds the attention light has no need to walk every app's data."""
    days, keep, jmax, jbytes = _space_params(req)
    sizes = req.get("sizes", True)
    if not isinstance(sizes, bool):
        raise Refused("sizes must be true or false")
    now, deadline = time.time(), time.monotonic() + SPACE_DU_BUDGET

    def size(path):
        if not sizes:
            return None
        left = deadline - time.monotonic()
        return drv.dir_bytes(path, left) if left > 0 else None

    cand = {c: {"count": 0, "bytes": 0} for c in SPACE_CLASSES}
    stores, volumes = [], []
    protected = _space_protected(cfg, drv)
    for name, rootful in SPACE_STORES:
        try:
            images, df = drv.space_images(rootful), drv.store_df(rootful)
            vols, boxes = drv.space_volumes(rootful), drv.space_containers(rootful)
        except drv.Failed as e:
            stores.append({"store": name, "images": None, "size": None, "reclaimable": None,
                           "error": str(e)[:160]})
            continue
        stores.append({"store": name, "images": df["total"], "size": df["size"],
                       "reclaimable": df["reclaimable"]})
        free = [i for i in images if not i["in_use"]]
        found = space_classify(images, days, keep, protected, now)
        found["unused_images"] = free
        for cls, group in found.items():
            cand[cls]["count"] += len(group)
            cand[cls]["bytes"] += _space_estimate(group, df, free)
        stopped = space_stopped(cfg, drv, boxes)
        cand["stopped_containers"]["count"] += len(stopped)
        cand["stopped_containers"]["bytes"] += sum(c["size"] for c in stopped)
        volumes += [{"store": name, "name": v["name"], "bytes": size(v["path"]), "in_use": v["in_use"]}
                    for v in vols]
    apps = []
    data = Path(cfg["root"]) / "data"
    try:
        names = sorted(d.name for d in data.iterdir() if d.is_dir() and APP_NAME.match(d.name))
    except OSError:
        names = []
    for app in names if sizes else ():
        if owner(cfg, drv, app) == "hmc":
            apps.append({"app": app, "bytes": size(data_dir(cfg, app))})
    jr = drv.journal_usage()
    cand["journal"] = {"count": 1 if jr is not None and jr > jbytes else 0,
                       "bytes": max(0, jr - jbytes) if jr is not None else 0}
    return {"filesystems": _space_mounts(cfg), "stores": stores, "apps": apps, "journal": jr,
            "volumes": volumes, "candidates": cand}


def v_space_clean(cfg, allow, drv, req):
    """Remove the classes asked for, classified again now. Per class: removed, bytes (the store's
    own size before and after, an estimate for a dry run), kept_in_use (podman refused: a
    container took the image since, or another image is built on it) and failed. dry_run lists
    what would go and removes nothing. A class of MANUAL_CLASSES needs `manual: true`: the
    scheduled job never sends it, so no setting or bug in HMC can make it run unattended.
    Volumes are not a class: no verb may delete an app's data (§14, see v_remove)."""
    classes, dry, manual = req.get("classes"), req.get("dry_run", False), req.get("manual", False)
    if (not isinstance(classes, list) or not classes or len(set(classes)) != len(classes)
            or any(c not in SPACE_CLASSES for c in classes)):
        raise Refused("classes: a list drawn from " + ", ".join(SPACE_CLASSES))
    if not isinstance(dry, bool) or not isinstance(manual, bool):
        raise Refused("dry_run and manual must be true or false")
    if not manual and any(c in MANUAL_CLASSES for c in classes):
        raise Refused("classes: " + ", ".join(c for c in classes if c in MANUAL_CLASSES)
                      + " are for a person to ask for (manual: true)")
    days, keep, jmax, jbytes = _space_params(req)
    now, stop = time.time(), time.monotonic() + SPACE_CLEAN_BUDGET
    out = {c: {"removed": 0, "bytes": 0, "kept_in_use": 0, "failed": 0} for c in classes}
    truncated = False
    protected = _space_protected(cfg, drv)
    for name, rootful in SPACE_STORES:
        if not set(classes) - {"journal"}:
            break
        try:
            images, df = drv.space_images(rootful), drv.store_df(rootful)
            boxes = drv.space_containers(rootful) if "stopped_containers" in classes else []
        except drv.Failed as e:
            for c in classes:
                if c != "journal":
                    out[c]["failed"] += 1
                    out[c].setdefault("error", str(e)[:160])
            continue
        free = [i for i in images if not i["in_use"]]
        found = space_classify(images, days, keep, protected, now)
        found["unused_images"] = free
        gone = set()            # removed by an earlier class of this run: unused_images contains them
        for cls in ("dangling", "old_images", "unused_images"):
            if cls not in classes:
                continue
            group, o = [i for i in found[cls] if i["id"] not in gone], out[cls]
            if dry:
                o["removed"] += len(group)
                o["bytes"] += _space_estimate(group, df, free)
                continue
            before = drv.store_df(rootful)["size"]
            for img in group:
                if time.monotonic() > stop:
                    truncated = True
                    break
                try:
                    # a tagged image goes tag by tag: `rmi <id>` of an image with several tags
                    # refuses without --force, and a ref removes only that name
                    if all(drv.rmi(r, rootful) == "removed" for r in (img["tags"] or [img["id"]])):
                        o["removed"] += 1
                        gone.add(img["id"])
                    else:
                        o["kept_in_use"] += 1
                except drv.Failed as e:
                    o["failed"] += 1
                    o.setdefault("error", str(e)[:160])
            o["bytes"] += max(0, before - drv.store_df(rootful)["size"])
        if "stopped_containers" in classes:
            o = out["stopped_containers"]
            for c in space_stopped(cfg, drv, boxes):
                if dry:
                    o["removed"] += 1
                    o["bytes"] += c["size"]
                elif time.monotonic() > stop:
                    truncated = True
                    break
                else:
                    try:
                        if drv.rm_container(c["id"], rootful) == "removed":
                            o["removed"] += 1
                            o["bytes"] += c["size"]
                        else:
                            o["kept_in_use"] += 1
                    except drv.Failed as e:
                        o["failed"] += 1
                        o.setdefault("error", str(e)[:160])
    if "journal" in classes:
        o = out["journal"]
        before = drv.journal_usage()
        if before is not None and before > jbytes:
            if dry:
                o["removed"], o["bytes"] = 1, before - jbytes
            else:
                try:
                    drv.journal_vacuum(jmax)
                    freed = max(0, before - (drv.journal_usage() or before))
                    o["removed"], o["bytes"] = (1 if freed else 0), freed
                except drv.Failed as e:
                    o["failed"] += 1
                    o["error"] = str(e)[:160]
    return {"dry_run": dry, "classes": out, "truncated": truncated}


# docs/architecture.md Part A: the host buttons. Each action is a transient
# systemd timer, so the caller gets its answer before the host goes down, and HMC's own restart
# does not kill the request that asked for it. One at a time; cancel stops the timer.
PROC_UPTIME = Path("/proc/uptime")
PROC_LOADAVG = Path("/proc/loadavg")
HOST_ACTIONS = {"reboot": 60, "shutdown": 60, "restart_hmc": 5}   # action -> seconds of delay


def _power_pending(cfg, drv):
    """{action, at} of the scheduled action, or None. The file says when; the timer says whether:
    a reboot that happened, or a timer stopped by hand, leaves a file whose timer is gone."""
    st = _read_json(self_dir(cfg) / "power.json") or {}
    a = st.get("action")
    if a in HOST_ACTIONS and drv.power_active(a):
        return {"action": a, "at": st.get("at")}
    return None


def v_host_state(cfg, allow, drv, req):
    """Uptime, load, memory, the root filesystem and the scheduled action: what `hmctl /status`
    read on the host itself."""
    out = {"uptime": None, "load": None, "memory": {}, "disk": None,
           "pending": _power_pending(cfg, drv)}
    try:
        out["uptime"] = int(float(PROC_UPTIME.read_text().split()[0]))
    except (OSError, ValueError, IndexError):
        pass
    try:
        out["load"] = [float(x) for x in PROC_LOADAVG.read_text().split()[:3]]
    except (OSError, ValueError):
        pass
    try:
        for line in PROC_MEMINFO.read_text().splitlines():
            k, _, v = line.partition(":")
            if k in ("MemTotal", "MemAvailable"):
                out["memory"][k[3:].lower()] = int(v.split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        du = shutil.disk_usage(cfg.get("root", "/"))
        out["disk"] = {"total": du.total, "used": du.used, "free": du.free}
    except OSError:
        pass
    return out


def v_host_schedule(cfg, allow, drv, req):
    action = req.get("action")
    if action not in HOST_ACTIONS:
        raise Refused(f"action must be one of {', '.join(HOST_ACTIONS)}")
    pending = _power_pending(cfg, drv)
    if pending:
        raise Refused(f"{pending['action']} is already scheduled; cancel it first")
    delay = HOST_ACTIONS[action]
    drv.power_schedule(action, delay, cfg["hmc_user"])
    at = int(time.time()) + delay
    _write(self_dir(cfg) / "power.json", json.dumps({"action": action, "at": at}) + "\n", 0o644)
    return {"action": action, "at": at, "delay": delay}


def v_host_cancel(cfg, allow, drv, req):
    pending = _power_pending(cfg, drv)
    if pending:
        drv.power_cancel(pending["action"])
    (self_dir(cfg) / "power.json").unlink(missing_ok=True)
    return {"cancelled": pending["action"] if pending else None}


def v_host_updates(cfg, allow, drv, req):
    """Pending OS package updates, read-only: what `hmctl /updates` read with zypper on the host
    (step 3 Part C). {manager, count}; count None when no known manager answered."""
    return drv.os_updates()


# Agent sessions (docs/operations.md). HMC holds no Claude or Codex: a host that has them
# runs a backend on a socket, and these two verbs relay to it, so a pod asks HMC with a token
# scope and an audit line instead of mounting a root socket. The backend decides what it can
# start; HMC checks only the shape. Neither verb takes a lock: nothing HMC owns is touched.
SESSION_PROVIDER = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
SESSION_NAME = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
SESSION_FIELDS = ("provider", "name", "remote_name", "state", "age_s", "activity")
SESSION_TEXT_MAX = 6000


def _sessions(drv, cfg, req):
    sock = cfg.get("agent_sessions") or DEFAULT_CONFIG["agent_sessions"]
    try:
        return drv.agent_sessions(sock, req)
    except drv.Failed as e:
        raise Refused(str(e)) from None


def _session_rows(resp):
    rows = resp.get("sessions") if isinstance(resp.get("sessions"), list) else []
    return [{k: r.get(k) for k in SESSION_FIELDS} for r in rows if isinstance(r, dict)]


def v_agents_list(cfg, allow, drv, req):
    """{available, providers, sessions, errors}. available false: no backend on this host."""
    resp = _sessions(drv, cfg, {"op": "list"})
    if resp is None:
        return {"available": False, "providers": [], "sessions": [], "errors": {}}
    if not resp.get("ok"):
        raise Refused(str(resp.get("error") or "the agent sessions backend refused")[:300])
    provs = [{k: p.get(k) for k in ("id", "label", "attach")} for p in resp.get("providers") or []
             if isinstance(p, dict) and isinstance(p.get("id"), str) and SESSION_PROVIDER.match(p["id"])]
    errors = resp.get("errors") if isinstance(resp.get("errors"), dict) else {}
    return {"available": True, "providers": provs, "sessions": _session_rows(resp),
            "errors": {str(k): str(v)[:300] for k, v in errors.items()}}


def v_agents_act(cfg, allow, drv, req):
    """start or stop one session (stop also takes `all`). {text, sessions}: the backend's
    sentence for the chat, and the list after the change."""
    op, provider, name = req.get("op"), req.get("provider"), req.get("name")
    if op not in ("start", "stop"):
        raise Refused("op must be start or stop")
    if not isinstance(provider, str) or not SESSION_PROVIDER.match(provider):
        raise Refused("provider: a short lower-case id")
    if name is not None and not (isinstance(name, str) and SESSION_NAME.match(name)):
        raise Refused("name: 1-32 letters, digits, underscores or hyphens")
    if op == "stop" and name is None:
        raise Refused("stop needs a name, or all")
    if op == "start" and name == "all":
        raise Refused("all is reserved")
    resp = _sessions(drv, cfg, {"op": op, "provider": provider, "name": name})
    if resp is None:
        raise Refused("no agent sessions backend on this host (docs/operations.md)")
    if not resp.get("ok"):
        raise Refused(str(resp.get("error") or "the agent sessions backend refused")[:SESSION_TEXT_MAX])
    return {"text": str(resp.get("text") or "")[:SESSION_TEXT_MAX], "sessions": _session_rows(resp)}


def _origin_host(req):
    host = req.get("host")
    if not isinstance(host, str) or not HOSTNAME.match(host):
        raise Refused("host: the origin's DNS name")
    return host


def v_origin_status(cfg, allow, drv, req):
    """HMC#454: the certificate Traefik serves for the origin, origin.crt where hmc-install wrote
    one, and whether the apps' trust bundle holds the current origin.crt. Read-only."""
    host = _origin_host(req)
    own = origin_own(cfg)
    managed = bool(own and own["self_signed"])
    try:
        served, error = _served(cfg, host), ""
    except (OSError, ValueError) as e:
        served, error = None, f"Traefik did not answer on {ORIGIN_PORT}: {e}"
    if served:
        served["own"] = bool(own) and served["sha256"] == own["sha256"]
    bundle = trust_dir(cfg) / "ca.pem"
    crt, _ = origin_paths(cfg)
    current = managed and bundle.is_file() and crt.read_text().strip() in bundle.read_text()
    return {"host": host, "managed": managed, "own": own, "served": served, "error": error,
            "trust": {"present": bundle.is_file(), "current": bool(current)}}


def _make_origin(host, crt, key):
    """The same certificate hmc-install makes, into the two given paths."""
    import subprocess
    r = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-days", str(ORIGIN_DAYS),
                        "-subj", f"/CN={host}", "-addext", f"subjectAltName=DNS:{host}",
                        "-keyout", str(key), "-out", str(crt)], capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise Refused(f"openssl: {(r.stderr or '').strip().splitlines()[-1:] or r.returncode}")


def v_origin_renew(cfg, allow, drv, req):
    """HMC#454: a new self-signed origin certificate, only where origin.crt is hmc-install's and
    for the name it already carries. The previous pair stays as *.previous. Traefik re-reads its
    certificates when a file in its dynamic directory changes, so the agent rewrites its own one
    there; the bundle is rewritten in place and the served certificate read back. Then every pod
    that mounts the bundle restarts: Python's urlopen builds its TLS context once per process, so
    a running HMCrunchy kept the old CA set and failed CERTIFICATE_VERIFY_FAILED until it
    restarted, while a fresh process in the same pod passed (testbox, 2026-11-15)."""
    host = _origin_host(req)
    own = origin_own(cfg)
    if own is None:
        raise Refused("no origin.crt here: the origin's certificate is not HMC's to renew")
    if not own["self_signed"]:
        raise Refused("origin.crt is not self-signed: its issuer renews it")
    if host not in own["names"]:
        raise Refused(f"origin.crt is for {', '.join(own['names']) or own['subject']}, not {host}")
    crt, key = origin_paths(cfg)
    poke = Path(cfg["traefik_dir"]) / "hmc-origin.yml"
    if poke.exists() and not _owned(poke):
        raise Refused(f"{poke.name} exists and is not the agent's")
    ncrt, nkey = crt.with_name(".origin.crt.new"), key.with_name(".origin.key.new")
    _make_origin(host, ncrt, nkey)
    os.chmod(nkey, 0o600)
    new = _decode(ncrt.read_bytes())
    shutil.copy2(crt, crt.with_name("origin.crt.previous"))
    if key.exists():
        shutil.copy2(key, key.with_name("origin.key.previous"))
    os.replace(nkey, key)
    os.replace(ncrt, crt)
    _write(poke, f"{MARKER}. Rewritten when the origin certificate is renewed, so Traefik re-reads it.\n"
                 f"# renewed {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n{{}}\n")
    trust_write(cfg)
    served = False
    deadline = time.monotonic() + RENEW_WAIT
    while True:
        try:
            served = _served(cfg, host)["sha256"] == new["sha256"]
        except (OSError, ValueError):
            served = False
        if served or time.monotonic() >= deadline:
            break
        time.sleep(1)
    restarted = []
    for app, rootful in _trusting_apps(cfg):
        drv.restart(app, rootful)
        restarted.append(app)
    return {"renewed": True, "not_after": new["not_after"], "served": served, "restarted": restarted}


def _trusting_apps(cfg):
    """(app, rootful) of each app whose current manifest has host_names: the pods that mount
    the bundle."""
    base = Path(cfg["root"]) / "cnfg/pods/hmc-agent"
    out = []
    for d in sorted(base.iterdir()) if base.is_dir() else []:
        cur = _read_json(d / "current.json")
        if APP_NAME.match(d.name) and cur and cur.get("host_names"):
            out.append((d.name, bool(cur.get("rootful"))))
    return out


VERBS = {
    "status": v_status,
    "oom.kills": v_oom_kills,
    "load.sample": v_load_sample,
    "plan": v_plan,
    "apply": v_apply,
    "pull": v_pull,
    "restart": v_restart,
    "stop": v_stop,
    "rollback": v_rollback,
    "logs": v_logs,
    "router.put": v_router_put,
    "router.delete": v_router_delete,
    "web_access.list": v_web_access_list,
    "web_access.set": v_web_access_set,
    "web_access.adopt": v_web_access_adopt,
    "bootstrap.status": v_bootstrap_status,
    "monitor.put": v_monitor_put,
    "monitor.delete": v_monitor_delete,
    "fs.ensure": v_fs_ensure,
    "move": v_move,
    "unmove": v_unmove,
    "finalize": v_finalize,
    "tags": v_tags,
    "remove": v_remove,
    "wipe": v_wipe,
    "seed": v_seed,
    "policy": v_policy,
    "policy_set": v_policy_set,
    "policy_passphrase": v_policy_passphrase,
    "hmc_status": v_hmc_status,
    "host_facts": v_host_facts,
    "host_power": v_host_power,
    "host.state": v_host_state,
    "host.schedule": v_host_schedule,
    "host.cancel": v_host_cancel,
    "host.updates": v_host_updates,
    "agents.list": v_agents_list,
    "agents.act": v_agents_act,
    "host.secret_reads": v_host_secret_reads,
    "hmc_update": v_hmc_update,
    "hmc_limits": v_hmc_limits,
    "hmc_logs": v_hmc_logs,
    "catalogue": v_catalogue,
    "deploy_label": v_deploy_label,
    "run": v_run,
    "secret.status": v_secret_status,
    "secret.set": v_secret_set,
    "secret.restore": v_secret_restore,
    "secret.reveal": v_secret_reveal,
    "files.list": v_files_list,
    "files.read": v_files_read,
    "files.write": v_files_write,
    "files.mkdir": v_files_mkdir,
    "files.rename": v_files_rename,
    "files.delete": v_files_delete,
    "files.chmod": v_files_chmod,
    "files.chown": v_files_chown,
    "space.report": v_space_report,
    "space.clean": v_space_clean,
    "origin.status": v_origin_status,
    "origin.renew": v_origin_renew,
}


SENT_ONLY = ("tunnel_token", "passphrase", "new_passphrase", "stdin", "value", "data")   # never hashed, only noted


def args_hash(req):
    """What the audit line identifies a request by. Secret values never enter it."""
    safe = {k: v for k, v in req.items() if k not in ("secrets",) + SENT_ONLY}
    if isinstance(req.get("secrets"), dict):
        safe["secrets"] = sorted(req["secrets"])
    for k in SENT_ONLY:
        if k in req:
            safe[k] = "sent"
    return hashlib.sha256(json.dumps(safe, sort_keys=True).encode()).hexdigest()[:16]


# Concurrency (updates run in parallel). Each connection is served in
# its own thread. A verb that names an app holds that app's lock, so one app's operations stay
# in order while another app's run beside them; it also holds the host lock shared. A write
# that names no app (policy_set, hmc_update) holds the host lock alone, so nothing else runs
# while the policy or the agent itself changes. Reads hold nothing: every file the agent
# writes is written whole (_write: tmp then rename), so a read sees before or after.
READ_VERBS = {"status", "oom.kills", "load.sample", "logs", "hmc_logs", "host.updates", "agents.list", "tags", "policy", "hmc_status", "host_facts", "host_power", "host.secret_reads", "catalogue", "deploy_label",
              "secret.status", "plan", "files.list", "files.read", "web_access.list",
              "space.report", "bootstrap.status", "origin.status"}


class HostLock:
    """Many app verbs at once, or one host-wide write alone."""

    def __init__(self):
        self._c = threading.Condition()
        self._shared = 0
        self._alone = False

    def shared(self):
        return _Hold(self, False)

    def alone(self):
        return _Hold(self, True)

    def _enter(self, alone):
        with self._c:
            if alone:
                self._c.wait_for(lambda: not self._alone and self._shared == 0)
                self._alone = True
            else:
                self._c.wait_for(lambda: not self._alone)
                self._shared += 1

    def _exit(self, alone):
        with self._c:
            if alone:
                self._alone = False
            else:
                self._shared -= 1
            self._c.notify_all()


class _Hold:
    def __init__(self, lock, alone):
        self.lock, self.alone_ = lock, alone

    def __enter__(self):
        self.lock._enter(self.alone_)

    def __exit__(self, *exc):
        self.lock._exit(self.alone_)


HOST = HostLock()
_app_locks = {}
_app_guard = threading.Lock()


def app_lock(app):
    with _app_guard:
        return _app_locks.setdefault(app, threading.Lock())


def _locks(verb, app):
    """The locks a request holds, outermost first."""
    if verb in READ_VERBS or verb == "agents.act":     # agents.act: nothing HMC owns
        return []
    if verb in ('web_access.set', 'web_access.adopt'):
        return [HOST.alone()]
    if isinstance(app, str) and app:
        return [HOST.shared(), app_lock(app)]
    if verb == "space.clean":
        # minutes long, and it touches no app: image removal that races an apply is refused by
        # podman when a container holds the image, so apps keep running beside it
        return [HOST.shared(), app_lock("space:")]
    if isinstance(verb, str) and verb.startswith("files."):
        return [HOST.shared(), app_lock("files:")]     # an upload does not stop the apps' operations
    return [HOST.alone()]


def handle(cfg, allow, drv, req, peer="-"):
    verb = req.get("verb") if isinstance(req, dict) else None
    app = req.get("app") if isinstance(req, dict) else None
    if verb not in VERBS:
        resp = {"ok": False, "error": f"unknown verb {verb!r}"}
    else:
        held = _locks(verb, app)
        try:
            for lk in held:
                lk.__enter__()
            try:
                resp = {"ok": True, "out": VERBS[verb](cfg, allow, drv, req)}
            except Refused as e:
                resp = {"ok": False, "error": str(e)}
            except drv.Failed as e:
                resp = {"ok": False, "error": f"host: {e}"}
        finally:
            for lk in reversed(held):
                lk.__exit__(None, None, None)
    # The journal half of A7; HMC writes the other half to its audit table.
    result = "ok" if resp["ok"] else "refused: " + resp["error"][:120]
    with _log_lock:
        sys.stderr.write(f"peer={peer} verb={verb} app={app if isinstance(app, str) else '-'} "
                         f"args={args_hash(req) if isinstance(req, dict) else '-'} {result}\n")
        sys.stderr.flush()
    return resp


_log_lock = threading.Lock()


def peer_uid(conn):
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


def main():
    if os.geteuid() != 0:
        sys.exit("hmc-agent must run as root")
    from driver.quadlet import QuadletDriver
    cfg = load(CONFIG, DEFAULT_CONFIG)
    drv = QuadletDriver(cfg)
    if sys.argv[1:] == ["--self-update"]:
        st = self_update(cfg, effective(load(ALLOW, DEFAULT_ALLOW), cfg.get("root", "/")), drv)
        sys.stderr.write(f"hmc-agent self-update: {st.get('state')} {st.get('detail', '')}\n")
        return
    allowed = set(cfg["peer_uids"]) | {0}
    os.makedirs(os.path.dirname(SOCK), exist_ok=True)
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(SOCK)
    # The directory, not just the socket, is what the hmc pod bind-mounts, so it
    # carries the group too; it outlives agent restarts (RuntimeDirectoryPreserve).
    try:
        import grp
        gid = grp.getgrnam("hmc-agent").gr_gid
        os.chown(os.path.dirname(SOCK), 0, gid)
        os.chmod(os.path.dirname(SOCK), 0o750)
        os.chown(SOCK, 0, gid)
    except KeyError:
        pass
    os.chmod(SOCK, 0o660)
    if os.path.exists("/sys/fs/selinux/enforce"):
        # HMC's pod is container_t: it may write a container_file_t socket, not a var_run_t one.
        # The directory keeps its type (systemd creates it); hmc-install's module allows the
        # connect itself (HMC#37 VM, 2026-10-07).
        try:
            os.setxattr(SOCK, "security.selinux", b"system_u:object_r:container_file_t:s0")
        except OSError as e:
            sys.stderr.write(f"hmc-agent: socket not relabelled for containers: {e}\n")
    s.listen(8)
    sys.stderr.write(f"hmc-agent listening on {SOCK}\n")
    sys.stderr.flush()
    while True:
        conn, _ = s.accept()
        threading.Thread(target=serve, args=(cfg, drv, allowed, conn), daemon=True).start()


REQUEST_MAX = 8 << 20     # one request line; was 1 MiB, raised for files.write's 4 MiB chunks


def serve(cfg, drv, allowed, conn):
    """One connection, in its own thread (handle() takes the locks)."""
    try:
        conn.settimeout(600)
        uid = peer_uid(conn)
        buf = b""
        while not buf.endswith(b"\n") and len(buf) < REQUEST_MAX:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
        if uid not in allowed:
            resp = {"ok": False, "error": "caller not allowed"}
            sys.stderr.write(f"peer={uid} refused: not in peer_uids\n")
        elif buf.strip():
            # Re-read the allowlist on every request: policy_set (or root) rewrites
            # it, and a narrowed list must apply without a restart.
            resp = handle(cfg, effective(load(ALLOW, DEFAULT_ALLOW), cfg.get("root", "/")), drv,
                          json.loads(buf.decode()), uid)
        else:
            return
        conn.sendall((json.dumps(resp) + "\n").encode())
    except Exception as e:
        try:
            conn.sendall((json.dumps({"ok": False, "error": f"agent: {e}"}) + "\n").encode())
        except Exception:
            pass
    finally:
        conn.close()


if __name__ == "__main__":
    main()
