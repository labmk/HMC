"""In-memory driver for the unit tests: records calls, owns no host state."""
from pathlib import Path


class Failed(RuntimeError):
    pass


class FakeDriver:
    Failed = Failed

    def __init__(self, unit_dir):
        self.unit_dir = Path(unit_dir)
        self.calls = []
        self.secrets = {}
        self.secret_at = {}
        self.tags = {}             # repo -> tags, newest first
        self.fail = set()          # verbs to fail, e.g. {"restart"}
        self.updates = 3           # pending OS packages os_updates reports
        self.sessions_backend = None   # a callable req -> resp standing in for hmagents; None: not installed
        self.log_tail = ""         # appended to every log, e.g. a line that prints a secret
        self.port_start = 1024     # ip_unprivileged_port_start
        self.subuid = True         # the rootless user has a subuid range
        self.linger = True         # ... and linger
        self.free_bytes = 10 ** 12  # free disk under the rootless store
        self.sizes = {}            # image -> bytes; any other is 100 MB
        self.owners_of = {}        # path -> {(uid, gid)}; any other is empty
        self.foreign = set()       # uids foreign_owner calls another user's
        self.acls_of = {}          # path -> [paths with a named ACL entry]
        self.remote = []           # the registry's tags for HMC's repo
        self.oom_lines = []        # [(epoch seconds, kernel message)] kernel_oom returns
        self.stores = {}           # uid or None (rootful) -> {container id: (name, pod, unit)}
        self.journal_names = {}    # container id -> (name, pod) from podman's journald events
        self.remote_by = {}        # repo -> its tags, or an error message (str); else `remote`
        self.labels = {}           # image -> its labels (S8 Part C2)
        self.digest = "sha256:" + "a" * 64
        self.root_digest = None    # what root's pull resolves to; None = the same
        self.staged_version = "9.99.0"
        self.spawned = 0
        self.power = set()         # host actions whose timer is active
        self.ran = []              # run_once: (args, stdin) each
        self.run_answer = None     # run_once: (args, stdin) -> (code, out, err)
        self.images = {True: [], False: []}   # space: rootful -> [{id, tags, created, size, in_use}]
        self.refuse = set()        # space: refs `rmi` and ids `rm_container` refuse
        self.containers = {True: [], False: []}  # space: rootful -> [{id, state, pod, infra, unit, size}]
        self.volumes = {True: [], False: []}  # space: rootful -> [{name, path, in_use}]
        self.dir_sizes = {}        # space: path -> bytes; any other is 0
        self.du_timeout = set()    # space: paths whose `du` does not finish
        self.journal = 0           # space: bytes journald holds

    def _call(self, *c):
        self.calls.append(c)
        if c[0] in self.fail:
            raise Failed(f"{c[0]} failed")

    def unit_paths(self, app):
        return [self.unit_dir / f"{app}.kube"]

    def host_uid(self, container_uid, rootful):
        # 50000, not a real subuid base like 100000: CI runs as root inside a
        # rootless job that maps only 65536 uids, and chown to an unmapped uid is
        # EINVAL (every publish test failed after hm#358 made the runner rootless).
        return container_uid if rootful else 50000 + container_uid

    def foreign_owner(self, uid, rootful):
        return uid in self.foreign

    def install_unit(self, app, rootful, text):
        self._call("install_unit", app, rootful)
        self.unit_dir.mkdir(parents=True, exist_ok=True)
        (self.unit_dir / f"{app}.kube").write_text(text)

    def remove_unit(self, app, rootful):
        self._call("remove_unit", app, rootful)
        (self.unit_dir / f"{app}.kube").unlink(missing_ok=True)

    def remove_secret(self, app, rootful, name):
        self._call("remove_secret", app, name)
        self.secrets.pop(name, None)

    def run_once(self, args, rootful, stdin, timeout):
        self._call("run_once", args, rootful)
        self.ran.append((args, stdin))
        return self.run_answer(args, stdin) if self.run_answer else (0, "{}", "")

    def restart(self, app, rootful):
        self._call("restart", app, rootful)

    def stop(self, app, rootful):
        self._call("stop", app, rootful)

    def status(self, app, rootful, metrics=False, user=None):
        return {"unit": "active"}

    def kernel_oom(self, since):
        self._call("kernel_oom", since)
        return [(t, m) for t, m in self.oom_lines if t >= since]

    def container_names(self, uid):
        return dict(self.stores.get(uid, {}))

    def container_journal(self, cid):
        return self.journal_names.get(cid)

    def web_access_health(self):
        self._call('web_access_health')
        return 'web_access_health' not in self.fail

    def pull(self, image, rootful):
        self._call("pull", image, rootful)
        return "sha256:fake"

    def logs(self, app, rootful, lines):
        self._call("logs", app, lines)
        return "\n".join(f"line {i}" for i in range(500)) + self.log_tail

    def put_secret(self, app, rootful, name, values):
        self._call("put_secret", app, name)
        self.secrets[name] = dict(values)
        self.secret_at[name] = f"t{len(self.calls)}"

    def get_secret(self, app, rootful, name):
        self._call("get_secret", app, name)
        return dict(self.secrets[name]) if name in self.secrets else None

    def secret_updated(self, app, rootful, name):
        return self.secret_at.get(name) if name in self.secrets else None

    def image_tags(self, repo, rootful):
        self._call("image_tags", repo, rootful)
        return list(self.tags.get(repo, []))

    # -- move (s6b Part B)
    def unprivileged_port_start(self):
        return self.port_start

    def has_subuid(self):
        return self.subuid

    def has_linger(self):
        return self.linger

    def rootless_free_bytes(self):
        return self.free_bytes

    def image_size(self, image):
        return self.sizes.get(image, 10 ** 8)

    def copy_image(self, image):
        self._call("copy_image", image)

    def remove_image(self, image, rootful):
        self._call("remove_image", image, rootful)

    def copy_secret(self, app, name):
        self._call("copy_secret", app, name)

    def owners(self, path):
        return set(self.owners_of.get(str(path), ()))

    def acl_paths(self, path):
        return list(self.acls_of.get(str(path), ()))

    def chown(self, path, from_uid, to_uid):
        self._call("chown", str(path), from_uid, to_uid)

    # -- HMC's own update (S8 Part D)
    def remote_tags(self, user, repo):
        self._call("remote_tags", user, repo)
        got = self.remote_by.get(repo, self.remote)
        if isinstance(got, str):
            raise self.Failed(got)
        return list(got)

    def pull_as(self, user, image):
        self._call("pull_as", user, image)
        return self.digest

    def image_labels(self, user, image):
        self._call("image_labels", user, image)
        return self.digest, dict(self.labels.get(image, {}))

    def extract_agent(self, image, stage):
        self._call("extract_agent", image)
        stage = Path(stage)
        (stage / "agent/driver").mkdir(parents=True)
        (stage / "agent/hmc_agent.py").write_text("# new agent\n")
        (stage / "agent/driver/quadlet.py").write_text("# new driver\n")
        (stage / "agent/grants.json").write_text('{"registries": [], "host": {}}\n')
        (stage / "VERSION").write_text(self.staged_version + "\n")
        (stage / "IMAGE").write_text((self.root_digest or self.digest) + "\n")

    def hmc_logs(self, user, lines):
        self._call("hmc_logs", user, lines)
        return "\n".join(f"hmc {i}" for i in range(lines))

    def restart_hmc(self, user):
        self._call("restart_hmc", user)

    def install_agent(self, stage, here):
        self._call("install_agent", str(stage))

    def restart_agent(self):
        self._call("restart_agent")

    # -- host actions
    def power_schedule(self, action, delay, user):
        self._call("power_schedule", action, delay, user)
        self.power.add(action)

    def power_active(self, action):
        return action in self.power

    def power_cancel(self, action):
        self._call("power_cancel", action)
        self.power.discard(action)

    def agent_sessions(self, sock, req):
        self._call("agent_sessions", sock, req.get("op"))
        return None if self.sessions_backend is None else self.sessions_backend(req)

    def os_updates(self):
        self._call("os_updates")
        return {"manager": "zypper", "count": self.updates}

    def spawn_self_update(self):
        self._call("spawn_self_update")
        self.spawned += 1

    # -- space (HMC#338)
    def unit_images(self):
        self._call("unit_images")
        return set(getattr(self, "unit_refs", ()))

    def space_images(self, rootful):
        self._call("space_images", rootful)
        return [{**i, "tags": list(i["tags"])} for i in self.images[rootful]]

    def store_df(self, rootful):
        self._call("store_df", rootful)
        imgs = self.images[rootful]
        return {"total": len(imgs), "size": sum(i["size"] for i in imgs),
                "reclaimable": sum(i["size"] for i in imgs if not i["in_use"])}

    def space_volumes(self, rootful):
        self._call("space_volumes", rootful)
        return [dict(v) for v in self.volumes[rootful]]

    def rmi(self, ref, rootful):
        self._call("rmi", ref, rootful)
        if ref in self.refuse:
            return "in_use"
        imgs = self.images[rootful]
        for i in imgs:
            if ref == i["id"]:
                imgs.remove(i)
                return "removed"
            if ref in i["tags"]:
                i["tags"].remove(ref)
                if not i["tags"]:
                    imgs.remove(i)
                return "removed"
        raise Failed(f"rmi {ref}: no such image")

    def dir_bytes(self, path, timeout):
        self._call("dir_bytes", str(path))
        return None if str(path) in self.du_timeout else self.dir_sizes.get(str(path), 0)

    def journal_usage(self):
        return self.journal

    def journal_vacuum(self, size):
        self._call("journal_vacuum", size)
        self.journal = min(self.journal, int(size[:-1]) << (20 if size[-1] == "M" else 30))

    def space_containers(self, rootful):
        self._call("space_containers", rootful)
        return [dict(c) for c in self.containers[rootful]]

    def rm_container(self, cid, rootful):
        self._call("rm_container", cid, rootful)
        if cid in self.refuse:
            return "in_use"
        boxes = self.containers[rootful]
        for c in boxes:
            if c["id"] == cid:
                boxes.remove(c)
                return "removed"
        raise Failed(f"rm {cid}: no such container")
