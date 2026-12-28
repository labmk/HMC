"""Model shutdowns (HMC#491, docs/operations.md): a pasted notice dates the catalogue's models,
Needs attention warns, and on the day their users move to the replacement."""
import datetime

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import db, models, retire
from conftest import section

# OpenAI's notice of 2026-11-25, as it arrived (the sender's address left out).
NOTICE = """We're writing with a reminder that API access to the following models will end on December 11, 2026:
GPT-5
GPT-5 mini
GPT-5 nano
GPT-5 pro
o3
o3-pro
To avoid any disruption, we recommend migrating to the replacement models here before the shutdown date.
For help migrating to the GPT-6.2 series, try the OpenAI Docs skill."""

DAY = datetime.date(2026, 12, 11)


def _con():
    return db.connect()


def _add(con, *names):
    for n in names:
        con.execute("INSERT OR IGNORE INTO models_catalogue(model, backend, purposes_json) VALUES (?, 'openai', ?)",
                    (n, '["text.ask", "text.extract"]'))


def test_the_notice_dates_exactly_the_models_it_names(client):
    con = _con()
    try:
        _add(con, "gpt-5", "gpt-5-mini", "gpt-5-nano", "gpt-5.1", "o3", "gpt-6.2")
        got = retire.parse(con, NOTICE)
        assert got["date"] == "2026-12-11"
        assert {m for m, _ in got["models"]} == {"gpt-5", "gpt-5-mini", "gpt-5-nano", "o3"}
        only = retire.parse(con, "GPT-5 mini ends on 2026-12-11.")
        assert [m for m, _ in only["models"]] == ["gpt-5-mini"]      # not gpt-5 too
        assert retire.parse(con, "gpt-5.1 retires 11 December 2026")["models"] == [("gpt-5.1", "openai")]
    finally:
        con.close()


def test_a_notice_without_a_model_or_a_date_stores_nothing(client):
    con = _con()
    try:
        _add(con, "gpt-5")
        for text in ("Nothing here ends on December 11, 2026.", "GPT-5 ends soon."):
            try:
                retire.note_notice(con, "t", text)
                raise AssertionError(text)
            except ValueError:
                pass
        assert not retire.retiring(con)
    finally:
        con.close()


def test_a_replacement_is_a_catalogue_model_that_does_not_retire_first(client):
    con = _con()
    try:
        _add(con, "gpt-5", "gpt-5-mini", "gpt-6.2")
        retire.note_notice(con, "t", NOTICE)
        for bad in ("gpt-5", "gpt-5-mini", "gpt-9"):
            try:
                retire.note(con, "t", "openai", "gpt-5", "2026-12-11", bad)
                raise AssertionError(bad)
            except ValueError:
                pass
        retire.note(con, "t", "openai", "gpt-5", "2026-12-11", "gpt-6.2")
        assert "gpt-6.2" in retire.replacements(con, "openai", "gpt-5")
        assert "gpt-5-mini" not in retire.replacements(con, "openai", "gpt-5")
        assert con.execute("SELECT count(*) FROM audit WHERE action='models.shutdown'").fetchone()[0] == 3
        retire.note(con, "t", "openai", "gpt-5", "")                          # an empty date clears it
        assert [m["model"] for m in retire.retiring(con)] == ["gpt-5-mini"]
    finally:
        con.close()


