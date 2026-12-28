"""S3 central admin (docs/architecture.md §C/§C2): refs, holdings and the never-store rule. A holding is a
binding (contract 2.0): an app reads the household value from `app/state`, nothing is sent to it,
so the apps here are rows in HMC's own tables.
"""
import json
import sqlite3
import time

import pytest

from conftest import ADMIN, login, setup_admin, section
from app import web  # noqa: F401  loads settings before central: central -> registry -> settings -> central.fp
from app import appstate, central, config, db, vault

ITEMS = [{"key": "openai_key", "layer": "instance", "type": "secret", "ref": "llm",
          "label": "OpenAI key", "group": "ai"}]
TZ = [{"key": "timezone", "layer": "instance", "type": "string", "ref": "hm/timezone", "label": "Timezone"}]
SECRET = "sk-test-TOPSECRETVALUE"


def _enroll(con, name, items=ITEMS):
    contract = {
        "contract": "2.0", "app": name, "name": f"HM{name}", "version": "0.1.0",
        "base_path": f"/{name}", "health": "healthz", "managed_by": "hmc",
        "anonymous": False, "sso": {"accepts": "hm-access/1"}, "settings": items,
    }
    con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (name, contract["name"], f"http://127.0.0.1:9/{name}/",
                 contract["base_path"], json.dumps(contract), "enrolled", "{}", int(time.time())))


def _read(name):
    """What the app reads from `app/state`, as HMC computes it."""
    con = db.connect()
    try:
        return appstate.state(con, con.execute("SELECT * FROM apps WHERE app=?", (name,)).fetchone())["settings"]
    finally:
        con.close()


def _db_bytes(tmp_path) -> bytes:
    out = (tmp_path / "hmc.sqlite").read_bytes()
    wal = tmp_path / "hmc.sqlite-wal"
    if wal.exists():
        out += wal.read_bytes()
    return out


def _two_apps():
    con = db.connect()
    try:
        _enroll(con, "appa")
        _enroll(con, "appb")
    finally:
        con.close()


def _hold(*apps):
    """What install, enroll, update and start do (central.HELD)."""
    con = db.connect()
    try:
        for name in apps:
            central.hold_household(con, ADMIN, name)
    finally:
        con.close()


KEY_A = bytes(range(32))          # synthetic keys, never a real one
KEY_B = bytes(range(32, 64))


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(config, "SECRETS_KEY", KEY_A)
    return KEY_A


def test_no_app_holds_a_provider_key_and_it_is_never_stored_in_clear(admin, keyed, tmp_path, caplog):
    """Contract 2.21: the gateway calls with the household key; an app declaring one reads nothing."""
    _two_apps()
    r = admin.post("/_hmc/admin/refs/llm/openai", data={"base_url": "https://api.openai.com/v1", "secret": SECRET})
    assert r.status_code == 200, r.text
    assert SECRET not in r.text
    _hold("appa", "appb")
    assert _read("appa")["openai_key"] is None and _read("appb")["openai_key"] is None
    con = db.connect()
    try:
        assert central.holdings_for_ref(con, "llm/openai") == []
        audit_rows = con.execute("SELECT detail FROM audit").fetchall()
    finally:
        con.close()
    assert not any(SECRET in row["detail"] for row in audit_rows)
    assert SECRET.encode() not in _db_bytes(tmp_path)
    assert SECRET not in caplog.text
    # HMC#76: the monthly JSONL files hold the same events, so the same check
    files = list((tmp_path / "audit").glob("*.jsonl"))
    assert files and not any(SECRET.encode() in p.read_bytes() for p in files)


def test_a_holding_changes_the_app_state_version(admin, keyed):
    """A household change reaches an app because its `app/state` version moves (the long poll wakes)."""
    assert admin.post("/_hmc/admin/refs/hm/timezone", data={"value": "Europe/Berlin"}).status_code == 200
    con = db.connect()
    try:
        _enroll(con, "appa", TZ)
        row = con.execute("SELECT * FROM apps WHERE app='appa'").fetchone()
        before = appstate.state(con, row)["version"]
        central.create_holding(con, ADMIN, "appa", "timezone", "hm/timezone")
        assert appstate.state(con, row)["version"] != before
        assert central.holding(con, "appa", "timezone")["status"] == "ok"
        central.release_holding(con, ADMIN, "appa", "timezone")
        assert central.holding(con, "appa", "timezone") is None
        assert appstate.state(con, row)["version"] == before
    finally:
        con.close()


def test_uninstall_deletes_holdings(admin):
    con = db.connect()
    try:
        _enroll(con, "appa", TZ)
    finally:
        con.close()
    _hold("appa")
    con = db.connect()
    try:
        assert central.holdings_for_app(con, "appa")
    finally:
        con.close()
    con = db.connect()
    try:
        central.delete_app_holdings(con, "appa")     # what Uninstall calls (ops.py)
        assert central.holdings_for_app(con, "appa") == []
    finally:
        con.close()


