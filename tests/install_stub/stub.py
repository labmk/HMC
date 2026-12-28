#!/usr/bin/env python3
"""Stand-in for every host command hmc-install calls (tests/test_install.py).

Symlinked under each command's name. State (users, active units, the image)
lives under HMC_INSTALL_SYSROOT, so a second run sees what the first one did.
Every call is logged to $STUB_LOG, one line each.
"""
import json
import os
import sys
from pathlib import Path

S = Path(os.environ["HMC_INSTALL_SYSROOT"])
REPO = Path(os.environ["STUB_REPO"])
STATE = S / "stub-state"
STATE.mkdir(exist_ok=True)
name, args = Path(sys.argv[0]).name, sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(" ".join([name, *args]) + "\n")
UIDS = {"hmc": 10144, "hmapps": 10145}
GIDS = {"hmc-agent": 10146, "hmapps": 10145}
DIGEST = "sha256:" + "ab" * 32


def table(f):
    p = S / "etc" / f
    return [l.split(":") for l in p.read_text().splitlines()] if p.exists() else []


def append(f, line):
    p = S / "etc" / f
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as fh:
        fh.write(line + "\n")


def active(unit):
    return (STATE / f"active-{unit}").exists()


if name == "id":
    print(0)
elif name == "getent":
    for row in table("passwd" if args[0] == "passwd" else "group"):
        if row[0] == args[1]:
            print(":".join(row))
            sys.exit(0)
    sys.exit(2)
elif name == "groupadd":
    append("group", f"{args[-1]}:x:{GIDS[args[-1]]}:")
elif name == "useradd":
    u = args[-1]
    gid = GIDS["hmc-agent"] if u == "hmc" else UIDS[u]
    if "--user-group" in args:
        append("group", f"{u}:x:{gid}:")
    append("passwd", f"{u}:x:{UIDS[u]}:{gid}::/var/lib/{u}:/usr/sbin/nologin")
    (S / f"var/lib/{u}").mkdir(parents=True, exist_ok=True)
elif name == "usermod":
    f = "subuid" if args[0] == "--add-subuids" else "subgid"
    lo, hi = map(int, args[1].split("-"))
    append(f, f"{args[2]}:{lo}:{hi - lo + 1}")
elif name == "loginctl":
    p = S / "var/lib/systemd/linger" / args[-1]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()
elif name == "systemctl":
    if args[0] == "is-active":
        sys.exit(0 if active(args[-1]) else 3)
    if args[0] == "restart":
        (STATE / f"active-{args[-1]}").touch()
    if args[0] == "stop":
        (STATE / f"active-{args[-1]}").unlink(missing_ok=True)
elif name == "runuser":
    cmd = args[args.index("--") + 1:]
    cmd = [a for a in cmd if a != "env" and "=" not in a]
    if cmd[:2] == ["systemctl", "--user"]:
        if cmd[2] == "is-active":
            sys.exit(0 if active("user-" + cmd[-1]) else 3)
        if cmd[2] in ("restart", "enable"):
            (STATE / f"active-user-{cmd[-1]}").touch()
            db = S / "srv/hm/data/hmc"     # HMC makes its database within seconds of starting
            if cmd[-1] == "hmc" and db.is_dir():
                (db / "hmc.sqlite").touch()
    elif cmd[:3] == ["podman", "image", "exists"]:
        sys.exit(0 if (STATE / "user-image").exists() else 1)
    elif cmd[:2] == ["podman", "pull"]:
        (STATE / "user-image").touch()
elif name == "podman":
    if args[0] == "version":
        print("5.4.2")
    elif args[:2] == ["image", "exists"]:
        sys.exit(0 if (STATE / "image").exists() else 1)
    elif args[0] == "pull" and os.environ.get("STUB_PRIVATE"):
        sys.exit(125)
    elif args[0] == "pull":
        (STATE / "image").touch()
    elif args[:2] == ["image", "inspect"]:
        print(DIGEST)
    elif args[0] == "create":
        print("c0ffee")
    elif args[0] == "run" and "app.hosttunnel" in args:
        # STUB_CF_REFUSE: what app/hosttunnel.py says when it refuses.
        verb, host = args[args.index("app.hosttunnel") + 1:][:2]
        assert os.environ.get("HMC_CF_TOKEN"), "the token did not reach the container"
        if os.environ.get("STUB_CF_REFUSE"):
            print(os.environ["STUB_CF_REFUSE"], file=sys.stderr)
            sys.exit(1)
        print({"check": f"{host} can be used", "ensure": "tun-1\nconnector-secret"}.get(verb, ""))
    elif args[0] == "cp":
        import shutil
        src, dst = args[1].split(":", 1)[1], Path(args[2])
        if src == "/app/agent":
            shutil.copytree(REPO / "agent", dst, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy(REPO / src.removeprefix("/app/"), dst)
    elif args[0] == "login":
        authfile = Path(args[args.index("--authfile") + 1])
        if "--get-login" in args:
            ok = authfile.exists() and args[-1] in json.loads(authfile.read_text())["auths"]
            sys.exit(0 if ok else 1)
        sys.stdin.read()
        authfile.write_text(json.dumps({"auths": {args[-1]: {"auth": "c3R1Yg=="}}}))
elif name == "openssl":
    if args[:2] == ["rand", "-hex"]:
        n = int((STATE / "rand").read_text()) + 1 if (STATE / "rand").exists() else 1
        (STATE / "rand").write_text(str(n))
        print(f"{n:016x}")
    elif args[:2] == ["rand", "-base64"]:
        print("MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
    elif args[0] == "req":
        Path(args[args.index("-keyout") + 1]).write_text("key\n")
        Path(args[args.index("-out") + 1]).write_text(args[args.index("-subj") + 1] + "\n")
    elif args[0] == "x509":
        ok = Path(args[args.index("-in") + 1]).read_text().strip() == "/CN=" + args[-1]
        print(f"Hostname {args[-1]} does {'' if ok else 'NOT '}match certificate")
        sys.exit(0 if ok else 1)
elif name == "ss":
    # STUB_LISTEN="8144 443": those ports have a listener.
    port = args[-1].rsplit(":", 1)[-1]
    if port in os.environ.get("STUB_LISTEN", "").split():
        print(f"LISTEN 0 4096 127.0.0.1:{port} 0.0.0.0:*")
elif name == "firewall-cmd":
    f = STATE / ("fw-permanent" if "--permanent" in args else "fw-runtime")
    have = f.read_text().split() if f.exists() else []
    op, svc = args[-1].split("=")
    if op == "--query-service":
        sys.exit(0 if svc in have else 1)
    f.write_text(" ".join([x for x in have if x != svc] + ([svc] if op == "--add-service" else [])))
elif name in ("zypper", "dnf", "apt-get"):
    # STUB_INSTALLS="podman": the commands an install brings, beside this one.
    if "install" in args:
        for c in os.environ.get("STUB_INSTALLS", "").split():
            Path(sys.argv[0]).with_name(c).symlink_to(Path(__file__).resolve())
# curl (healthy), anything else: success, no output.
