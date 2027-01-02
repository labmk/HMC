"""The model feed (HMC#512): a published hm-models/1 file adds models, newer prices and shutdown
dates; a second poll of the same file changes nothing; the household's own choices stay."""
import http.server
import json
import threading

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import db, modelfeed, retire, settings
from conftest import section

DAY = 86400


def _feed(*models, version="0.00.2"):
    return {"schema": "hm-models/1", "version": version, "models": list(models)}


def _m(mid, retires_on=None, replacement=None, price=None, functions=("text.ask", "text.extract")):
    return {"provider": "openai", "id": mid, "functions": list(functions), "price": price,
            "released": None, "retires_on": retires_on, "replacement": replacement}


def _get(doc):
    return lambda url: json.dumps(doc).encode()


def _row(con, model):
    return con.execute("SELECT * FROM models_catalogue WHERE backend='openai' AND model=?", (model,)).fetchone()


def _held(con, model, price_as_of=""):
    con.execute("INSERT OR IGNORE INTO models_catalogue(model, backend, purposes_json, price_in, price_out, price_unit, "
                "price_as_of) VALUES (?, 'openai', '[\"text.ask\"]', 1.0, 2.0, 'USD per 1M tokens', ?)",
                (model, price_as_of))


def test_one_poll_adds_the_model_and_the_retirement_and_a_second_changes_nothing(client):
    con = db.connect()
    try:
        settings.put(con, "admin", modelfeed.KEY, "http://feed.invalid/models.json")
        _held(con, "gpt-5", "2026-11-12")
        doc = _feed(_m("gpt-6.2-sol", price={"in": 2.5, "out": 9.0, "currency": "USD", "as_of": "2026-11-29"}),
                    _m("gpt-5", retires_on="2026-12-11", replacement="gpt-6.2-sol"))
        s = modelfeed.poll(con, now=1_000_000, get=_get(doc))
        assert s["error"] == "" and s["version"] == "0.00.2"
        new = _row(con, "gpt-6.2-sol")
        assert new and (new["price_in"], new["price_out"], new["price_as_of"]) == (2.5, 9.0, "2026-11-29")
        assert json.loads(new["review_purposes_json"]) == ["text.extract", "text.ask"]
        old = _row(con, "gpt-5")
        assert (old["retires_on"], old["replacement"]) == ("2026-12-11", "gpt-6.2-sol")
        assert s["changed"] == ["gpt-6.2-sol added", "gpt-5 shuts down on 2026-12-11"]
        assert [m["model"] for m in retire.retiring(con)] == ["gpt-5"]
        before = con.execute("SELECT count(*) FROM audit").fetchone()[0]
        assert modelfeed.poll(con, now=1_000_000 + 10, get=_get(doc))["fetched"] == 1_000_000   # not due
        s = modelfeed.poll(con, now=1_000_000 + DAY, get=_get(doc))
        assert s["changed"] == ["gpt-6.2-sol added", "gpt-5 shuts down on 2026-12-11"]          # last change kept
        assert con.execute("SELECT count(*) FROM audit").fetchone()[0] == before
        assert modelfeed.apply(con, doc) == []                                                    # idempotent too
    finally:
        con.close()


def test_the_household_keeps_its_price_its_replacement_and_its_removals(client):
    con = db.connect()
    try:
        _held(con, "gpt-4.1", "2026-12-01")      # priced by the household after the feed's date
        _held(con, "gpt-5")
        _held(con, "gpt-5.1")
        _held(con, "o3")
        retire.note(con, "admin", "openai", "gpt-5", "2026-12-11", "gpt-5.1")
        _held(con, "gpt-4o")
        con.execute("UPDATE models_catalogue SET removed_at='2026-11-20' WHERE model='gpt-4o'")
        doc = _feed(_m("gpt-4.1", price={"in": 9.0, "out": 9.0, "currency": "USD", "as_of": "2026-11-29"}),
                    _m("gpt-5", retires_on="2026-12-11", replacement="o3"),
                    _m("gpt-4o", price={"in": 9.0, "out": 9.0, "currency": "USD", "as_of": "2026-11-29"}),
                    _m("mistral-x", functions=("text.ask",)) | {"provider": "mistral"})
        assert modelfeed.apply(con, doc) == []
        assert _row(con, "gpt-4.1")["price_in"] == 1.0
        assert _row(con, "gpt-5")["replacement"] == "gpt-5.1"
        assert _row(con, "gpt-4o")["removed_at"] == "2026-11-20"
        assert con.execute("SELECT count(*) FROM models_catalogue WHERE model='mistral-x'").fetchone()[0] == 0
    finally:
        con.close()