def test_audit_rows_carry_fp_and_key_names_only(admin):
    con = db.connect()
    try:
        _enroll(con, "appa")
    finally:
        con.close()
    admin.post("/_hmc/admin/refs/llm/openai", data={"base_url": "", "secret": SECRET})
    con = db.connect()
    try:
        rows = con.execute("SELECT action, target, detail FROM audit WHERE action='ref-set'").fetchall()
    finally:
        con.close()
    assert rows
    for row in rows:
        assert SECRET not in row["detail"]
        assert row["target"] == "llm/openai"
        assert row["detail"].startswith("fp=") or row["detail"] == "fp=-"


def test_non_admin_refused_on_new_pages_and_posts(admin):
    con = db.connect()
    try:
        _enroll(con, "appa")
    finally:
        con.close()
    admin.post("/_hmc/people/new", data={"handle": "marta", "passphrase": "maple river onyx tulip"})
    admin.cookies.clear()
    login(admin, "marta", "maple river onyx tulip")
    for method, path, data in (
        ("get", "/_hmc/admin/refs", None),
        ("get", "/_hmc/admin/refs/llm/openai", None),
        ("post", "/_hmc/admin/refs/llm/openai", {"base_url": ""}),
        ("get", "/_hmc/admin/apps/appa", None),
        ("post", "/_hmc/admin/apps/appa", {"mode:openai_key": "literal"}),
    ):
        r = getattr(admin, method)(path, data=data) if data is not None else getattr(admin, method)(path)
        assert r.status_code == 404, (method, path, r.status_code)


def test_literal_write_is_hmcs_stored_value_and_sealed(admin, keyed, tmp_path):
    """A secret with no central ref is the app's own: typed on its Plugin settings, sealed."""
    con = db.connect()
    try:
        _enroll(con, "appa", ITEMS + [{"key": "bot_token", "layer": "instance", "type": "secret", "label": "Bot"}])
    finally:
        con.close()
    literal = "literal-value-not-central"
    r = admin.post("/_hmc/admin/apps/appa?place=plugins",
                   data={"mode:bot_token": "literal", "value:bot_token": literal}, follow_redirects=False)
    assert r.status_code == 303, r.text
    assert "m=saved" in r.headers["location"]
    assert _read("appa")["bot_token"] == literal
    assert literal.encode() not in _db_bytes(tmp_path)      # a secret is sealed (vault.py)


def test_a_central_item_is_not_on_the_app_page_and_a_post_cannot_set_it(admin, keyed):
    """The OpenAI key is HMC Settings' alone; a form naming it writes nothing and binds nothing."""
    con = db.connect()
    try:
        _enroll(con, "appa", ITEMS + [{"key": "bot_token", "layer": "instance", "type": "secret", "label": "Bot"}])
    finally:
        con.close()
    _hold("appa")
    for place in ("plugins", "app"):
        page = admin.get(f"/_hmc/admin/apps/appa?place={place}").text
        assert "openai_key" not in page and "OpenAI key" not in page
    admin.post("/_hmc/admin/apps/appa?place=plugins", data={"mode:openai_key": "literal", "value:openai_key": "x"})
    con = db.connect()
    try:
        assert central.holding(con, "appa", "openai_key") is None
        assert con.execute("SELECT COUNT(*) FROM app_values WHERE app='appa' AND key='openai_key'").fetchone()[0] == 0
    finally:
        con.close()


def test_tron_is_retired_to_auto_and_no_page_sets_data_theme(admin):
    # 4.01.0: Tron went; a stored or posted tron is Auto and the device decides.
    admin.post("/_hmc/admin/refs/hm/theme", data={"value": "tron"})
    con = db.connect()
    try:
        assert central.ref_fields(central.get_ref(con, "hm/theme")) == {"value": "auto"}
    finally:
        con.close()
    page = admin.get("/_hmc/account").text
    assert "data-theme" not in page and "tron." not in page


def test_household_light_or_dark_follows_the_device(admin):
    """light and dark are the device's; a stored Dark becomes Auto."""
    con = db.connect()
    try:
        central.upsert_ref(con, ADMIN, "hm/theme", {"value": "dark"}, None)
    finally:
        con.close()
    assert "data-theme" not in admin.get("/_hmc/account").text
    db.init()
    con = db.connect()
    try:
        assert central.ref_fields(con.execute("SELECT * FROM refs WHERE id='hm/theme'").fetchone()) == {"value": "auto"}
    finally:
        con.close()


