"""hmc-agent policy verbs (docs/architecture.md): allow.json from the UI behind a passphrase the agent
checks and HMC never keeps. Runs the agent in-process against a temporary /etc/hmc-agent."""
import io
import json
import sys
from contextlib import redirect_stderr
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parent.parent / "agent"
sys.path.insert(0, str(AGENT))

import hmc_agent as A  # noqa: E402
from driver.fake import FakeDriver  # noqa: E402
from conftest import section

PASS = "correct horse battery"
POLICY = {"registries": ["localhost/"], "rootful": [], "host_network": [], "middlewares": ["intranet"],
          "postgres_image": "docker.io/library/postgres",
          "cloudflared_image": "docker.io/cloudflare/cloudflared:2026.9.0"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    etc = tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setattr(A, "ALLOW", etc / "allow.json")
    monkeypatch.setattr(A, "GRANTS", etc / "grants.json")    # none shipped unless a test writes it
    monkeypatch.setattr(A, "POLICY_KEY", etc / "policy.key")
    monkeypatch.setattr(A, "_fails", [])
    monkeypatch.setattr(A, "_locked_until", 0.0)
    now = [1000.0]
    monkeypatch.setattr(A, "clock", lambda: now[0])
    cfg = {**A.DEFAULT_CONFIG, "root": str(tmp_path), "traefik_dir": str(tmp_path / "dyn")}
    (tmp_path / "dyn").mkdir()
    drv = FakeDriver(tmp_path / "units")
    log = io.StringIO()

    def call(verb, **req):
        # As main() does: the allowlist is read from the file on every request.
        with redirect_stderr(log):
            return A.handle(cfg, A.load(A.ALLOW, A.DEFAULT_ALLOW), drv, {"verb": verb, **req})
    return call, etc, now, log


def test_policy_reports_defaults_and_no_passphrase(env):
    call, *_ = env
    r = call("policy")
    assert r["ok"] and r["out"] == {"policy": A.DEFAULT_ALLOW, "passphrase_set": False,
                                      "shipped": {"registries": [], "rootful": [], "host_network": [], "host": {}}}


def test_first_save_sets_the_passphrase(env):
    call, etc, *_ = env
    r = call("policy_set", policy=POLICY, passphrase=PASS)
    assert r["ok"], r
    assert json.loads((etc / "allow.json").read_text()) == {**POLICY, "host": {}}
    assert (etc / "policy.key").stat().st_mode & 0o777 == 0o600
    assert PASS not in (etc / "policy.key").read_text()
    assert call("policy")["out"]["passphrase_set"] is True
    assert set(r["out"]["changed"]) == {"middlewares", "postgres_image", "cloudflared_image"}


def test_first_passphrase_too_short(env):
    call, etc, *_ = env
    r = call("policy_set", policy=POLICY, passphrase="short")
    assert not r["ok"] and "12 characters" in r["error"]
    assert not (etc / "allow.json").exists() and not (etc / "policy.key").exists()


def test_wrong_passphrase_refused_file_untouched(env):
    call, etc, *_ = env
    call("policy_set", policy=POLICY, passphrase=PASS)
    before = (etc / "allow.json").read_text()
    r = call("policy_set", policy={**POLICY, "rootful": ["*"]}, passphrase="not the one at all")
    assert not r["ok"] and r["error"] == "wrong passphrase"
    assert (etc / "allow.json").read_text() == before


def test_rate_limit_locks_out_even_the_right_passphrase(env):
    call, etc, now, _ = env
    call("policy_set", policy=POLICY, passphrase=PASS)
    for _ in range(A.FAIL_MAX):
        assert call("policy_set", policy=POLICY, passphrase="wrong wrong wrong")["error"] == "wrong passphrase"
    r = call("policy_set", policy=POLICY, passphrase=PASS)
    assert not r["ok"] and "too many" in r["error"]
    now[0] += A.LOCKOUT + 1
    assert call("policy_set", policy=POLICY, passphrase=PASS)["ok"]


def test_failures_outside_the_window_do_not_count(env):
    call, etc, now, _ = env
    call("policy_set", policy=POLICY, passphrase=PASS)
    for _ in range(A.FAIL_MAX - 1):
        call("policy_set", policy=POLICY, passphrase="wrong wrong wrong")
    now[0] += A.FAIL_WINDOW + 1
    call("policy_set", policy=POLICY, passphrase="wrong wrong wrong")
    assert call("policy_set", policy=POLICY, passphrase=PASS)["ok"]


@pytest.mark.parametrize("bad,why", [
    ({k: v for k, v in POLICY.items() if k != "rootful"}, "exactly the keys"),
    ({**POLICY, "extra": []}, "exactly the keys"),
    ({**POLICY, "registries": "localhost/"}, "a list of strings"),
    ({**POLICY, "registries": ["localhost"]}, "ending in /"),
    ({**POLICY, "rootful": ["Bad App"]}, "an app name"),
    ({**POLICY, "host_network": [1]}, "a list of strings"),
    ({**POLICY, "middlewares": ["a b"]}, "middleware"),
    ({**POLICY, "postgres_image": "docker.io/library/postgres:16"}, "repository only"),
    ({**POLICY, "cloudflared_image": "Not An Image"}, "full image reference"),
    ("not a dict", "exactly the keys"),
])
def test_invalid_policy_refused_file_untouched(env, bad, why):
    call, etc, *_ = env
    call("policy_set", policy=POLICY, passphrase=PASS)
    before = (etc / "allow.json").read_text()
    r = call("policy_set", policy=bad, passphrase=PASS)
    assert not r["ok"] and why in r["error"], r
    assert (etc / "allow.json").read_text() == before


def test_invalid_first_policy_sets_no_passphrase(env):
    call, etc, *_ = env
    assert not call("policy_set", policy={**POLICY, "registries": ["x"]}, passphrase=PASS)["ok"]
    assert not (etc / "policy.key").exists()


def test_cleaning(env):
    call, *_ = env
    r = call("policy_set", passphrase=PASS, policy={**POLICY, "rootful": ["*", " hmtrip ", "hmtrip"],
                                                    "postgres_image": "", "cloudflared_image": None})
    assert r["ok"]
    assert r["out"]["policy"]["rootful"] == ["*", "hmtrip"]
    assert r["out"]["policy"]["postgres_image"] is None and r["out"]["policy"]["cloudflared_image"] is None


def test_prev_written(env):
    call, etc, *_ = env
    call("policy_set", policy=POLICY, passphrase=PASS)
    first = (etc / "allow.json").read_text()
    call("policy_set", policy={**POLICY, "rootful": ["hmtrip"]}, passphrase=PASS)
    assert (etc / "allow.json.prev").read_text() == first


def test_apply_after_policy_set_sees_new_registries(env):
    call, *_ = env
    man = {"image": "ghcr.io/labmk/hmdemo:v1000", "ports": [{"container": 3000, "host": 3500}],
           "volumes": [{"name": "data", "mount": "/data"}], "run_as": 1000}
    r = call("plan", app="hmdemo", manifest=man)
    assert not r["ok"] and "registr" in r["error"]
    call("policy_set", policy={**POLICY, "registries": ["localhost/", "ghcr.io/"]}, passphrase=PASS)
    assert call("plan", app="hmdemo", manifest=man)["ok"]


def test_passphrase_never_in_audit_or_args_hash(env):
    call, _, _, log = env
    call("policy_set", policy=POLICY, passphrase=PASS)
    call("policy_passphrase", passphrase=PASS, new_passphrase="another long passphrase")
    assert PASS not in log.getvalue() and "another" not in log.getvalue()
    a = A.args_hash({"verb": "policy_set", "policy": POLICY, "passphrase": PASS})
    b = A.args_hash({"verb": "policy_set", "policy": POLICY, "passphrase": "x" * 20})
    assert a == b


def test_change_passphrase(env):
    call, *_ = env
    assert not call("policy_passphrase", passphrase=PASS, new_passphrase="x" * 12)["ok"]   # none set
    call("policy_set", policy=POLICY, passphrase=PASS)
    assert call("policy_passphrase", passphrase="wrong wrong wrong", new_passphrase="x" * 12)["error"] \
        == "wrong passphrase"
    assert "12 characters" in call("policy_passphrase", passphrase=PASS, new_passphrase="short")["error"]
    assert call("policy_passphrase", passphrase=PASS, new_passphrase="another long passphrase")["ok"]
    assert not call("policy_set", policy=POLICY, passphrase=PASS)["ok"]
    assert call("policy_set", policy=POLICY, passphrase="another long passphrase")["ok"]


def test_hmc_client_hash_matches_agent():
    sys.path.insert(0, str(AGENT.parent))
    from app import agent as client
    req = {"verb": "policy_passphrase", "passphrase": PASS, "new_passphrase": "y" * 12}
    assert client.args_hash(req) == A.args_hash(req)


# ------------------------------------------------------------ HMC's Host policy fold
@pytest.fixture
def ui(env, admin, monkeypatch):
    from app import agent as client
    call, etc, *_ = env
    seen = []

    def transport(req, timeout):
        seen.append(json.dumps(req))
        return call(req.pop("verb"), **json.loads(json.dumps(req)))
    monkeypatch.setattr(client, "transport", transport)
    return admin, etc, seen


def form(**kw):
    d = {f"p.{k}": ", ".join(v) if isinstance(v, list) else (v or "") for k, v in POLICY.items()}
    return {**d, **kw}


def test_fold_shows_policy_and_first_save_sets_passphrase(ui):
    c, etc, seen = ui
    r = section(c, "system")
    assert r.status_code == 200 and "Host policy" in r.text and "no passphrase" in r.text
    r = c.post("/_hmc/admin/policy", data=form(**{"p.rootful": "hmtrip, hmtree", "passphrase": PASS}))
    assert r.status_code == 200 and "Host policy saved" in r.text and "rootful" in r.text
    assert json.loads((etc / "allow.json").read_text())["rootful"] == ["hmtrip", "hmtree"]
    assert "passphrase set" in section(c, "system") and PASS not in r.text      # the row's answer


def test_wrong_passphrase_shows_typed_values_not_the_passphrase(ui):
    c, etc, _ = ui
    c.post("/_hmc/admin/policy", data=form(passphrase=PASS))
    r = c.post("/_hmc/admin/policy", data=form(**{"p.rootful": "*", "passphrase": "guess guess guess"}))
    assert r.status_code == 400 and "wrong passphrase" in r.text
    assert 'value="*"' in r.text and "guess guess" not in r.text
    assert json.loads((etc / "allow.json").read_text())["rootful"] == []


def test_invalid_policy_from_the_form(ui):
    c, etc, _ = ui
    r = c.post("/_hmc/admin/policy", data=form(**{"p.registries": "localhost", "passphrase": PASS}))
    assert r.status_code == 400 and "ending in /" in r.text
    assert not (etc / "allow.json").exists()


def test_passphrase_never_in_hmc_audit(ui):
    c, _, _ = ui
    c.post("/_hmc/admin/policy", data=form(passphrase=PASS))
    c.post("/_hmc/admin/policy/passphrase", data={"passphrase": PASS, "new_passphrase": "another long passphrase"})
    from app import db
    con = db.connect()
    try:
        rows = [" ".join(str(x) for x in r) for r in con.execute("select * from audit").fetchall()]
    finally:
        con.close()
    assert any("agent.policy_set" in r for r in rows) and any("agent.policy_passphrase" in r for r in rows)
    assert not any(PASS in r or "another long" in r for r in rows)


def test_change_passphrase_from_the_page(ui):
    c, *_ = ui
    c.post("/_hmc/admin/policy", data=form(passphrase=PASS))
    r = c.post("/_hmc/admin/policy/passphrase", data={"passphrase": "nope nope nope", "new_passphrase": "x" * 12})
    assert r.status_code == 400 and "wrong passphrase" in r.text
    r = c.post("/_hmc/admin/policy/passphrase", data={"passphrase": PASS, "new_passphrase": "x" * 12})
    assert r.status_code == 200 and "passphrase changed" in r.text


def test_agent_unreachable_leaves_the_page_working(admin, monkeypatch):
    from app import agent as client

    def gone(req, timeout):
        raise client.Unreachable("agent unreachable: No such file")
    monkeypatch.setattr(client, "transport", gone)
    r = section(admin, "system")
    assert r.status_code == 200 and "unreachable" in r.text and "Load tests" in r.text


def test_policy_routes_admin_only(client):
    for path in ("/_hmc/admin/policy", "/_hmc/admin/policy/passphrase"):
        r = client.post(path, data={}, follow_redirects=False)
        assert r.status_code in (302, 303, 401, 403)


# ------------------------------------------------------------ S7a D4 host grants
GRANT = {"bckp": {"paths": {"/": "ro"}, "devices": ["/dev/fuse"], "capabilities": ["SYS_ADMIN"]}}


def test_a_save_keeps_the_files_host_grant_and_never_takes_one(env):
    call, etc, *_ = env
    (etc / "allow.json").write_text(json.dumps({**POLICY, "host": GRANT}))
    assert call("policy")["out"]["policy"]["host"] == GRANT
    r = call("policy_set", policy={**POLICY, "host": {"hmc": {"paths": {"/": "rw"}}}}, passphrase=PASS)
    assert r["ok"], r
    assert json.loads((etc / "allow.json").read_text())["host"] == GRANT
    assert "host" not in r["out"]["changed"]
    assert call("policy_set", policy={**POLICY, "rootful": ["bckp"]}, passphrase=PASS)["ok"]
    assert json.loads((etc / "allow.json").read_text())["host"] == GRANT


def test_fold_lists_host_grants_read_only(ui):
    c, etc, _ = ui
    r = section(c, "system")
    assert "Host grants: none" in r.text
    (etc / "allow.json").write_text(json.dumps({**POLICY, "host": GRANT}))
    r = section(c, "system")
    assert ">Host grants</h" in r.text and "/ ro" in r.text and "/dev/fuse" in r.text
    assert 'name="p.host"' not in r.text


# ------------------------------------------------------------ S7a D4a shipped grants
SHIPPED = {"registries": ["ghcr.io/nicotsx/zerobyte"], "rootful": ["bckp"], "host_network": [],
           "host": {"bckp": {"paths": {"/": "ro", "/data/backups": "rw"}, "devices": ["/dev/fuse"],
                             "capabilities": ["SYS_ADMIN"]}}}
BCKP = {"image": "ghcr.io/nicotsx/zerobyte:v0.43.0", "rootful": True, "capabilities": ["SYS_ADMIN"],
        "host": {"paths": [{"path": "/", "mount": "/host_root", "readonly": True}], "devices": ["/dev/fuse"]}}


def test_shipped_grants_admit_the_catalogue_with_no_root_edit(env):
    """the release carries what its catalogue needs; a fresh allow.json
    with none of it still validates zerobyte."""
    _, etc, *_ = env
    (etc / "allow.json").write_text(json.dumps(POLICY))
    file = A.load(A.ALLOW, A.DEFAULT_ALLOW)
    with pytest.raises(A.Refused):
        A.validate("bckp", BCKP, A.effective(file))          # nothing shipped yet
    (etc / "grants.json").write_text(json.dumps(SHIPPED))
    allow = A.effective(file)
    assert A.validate("bckp", BCKP, allow)["host"]["devices"] == ["/dev/fuse"]
    assert allow["registries"] == ["localhost/", "ghcr.io/nicotsx/zerobyte"]
    assert allow["middlewares"] == POLICY["middlewares"]    # the rest is the file's alone
    with pytest.raises(A.Refused, match="not in bckp's host grant"):
        A.validate("bckp", {**BCKP, "host": {"paths": [{"path": "/etc", "mount": "/e", "readonly": True}]}}, allow)


def test_a_file_grant_replaces_the_shipped_one_for_its_app(env):
    _, etc, *_ = env
    (etc / "grants.json").write_text(json.dumps(SHIPPED))
    (etc / "allow.json").write_text(json.dumps({**POLICY, "rootful": ["x"], "host": GRANT | {"bckp": {"paths": {"/srv": "ro"}}}}))
    allow = A.effective(A.load(A.ALLOW, A.DEFAULT_ALLOW))
    assert allow["host"]["bckp"] == {"paths": {"/srv": "ro"}}
    assert allow["rootful"] == ["x", "bckp"]


def test_policy_reports_shipped_and_a_save_never_writes_them(env):
    call, etc, *_ = env
    (etc / "grants.json").write_text(json.dumps(SHIPPED))
    out = call("policy")["out"]
    assert out["shipped"] == SHIPPED and out["policy"]["host"] == {}
    assert call("policy_set", policy=POLICY, passphrase=PASS)["ok"]
    saved = json.loads((etc / "allow.json").read_text())
    assert saved["host"] == {} and saved["rootful"] == [] and "ghcr.io/nicotsx/zerobyte" not in saved["registries"]


def test_fold_lists_shipped_grants_read_only(ui):
    c, etc, _ = ui
    (etc / "grants.json").write_text(json.dumps(SHIPPED))
    r = section(c, "system")
    assert "This release also allows its catalogue: 1 image repository; rootful: bckp." in r.text
    assert "<td>release</td>" in r.text and "/dev/fuse" in r.text
    (etc / "allow.json").write_text(json.dumps({**POLICY, "host": GRANT}))
    assert "<td>allow.json</td>" in section(c, "system")
