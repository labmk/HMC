"""HMC#72: the agent's secret verbs. One name's value replaced in <app>-secret with the others
carried over, the old value kept for secret.restore, reveal, and the refusals: HMC itself, a
hand app, a name the manifest does not declare. The value never reaches the journal."""
import sys
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parent.parent / "agent"
sys.path.insert(0, str(AGENT))

import hmc_agent as A  # noqa: E402
from driver.fake import FakeDriver  # noqa: E402

ALLOW = {"registries": ["localhost/"], "rootful": [], "host_network": [], "middlewares": []}
MAN = {"image": "localhost/hmdemo:v1000", "ports": [{"container": 3000, "host": 3500}],
       "volumes": [{"name": "data", "mount": "/data"}], "run_as": 1000, "secrets": ["API_KEY", "DB_PASS"]}


@pytest.fixture
def env(tmp_path, capsys):
    cfg = {**A.DEFAULT_CONFIG, "root": str(tmp_path), "traefik_dir": str(tmp_path / "dyn")}
    (tmp_path / "dyn").mkdir()
    drv = FakeDriver(tmp_path / "units")

    def call(verb, **req):
        return A.handle(cfg, ALLOW, drv, {"verb": verb, **req})
    assert call("fs.ensure", app="hmdemo", manifest=MAN)["ok"]
    assert call("apply", app="hmdemo", manifest=MAN, secrets={"API_KEY": "old-key", "DB_PASS": "db-pw"})["ok"]
    capsys.readouterr()
    return drv, call, tmp_path


def test_set_replaces_one_name_keeps_the_rest_and_restarts(env, capsys):
    drv, call, _ = env
    drv.calls.clear()
    r = call("secret.set", app="hmdemo", name="API_KEY", value="new-key-123")
    assert r["ok"], r
    assert drv.secrets["hmdemo-secret"] == {"API_KEY": "new-key-123", "DB_PASS": "db-pw"}
    assert drv.secrets["hmdemo-secret-prev"] == {"API_KEY": "old-key", "DB_PASS": "db-pw"}
    assert [c[0] for c in drv.calls][-1] == "restart"
    journal = capsys.readouterr().err
    assert "verb=secret.set" in journal and "new-key-123" not in journal
    assert "new-key-123" not in str(r["out"])
    st = call("secret.status", app="hmdemo")["out"]
    assert st["names"] == ["API_KEY", "DB_PASS"] and st["prev"] is True and st["secret_at"]


def test_restore_puts_the_previous_value_back_once(env):
    drv, call, _ = env
    assert not call("secret.restore", app="hmdemo")["ok"]          # nothing kept yet
    call("secret.set", app="hmdemo", name="API_KEY", value="broken")
    assert call("secret.restore", app="hmdemo")["ok"]
    assert drv.secrets["hmdemo-secret"]["API_KEY"] == "old-key"
    assert "hmdemo-secret-prev" not in drv.secrets
    assert not call("secret.restore", app="hmdemo")["ok"]


def test_reveal_returns_one_value(env):
    _, call, _ = env
    r = call("secret.reveal", app="hmdemo", name="DB_PASS")
    assert r["ok"] and r["out"] == {"app": "hmdemo", "name": "DB_PASS", "value": "db-pw"}


def test_refusals(env):
    drv, call, root = env
    for verb in ("secret.set", "secret.reveal"):
        r = call(verb, app="hmdemo", name="NOT_DECLARED", value="x")
        assert not r["ok"] and "not one of the manifest's secrets" in r["error"]
        r = call(verb, app="hmc", name="HMC_ALERT_TG_TOKEN", value="x")
        assert not r["ok"] and "hm's SOPS Secret" in r["error"]
    for bad in ("", None, 5, "a\x00b", "x" * (A.SECRET_MAX + 1)):
        assert not call("secret.set", app="hmdemo", name="API_KEY", value=bad)["ok"]
    assert drv.secrets["hmdemo-secret"]["API_KEY"] == "old-key"
    kube = root / "cnfg/pods/kube/hand.yaml"
    kube.parent.mkdir(parents=True, exist_ok=True)
    kube.write_text("# written by the hm repo\napiVersion: v1\n")
    r = call("secret.set", app="hand", name="X", value="y")
    assert not r["ok"] and "hand-managed" in r["error"]


def test_value_is_never_in_the_args_hash():
    a = A.args_hash({"verb": "secret.set", "app": "x", "name": "K", "value": "one"})
    b = A.args_hash({"verb": "secret.set", "app": "x", "name": "K", "value": "two"})
    assert a == b
    from app import agent as client
    assert client.args_hash({"verb": "secret.set", "app": "x", "name": "K", "value": "one"}) == a
