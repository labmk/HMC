"""New models from the providers' lists (modelnew.py): newer in a known line, or the newest of a new
line in the current generation; never a snapshot, a preview or a model the household removed."""
import json

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import db, house, ladder, modelnew

T = ["text.extract", "text.ask"]


def _names(backend, ids, known):
    return [m for m, _ in modelnew.newer(backend, ids, known)]


def test_a_release_is_found_in_its_line_with_its_functions():
    got = modelnew.newer("anthropic", ["claude-opus-5-5", "claude-opus-5-6", "claude-opus-5-6-20261220", "claude-haiku-4-5-20251001",
                                       "claude-3-5-sonnet-20241022", "claude-fable-5-2"], {"claude-opus-5-5": T, "claude-haiku-5-5": T})
    assert got[1] == ("claude-opus-5-6", T) and [m for m, _ in got] == ["claude-fable-5-2", "claude-opus-5-6"]
    assert len(got[0][1]) == 5                                        # a line not known: every model function


def test_openai_and_gemini_names():
    known = {"gpt-6.1-sol": T, "gpt-5.1": T}
    ids = ["gpt-6.2-sol", "gpt-6-sol", "gpt-6-luna", "gpt-5.4-mini", "gpt-5.1-2026-01-01", "gpt-4o", "gpt-6.3-pro", "gpt-6.2-sol-healthcare", "gpt-6-chat-latest", "o3"]
    assert _names("openai", ids, known) == ["gpt-6-luna", "gpt-6.2-sol"]
    assert _names("gemini", ["gemini-3.9-flash", "gemini-4-flash-preview", "gemini-3.5-flash-lite", "gemini-4-neon"],
                  {"gemini-3.8-flash": T, "gemini-3.5-flash-lite": T}) == ["gemini-3.9-flash", "gemini-4-neon"]


def test_check_adds_once_leaves_removed_out_and_reports_a_silent_provider(client, monkeypatch):
    monkeypatch.setattr(house, "key", lambda con, b: {"anthropic": "k", "openai": "k"}.get(b))
    lists = {"anthropic": lambda key: ["claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-6"], "openai": lambda key: None,
             "gemini": lambda key: 1 / 0}                                  # no key held: not asked
    con = db.connect()
    try:
        con.execute("INSERT INTO models_catalogue(model, backend, purposes_json, removed_at) VALUES "
                    "('claude-opus-5-5', 'anthropic', '[\"text.ask\"]', NULL), ('claude-sonnet-5-6', 'anthropic', '[\"text.ask\"]', '2026-12-01')")
        s = modelnew.check(con, lists=lists)
        assert s["added"] == ["claude-opus-5-6"] and s["failed"] == ["OpenAI"] and s["asked"] == 2
        row = con.execute("SELECT * FROM models_catalogue WHERE model='claude-opus-5-6'").fetchone()
        assert json.loads(row["review_purposes_json"]) == ["text.ask"] and row["price_in"] is None
        assert modelnew.check(con, lists=lists)["added"] == []
        assert modelnew.newest(con, "anthropic", "claude-opus-5-5") == "claude-opus-5-6"
        assert modelnew.newest(con, "anthropic", "claude-sonnet-5-5") == "claude-sonnet-5-5"     # the newer one was removed
        rungs = ladder.preset("full", "anthropic", {}, lambda b, m: modelnew.newest(con, b, m))
        assert rungs["text.ask"]["best"]["model"] == "claude-opus-5-6"
    finally:
        con.close()


def test_the_button_says_what_happened(admin, monkeypatch):
    from app import modelfeed, modelreview
    monkeypatch.setattr(modelfeed, "poll", lambda con, force=False: {})
    assert "No AI key is held" in admin.post("/_hmc/admin/models/new").text
    monkeypatch.setattr(house, "key", lambda con, b: "k" if b == "anthropic" else None)
    monkeypatch.setitem(modelreview.LISTS, "anthropic", lambda key: ["claude-opus-7"])
    r = admin.post("/_hmc/admin/models/new")
    assert r.status_code == 200 and "Added: claude-opus-7." in r.text
    assert "No new models." in admin.post("/_hmc/admin/models/new").text
    assert admin.post("/_hmc/api/models/new").json()["added"] == []
