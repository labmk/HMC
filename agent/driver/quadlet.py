"""Podman quadlet driver: rootful units in /etc/containers/systemd, rootless
ones in /etc/containers/systemd/users/<D1 uid>, driven by systemctl."""
import json
import os
import pwd
import re
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from . import registry

ROOTFUL_DIR = Path("/etc/containers/systemd")
ROOTLESS_BASE = ROOTFUL_DIR / "users"
TIMEOUT = 300
OS_UPDATES_TIMEOUT = 180   # zypper refreshes its repositories first; hmctl gave it the same
AGENT_SESSIONS_TIMEOUT = 120   # hmagents waits 8 s on a Claude start, up to 90 s on hmcodex
IMAGE_TIMEOUT = 1800        # a pull or save | load of a large image outlasts an ordinary call
RECOVER_WAIT = 90           # a failed restart: how long systemd's own retry (RestartSec=10) gets
RECOVER_POLL = 5
# podman's words for why a pod did not come back, and what they mean to the person reading them
REASONS = (("did not die within timeout", "its old container did not stop, not even on SIGKILL "
            "(a process stuck on a hung mount)"),
           ("is in use: pod already exists", "its old pod was still there when the new one started"))
SUBUID = Path("/etc/subuid")
LINGER = Path("/var/lib/systemd/linger")
PORT_START = Path("/proc/sys/net/ipv4/ip_unprivileged_port_start")
AUTHFILE = Path("/etc/containers/auth.json")    # hmc-install's; not a podman default path


class Failed(RuntimeError):
    pass


