"""A failed `systemctl restart` waits for the unit's own Restart=on-failure before it fails, and
a failure says podman's reason, not "see journalctl" (bckp's retire: the old zerobyte container
hung on a stale CIFS mount, systemd brought the pod up 30 s after HMC had undone the DNS record)."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent.driver import quadlet  # noqa: E402

FAILED = SimpleNamespace(returncode=1, stdout="", stderr="Job for bckp.service failed. See \"journalctl -xeu\".")
JOURNAL = ("Error: stopping container d771: given PID did not die within timeout\n"
           "Error: %!s(<nil>)\nError: adding pod to state: name \"bckp\" is in use: pod already exists\n")


def _driver(monkeypatch, states, journal=JOURNAL):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if "restart" in cmd:
            return FAILED
        if "show" in cmd:
            return SimpleNamespace(returncode=0, stdout=f"ActiveState={states.pop(0)}\n", stderr="")
        if cmd[0] == "journalctl":
            return SimpleNamespace(returncode=0, stdout=journal, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(quadlet.subprocess, "run", run)
    monkeypatch.setattr(quadlet.time, "sleep", lambda s: None)
    monkeypatch.setattr(quadlet, "RECOVER_WAIT", 0)
    return quadlet.QuadletDriver({"rootless_user": "hmapps"}), calls


def test_a_unit_systemd_brings_back_is_a_restart_that_worked(monkeypatch):
    d, calls = _driver(monkeypatch, ["active"])
    d.restart("bckp", True)
    assert not any(c[0] == "journalctl" for c in calls)


def test_a_unit_still_down_fails_with_podmans_reason_in_words(monkeypatch):
    d, calls = _driver(monkeypatch, ["failed"])
    with pytest.raises(quadlet.Failed) as e:
        d.restart("bckp", True)
    msg = str(e.value)
    assert msg.startswith("bckp did not start again: its old container did not stop")
    assert "journalctl" not in msg and "%!" not in msg
    j = next(c for c in calls if c[0] == "journalctl")
    assert "--unit=bckp.service" in j and any(a.startswith("--since=@") for a in j)


def test_an_unknown_error_line_is_given_as_podman_wrote_it(monkeypatch):
    d, _ = _driver(monkeypatch, ["failed"], journal="Error: %!s(<nil>)\nError: image not known\n")
    with pytest.raises(quadlet.Failed, match="did not start again: image not known$"):
        d.restart("bckp", True)
