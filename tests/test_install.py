"""install/hmc-install (docs/architecture.md), run against a sysroot.

Every host command it calls is tests/install_stub/stub.py, so this checks the
installer's own logic: what it writes, that a second run changes nothing, that a
dry run changes nothing, and that the secrets key and the registry token never
reach the terminal. That it works on a real host is HMC#37's VM run (Part E).
"""
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "install/hmc-install"
STUBS = ["id", "getent", "groupadd", "useradd", "usermod", "loginctl", "systemctl", "runuser",
         "podman", "openssl", "ss", "curl", "semodule", "restorecon",
         "zypper", "dnf", "apt-get", "firewall-cmd"]
IMAGE = "forge.example/labmk/hmc:v1210"
TOKEN = "tok-never-printed-1234"

pytestmark = pytest.mark.skipif(os.geteuid() != 0, reason="chowns to the stub users' uids")


@pytest.fixture
def host(tmp_path):
    sysroot, bindir = tmp_path / "sys", tmp_path / "bin"
    (sysroot / "etc").mkdir(parents=True)
    (sysroot / "etc/os-release").write_text('ID="opensuse-leap"\nVERSION_ID="16.0"\n'
                                            'PRETTY_NAME="openSUSE Leap 16.0"\n')
    (sysroot / "etc/subuid").write_text("someone:100000:65536\n")
    (sysroot / "etc/subgid").write_text("someone:100000:65536\n")
    bindir.mkdir()
    for s in STUBS:
        (bindir / s).symlink_to(ROOT / "tests/install_stub/stub.py")
    log = tmp_path / "calls.log"

    def run(*args, env=None, umask=-1):
        e = {"PATH": f"{bindir}:{os.environ['PATH']}", "HMC_INSTALL_SYSROOT": str(sysroot),
             "STUB_REPO": str(ROOT), "STUB_LOG": str(log), **(env or {})}
        log.write_text("")
        r = subprocess.run(["bash", str(INSTALLER), *args], env=e, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=60, umask=umask)
        return r, log.read_text().splitlines()

    run.sysroot, run.bindir = sysroot, bindir
    return run


def first(host):
    r, calls = host("--image", IMAGE, "--origin", "https://hmc.lan",
                    env={"HMC_REGISTRY_TOKEN": TOKEN})
    assert r.returncode == 0, r.stderr
    return r, calls


def snapshot(sysroot):
    return {str(p.relative_to(sysroot)): (p.read_bytes(), p.stat().st_mode, p.stat().st_uid)
            for p in sorted(sysroot.rglob("*")) if p.is_file() and "stub-state" not in p.parts}


def changes(out):
    return int(re.search(r"\((\d+) changes\)", out).group(1))


