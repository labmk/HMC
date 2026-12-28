"""HMC's own update through the agent (S8 Part D): hmc_status, hmc_update and the transient
unit's self_update, against the fake driver and a temporary <root>."""
import json
import stat
import sys
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parent.parent / "agent"
sys.path.insert(0, str(AGENT))

import hmc_agent as A  # noqa: E402
from driver.fake import FakeDriver  # noqa: E402

ALLOW = {**A.DEFAULT_ALLOW, "registries": ["ghcr.io/"]}
OLD = "ghcr.io/labmk/hmc:v1210"
KUBE = f"""# hmc-install: HMC 1.21.0
apiVersion: v1
kind: Secret
data:
  HMC_SECRETS_KEY: c2VjcmV0
---
kind: Pod
spec:
  containers:
    - name: hmc
      image: {OLD}
      ports:
        - {{ containerPort: 8144, hostPort: 8144, hostIP: 127.0.0.1 }}
    - name: tunnel
      image: docker.io/cloudflare/cloudflared:latest  # the sidecar is not HMC
"""


@pytest.fixture
def env(tmp_path):
    cfg = {**A.DEFAULT_CONFIG, "root": str(tmp_path), "install_env": str(tmp_path / "hmc-install.env")}
    kube = A.hmc_kube(cfg)
    kube.parent.mkdir(parents=True)
    kube.write_text(KUBE)
    kube.chmod(0o600)
    drv = FakeDriver(tmp_path / "units")

    def call(verb, **req):
        return A.handle(cfg, ALLOW, drv, {"verb": verb, **req})
    return cfg, drv, call, kube


class Hmc:
    """/_hmc/version as the restarted HMC answers it: `runs` per restart, in order."""
    def __init__(self, *runs):
        self.runs, self.n = list(runs), 0

    def restarted(self):
        self.n += 1

    def __call__(self, url):
        v = self.runs[min(self.n, len(self.runs)) - 1] if self.n else "1.21.0"
        if v is None:
            raise OSError("connection refused")
        if url.endswith("/healthz"):
            return "{}"
        return json.dumps({"app": "hmc", "version": v})


def run(cfg, drv, hmc):
    real = drv.restart_hmc

    def restart(user):
        real(user)
        hmc.restarted()
    drv.restart_hmc = restart
    return A.self_update(cfg, ALLOW, drv, wait=0.05, poll=0.01, fetch=hmc)


def test_status_lists_newer_tags_newest_first(env):
    cfg, drv, call, _ = env
    drv.remote = ["v1210", "v1300", "latest", "v1220", "bad tag"]
    out = call("hmc_status")["out"]
    assert out["image"] == OLD and out["repo"] == "ghcr.io/labmk/hmc"
    assert out["tags"][:3] == ["v1300", "v1220", "v1210"] and "bad tag" not in out["tags"]
    assert ("remote_tags", "hmc", "ghcr.io/labmk/hmc") in drv.calls


def test_update_refusals(env):
    cfg, drv, call, kube = env
    assert "tag" in call("hmc_update", tag="v1 2")["error"]
    assert "already runs" in call("hmc_update", tag="v1210")["error"]
    assert call("hmc_update", tag="v1220")["ok"] and drv.spawned == 1
    assert "already running" in call("hmc_update", tag="v1230")["error"]
    kube.write_text(KUBE.replace(OLD, "evil.example/x/hmc:v1"))
    (A.self_dir(cfg) / "update.json").unlink()
    assert "allowlist" in call("hmc_update", tag="v1220")["error"]
    kube.write_text(KUBE.replace("docker.io/cloudflare/cloudflared:latest", "ghcr.io/other/hmc:v1"))
    assert "exactly one" in call("hmc_update", tag="v1220")["error"]


def test_hmc_moves_to_another_repository_at_its_version(env):
    cfg, drv, call, kube = env
    for bad in ("ghcr.io/other/app", "ghcr.io/other/hmc:v1", 5):
        assert "host/path/hmc" in call("hmc_update", tag="v1210", repo=bad)["error"]
    assert "allowlist" in call("hmc_update", tag="v1210", repo="evil.example/x/hmc")["error"]
    out = call("hmc_update", tag="v1210", repo="ghcr.io/other/hmc")
    assert out["out"]["to"] == "ghcr.io/other/hmc:v1210" and out["out"]["from"] == OLD


