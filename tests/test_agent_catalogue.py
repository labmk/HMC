"""S8 Part C2: the agent's catalogue and deploy_label verbs, against the fake driver."""
import sys
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parent.parent / "agent"
sys.path.insert(0, str(AGENT))

import hmc_agent as A  # noqa: E402
from driver.fake import FakeDriver  # noqa: E402

ALLOW = {**A.DEFAULT_ALLOW, "registries": ["ghcr.io/"]}
KUBE = """kind: Pod
spec:
  containers:
    - name: hmc
      image: ghcr.io/labmk/hmc:v1240
"""


@pytest.fixture
def env(tmp_path):
    cfg = {**A.DEFAULT_CONFIG, "root": str(tmp_path)}
    kube = A.hmc_kube(cfg)
    kube.parent.mkdir(parents=True)
    kube.write_text(KUBE)
    drv = FakeDriver(tmp_path / "units")

    def call(verb, **req):
        return A.handle(cfg, ALLOW, drv, {"verb": verb, **req})
    return cfg, drv, call, kube


def test_catalogue_lists_siblings_as_the_apps_user(env):
    cfg, drv, call, _ = env
    drv.remote_by = {"ghcr.io/labmk/hmtrip": ["v2043", "v2100", "latest", "v2044"],
                     "ghcr.io/labmk/hmbi": "unauthorized"}
    out = call("catalogue", names=["hmtrip", "hmbi", "hmtree"])["out"]
    assert out["prefix"] == "ghcr.io/labmk/"
    trip = out["apps"]["hmtrip"]
    assert trip["tags"][:3] == ["v2100", "v2044", "v2043"] and trip["error"] is None
    assert "unauthorized" in out["apps"]["hmbi"]["error"] and out["apps"]["hmbi"]["tags"] == []
    assert out["apps"]["hmtree"]["tags"] == []
    assert ("remote_tags", "hmapps", "ghcr.io/labmk/hmtrip") in drv.calls


def test_catalogue_refusals(env):
    cfg, drv, call, kube = env
    assert "names" in call("catalogue", names=[])["error"]
    assert "names" in call("catalogue", names=["Bad"])["error"]
    assert "names" in call("catalogue", names=["hmtrip", "hmtrip"])["error"]
    kube.write_text(KUBE.replace("ghcr.io/labmk/hmc:v1240", "localhost/hmc:v1240"))
    assert "no catalogue" in call("catalogue", names=["hmtrip"])["error"]
    kube.unlink()
    assert "hmc-install" in call("catalogue", names=["hmtrip"])["error"]


def test_deploy_label_reads_the_registry_and_pulls_nothing(env):
    cfg, drv, call, _ = env
    img = "ghcr.io/labmk/hmtrip:v2100"
    drv.labels = {img: {"hm.deploy": '{"name":"hmtrip"}', "other": "x"}}
    out = call("deploy_label", image=img)["out"]
    assert out == {"image": img, "digest": drv.digest, "label": '{"name":"hmtrip"}', "changes": None}
    assert ("image_labels", "hmapps", img) in drv.calls
    assert not [c for c in drv.calls if c[0].startswith("pull")]     # HMC#735: no page downloads an image
    assert call("deploy_label", image="ghcr.io/labmk/hmtree:v1")["out"]["label"] is None


def test_deploy_label_refusals(env):
    _, _, call, _ = env
    assert "allowlist" in call("deploy_label", image="localhost/hmtrip:v1")["error"]
    assert "allowlist" in call("deploy_label", image="evil.example/hmtrip:v1")["error"]
    assert "repo:tag" in call("deploy_label", image="ghcr.io/x@sha256:" + "a" * 64)["error"]


def test_tags_lists_a_registry_repo_as_the_apps_user(env):
    """HMC's anonymous registry listing got 401 from the forge and hid Redeploy (2026-10-08)."""
    _, drv, call, _ = env
    drv.remote_by = {"ghcr.io/labmk/hmedia": ["v6020", "latest", "v6050", "v6040"]}
    out = call("tags", repo="ghcr.io/labmk/hmedia")["out"]
    assert out["tags"] == ["v6050", "v6040", "v6020", "latest"]
    assert ("remote_tags", "hmapps", "ghcr.io/labmk/hmedia") in drv.calls
    assert not any(c[0] == "image_tags" for c in drv.calls)


def test_tags_registry_failure_is_a_refusal(env):
    _, drv, call, _ = env
    drv.remote_by = {"ghcr.io/labmk/hmbi": "unauthorized"}
    r = call("tags", repo="ghcr.io/labmk/hmbi")
    assert not r["ok"] and "unauthorized" in r["error"]
    assert not call("tags", repo="docker.io/library/alpine")["ok"]


def test_tags_like_lists_the_same_shape_newest_by_number(env):
    """A third-party repository (catalogue page, 2026-10-30): name order put 9.5.0 above
    13.3.0, and rc, nightly and variant tags are not releases of the pinned kind."""
    _, drv, call, _ = env
    drv.remote_by = {"docker.io/grafana/grafana": ["9.5.0", "13.3.0", "13.2.3", "13.3.0-ubuntu",
                                                   "main", "latest", "10.0.0-12345pre"]}
    out = call("tags", repo="docker.io/grafana/grafana", like="13.2.3")
    assert not out["ok"]           # not in this allowlist: refused before any listing
    drv.remote_by = {"ghcr.io/labmk/x": ["v3.9.0", "v3.15.0", "v3.16.1-rc.0", "v10.0.1", "latest"]}
    out = call("tags", repo="ghcr.io/labmk/x", like="v3.15.0")["out"]
    assert out["tags"] == ["v10.0.1", "v3.15.0", "v3.9.0"]
    assert "like" in call("tags", repo="ghcr.io/labmk/x", like="a b")["error"]


def test_arm_catalogue_checks_the_latest_tag_without_pulling(env, monkeypatch):
    cfg, drv, call, _ = env
    monkeypatch.setattr(A, "architecture", lambda: "arm64")
    drv.remote_by = {"ghcr.io/labmk/hmtrip": ["v3170", "v3180"], "ghcr.io/labmk/hmbi": ["v1900"]}

    def labels(user, image):
        if image == "ghcr.io/labmk/hmbi:v1900":
            raise drv.Failed("no Linux arm64 image")
        assert (user, image) == (cfg["rootless_user"], "ghcr.io/labmk/hmtrip:v3180")
        return drv.digest, {}

    monkeypatch.setattr(drv, "image_labels", labels)
    apps = call("catalogue", names=["hmtrip", "hmbi"])["out"]["apps"]
    assert apps["hmtrip"]["tags"][0] == "v3180"
    assert apps["hmbi"]["tags"] == []
    assert apps["hmbi"]["error"] == "no Linux arm64 image"
    assert not [c for c in drv.calls if c[0].startswith("pull")]