def test_shellcheck_clean():
    sc = shutil.which("shellcheck")
    if not sc:
        pytest.skip("shellcheck not installed")
    r = subprocess.run([sc, str(INSTALLER)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


def test_fresh_install_writes_the_host(host):
    r, calls = first(host)
    S = host.sysroot
    agent = json.loads((S / "etc/hmc-agent/agent.json").read_text())
    assert agent == {"root": "/srv/hm", "peer_uids": [10144], "rootless_user": "hmapps",
                     "traefik_dir": "/srv/hm/cnfg/pods/traefik/dynamic", "upstream": "127.0.0.1",
                     "web_access_defaults": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                                             "127.0.0.1/32", "::1/128", "fc00::/7"]}
    allow = json.loads((S / "etc/hmc-agent/allow.json").read_text())
    assert allow["registries"] == ["forge.example/"] and allow["rootful"] == allow["host_network"] == []
    assert not (S / "etc/hmc-agent/policy.key").exists()
    assert (S / "usr/local/lib/hmc-agent/hmc_agent.py").read_bytes() == (ROOT / "agent/hmc_agent.py").read_bytes()
    assert (S / "usr/local/lib/hmc-agent/VERSION").read_text() == (ROOT / "VERSION").read_text()
    assert (S / "usr/local/lib/hmc-agent/grants.json").read_bytes() == (ROOT / "agent/grants.json").read_bytes()

    kube = (S / "srv/hm/cnfg/apps/kube/hmc.yaml").read_text()
    assert "image: forge.example/labmk/hmc@sha256:" + "ab" * 32 in kube
    assert "hostNetwork" not in kube and "hostIP: 127.0.0.1" in kube
    assert 'value: "https://hmc.lan"' in kube
    # HMC#37, docs/architecture.md: the settings' own defaults are what this rootless pod sees, so the
    # installer seeds none of them, and each default passes its own validator.
    from app import settings
    for key in ("ops.upstream", "net.local_hosts"):
        env, default, check = settings.KEYS[key][:3]
        assert env not in kube and "host.containers.internal" in check(default)
    # HMC#37: every middleware HMC routes apps through exists on the edge and is on the allowlist.
    from app import ops
    allow = json.loads((S / "etc/hmc-agent/allow.json").read_text())
    mws = (S / "srv/hm/cnfg/pods/traefik/dynamic/middlewares.yml").read_text()
    for m in ops.ROUTE_MIDDLEWARES:
        assert m in allow["middlewares"] and f"\n    {m}:\n" in mws
    key = (S / "root/hmc-secrets-key.backup").read_text().strip()
    assert len(base64.b64decode(key)) == 32
    assert f"HMC_SECRETS_KEY: {base64.b64encode(key.encode()).decode()}" in kube
    assert oct((S / "root/hmc-secrets-key.backup").stat().st_mode)[-3:] == "400"
    assert oct((S / "srv/hm/cnfg/apps/kube/hmc.yaml").stat().st_mode)[-3:] == "600"
    assert (S / "srv/hm/cnfg/apps/kube/hmc.yaml").stat().st_uid == 10144
    assert key not in r.stdout + r.stderr and TOKEN not in r.stdout + r.stderr
    assert not any(TOKEN in c for c in calls)            # stdin, never argv

    quadlet = (S / "etc/containers/systemd/users/10144/hmc.kube").read_text()
    assert "UserNS=keep-id:uid=10144,gid=10144" in quadlet
    assert "[Service]\nRestart=on-failure\n" in quadlet     # a start lost at boot is retried
    assert "Host(`hmc.lan`)" in (S / "srv/hm/cnfg/pods/traefik/dynamic/hmc.yml").read_text()
    assert (S / "var/lib/systemd/linger/hmc").exists() and (S / "var/lib/systemd/linger/hmapps").exists()
    assert "hmc:165536:65536\nhmapps:231072:65536" in (S / "etc/subuid").read_text()

    hmc_auth = json.loads((S / "var/lib/hmc/.config/containers/auth.json").read_text())
    assert list(hmc_auth["auths"]) == ["forge.example"]
    apps_auth = S / "var/lib/hmapps/.config/containers/auth.json"   # apps pull rootless as hmapps
    assert json.loads(apps_auth.read_text()) == hmc_auth and oct(apps_auth.stat().st_mode)[-3:] == "600"
    assert apps_auth.stat().st_uid == 10145

    code = re.search(r"setup code: ([0-9a-f-]+)", r.stdout).group(1)
    assert re.fullmatch(r"[0-9a-f]{4}(-[0-9a-f]{4}){3}", code)
    stored = (S / "srv/hm/data/hmc/setup-code").read_text().strip()
    assert stored == hashlib.sha256(code.replace("-", "").encode()).hexdigest()
    # zerobyte's writable host paths: the agent never creates a granted one (HMC#34 drill)
    for d in ("backups", "restore"):
        assert oct((S / "srv/hm/data" / d).stat().st_mode)[-3:] == "700"
    # podman-exporter's socket: the agent never starts a user's unit (docs/architecture.md)
    assert any(c.startswith("runuser -u hmapps") and c.endswith("enable --now podman.socket") for c in calls)
    assert any(c.startswith("systemctl restart hmc-agent") for c in calls)


def test_second_run_changes_nothing(host):
    first(host)
    before = snapshot(host.sysroot)
    r, calls = host()                                    # answers come from /etc/hmc-install.env
    assert r.returncode == 0, r.stderr
    assert changes(r.stdout) == 0
    assert snapshot(host.sysroot) == before
    assert "setup code" not in r.stdout
    assert not [c for c in calls if re.match(r"(systemctl (restart|daemon-reload)|useradd|usermod|"
                                             r"groupadd|loginctl|openssl req|podman pull |podman login (?!--get-login))", c)]


def test_repair_restores_a_drifted_file_and_keeps_the_key(host):
    first(host)
    S = host.sysroot
    key = (S / "root/hmc-secrets-key.backup").read_text()
    (S / "usr/local/lib/hmc-agent/hmc_agent.py").write_text("tampered\n")
    (S / "etc/hmc-agent/allow.json").write_text('{"changed": "by the UI"}\n')
    r, calls = host()
    assert r.returncode == 0, r.stderr
    assert (S / "usr/local/lib/hmc-agent/hmc_agent.py").read_bytes() == (ROOT / "agent/hmc_agent.py").read_bytes()
    assert (S / "etc/hmc-agent/allow.json").read_text() == '{"changed": "by the UI"}\n'
    assert (S / "root/hmc-secrets-key.backup").read_text() == key
    assert "systemctl restart hmc-agent" in calls


def test_a_moved_key_copy_stays_away(host):
    first(host)
    backup, kube = host.sysroot / "root/hmc-secrets-key.backup", host.sysroot / "srv/hm/cnfg/apps/kube/hmc.yaml"
    before = kube.read_text()
    backup.unlink()                                      # the operator moved it to the password manager
    r, _ = host()
    assert r.returncode == 0 and changes(r.stdout) == 0
    assert not backup.exists() and kube.read_text() == before


def test_dry_run_changes_nothing(host):
    first(host)
    (host.sysroot / "usr/local/lib/hmc-agent/hmc_agent.py").write_text("tampered\n")
    before = snapshot(host.sysroot)
    r, calls = host("--dry-run")
    assert r.returncode == 0, r.stderr
    assert snapshot(host.sysroot) == before
    assert "would write" in r.stdout and "hmc_agent.py" in r.stdout
    assert "+ systemctl restart hmc-agent" in r.stdout
    assert "systemctl restart hmc-agent" not in calls


def test_new_setup_code_replaces_the_old_one(host):
    r1, _ = first(host)
    old = (host.sysroot / "srv/hm/data/hmc/setup-code").read_text()
    r2, _ = host("--new-setup-code")
    assert r2.returncode == 0, r2.stderr
    code = re.search(r"setup code: ([0-9a-f-]+)", r2.stdout).group(1)
    new = (host.sysroot / "srv/hm/data/hmc/setup-code").read_text()
    assert new != old and new.strip() == hashlib.sha256(code.replace("-", "").encode()).hexdigest()


def test_refuses_another_os_without_changing_anything(host):
    (host.sysroot / "etc/os-release").write_text('ID="arch"\nPRETTY_NAME="Arch Linux"\n')
    r, calls = host("--image", IMAGE, "--origin", "https://hmc.lan")
    assert r.returncode == 1 and "host is needed" in r.stderr and "Arch Linux" in r.stderr
    assert not [c for c in calls if not c.startswith(("id", "podman version", "ss"))]


@pytest.mark.parametrize("release", [
    'ID=fedora\nVERSION_ID=43\nPRETTY_NAME="Fedora Linux 43"\n',
    'ID="almalinux"\nID_LIKE="rhel centos fedora"\nVERSION_ID="10.0"\nPRETTY_NAME="AlmaLinux 10.0"\n',
    'ID="opensuse-tumbleweed"\nID_LIKE="opensuse suse"\nVERSION_ID="20261101"\n'
    'PRETTY_NAME="openSUSE Tumbleweed"\n',
    'ID=linuxmint\nID_LIKE="ubuntu debian"\nVERSION_ID="23"\nPRETTY_NAME="Linux Mint 23"\n',
])
def test_an_accepted_family_passes_the_gate_and_is_told_what_is_tested(host, release):
    """Operator, 2026-11-16 and 2026-11-19 (HMC#464): the rpm family, Debian and Ubuntu. What is
    present decides (commands, Podman 5); the family only picks the package manager, and a host
    no release is VM-installed on is told."""
    (host.sysroot / "etc/os-release").write_text(release)
    r, calls = first(host)
    assert "releases are test-installed on openSUSE Leap 16, Fedora 45" in r.stdout + r.stderr
    assert any(c.startswith("useradd") for c in calls)


@pytest.mark.parametrize("release", [
    'ID=fedora\nVERSION_ID=45\nPRETTY_NAME="Fedora Linux 45"\n',
    'ID="rocky"\nID_LIKE="rhel centos fedora"\nVERSION_ID="10.1"\nPRETTY_NAME="Rocky Linux 10.1"\n',
    'ID=debian\nVERSION_ID="13"\nPRETTY_NAME="Debian GNU/Linux 13 (trixie)"\n',
    'ID=ubuntu\nID_LIKE=debian\nVERSION_ID="26.04"\nPRETTY_NAME="Ubuntu 26.04 LTS"\n',
])
def test_a_vm_tested_distro_is_not_told_it_is_untested(host, release):
    (host.sysroot / "etc/os-release").write_text(release)
    r, calls = first(host)
    assert "test-installed" not in r.stdout + r.stderr
    assert any(c.startswith("useradd") for c in calls)


def test_leap_16_is_not_told_it_is_untested(host):
    r, _ = first(host)
    assert "test-installed" not in r.stdout + r.stderr


def test_headless_without_answers_stops():
    r = subprocess.run(["bash", str(INSTALLER)], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, env={"PATH": os.environ["PATH"],
                                                      "HMC_INSTALL_SYSROOT": "/nonexistent"})
    assert r.returncode == 1 and "no image: pass --image" in r.stderr


def test_image_ships_the_installer():
    lines = [l.split() for l in (ROOT / "Dockerfile").read_text().splitlines()]
    assert ["COPY", "install/", "./install/"] in lines


def test_user_managers_get_the_cgroup_controllers(host):
    """HMC#37 VM: a default Leap 16 delegates pids only, and HMC's pod (memory and cpu limits)
    failed at runc create."""
    r, calls = first(host)
    conf = (host.sysroot / "etc/systemd/system/user@.service.d/hmc-delegate.conf").read_text()
    assert "Delegate=cpu cpuset io memory pids" in conf
    i = calls.index("systemctl daemon-reload")
    assert i < calls.index("loginctl enable-linger hmc")      # before the managers start
    (host.sysroot / "etc/systemd/system/user@.service.d/hmc-delegate.conf").unlink()
    r, calls = host()                                          # a repair run that adds it
    assert r.returncode == 0, r.stderr
    assert "systemctl restart user@10144.service" in calls and "systemctl restart user@10145.service" in calls


def test_selinux_module_only_where_selinux_is(host):
    r, calls = first(host)
    assert not [c for c in calls if c.startswith(("semodule", "restorecon"))]
    (host.sysroot / "sys/fs/selinux").mkdir(parents=True)
    (host.sysroot / "sys/fs/selinux/enforce").write_text("1")
    r, calls = host()
    assert r.returncode == 0, r.stderr
    cil = (host.sysroot / "usr/local/share/hmc-install/hmc.cil").read_text()
    assert '(filecon "/srv/hm/data(/.*)?" any' in cil and "unix_stream_socket (connectto)" in cil
    assert any(c.startswith("semodule -i") for c in calls) and any(c.startswith("restorecon -R") for c in calls)
    r, calls = host()
    assert changes(r.stdout) == 0 and not [c for c in calls if c.startswith(("semodule", "restorecon"))]


def test_a_run_that_failed_before_the_edge_can_be_repaired(host):
    """HMC#37 VM: HMC was up on 8144, Traefik not yet written; the repair run refused 8144."""
    first(host)
    (host.sysroot / "etc/containers/systemd/hmc-traefik.container").unlink()
    r, _ = host(env={"STUB_LISTEN": "8144"})
    assert r.returncode == 0, r.stderr
    r, _ = host(env={"STUB_LISTEN": "443"})
    assert r.returncode == 0                                   # Traefik's unit is back: ours


def test_a_foreign_listener_is_still_refused(host):
    r, _ = host("--image", IMAGE, "--origin", "https://hmc.lan", env={"HMC_REGISTRY_TOKEN": TOKEN, "STUB_LISTEN": "8144"})
    assert r.returncode != 0 and "port 8144 is in use" in r.stderr


def without(host, *cmds):
    """PATH with everything this machine has except `cmds`, for a host that lacks them."""
    rest = host.bindir.parent / "rest"
    rest.mkdir()
    for d in os.environ["PATH"].split(":"):
        for f in Path(d).iterdir() if Path(d).is_dir() else []:
            if f.name not in cmds and not (rest / f.name).is_symlink():
                (rest / f.name).symlink_to(f)
    for c in cmds:
        (host.bindir / c).unlink()
    return {"PATH": f"{host.bindir}:{rest}", "HMC_REGISTRY_TOKEN": TOKEN}


@pytest.mark.parametrize("release,wanted", [
    (None, "zypper --non-interactive install --no-recommends podman"),
    ('ID=fedora\nVERSION_ID=45\n', "dnf -y install podman"),
    ('ID=debian\nVERSION_ID="13"\n', "apt-get install -y podman passt uidmap dbus-user-session"),
])
def test_a_missing_prerequisite_is_installed(host, release, wanted):
    """HMC#781: a fresh machine needs nothing by hand."""
    if release:
        (host.sysroot / "etc/os-release").write_text(release)
    env = without(host, "podman")
    r, calls = host("--dry-run", "--image", IMAGE, "--origin", "https://hmc.lan", env=env)
    assert r.returncode == 0 and wanted.split(" install ")[1] in r.stdout, r.stderr
    assert not any(" install" in c for c in calls)
    r, calls = host("--image", IMAGE, "--origin", "https://hmc.lan", env={**env, "STUB_INSTALLS": "podman"})
    assert r.returncode == 0, r.stderr
    assert wanted in calls and calls.index(wanted) < next(i for i, c in enumerate(calls) if c.startswith("useradd"))


def test_an_install_that_brings_nothing_stops(host):
    r, calls = host("--image", IMAGE, "--origin", "https://hmc.lan", env=without(host, "podman"))
    assert r.returncode == 1 and "still missing after the install: podman" in r.stderr
    assert not any(c.startswith("useradd") for c in calls)


def test_a_running_firewalld_lets_the_edge_through(host):
    _, calls = first(host)
    assert not any(c.startswith("firewall-cmd") for c in calls)     # not running: left alone
    (host.sysroot / "stub-state/active-firewalld").touch()
    r, calls = host()
    assert r.returncode == 0, r.stderr
    for svc in ("http", "https"):
        assert f"firewall-cmd -q --permanent --add-service={svc}" in calls
        assert f"firewall-cmd -q --add-service={svc}" in calls
    r, _ = host()
    assert changes(r.stdout) == 0


def test_a_public_image_needs_no_token(host):
    r, calls = host("--image", IMAGE, "--origin", "https://hmc.lan")
    assert r.returncode == 0, r.stderr
    assert not any(c.startswith("podman login") and "--get-login" not in c for c in calls)
    assert not (host.sysroot / "var/lib/hmc/.config/containers/auth.json").exists()
    r, _ = host()
    assert r.returncode == 0 and changes(r.stdout) == 0


def test_a_private_image_without_a_token_says_so(host):
    r, _ = host("--image", IMAGE, "--origin", "https://hmc.lan", env={"STUB_PRIVATE": "1"})
    assert r.returncode == 1 and "set HMC_REGISTRY_TOKEN" in r.stderr


def test_a_strict_umask_leaves_hmcs_units_readable(host):
    """HMC#781: under umask 077 hmc could not read its quadlet and the first start failed."""
    r, _ = host("--image", IMAGE, "--origin", "https://hmc.lan", umask=0o077)
    assert r.returncode == 0, r.stderr
    users = host.sysroot / "etc/containers/systemd/users"
    for d in (users, users / "10144"):
        assert d.stat().st_mode & 0o777 == 0o755
        d.chmod(0o700)
    r, _ = host()                                              # a repair run opens them again
    assert r.returncode == 0 and users.stat().st_mode & 0o777 == 0o755


# ------------------------------------------------------------ access cloudflare

CF_TOKEN = "cf-token-never-printed-5678"
CF_ARGS = ("--image", IMAGE, "--origin", "https://demo.example.org", "--access", "cloudflare")


def test_cloudflare_makes_the_tunnel_and_closes_this_network(host):
    first(host)                                                # local, with the edge ports open
    (host.sysroot / "stub-state/active-firewalld").touch()
    host()
    r, calls = host(*CF_ARGS, env={"HMC_CF_TOKEN": CF_TOKEN})
    assert r.returncode == 0, r.stderr
    S = host.sysroot
    env = S / "etc/hmc-cloudflared.env"
    assert env.read_text().endswith("# host=demo.example.org\n# tunnel=tun-1\nTUNNEL_TOKEN=connector-secret\n")
    assert env.stat().st_mode & 0o777 == 0o600
    assert "systemctl restart hmc-cloudflared" in calls
    assert (S / "stub-state/fw-permanent").read_text() == (S / "stub-state/fw-runtime").read_text() == ""
    # the new origin has its own certificate and route
    assert "demo.example.org" in (S / "srv/hm/cnfg/pods/traefik/certs/origin.crt").read_text()
    assert "Host(`demo.example.org`)" in (S / "srv/hm/cnfg/pods/traefik/dynamic/hmc.yml").read_text()
    # neither token is printed, on a command line, or (the API token) kept
    for secret in (CF_TOKEN, "connector-secret"):
        assert secret not in r.stdout + r.stderr and not any(secret in c for c in calls)
    assert not any(CF_TOKEN.encode() in p.read_bytes() for p in S.rglob("*") if p.is_file())
    # a repair run needs no API token and asks Cloudflare nothing
    r, calls = host()
    assert r.returncode == 0 and changes(r.stdout) == 0, r.stdout + r.stderr
    assert not any("hosttunnel" in c for c in calls)


def test_back_to_local_stops_the_tunnel(host):
    assert host(*CF_ARGS, env={"HMC_CF_TOKEN": CF_TOKEN})[0].returncode == 0
    r, calls = host("--access", "local")
    assert r.returncode == 0, r.stderr
    assert "systemctl stop hmc-cloudflared" in calls and "still at Cloudflare" in r.stdout
    assert not (host.sysroot / "etc/hmc-cloudflared.env").exists()
    assert not (host.sysroot / "etc/containers/systemd/hmc-cloudflared.container").exists()


def test_cloudflare_refusals_change_nothing(host):
    r, _ = host(*CF_ARGS)
    assert r.returncode == 1 and "HMC_CF_TOKEN" in r.stderr
    first(host)
    before = snapshot(host.sysroot)
    r, _ = host(*CF_ARGS, env={"HMC_CF_TOKEN": CF_TOKEN, "STUB_CF_REFUSE": "the name is taken"})
    assert r.returncode == 1 and "Cloudflare: the name is taken" in r.stderr
    r, _ = host(*CF_ARGS, "--dry-run", env={"HMC_CF_TOKEN": CF_TOKEN})
    assert r.returncode == 0 and "would make or check the tunnel" in r.stdout
    assert snapshot(host.sysroot) == before


# --- a demo (docs/operations.md, Demo) ---------------------------------------------------

def demo_first(host):
    r, calls = host("--image", IMAGE, "--origin", "https://hmc.lan", "--demo", env={"HMC_REGISTRY_TOKEN": TOKEN})
    assert r.returncode == 0, r.stderr
    return r, calls


def test_a_demo_gets_its_reset_and_stays_one(host):
    S = host.sysroot
    (S / "etc/localtime").symlink_to("../usr/share/zoneinfo/Europe/Berlin")
    r, calls = demo_first(host)
    assert "DEMO=1\n" in (S / "etc/hmc-install.env").read_text()
    kube = (S / "srv/hm/cnfg/apps/kube/hmc.yaml").read_text()
    assert '{ name: HMC_DEMO, value: "1" }' in kube and '{ name: HMC_DEMO_TZ, value: "Europe/Berlin" }' in kube
    assert (S / "usr/local/sbin/hmc-demo-reset").read_bytes() == (ROOT / "install/hmc-demo-reset").read_bytes()
    assert any("enable" in c and "hmc-demo-reset.timer" in c for c in calls)
    before = snapshot(S)
    r, _ = host()                              # a repair run without the flag
    assert r.returncode == 0, r.stderr
    assert changes(r.stdout) == 0 and snapshot(S) == before and "this host is a demo" in r.stdout


def test_a_demo_moves_to_another_version_from_its_kept_state(host, tmp_path):
    demo_first(host)
    (host.sysroot / "srv/hm/demo/baseline").mkdir()
    tool = f'#!/bin/sh\necho "$1 with %s" >> {host.sysroot}/demo.log\n'
    (host.sysroot / "usr/local/sbin/hmc-demo-reset").write_text(tool % "old")
    image = tmp_path / "image"                 # what the new version's image holds
    (image / "install").mkdir(parents=True)
    for n in ("agent", "VERSION"):
        (image / n).symlink_to(ROOT / n)
    (image / "install/hmc-demo-reset").write_text(tool % "new")
    r, _ = host("--image", IMAGE.replace("v1210", "v1211"), env={"STUB_REPO": str(image)})
    assert r.returncode == 0, r.stderr
    assert (host.sysroot / "demo.log").read_text() == "reset with old\nkeep with new\n"


def test_production_does_not_become_a_demo(host):
    first(host)
    before = snapshot(host.sysroot)
    r, _ = host("--demo")
    assert r.returncode != 0 and "already installed here as production" in r.stderr
    assert snapshot(host.sysroot) == before
    assert "HMC_DEMO" not in (host.sysroot / "srv/hm/cnfg/apps/kube/hmc.yaml").read_text()
    assert not (host.sysroot / "etc/systemd/system/hmc-demo-reset.timer").exists()
