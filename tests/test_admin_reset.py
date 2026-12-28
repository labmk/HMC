"""Reset data (contract 1.20 §15, HMC#296) against the kit's mock demo app: a snapshot is taken
before the reset, `events` leaves `notes` alone, and a failed snapshot leaves both."""
import importlib.util
import socket
import subprocess
import sys
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

from app import db, registry, web
from conftest import enroll_app

ROOT = Path(__file__).resolve().parent.parent
MOCK = ROOT / "vendor/hmkit/tools/mock-hmc"


def _mock_module():
    spec = importlib.util.spec_from_loader("mock_hmc_tool", SourceFileLoader("mock_hmc_tool", str(MOCK)))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def demo():
    # Its own instance: this test empties the demo's notes and events, which the shared
    # session mock serves to the routing and person API tests.
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    p = subprocess.Popen([sys.executable, str(MOCK), "--port", str(port)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    yield f"http://127.0.0.1:{port}"
    p.terminate()


@pytest.fixture
def enrolled(admin, demo, monkeypatch):
    """The demo enrolled, and HMC's person tokens minted with the mock's key for alice (the
    demo's admin): the demo trusts only its own issuer."""
    mock = _mock_module()
    issued = []

    def issue(handle):
        issued.append(handle)
        return mock.hmtoken.issue(mock.SEED, mock.KID, mock.ISS, demo, "alice")
    monkeypatch.setattr(web, "_issue", issue)
    ok, report = enroll_app("demo", f"{demo}/demo/")
    assert ok and registry.get(db.connect(), "demo")["state"] == "enrolled", report
    return admin, mock, issued


def _counts(demo, mock):
    tok = mock.hmtoken.issue(mock.SEED, mock.KID, mock.ISS, demo, "alice")
    status, body = registry.fetch_json(f"{demo}/demo/api/v1/admin/reset", tok)
    assert status == 200
    return {s["key"]: s["counts"] for s in body["scopes"]}["all"]


def _snapshots(demo, mock):
    tok = mock.hmtoken.issue(mock.SEED, mock.KID, mock.ISS, demo, "alice")
    status, body = registry.fetch_json(f"{demo}/demo/api/v1/admin/backup", tok)
    assert status == 200
    return [s["id"] for s in body["snapshots"]]


def test_admin_reset_fold_lists_scopes_with_counts(enrolled, demo):
    admin, mock, _ = enrolled
    assert 'data-panel-src="/_hmc/registry/demo/reset?fragment=1"' in admin.get("/_hmc/registry/demo/backup").text
    page = admin.get("/_hmc/registry/demo/reset?fragment=1").text
    for key in ("all", "notes", "events"):
        assert f'name="scope" value="{key}"' in page
    assert "Snapshot and reset" in page and 'name="confirm"' in page


def test_admin_reset_failed_snapshot_resets_nothing(enrolled, demo, monkeypatch):
    admin, mock, _ = enrolled
    before, snaps = _counts(demo, mock), _snapshots(demo, mock)
    real = registry.fetch_json

    def failing(url, token=None, method="GET", body=None, timeout=10):
        if method == "POST" and url.endswith("admin/backup"):
            return 500, {"error": "disk full"}
        assert not (method == "POST" and url.endswith("admin/reset")), "reset sent without a snapshot"
        return real(url, token, method, body, timeout)
    monkeypatch.setattr(registry, "fetch_json", failing)
    r = admin.post("/_hmc/registry/demo/reset", data={"scope": "events", "confirm": "demo"})
    assert r.status_code == 502 and "nothing was reset" in r.text
    monkeypatch.setattr(registry, "fetch_json", real)
    assert _counts(demo, mock) == before and _snapshots(demo, mock) == snaps


def test_admin_reset_wrong_confirm_takes_no_snapshot(enrolled, demo):
    admin, mock, _ = enrolled
    snaps = _snapshots(demo, mock)
    r = admin.post("/_hmc/registry/demo/reset", data={"scope": "events", "confirm": "other"})
    assert r.status_code == 400 and "type demo to confirm" in r.text
    assert _snapshots(demo, mock) == snaps


def test_admin_reset_events_snapshots_first_and_leaves_notes(enrolled, demo):
    admin, mock, issued = enrolled
    before, snaps = _counts(demo, mock), _snapshots(demo, mock)
    assert before["events"] > 0 and before["notes"] > 0
    r = admin.post("/_hmc/registry/demo/reset", data={"scope": "events", "confirm": "demo"},
                   follow_redirects=False)
    assert r.status_code == 303, r.text
    after = _counts(demo, mock)
    assert after == {"notes": before["notes"], "events": 0}
    new = [s for s in _snapshots(demo, mock) if s not in snaps]
    assert len(new) == 1
    # The person's token, never the governor's own (§15)
    assert issued and "hmc" not in issued
    page = admin.get(r.headers["location"]).text
    assert "Reset done." in page and new[0] in page and f"events {before['events']}" in page
    rows = web.db.connect().execute(
        "SELECT action, result, fields_json FROM audit WHERE target='demo' AND action LIKE 'app.reset%' "
        "ORDER BY id").fetchall()
    assert [(a, res) for a, res, _ in rows][-2:] == [("app.reset.snapshot", "ok"), ("app.reset", "ok")]
    assert new[0] in rows[-1][2] and '"removed"' in rows[-1][2]


def test_admin_reset_as_json(enrolled, demo):
    """HMC#554: Reset for a native app: the scopes with live counts, a mistyped confirm takes no
    snapshot, a confirmed one answers the audit record."""
    admin, mock, _ = enrolled
    scopes = admin.get("/_hmc/api/registry/demo/reset").json()["scopes"]
    assert {"all", "notes", "events"} <= {s["key"] for s in scopes}
    snaps = _snapshots(demo, mock)
    r = admin.post("/_hmc/api/registry/demo/reset", json={"scope": "events", "confirm": "dem"})
    assert r.status_code == 400 and _snapshots(demo, mock) == snaps
    r = admin.post("/_hmc/api/registry/demo/reset", json={"scope": "events", "confirm": "demo"})
    assert r.status_code == 200, r.text
    assert r.json()["scope"] == "events" and r.json()["snapshot"] in _snapshots(demo, mock)
    assert admin.get("/_hmc/api/registry/nope/reset").status_code == 404