def test_a_bad_or_unreachable_feed_changes_nothing_and_says_why(client):
    con = db.connect()
    try:
        settings.put(con, "admin", modelfeed.KEY, "http://feed.invalid/models.json")
        s = modelfeed.poll(con, now=5, get=lambda url: b'{"schema": "other"}')
        assert s["error"] == "the feed is not hm-models/1" and "sha" not in s

        def down(url):
            raise OSError("connection refused")
        assert modelfeed.poll(con, now=5 + DAY, get=down)["error"] == "connection refused"
        settings.put(con, "admin", modelfeed.KEY, "")
        assert modelfeed.poll(con, now=5 + 9 * DAY, force=True, get=down)["error"] == "connection refused"   # off: untouched
    finally:
        con.close()


def test_the_feed_url_refuses_credentials(client):
    con = db.connect()
    try:
        for bad in ("ftp://host/models.json", "https://user:pw@host/models.json", "models.json"):
            try:
                settings.put(con, "admin", modelfeed.KEY, bad)
            except ValueError:
                continue
            raise AssertionError(bad)
    finally:
        con.close()


def test_the_models_page_saves_fetches_and_shows_the_feed(admin):
    body = json.dumps(_feed(_m("gpt-6.2-sol"), version="0.00.7")).encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        page = section(admin, "settings")
        assert 'action="/_hmc/admin/models/feed"' in page and "Off: new models" in page
        url = f"http://127.0.0.1:{srv.server_port}/models.json"
        r = admin.post("/_hmc/admin/models/feed", data={"url": url})
        assert r.status_code == 200 and "Model feed 0.00.7 read." in r.text
        assert "version 0.00.7" in r.text and "gpt-6.2-sol added" in r.text
        r = admin.post("/_hmc/admin/models/feed", data={"url": "https://u:p@host/x"})
        assert r.status_code == 400 and "Model feed: an http(s) URL" in r.text
        r = admin.post("/_hmc/admin/models/feed", data={"url": ""})
        assert r.status_code == 200 and "Model feed off." in r.text
    finally:
        srv.shutdown()


def test_a_new_installation_reads_the_feed_on_github_and_an_empty_value_turns_it_off(client, monkeypatch):
    con = db.connect()
    try:
        monkeypatch.delenv("HMC_AI_MODEL_FEED")
        assert settings.source(modelfeed.KEY, con) == (settings.MODEL_FEED, "default")
        assert settings.check(modelfeed.KEY, settings.MODEL_FEED).startswith("https://raw.githubusercontent.com/labmk/")
        monkeypatch.setenv("HMC_AI_MODEL_FEED", "")
        assert settings.source(modelfeed.KEY, con) == ("", "environment")
        monkeypatch.delenv("HMC_AI_MODEL_FEED")
        settings.put(con, "admin", modelfeed.KEY, "")
        assert settings.source(modelfeed.KEY, con) == ("", "saved")
    finally:
        con.close()


def test_the_feeds_test_results_are_taken_even_from_a_file_an_older_hmc_applied(client):
    con = db.connect()
    try:
        settings.put(con, "t", "ai.model_feed", "http://feed.test/models.json")
        doc = {**_feed(_m("gpt-t")), "tests": [{"provider": "openai", "id": "gpt-t", "function": "text.ask", "test": "a1", "score": 1.0,
               "jobs": 12, "unusable": 0, "tokens_in": 300, "tokens_out": 20, "seconds": 1.2, "at": "2027-01-02"}]}
        count = lambda: con.execute("SELECT COUNT(*) FROM model_test WHERE model='gpt-t'").fetchone()[0]   # noqa: E731
        s = modelfeed.poll(con, 1000, force=True, get=_get(doc))
        assert s["error"] == "" and s["tests"] == 1 and count() == 1
        con.execute("DELETE FROM model_test")
        modelfeed._save(con, {k: v for k, v in s.items() if k != "tests"})
        modelfeed.poll(con, 2000, force=True, get=_get(doc))
        assert count() == 1
        modelfeed.poll(con, 3000, force=True, get=_get(_feed(_m("gpt-t"), version="0.00.3")))       # a feed without results
        assert count() == 1
    finally:
        con.close()