class QuadletDriver:
    Failed = Failed

    def __init__(self, cfg):
        self.user = cfg["rootless_user"]

    # -- identity
    def _pw(self):
        try:
            return pwd.getpwnam(self.user)
        except KeyError:
            raise Failed(f"rootless user {self.user} does not exist (installer step)")

    def _user_dir(self):
        # Quadlet's root-owned search path for one user's units, not the user's
        # ~/.config: root writing into a directory the user owns follows any
        # symlink the user planted there (podman 4.4+).
        return ROOTLESS_BASE / str(self._pw().pw_uid)

    def unit_paths(self, app):
        paths = [ROOTFUL_DIR / f"{app}.kube"]
        try:
            paths.append(self._user_dir() / f"{app}.kube")
        except Failed:
            pass
        return paths

    def host_uid(self, container_uid, rootful):
        """The host uid a container uid lands on. Rootless: uid 0 is the user
        itself and uid n is subuid_start + n - 1 (podman's default mapping)."""
        if rootful:
            return container_uid
        pw = self._pw()
        if container_uid == 0:
            return pw.pw_uid
        for line in SUBUID.read_text().splitlines():
            name, start, count = line.split(":")
            if name in (self.user, str(pw.pw_uid)) and container_uid <= int(count):
                return int(start) + container_uid - 1
        raise Failed(f"no subuid range for {self.user}")

    def foreign_owner(self, uid, rootful):
        """Whether a data folder owned by `uid` belongs to someone other than this store.
        Rootless: anything but root, the user and its subuid range. Rootful apps may run as
        any uid and a container may chown its own folders, so nothing is foreign there."""
        if rootful or uid == 0:
            return False
        pw = self._pw()
        if uid == pw.pw_uid:
            return False
        for line in SUBUID.read_text().splitlines():
            name, start, count = line.split(":")
            if name in (self.user, str(pw.pw_uid)) and int(start) <= uid < int(start) + int(count):
                return False
        return True

    # -- running things
    def _run(self, cmd, rootful, stdin=None, secret=False, timeout=TIMEOUT):
        if not rootful:
            pw = self._pw()
            cmd = ["runuser", "-u", self.user, "--", "env",
                   f"XDG_RUNTIME_DIR=/run/user/{pw.pw_uid}"] + cmd
        r = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            # A secret's stdout is its value: a failure reports stderr only (rules §9).
            out = r.stderr if secret else (r.stderr or r.stdout)
            raise Failed(f"{' '.join(cmd[-3:])}: {out.strip()[-300:]}")
        return r.stdout

    def _systemctl(self, rootful, *args):
        if rootful:
            return self._run(["systemctl", *args], True)
        return self._run(["systemctl", "--user", *args], False)

    def install_unit(self, app, rootful, text):
        d = ROOTFUL_DIR if rootful else self._user_dir()
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{app}.kube").write_text(text)
        self._systemctl(rootful, "daemon-reload")

    def remove_unit(self, app, rootful):
        """Stop (quadlet's stop is `kube down`), then drop the unit file."""
        try:
            self._systemctl(rootful, "stop", f"{app}.service")
        except Failed:
            pass                    # already stopped or never started
        d = ROOTFUL_DIR if rootful else self._user_dir()
        (d / f"{app}.kube").unlink(missing_ok=True)
        self._systemctl(rootful, "daemon-reload")

    def remove_secret(self, app, rootful, name):
        try:
            self._run(["podman", "secret", "rm", name], rootful)
        except Failed:
            pass                    # podman may already have dropped it at kube down

    def restart(self, app, rootful):
        """A failed restart is not yet a failure: the unit's Restart=on-failure (UNIT_SERVICE) tries
        again 10 s later, and a pod whose old container was slow to die (zerobyte on a stale CIFS
        mount) comes up on that second try. Only a unit still down after RECOVER_WAIT fails, with
        the reason podman logged instead of systemctl's "see journalctl"."""
        since = int(time.time())
        try:
            self._systemctl(rootful, "restart", f"{app}.service")
        except Failed as e:
            if not self._recovered(app, rootful):
                raise Failed(f"{app} did not start again: {self._why(app, rootful, since) or e}") from None

    def _recovered(self, app, rootful):
        end = time.monotonic() + RECOVER_WAIT
        while True:
            try:
                out = self._systemctl(rootful, "show", f"{app}.service", "-p", "ActiveState")
            except Failed:
                out = ""
            if out.strip() == "ActiveState=active":
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(RECOVER_POLL)

    def _why(self, app, rootful, since):
        """podman's own error lines for the unit since `since`, the most telling first, in words."""
        unit = [f"--unit={app}.service"] if rootful else [f"_SYSTEMD_USER_UNIT={app}.service"]
        try:
            out = self._run(["journalctl", *unit, f"--since=@{since}", "-o", "cat", "--no-pager"], True, timeout=10)
        except (Failed, subprocess.TimeoutExpired):
            return ""
        lines = [ln.strip() for ln in out.splitlines()]
        for needle, words in REASONS:
            if any(needle in ln for ln in lines):
                return words
        errs = [ln.split("Error:", 1)[1].strip() for ln in lines if "Error:" in ln and "%!" not in ln]
        return errs[-1][:200] if errs else ""

    def stop(self, app, rootful):
        self._systemctl(rootful, "stop", f"{app}.service")

    def status(self, app, rootful, metrics=False, user=None):
        def run(cmd, rootful):
            return self._run_as(user,cmd,timeout=10) if user else self._run(cmd,rootful,timeout=10 if metrics else TIMEOUT)
        try:
            args = ['show',f'{app}.service','-p','ActiveState,SubState,ActiveEnterTimestamp']
            out = run(['systemctl','--user',*args],False) if user else self._systemctl(rootful,*args)
        except Failed as e:
            return {"unit": "unknown", "detail": str(e)}
        kv = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        st = {"unit": kv.get("ActiveState", "unknown"), "sub": kv.get("SubState"),
              "since": kv.get("ActiveEnterTimestamp") or None}
        try:
            info = json.loads(run(["podman", "pod", "inspect", app], rootful))
            st["pod"] = (info[0] if isinstance(info, list) else info).get("State")
        except (Failed, ValueError):
            st["pod"] = None
        # Every container's image, not "<app>-<app>": a hand-written manifest
        # names its containers freely, and status must read those too.
        try:
            out = run(["podman", "ps", "-a", "--filter", f"pod={app}",
                             "--format", "{{.Names}} {{.Image}} {{.State}} {{.Restarts}}"], rootful)
            # Restarts is what tells a crash loop from a running pod: under
            # restartPolicy Always a container that exits at once reads
            # "running" on every sample (measured 2026-10-03), only the count moves.
            st["containers"] = []
            for line in out.splitlines():
                f = line.split()
                if len(f) < 3 or f[0].endswith("-infra"):
                    continue
                c = dict(zip(("name", "image", "state"), f))
                if len(f) > 3 and f[3].isdigit():
                    c["restarts"] = int(f[3])
                try:
                    if not metrics:
                        st['containers'].append(c)
                        continue
                    identity = json.loads(run(['podman', 'inspect', '--format',
                        '[{{json .Id}},{{json .State.StartedAt}},{{json .State.OOMKilled}}]', f[0]], rootful))
                    if len(identity)==3 and all(isinstance(x,str) for x in identity[:2]) and type(identity[2]) is bool:
                        c['id'], c['started'], c['oom'] = identity
                    memory = run(['podman', 'stats', '--no-stream', '--format', '{{.MemUsageBytes}}', f[0]], rootful)
                    match = re.match(r'\s*([0-9.]+)\s*(B|KiB|MiB|GiB|TiB)?', memory)
                    if match:
                        c['memory'] = int(float(match[1]) * 1024 ** ('B','KiB','MiB','GiB','TiB').index(match[2] or 'B'))
                except (Failed, ValueError):
                    pass
                st["containers"].append(c)
        except Failed:
            st["containers"] = []
        return st

    def kernel_oom(self, since):
        """The kernel's OOM-kill lines since `since` (unix seconds): [(epoch seconds, message)].
        journalctl exits 1 when --grep matched nothing, which is the usual answer."""
        r = subprocess.run(["journalctl", "-k", "--no-pager", "-o", "json", "--since", f"@{int(since)}",
                            "--grep", "oom-kill:constraint|Killed process"],
                           capture_output=True, text=True, timeout=TIMEOUT, cwd="/")
        if r.returncode not in (0, 1):
            raise Failed(f"journalctl -k: {(r.stderr or r.stdout).strip()[-300:]}")
        out = []
        for line in r.stdout.splitlines():
            try:
                e = json.loads(line)
                out.append((int(e["__REALTIME_TIMESTAMP"]) / 1e6, str(e["MESSAGE"])))
            except (ValueError, KeyError, TypeError):
                continue
        return out

    def container_names(self, uid):
        """{full container id: (name, pod, unit)} in one store: rootful for uid None, else that user's.
        `unit` is the systemd unit that runs it, "" for a container somebody started by hand."""
        cmd = ["podman", "ps", "-a", "--no-trunc", "--format",
               '{{.ID}}|{{.Names}}|{{.PodName}}|{{index .Labels "PODMAN_SYSTEMD_UNIT"}}']
        if uid is None:
            text = self._run(cmd, True)
        else:
            try:
                text = self._run_as(pwd.getpwuid(uid).pw_name, cmd)
            except KeyError:
                return {}
        names = {}
        for line in text.splitlines():
            f = [x.strip() for x in line.split("|")]
            if len(f) == 4 and f[1]:
                names[f[0]] = (f[1], f[2], f[3])
        return names

    def container_journal(self, cid):
        """(name, pod, unit) of a container the store no longer has, from podman's journald events:
        an update replaces the container a kill named, so the store's lookup comes back empty
        for every kill before the last deploy. Pod is the `app` label HMC's manifests carry."""
        r = subprocess.run(["journalctl", "--no-pager", "-o", "json", "-n", "1", f"PODMAN_ID={cid}"],
                           capture_output=True, text=True, timeout=TIMEOUT, cwd="/")
        for line in r.stdout.splitlines():
            try:
                e = json.loads(line)
                labels = json.loads(e.get("PODMAN_LABELS") or "{}")
                return e["PODMAN_NAME"], labels.get("app") or "", labels.get("PODMAN_SYSTEMD_UNIT") or ""
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
        return None

    def web_access_health(self):
        rootful = Path(self.unit_paths('traefik')[0]).exists()
        name = self._container('traefik', rootful)
        try:
            self._run(['podman', 'healthcheck', 'run', name], rootful, timeout=30)
            return True
        except Failed:
            return False

    def pull(self, image, rootful):
        # ollama (about 3 GB) outlasted TIMEOUT on move's rootless pull (ai, op 28).
        out = self._run(["podman", "pull", "-q", image], rootful, timeout=IMAGE_TIMEOUT)
        return out.strip().splitlines()[-1] if out.strip() else None

    def image_tags(self, repo, rootful):
        """Local tags of one repository, newest first (the store's own order)."""
        out = self._run(["podman", "images", "--sort", "created",
                         "--filter", f"reference={repo}", "--format", "{{.Tag}}"], rootful)
        return [t for t in out.split() if t != "<none>"]

    def _container(self, app, rootful):
        """The pod's first non-infra container. Part A named it <app>, Part B
        names it `app`; asking podman covers both and a hand-written pod."""
        out = self._run(["podman", "ps", "-a", "--filter", f"pod={app}",
                         "--format", "{{.Names}}"], rootful)
        names = [n for n in out.split() if not n.endswith("-infra")]
        return names[0] if names else f"{app}-app"

    def logs(self, app, rootful, lines):
        name = self._container(app, rootful)
        # journald first: `podman logs --tail` on the journald driver walks the whole journal
        # (Resilio 14 s, past the page's deadline, HMC#62 part 5); journalctl reads from the
        # end in milliseconds. No entry means another log driver, so podman answers.
        uid = 0 if rootful else self._pw().pw_uid
        j = subprocess.run(["journalctl", "--no-pager", "-o", "cat", "-n", str(lines),
                            f"CONTAINER_NAME={name}", f"_UID={uid}"],
                           capture_output=True, timeout=30)
        if j.returncode == 0 and j.stdout.strip():
            return j.stdout.decode(errors="replace")
        r = subprocess.run((["runuser", "-u", self.user, "--", "env",
                             f"XDG_RUNTIME_DIR=/run/user/{self._pw().pw_uid}"]
                            if not rootful else [])
                           + ["podman", "logs", "--tail", str(lines), name],
                           capture_output=True, timeout=60)
        # an app's output is not ours to vouch for: one bad byte failed the whole read
        out, err = r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace")
        if r.returncode != 0:
            raise Failed(f"logs: {err.strip()[-300:]}")
        return out + err                    # podman replays the container's stderr here

    def run_once(self, args, rootful, stdin, timeout):
        """S7a D5a: `podman run --rm -i` with the args the agent built. The exit code,
        stdout and stderr come back unjudged: a script's refusal is its answer, not a
        failure of the agent. podman's own --timeout stops the container; ours stops
        the client a little later in case podman does not."""
        cmd = (["runuser", "-u", self.user, "--", "env",
                f"XDG_RUNTIME_DIR=/run/user/{self._pw().pw_uid}"] if not rootful else [])
        cmd += ["podman", "run", "--rm", "-i", "--timeout", str(timeout)] + args
        try:
            r = subprocess.run(cmd, input=stdin, capture_output=True, text=True,
                               timeout=timeout + 30)
        except subprocess.TimeoutExpired:
            raise Failed(f"run: no answer in {timeout} s")
        return r.returncode, r.stdout, r.stderr

    def put_secret(self, app, rootful, name, values):
        """A kube Secret held by podman, referenced by envFrom. The values reach
        podman on stdin and never touch a file the agent writes."""
        doc = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name},
               "stringData": values}
        self._run(["podman", "secret", "create", "--replace", name, "-"], rootful,
                  stdin=json.dumps(doc))

    def get_secret(self, app, rootful, name):
        """The values put_secret wrote, or None when podman holds no such secret (HMC#72).
        Only for secret.set (the other names are carried over) and secret.reveal; a parse
        failure names the secret, never its content."""
        try:
            out = self._run(["podman", "secret", "inspect", "--showsecret", name], rootful, secret=True)
        except Failed:
            return None
        try:
            values = json.loads(json.loads(out)[0]["SecretData"])["stringData"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise Failed(f"{name}: not a secret the agent wrote") from None
        if not isinstance(values, dict):
            raise Failed(f"{name}: not a secret the agent wrote")
        return values

    def secret_updated(self, app, rootful, name):
        """When podman last wrote the secret (RFC 3339), or None; no value is read."""
        try:
            out = self._run(["podman", "secret", "inspect", "--format", "{{.UpdatedAt}}", name], rootful)
        except Failed:
            return None
        return out.strip() or None

    # -- move (s6b Part B): host facts, each its own method so the fake can set it
    def unprivileged_port_start(self):
        return int(PORT_START.read_text())

    def has_subuid(self):
        pw = self._pw()
        try:
            lines = SUBUID.read_text().splitlines()
        except OSError:
            return False
        for line in lines:
            f = line.split(":")
            if len(f) == 3 and f[0] in (self.user, str(pw.pw_uid)) and int(f[2]) > 0:
                return True
        return False

    def has_linger(self):
        self._pw()
        return (LINGER / self.user).exists()

    def rootless_free_bytes(self):
        """Free space where the rootless store lives (or will): the nearest existing
        parent of the user's graph root."""
        p = Path(self._pw().pw_dir) / ".local/share/containers/storage"
        while not p.exists() and p != p.parent:
            p = p.parent
        return shutil.disk_usage(p).free

    def image_size(self, image):
        """Bytes of an image in root's store, where a rootful app's image is."""
        return int(self._run(["podman", "image", "inspect", "--format", "{{.Size}}", image],
                             True).strip())

    def copy_image(self, image):
        """root's store -> hmapps's store. A localhost/ image exists only in root's
        store, so it travels as a save piped into a load; a registry image is pulled
        by the rootless user, who then holds its own verified copy."""
        if not image.startswith("localhost/"):
            self.pull(image, False)
            return
        pw = self._pw()
        with tempfile.TemporaryFile() as serr:
            save = subprocess.Popen(["podman", "save", image], stdout=subprocess.PIPE, stderr=serr)
            load = subprocess.Popen(["runuser", "-u", self.user, "--", "env",
                                     f"XDG_RUNTIME_DIR=/run/user/{pw.pw_uid}", "podman", "load"],
                                    stdin=save.stdout, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
            save.stdout.close()         # load must see EOF when save ends
            try:
                _, lerr = load.communicate(timeout=IMAGE_TIMEOUT)
                save.wait(timeout=60)
            except subprocess.TimeoutExpired:
                load.kill()
                save.kill()
                raise Failed(f"copy_image {image}: timed out")
            if save.returncode != 0 or load.returncode != 0:
                serr.seek(0)
                raise Failed(f"copy_image {image}: "
                             f"{(lerr or serr.read().decode(errors='replace')).strip()[-300:]}")

    def remove_image(self, image, rootful):
        try:
            self._run(["podman", "rmi", image], rootful)
        except Failed:
            pass                    # in use by another app, or already gone

    # -- space (HMC#338): the store, the journal and the data directories, each its own method
    # so the fake can set it. Classification is the agent's; these only read and remove.
    def space_images(self, rootful):
        """One store's top-level images: id, tag refs (digest refs and <none> are not tags),
        created (epoch), size and whether a container, running or stopped, uses it."""
        imgs = json.loads(self._run(["podman", "image", "ls", "--format", "json"], rootful) or "[]") or []
        used = {c.get("ImageID") for c in
                json.loads(self._run(["podman", "ps", "-a", "--format", "json"], rootful) or "[]") or []}
        out = []
        for i in imgs:
            names = list(i.get("Names") or []) + list(i.get("RepoTags") or [])
            tags = sorted({n for n in names if "@" not in n and not n.endswith(":<none>")})
            out.append({"id": i["Id"], "tags": tags, "digests": sorted(set(i.get("RepoDigests") or [])),
                        "created": int(i.get("Created") or 0),
                        "size": int(i.get("Size") or 0),
                        "in_use": bool(i.get("Containers")) or i["Id"] in used})
        return out

    def unit_images(self):
        """Every image a quadlet unit on this host names (rootful and every user's), the hand
        units in hm/kube included: a pod stopped for a restart has no container for a moment,
        and its image must not look unused then."""
        out = set()
        for f in ROOTFUL_DIR.rglob("*"):
            try:
                if f.suffix == ".kube":
                    for line in f.read_text().splitlines():
                        if line.startswith("Yaml="):
                            text = Path(line[5:].strip()).read_text()
                            out.update(re.findall(r"^\s*-?\s*image:\s*[\"']?([^\"'\s]+)", text, re.M))
                elif f.suffix == ".container":
                    out.update(re.findall(r"^Image=\s*(\S+)", f.read_text(), re.M))
            except OSError:
                continue
        return out

    def store_df(self, rootful):
        """The Images row of `podman system df`: it counts a shared layer once, which the sum of
        the images' own sizes does not."""
        rows = json.loads(self._run(["podman", "system", "df", "--format", "json"], rootful) or "[]")
        row = next((r for r in rows if r.get("Type") == "Images"), {})
        return {"total": int(row.get("TotalCount") or 0), "size": int(row.get("RawSize") or 0),
                "reclaimable": int(row.get("RawReclaimable") or 0)}

    def space_volumes(self, rootful):
        out = json.loads(self._run(["podman", "volume", "ls", "--format", "json"], rootful) or "[]") or []
        return [{"name": v["Name"], "path": v["Mountpoint"], "in_use": bool(v.get("MountCount"))}
                for v in out]

    def space_containers(self, rootful):
        """Every container of one store (running or not): id, state, the pod it belongs to,
        whether a systemd unit made it, whether it is a pod's infra container, and the bytes of
        its writable layer."""
        out = []
        for c in json.loads(self._run(["podman", "ps", "-a", "--size", "--format", "json"], rootful) or "[]") or []:
            size = c.get("Size")
            out.append({"id": c["Id"], "state": str(c.get("State") or "").lower(),
                        "pod": c.get("PodName") or "", "infra": bool(c.get("IsInfra")),
                        "unit": bool((c.get("Labels") or {}).get("PODMAN_SYSTEMD_UNIT")),
                        "size": int(size.get("rwSize") or 0) if isinstance(size, dict) else 0})
        return out

    def rm_container(self, cid, rootful):
        """`podman rm` without --force: 'removed', or 'in_use' when it is running (or a pod's
        other containers need it). Anything else is a failure."""
        try:
            self._run(["podman", "rm", cid], rootful)
        except Failed as e:
            if re.search(r"running|paused|in use|depend", str(e)):
                return "in_use"
            raise
        return "removed"

    def rmi(self, ref, rootful):
        """`podman rmi` without --force: 'removed', or 'in_use' when podman refuses because a
        container holds the image or another image is built on it. An image already gone is
        'removed': a tag removed with an untagged parent, or a second name of one image id, made
        homesrv's first real cleanup report 8 of 439 as failed (2026-11-03) when nothing was wrong.
        Anything else is a failure."""
        try:
            self._run(["podman", "rmi", ref], rootful, timeout=IMAGE_TIMEOUT)
        except Failed as e:
            if re.search(r"image is in use|image used by|dependent child", str(e)):
                return "in_use"
            if re.search(r"image not known|no such image", str(e), re.I):
                return "removed"
            raise
        return "removed"

    def dir_bytes(self, path, timeout):
        """`du -sx` bytes of a directory, or None when it does not finish in `timeout` seconds.
        An unreadable corner still prints the total (du exits 1), so the output is read first."""
        try:
            r = subprocess.run(["du", "-sx", "--block-size=1", "--", str(path)],
                               capture_output=True, text=True, timeout=max(1, timeout))
        except subprocess.TimeoutExpired:
            return None
        head = r.stdout.split()
        return int(head[0]) if head and head[0].isdigit() else None

    def journal_usage(self):
        """Bytes journald holds (archived and active), or None when it cannot be read."""
        try:
            out = self._run(["journalctl", "--disk-usage"], True)
        except Failed:
            return None
        m = re.search(r"take up ([0-9.]+)([BKMGT]?)", out)
        if not m:
            return None
        return int(float(m.group(1)) * 1024 ** "BKMGT".index(m.group(2) or "B"))

    def journal_vacuum(self, size):
        self._run(["journalctl", f"--vacuum-size={size}"], True)

    def copy_secret(self, app, name):
        """A podman secret from root's store into hmapps's. The value goes from one
        podman to the other through this process's memory, never a file and never a log."""
        data = self._run(["podman", "secret", "inspect", "--showsecret",
                          "--format", "{{.SecretData}}", name], True, secret=True)
        self._run(["podman", "secret", "create", "--replace", name, "-"], False,
                  stdin=data.rstrip("\n"), secret=True)

    def owners(self, path):
        """The distinct (uid, gid) pairs that own anything under path, path included."""
        out = self._run(["find", str(path), "-xdev", "-printf", "%U:%G\\n"], True)
        return {tuple(int(x) for x in line.split(":")) for line in out.split()}

    def acl_paths(self, path):
        """Paths under path whose ACL names a user or group: `getfacl -s` skips the
        files whose ACL is only the mode bits."""
        out = self._run(["getfacl", "-R", "-s", "-p", "-n", "--", str(path)], True)
        return [line[len("# file: "):] for line in out.splitlines() if line.startswith("# file: ")]

    def chown(self, path, from_uid, to_uid):
        """Only what `from` owns moves: a file the app did not own (root's, a
        restore's) is left, so a later chown back changes exactly what this did."""
        self._run(["chown", "-R", f"--from={from_uid}:{from_uid}",
                   f"{to_uid}:{to_uid}", "--", str(path)], True)

    # -- HMC's own update (S8 Part D). HMC runs under its own user (cfg hmc_user), not the
    # apps' rootless user, so these take the user rather than using self.user.
    def _run_as(self, user, cmd, timeout=TIMEOUT):
        try:
            uid = pwd.getpwnam(user).pw_uid
        except KeyError:
            raise Failed(f"user {user} does not exist")
        home = pwd.getpwnam(user).pw_dir
        return self._exec(["runuser", "-u", user, "--", "env", f"XDG_RUNTIME_DIR=/run/user/{uid}",
                           f"HOME={home}"] + cmd, timeout)

    def _exec(self, cmd, timeout=TIMEOUT):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd="/")
        if r.returncode != 0:
            raise Failed(f"{' '.join(cmd[-3:])}: {(r.stderr or r.stdout).strip()[-300:]}")
        return r.stdout

    def remote_tags(self, user, repo):
        """The registry's tags, with that user's pull credentials (the installer gave hmc
        exactly the registry's entry)."""
        # 5000: Docker Hub lists grafana/grafana with 2045 tags, in name order (2026-10-30)
        out = self._run_as(user, ["podman", "search", "--list-tags", "--limit", "5000",
                                  "--format", "{{.Tag}}", repo], timeout=60)
        return out.split()

    def pull_as(self, user, image):
        self._run_as(user, ["podman", "pull", "-q", image], timeout=IMAGE_TIMEOUT)
        return self._run_as(user, ["podman", "image", "inspect", "--format", "{{.Digest}}", image]).strip()

    def image_labels(self, user, image):
        """(digest, labels) from the registry with that user's login, nothing pulled; from the
        user's image store when the registry does not answer."""
        try:
            auths = json.loads((Path(pwd.getpwnam(user).pw_dir) / ".config/containers/auth.json").read_text())
        except (KeyError, OSError, ValueError):
            auths = {}
        try:
            return registry.labels(image, registry.login_of(auths, image.partition("/")[0]))
        except registry.UnsupportedPlatform as why:
            raise Failed(str(why)) from None
        except registry.Error as why:
            try:
                out = self._run_as(user, ["podman", "image", "inspect", "--format",
                                          "{{.Digest}} {{json .Labels}}", image])
            except Failed:
                raise Failed(str(why)) from None
        digest, _, raw = out.strip().partition(" ")
        return digest, json.loads(raw or "null") or {}

    def extract_agent(self, image, stage):
        """Root's own pull of the same tag, then /app/agent and /app/VERSION copied out, as
        hmc-install does; IMAGE records the digest root resolved."""
        auth = ["--authfile", str(AUTHFILE)] if AUTHFILE.exists() else []
        self._exec(["podman", "pull", "-q", *auth, image], IMAGE_TIMEOUT)
        digest = self._exec(["podman", "image", "inspect", "--format", "{{.Digest}}", image]).strip()
        stage = Path(stage)
        stage.mkdir(parents=True, mode=0o700)
        c = self._exec(["podman", "create", "-q", image]).strip()
        try:
            self._exec(["podman", "cp", f"{c}:/app/agent", str(stage / "agent")])
            self._exec(["podman", "cp", f"{c}:/app/VERSION", str(stage / "VERSION")])
        finally:
            subprocess.run(["podman", "rm", "-f", c], capture_output=True)
        (stage / "IMAGE").write_text(digest + "\n")

    def hmc_logs(self, user, lines):
        """HMC's own container (hmc-hmc) under the hmc user, journald first as logs()."""
        uid = pwd.getpwnam(user).pw_uid
        j = subprocess.run(["journalctl", "--no-pager", "-o", "cat", "-n", str(lines),
                            "CONTAINER_NAME=hmc-hmc", f"_UID={uid}"], capture_output=True, timeout=30)
        if j.returncode == 0 and j.stdout.strip():
            return j.stdout.decode(errors="replace")
        return self._run_as(user, ["podman", "logs", "--tail", str(lines), "hmc-hmc"], timeout=60)

    def restart_hmc(self, user):
        self._run_as(user, ["systemctl", "--user", "daemon-reload"])
        self._run_as(user, ["systemctl", "--user", "restart", "hmc.service"])

    def install_agent(self, stage, here):
        """The installer's file set, each replaced atomically; the unit file too."""
        stage, here = Path(stage), Path(here)
        files = [(stage / "agent/hmc_agent.py", here / "hmc_agent.py"),
                 (stage / "VERSION", here / "VERSION"), (stage / "IMAGE", here / "IMAGE")]
        files += [(f, here / "driver" / f.name) for f in sorted((stage / "agent/driver").glob("*.py"))]
        # S7a D4a: the release's grants. An image older than 1.44.0 has none; a rollback to one
        # leaves the newer file, which that agent never reads.
        if (stage / "agent/grants.json").exists():
            files.append((stage / "agent/grants.json", here / "grants.json"))
        files.append((stage / "agent/hmc-agent.service", Path("/etc/systemd/system/hmc-agent.service")))
        for src, dst in files:
            tmp = dst.with_name(f".{dst.name}.new")
            shutil.copyfile(src, tmp)
            tmp.chmod(0o644)
            tmp.replace(dst)
        self._exec(["systemctl", "daemon-reload"])

    def restart_agent(self):
        self._exec(["systemctl", "--no-block", "restart", "hmc-agent.service"])

    # -- host actions (docs/architecture.md Part A)
    def _power_argv(self, action, user):
        if action == "reboot":
            return ["systemctl", "reboot"]
        if action == "shutdown":
            return ["systemctl", "poweroff"]
        pw = pwd.getpwnam(user)
        return ["runuser", "-u", user, "--", "env", f"XDG_RUNTIME_DIR=/run/user/{pw.pw_uid}",
                f"HOME={pw.pw_dir}", "systemctl", "--user", "restart", "hmc.service"]

    def power_schedule(self, action, delay, user):
        """A transient timer and its service, named for the action, gone once it has run."""
        self._exec(["systemd-run", f"--unit=hmc-host-{action}", f"--on-active={delay}s",
                    "--timer-property=AccuracySec=1s", "--collect",
                    f"--description=HMC host {action} (hmc-agent)", *self._power_argv(action, user)])

    def power_active(self, action):
        r = subprocess.run(["systemctl", "is-active", f"hmc-host-{action}.timer"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() == "active"

    def power_cancel(self, action):
        self._exec(["systemctl", "stop", f"hmc-host-{action}.timer"])

    def agent_sessions(self, sock, req):
        """One JSON line each way to the host's agent sessions backend (docs/operations.md).
        None when nothing is installed there: a host without one is not an error."""
        if not os.path.exists(sock):
            return None
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(AGENT_SESSIONS_TIMEOUT)
        try:
            s.connect(sock)
            s.sendall((json.dumps(req) + "\n").encode())
            line = s.makefile("r").readline()
        except OSError as e:
            raise Failed(f"agent sessions backend unreachable: {e.strerror or e}") from None
        finally:
            s.close()
        try:
            resp = json.loads(line)
        except ValueError:
            raise Failed("agent sessions backend gave no answer") from None
        if not isinstance(resp, dict):
            raise Failed("agent sessions backend gave a malformed answer")
        return resp

    def os_updates(self):
        """The first package manager present answers. zypper prints one `v |` row per package;
        `dnf check-update` exits 100 when there are updates; `apt list --upgradable` prints a
        header line first. Nothing is refreshed beyond what each one does on its own."""
        if shutil.which("zypper"):
            r = subprocess.run(["zypper", "--non-interactive", "list-updates"], capture_output=True,
                               text=True, timeout=OS_UPDATES_TIMEOUT, cwd="/")
            n = sum(1 for line in r.stdout.splitlines() if line.startswith("v |"))
            return {"manager": "zypper", "count": n if r.returncode == 0 else None}
        if shutil.which("dnf"):
            r = subprocess.run(["dnf", "-q", "check-update"], capture_output=True, text=True,
                               timeout=OS_UPDATES_TIMEOUT, cwd="/")
            n = sum(1 for line in r.stdout.splitlines() if line.strip() and not line.startswith(" "))
            return {"manager": "dnf", "count": 0 if r.returncode == 0 else n if r.returncode == 100 else None}
        if shutil.which("apt"):
            r = subprocess.run(["apt", "list", "--upgradable"], capture_output=True, text=True,
                               timeout=OS_UPDATES_TIMEOUT, cwd="/")
            n = sum(1 for line in r.stdout.splitlines() if "/" in line and "[upgradable" in line)
            return {"manager": "apt", "count": n if r.returncode == 0 else None}
        return {"manager": None, "count": None}

    def spawn_self_update(self):
        """A transient unit: it outlives HMC's restart and the agent's own."""
        here = Path(__file__).resolve().parent.parent
        self._exec(["systemd-run", f"--unit=hmc-self-update-{int(time.time())}", "--collect",
                    "--description=HMC update (hmc-agent)", "/usr/bin/python3",
                    str(here / "hmc_agent.py"), "--self-update"])