def test_a_stale_running_state_does_not_block(env):
    cfg, drv, call, _ = env
    A._put_state(cfg, {"state": "pulling"})
    st = json.loads((A.self_dir(cfg) / "update.json").read_text())
    st["updated"] -= A.UPDATE_STALE + 1
    (A.self_dir(cfg) / "update.json").write_text(json.dumps(st))
    assert call("hmc_update", tag="v1220")["ok"]


def test_green_pins_the_digest_then_updates_the_agent(env):
    cfg, drv, call, kube = env
    call("hmc_update", tag="v1220", by="mikolas")
    drv.staged_version = "1.22.0"
    st = run(cfg, drv, Hmc("1.22.0"))
    assert st["state"] == "ok" and "agent updated" in st["detail"] and st["by"] == "mikolas"
    text = kube.read_text()
    assert f"image: ghcr.io/labmk/hmc@{drv.digest}" in text
    assert "cloudflared:latest  # the sidecar" in text and "HMC_SECRETS_KEY: c2VjcmV0" in text
    assert stat.S_IMODE(kube.stat().st_mode) == 0o600
    assert stat.S_IMODE((A.self_dir(cfg) / "hmc.yaml.prev").stat().st_mode) == 0o600
    verbs = [c[0] for c in drv.calls]
    assert verbs.index("pull_as") < verbs.index("extract_agent") < verbs.index("restart_hmc") \
        < verbs.index("install_agent") < verbs.index("restart_agent")


def test_green_moves_the_installers_image_so_a_repair_run_keeps_it(env):
    cfg, drv, call, _ = env
    answers = Path(cfg["install_env"])
    answers.write_text(f"# hmc-install answers; a repair run reads them.\nIMAGE={OLD}\nORIGIN=https://hmc.lan\nROOT=/srv/hm\n")
    answers.chmod(0o600)
    call("hmc_update", tag="v1220")
    drv.staged_version = "1.22.0"
    assert run(cfg, drv, Hmc("1.22.0"))["state"] == "ok"
    assert answers.read_text() == ("# hmc-install answers; a repair run reads them.\n"
                                   "IMAGE=ghcr.io/labmk/hmc:v1220\nORIGIN=https://hmc.lan\nROOT=/srv/hm\n")
    assert stat.S_IMODE(answers.stat().st_mode) == 0o600


def test_red_leaves_the_installers_image_alone(env):
    cfg, drv, call, _ = env
    answers = Path(cfg["install_env"])
    answers.write_text(f"IMAGE={OLD}\n")
    call("hmc_update", tag="v1220")
    drv.staged_version = "1.22.0"
    assert run(cfg, drv, Hmc(None, "1.21.0"))["state"] == "rolled_back"
    assert answers.read_text() == f"IMAGE={OLD}\n"


def test_red_restores_the_previous_file_and_says_so(env):
    cfg, drv, call, kube = env
    call("hmc_update", tag="v1220")
    drv.staged_version = "1.22.0"
    st = run(cfg, drv, Hmc(None, "1.21.0"))          # the new one never answers; the old one does
    assert st["state"] == "rolled_back" and "not healthy" in st["detail"]
    assert kube.read_text() == KUBE
    verbs = [c[0] for c in drv.calls]
    assert verbs.count("restart_hmc") == 2 and "install_agent" not in verbs and "restart_agent" not in verbs


def test_an_old_version_answering_is_not_green(env):
    cfg, drv, call, kube = env
    call("hmc_update", tag="v1220")
    drv.staged_version = "1.22.0"
    st = run(cfg, drv, Hmc("1.21.0", "1.21.0"))     # the restart did not take
    assert st["state"] == "rolled_back"


def test_red_twice_is_failed(env):
    cfg, drv, call, kube = env
    call("hmc_update", tag="v1220")
    st = run(cfg, drv, Hmc(None, None))
    assert st["state"] == "failed" and "not healthy either" in st["detail"] and kube.read_text() == KUBE


def test_a_pull_failure_changes_nothing(env):
    cfg, drv, call, kube = env
    call("hmc_update", tag="v1220")
    drv.fail.add("pull_as")
    st = run(cfg, drv, Hmc("1.22.0"))
    assert st["state"] == "failed" and "nothing changed" in st["detail"]
    assert kube.read_text() == KUBE and "restart_hmc" not in [c[0] for c in drv.calls]


