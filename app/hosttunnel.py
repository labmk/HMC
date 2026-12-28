"""HMC's own name through a Cloudflare tunnel, for hmc-install (docs/operations.md).

    python3 -m app.hosttunnel check  HOST [TUNNEL_ID]   # reads only: the token, the name
    python3 -m app.hosttunnel ensure HOST [TUNNEL_ID]   # prints the tunnel's id, then its connector token
    python3 -m app.hosttunnel wait   HOST TUNNEL_ID     # until Cloudflare calls the tunnel healthy
    python3 -m app.hosttunnel remove HOST               # the DNS record and the tunnel

hmc-install runs this from the image before HMC exists, with the API token in HMC_CF_TOKEN, never
argv. The steps are edge.py's. Here the origin is the host's Traefik, so the one name carries HMC
and every app under it; any other name in the tunnel answers 404.
"""
from __future__ import annotations

import os
import sys

from . import cloudflare, edge

# Dots, which no app name has: an app's tunnel (edge.tunnel_name) is never taken for this one, and
# neither is a tunnel somebody made by hand.
PREFIX = "hmc-install-"
WAIT = 120


def zone(token: str, host: str) -> dict:
    """cloudflare.check for the zone that holds `host`: the longest parent name the token reads."""
    labels = host.split(".")
    res: dict = {"ok": False, "checks": {}}
    for i in range(1, len(labels) - 1):
        res = cloudflare.check(token, ".".join(labels[i:]), get=lambda t, p: edge._api(t, "GET", p))
        if not res["checks"]["active"][0] or res["checks"]["zone"][0]:
            break
    if not res["ok"]:
        raise edge.Step("the Cloudflare token lacks " + (", ".join(cloudflare.missing(res)) or "a zone for " + host)
                        + "".join(f"; {why}" for ok, why in res["checks"].values() if not ok))
    return res


def check(token: str, host: str, known: str = "") -> tuple[dict, str | None]:
    """The zone and this host's tunnel if there is one. Refuses a name that serves something else
    and a tunnel another machine is connected to: taking either over would cut that one off."""
    if not edge.HOST.match(host):
        raise edge.Step(f"{host} is not a public host name")
    z = zone(token, host)
    acc = z["account_id"]
    tid = edge._find_tunnel(token, acc, PREFIX + host)
    recs = edge._ok(*edge._api(token, "GET", f"/zones/{z['zone_id']}/dns_records?name={host}"), "read DNS") or []
    if any(r.get("type") != "CNAME" or r.get("content") != f"{tid}.cfargotunnel.com" for r in recs):
        raise edge.Step(f"{host} already has a DNS record that is not this installer's; choose another "
                        "name, or delete the record if nothing uses it")
    if tid and tid != known:
        t = edge._ok(*edge._api(token, "GET", f"/accounts/{acc}/cfd_tunnel/{tid}"), "read tunnel") or {}
        if t.get("status") in ("healthy", "degraded"):
            raise edge.Step(f"another machine is serving {host} through the tunnel {PREFIX}{host}; stop it first")
    return z, tid


def ensure(token: str, host: str, known: str = "") -> tuple[str, str]:
    """Tunnel, ingress, DNS; each step finds what an earlier run left. (tunnel id, connector token)"""
    z, _ = check(token, host, known)
    acc = z["account_id"]
    tid = edge._create_tunnel(token, acc, PREFIX + host)
    # Traefik's certificate is self-signed and the hop never leaves the host.
    edge._ok(*edge._api(token, "PUT", f"/accounts/{acc}/cfd_tunnel/{tid}/configurations", {"config": {"ingress": [
        {"hostname": host, "service": "https://localhost:443",
         "originRequest": {"originServerName": host, "noTLSVerify": True}},
        {"service": "http_status:404"}]}}), "write ingress")
    connector = edge._connector_token(token, acc, tid)
    edge._create_dns(token, z["zone_id"], host, tid, "hmc-install")
    return tid, connector


def remove(token: str, host: str) -> None:
    z = zone(token, host)
    acc = z["account_id"]
    tid = edge._find_tunnel(token, acc, PREFIX + host)
    if not tid:
        raise edge.Step(f"no tunnel {PREFIX}{host}")
    recs = edge._ok(*edge._api(token, "GET", f"/zones/{z['zone_id']}/dns_records?name={host}"), "read DNS") or []
    for r in recs:
        if r.get("content") == f"{tid}.cfargotunnel.com":
            edge._delete_dns(token, z["zone_id"], r["id"])
    edge._delete_tunnel(token, acc, tid)


def main(argv: list[str]) -> int:
    token = os.environ.get("HMC_CF_TOKEN", "").strip()
    if len(argv) not in (2, 3) or argv[0] not in ("check", "ensure", "wait", "remove") or not token:
        print("usage: HMC_CF_TOKEN=... python3 -m app.hosttunnel check|ensure|wait|remove HOST [TUNNEL_ID]",
              file=sys.stderr)
        return 2
    verb, host, known = argv[0], argv[1], argv[2] if len(argv) == 3 else ""
    try:
        if verb == "check":
            check(token, host, known)
            print(f"the Cloudflare token works and {host} can be used")
        elif verb == "ensure":
            print("\n".join(ensure(token, host, known)))
        elif verb == "wait":
            edge._wait_healthy(token, zone(token, host)["account_id"], known, WAIT)
        else:
            remove(token, host)
            print(f"{host}: DNS record and tunnel removed")
    except edge.Step as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
