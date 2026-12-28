"""The driver's logs read (HMC#62 part 5): journald from the end, podman only as the fallback,
and an app's bad bytes never fail the read."""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent.driver import quadlet  # noqa: E402


def _driver(monkeypatch, answers):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if "ps" in cmd:                         # _container's lookup
            return SimpleNamespace(returncode=0, stdout="resilio-app\nabc-infra\n", stderr="")
        return answers.pop(0)

    monkeypatch.setattr(quadlet.subprocess, "run", run)
    monkeypatch.setattr(quadlet.QuadletDriver, "_pw", lambda self: SimpleNamespace(pw_uid=10145))
    return quadlet.QuadletDriver({"rootless_user": "hmapps"}), calls


def test_journald_container_is_read_with_journalctl(monkeypatch):
    d, calls = _driver(monkeypatch, [SimpleNamespace(returncode=0, stdout=b"one\n\xd9two\n", stderr=b"")])
    out = d.logs("resilio", False, 50)
    assert out == "one\n�two\n"
    j = calls[-1]
    assert j[0] == "journalctl" and "CONTAINER_NAME=resilio-app" in j and "_UID=10145" in j
    assert j[j.index("-n") + 1] == "50"
    assert not any("logs" in c for c in calls if c[0] != "journalctl")


def test_other_log_driver_falls_back_to_podman_lossy(monkeypatch):
    d, calls = _driver(monkeypatch, [SimpleNamespace(returncode=0, stdout=b"", stderr=b""),
                                     SimpleNamespace(returncode=0, stdout=b"a\xff\n", stderr=b"e\n")])
    assert d.logs("resilio", True, 10) == "a�\ne\n"
    assert "_UID=0" in calls[-2]
    assert calls[-1][:4] == ["podman", "logs", "--tail", "10"]


def test_podman_failure_still_raises(monkeypatch):
    d, _ = _driver(monkeypatch, [SimpleNamespace(returncode=1, stdout=b"", stderr=b""),
                                 SimpleNamespace(returncode=125, stdout=b"", stderr=b"no such container")])
    try:
        d.logs("resilio", True, 10)
    except quadlet.Failed as e:
        assert "no such container" in str(e)
    else:
        raise AssertionError("expected Failed")


def test_rmi_of_an_image_already_gone_is_removed_not_failed(monkeypatch):
    # homesrv's first cleanup (2026-11-03): 8 tags were gone by the time their turn came.
    d, _ = _driver(monkeypatch, [])

    def run(cmd, rootful, timeout=None):
        raise quadlet.Failed(f"podman rmi {cmd[-1]}: Error: {cmd[-1]}: image not known")
    monkeypatch.setattr(d, "_run", run)
    assert d.rmi("localhost/hmedia-pytest:v561", False) == "removed"

    def busy(cmd, rootful, timeout=None):
        raise quadlet.Failed("Error: image used by 1a2b: image is in use by a container")
    monkeypatch.setattr(d, "_run", busy)
    assert d.rmi("localhost/x:v1", False) == "in_use"


def test_a_data_folder_is_foreign_outside_the_rootless_users_ids(monkeypatch, tmp_path):
    """fs.ensure's owner check (2026-11-09): hmci's /data/ci is not the store's to use."""
    sub = tmp_path / "subuid"
    sub.write_text("hmci:300000:65536\nhmapps:500000:65536\n")
    monkeypatch.setattr(quadlet, "SUBUID", sub)
    d, _ = _driver(monkeypatch, [])
    assert [d.foreign_owner(u, False) for u in (0, 10145, 500000, 565535)] == [False] * 4
    assert [d.foreign_owner(u, False) for u in (10147, 300000, 565536)] == [True] * 3
    assert d.foreign_owner(10147, True) is False