def test_attention_warns_and_the_day_moves_every_user(client, monkeypatch):
    con = _con()
    try:
        _add(con, "gpt-5", "gpt-5-mini", "gpt-6.2")
        models.save(con, "t", {"text.ask": models.check("text.ask", "openai", "gpt-5", "", False)},
                    {"text.ask": False})
        monkeypatch.setattr(models, "declared", lambda con: {"text.extract": ["hmfin"], "text.ask": []})
        models.set_override(con, "t", "hmfin", "text.extract",
                            models.check("text.extract", "openai", "gpt-5-mini", "", False), False)
        retire.note_notice(con, "t", NOTICE)
        retire.note(con, "t", "openai", "gpt-5", "2026-12-11", "gpt-6.2")

        assert retire.attention_items(con, DAY - datetime.timedelta(days=31)) == []
        soon = {i["key"]: i for i in retire.attention_items(con, DAY - datetime.timedelta(days=10))}
        assert soon["shutdown:openai:gpt-5"]["severity"] == "yellow"
        assert "switches to gpt-6.2" in soon["shutdown:openai:gpt-5"]["text"]
        assert soon["shutdown:openai:gpt-5-mini"]["severity"] == "red"            # no replacement chosen

        assert retire.switch(con, DAY - datetime.timedelta(days=1)) == []
        moved = retire.switch(con, DAY)
        assert moved == ["household: text.ask gpt-5 -> gpt-6.2"]
        assert models.current(con)["text.ask"]["value"]["model"] == "gpt-6.2"
        assert models.overrides(con)[("hmfin", "text.extract")]["value"]["model"] == "gpt-5-mini"   # stays, red
        late = {i["key"]: i for i in retire.attention_items(con, DAY)}
        assert set(late) == {"shutdown:openai:gpt-5-mini"} and late["shutdown:openai:gpt-5-mini"]["severity"] == "red"
        assert retire.switch(con, DAY) == []                     # once
        assert con.execute("SELECT actor FROM audit WHERE action='models.shutdown-switch'").fetchone()[0] == "hmc"
    finally:
        con.close()


def test_the_models_page_reads_a_pasted_notice(admin):
    con = _con()
    try:
        _add(con, "gpt-5", "gpt-6.2")
    finally:
        con.close()
    page = section(admin, "settings")
    assert 'action="/_hmc/admin/models/shutdowns/notice"' in page
    r = admin.post("/_hmc/admin/models/shutdowns/notice", data={"notice": NOTICE})
    assert r.status_code == 200 and "Shutdown on 2026-12-11 noted for gpt-5." in r.text
    assert '<option value="gpt-6.2">gpt-6.2</option>' in r.text
    r = admin.post("/_hmc/admin/models/shutdowns",
                   data={"backend": "openai", "model": "gpt-5", "retires_on": "2026-12-11", "replacement": "gpt-6.2"})
    assert r.status_code == 200 and "gpt-5: shutdown saved." in r.text
    r = admin.post("/_hmc/admin/models/shutdowns/notice", data={"notice": "nothing"})
    assert r.status_code == 400 and "names no cloud model" in r.text and ">nothing</textarea>" in r.text


def test_shutdowns_as_json(admin):
    """HMC#554: the Model shutdowns fold for a native app: read, paste a notice, set, clear."""
    con = _con()
    try:
        _add(con, "gpt-5", "gpt-6.2")
    finally:
        con.close()
    assert admin.get("/_hmc/api/models/shutdowns").json() == {"shutdowns": []}
    r = admin.post("/_hmc/api/models/shutdowns/notice", json={"notice": NOTICE})
    assert r.json() == {"date": "2026-12-11", "models": ["gpt-5"]}
    assert admin.post("/_hmc/api/models/shutdowns/notice", json={"notice": "nothing"}).status_code == 400
    r = admin.put("/_hmc/api/models/shutdowns", json={"backend": "openai", "model": "gpt-5",
                                                       "retires_on": "2026-12-11", "replacement": "gpt-6.2"})
    (row,) = r.json()["shutdowns"]
    assert (row["model"], row["retires_on"], row["replacement"]) == ("gpt-5", "2026-12-11", "gpt-6.2")
    assert "gpt-6.2" in row["replacements"] and "gpt-5" not in row["replacements"]
    assert admin.put("/_hmc/api/models/shutdowns", json={"backend": "openai", "model": "nope",
                                                          "retires_on": "2026-12-11"}).status_code == 404
    r = admin.put("/_hmc/api/models/shutdowns", json={"backend": "openai", "model": "gpt-5", "retires_on": ""})
    assert r.json() == {"shutdowns": []}
    admin.post("/_hmc/logout")
    assert admin.get("/_hmc/api/models/shutdowns").status_code == 401
