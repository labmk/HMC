#!/usr/bin/env python3
"""S6b done check (docs/architecture.md): HMC#50 closes when this exits 0.

- allow.json `rootful` and `host_network` are named lists, not "*". The "*" was the price of
  onboarding without editing allow.json; S6b ends it.
- every rootful unit (/etc/containers/systemd/*.kube) is named on `rootful`.
- every rootless unit (/etc/containers/systemd/users/<uid>/*.kube) is active under its user.

Read-only. Prints one line per finding, then `ok` or the count. The test VM runs it too.
"""
import argparse
import json
import pwd
import subprocess
import sys
from pathlib import Path

UNITS = "etc/containers/systemd"


def user_active(user, unit):
    r = subprocess.run(["systemctl", "--user", "-M", f"{user}@", "is-active", unit],
                       capture_output=True, text=True, timeout=30)
    return r.stdout.strip() == "active"


def uid_user(uid):
    try:
        return pwd.getpwuid(int(uid)).pw_name
    except (KeyError, ValueError):
        return None


def check(root, allow, active=user_active, user_of=uid_user):
    out = []
    for key in ("rootful", "host_network"):
        names = allow.get(key, [])
        if "*" in names:
            out.append(f"allow.json {key} holds \"*\"; name the pods instead")
    units = Path(root) / UNITS
    rootful = allow.get("rootful", [])
    for u in sorted(units.glob("*.kube")):
        if u.stem not in rootful:  # by name: "*" does not count, it is reported above
            out.append(f"rootful {u.stem}: not named on allow.json rootful")
    for d in sorted(p for p in (units / "users").glob("*") if p.is_dir()):
        user = user_of(d.name)
        for u in sorted(d.glob("*.kube")):
            if user is None:
                out.append(f"rootless {u.stem}: uid {d.name} has no user")
            elif not active(user, f"{u.stem}.service"):
                out.append(f"rootless {u.stem}: {user} unit not active")
    return out


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--root", default="/")
    p.add_argument("--allow", default="/etc/hmc-agent/allow.json")
    a = p.parse_args(argv)
    findings = check(a.root, json.loads(Path(a.allow).read_text()))
    for f in findings:
        print(f)
    print("ok" if not findings else f"{len(findings)} finding(s)")
    return 0 if not findings else 1


if __name__ == "__main__":
    sys.exit(main())