def test_save_without_changes_writes_nothing(admin):
    # Only what changed is stored: a Save that re-sent the form would turn every setting into a
    # stored page value (source `page`) although the admin changed nothing.
    con = db.connect()
    try:
        _enroll(con, "appa")
    finally:
        con.close()
    r = admin.post("/_hmc/admin/apps/appa", data={"mode:openai_key": "literal", "value:openai_key": ""},
                   follow_redirects=False)
    assert r.status_code == 303
    con = db.connect()
    try:
        assert con.execute("SELECT COUNT(*) FROM app_values WHERE app='appa'").fetchone()[0] == 0
    finally:
        con.close()


def test_the_app_detail_draws_configuration_only_where_an_item_is_placed(admin):
    """An app whose only item has a central ref has no Plugins row; a secret of its own puts one there."""
    con = db.connect()
    try:
        _enroll(con, "appa")
        _enroll(con, "appb", ITEMS + [{"key": "bot_token", "layer": "instance", "type": "secret", "label": "Bot"}])
    finally:
        con.close()
    assert "/_hmc/registry/appa/plugins" not in admin.get("/_hmc/registry/appa").text
    detail = admin.get("/_hmc/registry/appb").text
    assert "/_hmc/registry/appb/plugins" in detail and "/_hmc/admin/apps/appb?place=app" in detail
    assert "/_hmc/admin/apps/appb?place=plugins&amp;fragment=1" in admin.get("/_hmc/registry/appb/plugins").text


def test_refs_are_dropdowns_and_refuse_a_value_off_the_list(admin):
    page = section(admin, "settings")
    assert 'name="base_url"' not in page
    assert '<option value="Europe/Berlin"' in page and "/_hmc/admin/refs/hm/theme" not in page
    assert 'data-detect="tz"' in page
    r = admin.post("/_hmc/admin/refs/hm/timezone", data={"value": "Mars/Olympus"})
    assert r.status_code == 400
    con = db.connect()
    try:
        assert central.get_ref(con, "hm/timezone") is None
    finally:
        con.close()


# --- HMC#60: central secrets stored encrypted --------------------------------

def test_stored_seal_open_round_trip(keyed):
    blob = vault.seal("llm/openai", SECRET)
    assert blob.startswith("v1:") and SECRET not in blob
    assert vault.open_("llm/openai", blob) == SECRET
    assert vault.seal("llm/openai", SECRET) != blob   # fresh nonce each time


def test_stored_open_fails_on_wrong_ref_other_key_and_tamper(keyed, monkeypatch):
    blob = vault.seal("llm/openai", SECRET)
    assert vault.open_("hm/theme", blob) is None                       # associated data = ref id
    flipped = blob[:-4] + ("AAAA" if not blob.endswith("AAAA") else "BBBB")
    assert vault.open_("llm/openai", flipped) is None
    for junk in ("", "v2:" + blob[3:], "v1:not base64!", "v1:AAAA", None):
        assert vault.open_("llm/openai", junk) is None
    monkeypatch.setattr(config, "SECRETS_KEY", KEY_B)
    assert vault.open_("llm/openai", blob) is None


def test_stored_no_key_seals_and_opens_nothing(monkeypatch):
    monkeypatch.setattr(config, "SECRETS_KEY", KEY_A)
    blob = vault.seal("llm/openai", SECRET)
    monkeypatch.setattr(config, "SECRETS_KEY", None)
    assert vault.seal("llm/openai", SECRET) is None
    assert vault.open_("llm/openai", blob) is None


def test_stored_key_parsing_accepts_both_alphabets_and_refuses_the_rest(caplog):
    import base64
    raw = bytes([251, 255] * 16)       # encodes differently in standard and urlsafe
    assert config._secrets_key(base64.b64encode(raw).decode()) == raw
    assert config._secrets_key(base64.urlsafe_b64encode(raw).decode()) == raw
    assert config._secrets_key(None) is None and config._secrets_key("") is None
    bad = "c2hvcnQ="                   # base64 of 5 bytes
    assert config._secrets_key(bad) is None
    assert config._secrets_key("%%%not-base64%%%") is None
    assert "HMC_SECRETS_KEY" in caplog.text and bad not in caplog.text


def test_stored_upsert_keeps_ciphertext_not_plaintext(admin, keyed, tmp_path):
    admin.post("/_hmc/admin/refs/llm/openai", data={"secret": SECRET})
    con = db.connect()
    try:
        ref = central.get_ref(con, "llm/openai")
        enc = ref["secret_enc"]
        assert enc and enc.startswith("v1:") and vault.open_("llm/openai", enc) == SECRET
        audit_rows = con.execute("SELECT detail FROM audit").fetchall()
    finally:
        con.close()
    assert SECRET.encode() not in _db_bytes(tmp_path)
    assert not any(SECRET in r["detail"] or enc in r["detail"] for r in audit_rows)
    page = admin.get("/_hmc/admin/refs/llm/openai").text + section(admin, "settings")
    assert SECRET not in page and enc not in page and "Stored encrypted" in page