def test_root_and_hmc_resolving_different_images_is_refused(env):
    cfg, drv, call, kube = env
    call("hmc_update", tag="v1220")
    drv.root_digest = "sha256:" + "b" * 64
    st = run(cfg, drv, Hmc("1.22.0"))
    assert st["state"] == "failed" and "different digests" in st["detail"] and kube.read_text() == KUBE


def test_the_unit_only_acts_on_a_started_request(env):
    cfg, drv, call, kube = env
    assert A.self_update(cfg, ALLOW, drv) == {}
    A._put_state(cfg, {"state": "ok"})
    assert A.self_update(cfg, ALLOW, drv)["state"] == "ok" and not drv.calls


def test_the_port_comes_from_the_manifest():
    assert A.hmc_port(KUBE) == 8144
    host_net = 'hostNetwork: true\n  command: ["uvicorn", "app.web:app", "--host", "0.0.0.0", "--port", "8155"]\n'
    assert A.hmc_port(host_net) == 8155
    assert A.hmc_port("nothing") == 8144


# --- HMC#472: HMC's own limits through the same unit -------------------------------------------
LIMITED = KUBE.replace(f"      image: {OLD}\n", f'      image: {OLD}\n      resources: {{ limits: {{ memory: "1Gi", cpu: "500m" }} }}  # why\n') \
    + '      resources: { limits: { memory: "128Mi", cpu: "500m" } }\n'


def test_limits_read_and_rewrite_only_hmcs_line():
    assert A.hmc_limits(LIMITED) == {"memory": "1Gi", "cpu": "500m"}
    new = A.set_hmc_limits(LIMITED, {"memory": "2Gi", "cpu": "1500m"})
    assert '      resources: { limits: { memory: "2Gi", cpu: "1500m" } }  # why\n' in new
    assert new.count('memory: "128Mi", cpu: "500m"') == 1          # the sidecar's is kept
    assert A.set_hmc_limits(new, {"memory": "1Gi", "cpu": "500m"}) == LIMITED
    with pytest.raises(A.Refused, match="one-line"):
        A.hmc_limits(KUBE)                                          # no resources: refused, not guessed


def test_limits_verb_refuses_then_starts(env):
    cfg, drv, call, kube = env
    kube.write_text(LIMITED)
    assert call("hmc_status")["out"]["limits"] == {"memory": "1Gi", "cpu": "500m"}
    assert "limits:" in call("hmc_limits", limits={"memory": "lots"})["error"]
    assert "limits:" in call("hmc_limits", limits={"memory": "1Gi", "cpu": "1.5"})["error"]
    assert "already runs" in call("hmc_limits", limits={"memory": "1Gi", "cpu": "500m"})["error"]
    out = call("hmc_limits", limits={"memory": "1Gi", "cpu": "1000m"}, by="mikolas")
    assert out["ok"] and drv.spawned == 1
    assert out["out"]["from"] == "memory 1Gi, cpu 500m" and out["out"]["to"] == "memory 1Gi, cpu 1000m"
    assert "already running" in call("hmc_limits", limits={"memory": "1Gi", "cpu": "2000m"})["error"]
    assert "already running" in call("hmc_update", tag="v1220")["error"]


def test_limits_green_keeps_the_new_line(env):
    cfg, drv, call, kube = env
    kube.write_text(LIMITED)
    call("hmc_limits", limits={"memory": "1Gi", "cpu": "1000m"})
    st = run(cfg, drv, Hmc("1.21.0"))
    assert st["state"] == "ok" and "cpu 1000m" in st["detail"]
    assert A.hmc_limits(kube.read_text()) == {"memory": "1Gi", "cpu": "1000m"}
    assert stat.S_IMODE(kube.stat().st_mode) == 0o600
    assert not any(c[0] in ("pull_as", "install_agent", "restart_agent") for c in drv.calls)


def test_limits_red_puts_the_old_line_back(env):
    cfg, drv, call, kube = env
    kube.write_text(LIMITED)
    call("hmc_limits", limits={"memory": "1Gi", "cpu": "1000m"})
    st = run(cfg, drv, Hmc(None, "1.21.0"))
    assert st["state"] == "rolled_back" and "previous limits runs" in st["detail"]
    assert kube.read_text() == LIMITED


def test_hmc_logs(env):
    cfg, drv, call, _ = env
    assert call("hmc_logs", lines=2)["out"]["lines"] == ["hmc 0", "hmc 1"]
    assert "positive" in call("hmc_logs", lines=0)["error"]