def test_stored_save_without_a_new_secret_keeps_it(admin, keyed):
    admin.post("/_hmc/admin/refs/llm/openai", data={"secret": SECRET})
    admin.post("/_hmc/admin/refs/llm/openai", data={"base_url": "https://x.example/v1"})
    con = db.connect()
    try:
        assert vault.open_("llm/openai", central.get_ref(con, "llm/openai")["secret_enc"]) == SECRET
    finally:
        con.close()


def test_a_provider_key_held_before_2_21_is_released_at_start(admin, keyed):
    con = db.connect()
    try:
        _enroll(con, "appa")
    finally:
        con.close()
    admin.post("/_hmc/admin/refs/llm/openai", data={"secret": SECRET})
    con = db.connect()
    try:
        central.create_holding(con, ADMIN, "appa", "openai_key", "llm/openai")
        assert _read("appa")["openai_key"] is None      # withheld even while the old row exists
        central.hold_all(con)
        assert central.holding(con, "appa", "openai_key") is None
    finally:
        con.close()


def test_without_a_key_a_holding_reads_nothing_until_the_value_is_stored(admin):
    con = db.connect()
    try:
        _enroll(con, "appa")
    finally:
        con.close()
    assert config.SECRETS_KEY is None
    admin.post("/_hmc/admin/refs/llm/openai", data={"secret": SECRET})
    con = db.connect()
    try:
        assert central.get_ref(con, "llm/openai")["secret_enc"] is None
        assert not central.holds_value(con, "llm/openai")
        central.create_holding(con, ADMIN, "appa", "openai_key", "llm/openai")
    finally:
        con.close()
    assert _read("appa")["openai_key"] is None
    assert "Not stored: typed values are dropped" in admin.get("/_hmc/admin/refs/llm/openai").text


def test_stored_fingerprint_mismatch_is_not_served(admin, keyed):
    admin.post("/_hmc/admin/refs/llm/openai", data={"secret": SECRET})
    con = db.connect()
    try:
        # a ciphertext that opens, but to a value other than the one the fingerprint names
        con.execute("UPDATE refs SET secret_enc=? WHERE id='llm/openai'",
                    (vault.seal("llm/openai", "sk-test-ANOTHERVALUE"),))
        row = central.get_ref(con, "llm/openai")
        assert central.ref_value(row, "llm/openai") is None
    finally:
        con.close()


def test_stored_forget_clears_the_value_keeps_the_fingerprint(admin, keyed):
    admin.post("/_hmc/admin/refs/llm/openai", data={"secret": SECRET})
    page = admin.get("/_hmc/admin/refs/llm/openai").text
    assert "Forget stored value" in page and "/_hmc/admin/refs/llm/openai/forget" in page
    r = admin.post("/_hmc/admin/refs/llm/openai/forget")
    assert r.status_code == 200, r.text
    assert "Not stored yet: type it once to store it" in r.text and "Forget stored value" not in r.text
    con = db.connect()
    try:
        ref = central.get_ref(con, "llm/openai")
        assert ref["secret_enc"] is None and ref["secret_fp"] == central.fp(SECRET)
        row = con.execute("SELECT actor, target, detail FROM audit WHERE action='ref-forget'").fetchone()
        assert row["target"] == "llm/openai" and row["detail"] == f"fp={central.fp(SECRET)}"
    finally:
        con.close()


def test_stored_forget_is_admin_only_and_secret_refs_only(admin, keyed):
    assert admin.post("/_hmc/admin/refs/hm/theme/forget").status_code == 404
    assert admin.post("/_hmc/admin/refs/nope/forget").status_code == 404
    admin.post("/_hmc/logout")
    r = admin.post("/_hmc/admin/refs/llm/openai/forget", follow_redirects=False)
    assert r.status_code in (302, 303, 401)


def test_ref_and_forget_as_json(admin, keyed):
    """HMC#554: a ref's page and Forget stored value for a native app; secrets only, fingerprint kept."""
    admin.post("/_hmc/admin/refs/llm/openai", data={"secret": SECRET})
    r = admin.get("/_hmc/api/settings/refs/llm/openai").json()
    assert (r["secret"], r["set"], r["stored"], r["fp"]) == (True, True, True, central.fp(SECRET))
    assert SECRET not in json.dumps(r)
    r = admin.post("/_hmc/api/settings/refs/llm/openai/forget").json()
    assert (r["set"], r["stored"], r["fp"]) == (True, False, central.fp(SECRET))
    assert admin.get("/_hmc/api/settings/refs/hm/theme").json()["secret"] is False
    assert admin.post("/_hmc/api/settings/refs/hm/theme/forget").status_code == 404
    assert admin.get("/_hmc/api/settings/refs/nope").status_code == 404
