"""S8b Part C (docs/architecture.md, contract 1.6 §10): the Models fold, the tier switch, sizing and
the agent's host_facts. Two enrolled fake apps read every purpose value with the kit's own
`hmcontract.purpose_errors`, so a value HMC serves is one a contract-conforming app accepts.
"""
import http.server
import json
import re
import sys
import threading
import time
from pathlib import Path

import pytest

from conftest import ADMIN, ROOT, section
from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import agent, central, db, modelcat, models, pages, settings

sys.path.insert(0, str(ROOT / "vendor/hmkit/tools"))
import hmcontract  # noqa: E402
sys.path.insert(0, str(ROOT / "agent"))
import hmc_agent  # noqa: E402

OLLAMA = "http://192.168.15.10:11434"
# homesrv, 2026-10-08
HOMESRV = {"mem_total": 67_000_000_000, "mem_available": 49_000_000_000, "cores": 6, "gpus": ["intel"]}


class FakeApp:
    """An enrolled 2.0 app declaring one `purpose` setting per purpose, key ai_<purpose>. Nothing is
    pushed to it: `values` is what it would read from `app/state`, with the value of each setting
    checked by the kit's own `hmcontract.purpose_errors`, so a value HMC serves is one a
    contract-conforming app accepts."""

    def __init__(self, name, purposes):
        """purposes: {purpose: choices}."""
        self.name, self.purposes = name, list(purposes)
        self.schema = [{"key": "ai_" + p.replace(".", "_"), "layer": "instance", "type": "purpose",
                        "ref": f"ai/{p}", "choices": c, "label": p, "group": "ai",
                        "default": {"backend": "none", "model": None}} for p, c in purposes.items()]

    @property
    def values(self) -> dict:
        from app import appstate
        con = db.connect()
        try:
            got = appstate.values(con, self.name, self.schema)
        finally:
            con.close()
        decl = {s["key"]: s for s in self.schema}
        for k, v in got.items():
            assert not hmcontract.purpose_errors(v, decl[k]["choices"], k), (k, v)
        return {k: {"value": v} for k, v in got.items()}


def _start(name, purposes):
    return FakeApp(name, purposes)


def _enroll(app):
    contract = {"contract": "2.0", "app": app.name, "name": f"HM{app.name}", "version": "0.1.0",
                "base_path": f"/{app.name}", "health": "healthz", "managed_by": "hmc",
                "anonymous": False, "sso": {"accepts": "hm-access/1"},
                "settings": app.schema, "ai": {"purposes": app.purposes}}
    con = db.connect()
    try:
        con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (app.name, contract["name"], f"http://127.0.0.1:9/{app.name}/",
                     contract["base_path"], json.dumps(contract), "enrolled", "{}", int(time.time())))
    finally:
        con.close()


@pytest.fixture
def apps(admin):
    trip = _start("trip", {"text.extract": ["ollama", "openai"], "ocr": ["onnx"]})
    bi = _start("bi", {"text.extract": ["ollama"]})
    _enroll(trip)
    _enroll(bi)
    yield trip, bi


@pytest.fixture
def host(monkeypatch):
    facts = dict(HOMESRV)
    monkeypatch.setattr(agent, "call", lambda who, verb, app=None, **kw: facts if verb == "host_facts"
                        else (_ for _ in ()).throw(agent.Error(f"unexpected {verb}")))
    monkeypatch.setattr(models, "ollama_models", lambda ep, timeout=3.0: ([models.QWEN25], "") if ep
                        else (None, "no endpoint set"))
    return facts


def _con():
    return db.connect()


def _holdings():
    con = _con()
    try:
        return {(h["app"], h["key"]): h["status"] for h in con.execute("SELECT * FROM holdings")}
    finally:
        con.close()


def _form(rows: dict, link=True, ollama=OLLAMA) -> dict:
    """rows: {purpose: (backend, model, local_only)}, sent as the page's one `choice` per purpose"""
    f = {"ollama": ollama}
    for p, (b, m, lo) in rows.items():
        f[f"{p}:choice"] = f"{b}|{m or ''}"
        if lo:
            f[f"{p}:local_only"] = "1"
    if link:
        f["link"] = "1"
    return f


# --- the model ---------------------------------------------------------------

@pytest.mark.parametrize("tier", models.TIER_NAMES)
def test_every_tier_row_is_a_value_the_contract_accepts(tier):
    for p, v in models.tier_rows(tier, OLLAMA).items():
        assert hmcontract.purpose_errors(v, list(models.BACKENDS), p) == [], (tier, p, v)
        assert p not in models.LOCAL_ONLY or v["backend"] not in models.CLOUD


def test_tiers_follow_the_plan_table():
    full, light = models.tier_rows("full", OLLAMA), models.tier_rows("light", OLLAMA)
    ext, off = models.tier_rows("external"), models.tier_rows("off")
    assert full["text.ask"] == {"backend": "ollama", "model": models.QWEN3, "endpoint": OLLAMA}
    assert light["text.extract"]["model"] == models.QWEN25 and light["vision.describe"]["backend"] == "none"
    assert ext["text.label"]["backend"] == "openai" and ext["vision.describe"]["backend"] == "none"
    # vision.extract (contract 1.7): cloud in every tier but off, never local_only
    assert "vision.extract" not in models.LOCAL_ONLY
    for t in (full, light, ext):
        assert t["vision.extract"] == {"backend": "openai", "model": "gpt-6.1-sol", "endpoint": None}
    assert off["vision.extract"]["backend"] == "none"
    assert off["text.extract"] == {"backend": "none", "model": None, "endpoint": None}
    assert off["embed.image"]["model"] == models.CLIP and full["embed.image"]["model"] == models.SIGLIP2
    # embed.text (contract 1.62): bge-m3 on Ollama in `full`, off in every other tier, never local only
    assert full["embed.text"] == {"backend": "ollama", "model": models.BGE_M3, "endpoint": OLLAMA}
    assert [t["embed.text"]["backend"] for t in (light, ext, off)] == ["none"] * 3
    assert "embed.text" not in models.LOCAL_ONLY
    assert models.check("embed.text", "openai", "text-embedding-3-small", "", False)["backend"] == "openai"
    # A text purpose marked local only drops the cloud in `external`, never sends it out.
    lo = {p: True for p in models.PURPOSES}
    assert models.tier_rows("external", "", lo)["text.extract"]["backend"] == "none"


@pytest.mark.parametrize("avail_gb,key,ollama,want", [
    (49, False, OLLAMA, "full"),      # homesrv: 41 GB after the reserve
    (36, False, OLLAMA, "full"),      # exactly 28 after the reserve
    (35, True, OLLAMA, "light"),
    (18, False, OLLAMA, "light"),
    (17, True, OLLAMA, "external"),
    (17, False, OLLAMA, "off"),
    (49, False, "", "off"),           # memory for full, no engine to run it on
    (49, True, "", "external"),
    (None, True, OLLAMA, "external"),  # the agent could not say
])
def test_sizing_proposes_the_largest_tier_that_fits(avail_gb, key, ollama, want):
    facts = {"mem_available": avail_gb * 10**9} if avail_gb else None
    assert models.propose(facts, key, ollama)[0] == want


def test_check_refuses_a_cloud_backend_on_a_local_only_purpose():
    with pytest.raises(ValueError, match="local only"):
        models.check("ocr", "openai", "gpt-4.1", "", True)
    assert models.check("ocr", "none", "anything", "", True) == {"backend": "none", "model": None, "endpoint": None}
    with pytest.raises(ValueError, match="endpoint"):
        models.check("text.ask", "ollama", models.QWEN3, "", False)
    with pytest.raises(ValueError, match="name the model"):
        models.check("text.ask", "openai", "", "", False)


# --- the fold ----------------------------------------------------------------

def _cells(page, app=""):
    """{purpose: select html} of one by-purpose row, the household's or an app's."""
    row = re.escape(f"{app}:" if app else "")
    return {m[1]: m[2] for m in re.finditer(rf'<select id="mg-[^"]+" name="{row}([a-z.]+):choice"[^>]*>(.*?)</select>', page, re.S)}


def test_fold_lists_every_purpose_with_the_apps_declaring_it(apps):
    """By purpose (docs/architecture.md 2): the household row has every function, an app row
    only those it declares; an app not holding a function yet says so."""
    page = _page()
    for p in models.PURPOSES:
        assert f'<label for="mg-household-{p.replace(".", "-")}">{" ".join(pages.MODEL_SHORT[p])}</label>'.replace("&", "&amp;") in page
    assert set(_cells(page)) == set(models.PURPOSES)
    assert set(_cells(page, "trip")) == {"text.extract", "ocr"} and set(_cells(page, "bi")) == {"text.extract"}
    assert page.count('<span class="hmc-muted">not handed over</span>') == 3
    assert 'Models<span class="fold-sub">not set</span>' in page
    assert "still use their own value (3)" in page
    _post("/_hmc/admin/models", _form({"text.extract": ("ollama", models.QWEN25, False)}, link=False))
    assert "1 custom" not in _page() and ", 2 not handed over</span>" in _page()


def test_by_purpose_has_one_save_and_a_missing_purpose_keeps_its_value(apps):
    """docs/architecture.md 2: the whole table is one form with one Save under it; a purpose the
    post does not carry keeps its value and its local only."""
    trip, bi = apps
    _post("/_hmc/admin/models", _form({"text.extract": ("ollama", models.QWEN25, False),
                                        "ocr": ("onnx", models.PPOCR, True)}))
    page = _page()
    form = re.search(r'<form id="mg" method="post" action="/_hmc/admin/models"[^>]*>(.*?)</form>', page, re.S)[1]
    assert form.count('type="submit"') == 1 and form.rindex("</fieldset>") < form.index('type="submit"')
    assert _cells(form) and _cells(form, "trip") and _cells(form, "bi")
    r = _post("/_hmc/admin/models", {f"text.extract:choice": f"ollama|{models.QWEN3}"})   # one purpose (the API)
    assert r.status_code == 200, r.text
    with db.connect() as con:
        now = models.current(con)
    assert now["text.extract"]["value"]["model"] == models.QWEN3
    assert now["ocr"]["value"]["model"] == models.PPOCR and now["ocr"]["local_only"] is True
    assert bi.values["ai_text_extract"]["value"]["model"] == models.QWEN3
    assert trip.values["ai_ocr"]["value"]["model"] == models.PPOCR


def test_the_household_row_keeps_a_rows_own_endpoint(apps):
    """The table sends no endpoint: a purpose's own Ollama endpoint, set by the API, stays."""
    own = "http://other:11434"
    _post("/_hmc/admin/models", {f"text.ask:choice": f"ollama|{models.QWEN25}", "text.ask:endpoint": own})
    _post("/_hmc/admin/models", {f"text.ask:choice": f"ollama|{models.QWEN3}"})
    with db.connect() as con:
        assert models.current(con)["text.ask"]["value"] == {"backend": "ollama", "model": models.QWEN3, "endpoint": own}


_CLIENT = {}


@pytest.fixture(autouse=True)
def _remember_client(request):
    if "admin" in request.fixturenames:
        _CLIENT["c"] = request.getfixturevalue("admin")
    yield
    _CLIENT.clear()


def _page():
    r = section(_CLIENT["c"], "settings")
    assert r.status_code == 200
    return r.text


def _post(path, data):
    return _CLIENT["c"].post(path, data=data)


def test_save_links_to_every_app_and_a_change_reaches_both(apps):
    trip, bi = apps
    rows = {"text.extract": ("ollama", models.QWEN25, False), "ocr": ("onnx", models.PPOCR, True)}
    r = _post("/_hmc/admin/models", _form(rows))
    assert r.status_code == 200, r.text
    assert _holdings() == {("trip", "ai_text_extract"): "ok", ("trip", "ai_ocr"): "ok",
                           ("bi", "ai_text_extract"): "ok"}
    assert bi.values["ai_text_extract"]["value"] == {"backend": "ollama", "model": models.QWEN25,
                                                      "endpoint": OLLAMA}
    # The plan's verify: changing text.extract's model reaches both (their state moves), nothing sent.
    rows["text.extract"] = ("ollama", models.QWEN3, False)
    r = _post("/_hmc/admin/models", _form(rows, link=False))
    assert r.status_code == 200 and "Push result" not in r.text
    assert trip.values["ai_text_extract"]["value"]["model"] == models.QWEN3
    assert bi.values["ai_text_extract"]["value"]["model"] == models.QWEN3
    assert trip.values["ai_ocr"]["value"]["model"] == models.PPOCR     # the row that did not change stands


def test_the_model_is_picked_from_the_catalogue_not_typed(apps):
    """Nobody knows a model's exact name by heart: the household row's
    Model is a list of the catalogue's models for that function, plus Off, plus the one set now
    when the catalogue lacks it."""
    page = _page()
    sel = _cells(page)["text.ask"]
    assert 'value="none|"' in sel
    con = _con()
    try:
        want = [r for r in modelcat.view(con)["rows"] if "text.ask" in r["purposes"]]
    finally:
        con.close()
    assert want and all(f'value="{r["backend"]}|{r["model"]}"' in sel for r in want)
    assert 'name="text.ask:model"' not in page and 'name="text.ask:backend"' not in page
    _post("/_hmc/admin/models", _form({"text.ask": ("ollama", "my-own:3b", False)}))
    assert 'value="ollama|my-own:3b" selected>my-own:3b (ollama), not in the catalogue' in _page()


def test_local_only_refuses_openai_and_keeps_what_was_typed(apps):
    r = _post("/_hmc/admin/models", _form({"vision.describe": ("openai", "gpt-4.1", True)}))
    assert r.status_code == 400 and "vision.describe is local only: openai is a cloud backend" in r.text
    assert 'value="openai|gpt-4.1" selected' in r.text
    con = _con()
    try:
        assert central.get_ref(con, "ai/vision.describe") is None
    finally:
        con.close()


def test_tier_rewrites_the_rows_and_a_hand_edit_shows_custom(apps, host):
    trip, bi = apps
    _post("/_hmc/admin/models", {"ollama": OLLAMA})
    r = _post("/_hmc/admin/models/tier", {"tier": "light"})
    assert r.status_code == 200 and "Tier light set." in r.text
    con = _con()
    try:
        rows = models.current(con)
        assert {p: rows[p]["value"] for p in models.PURPOSES} == models.tier_rows("light", OLLAMA)
        assert settings.get("ai.tier", con) == "light"
    finally:
        con.close()
    assert trip.values["ai_ocr"]["value"]["model"] == models.PPOCR       # linked by the tier
    assert bi.values["ai_text_extract"]["value"]["model"] == models.QWEN25
    form = {"ollama": OLLAMA}
    for p, v in models.tier_rows("light", OLLAMA).items():
        form[f"{p}:backend"], form[f"{p}:model"] = v["backend"], v["model"] or ""
        if p in models.LOCAL_ONLY:
            form[f"{p}:local_only"] = "1"
    form["text.ask:model"] = "llama3.1:8b"      # the separate fields (API, an older page) still count
    page = _post("/_hmc/admin/models", form).text
    custom = [q for q in models.PURPOSES
              if '<span class="hmc-muted">custom</span>' in re.search(rf'id="mg-household-{q.replace(".", "-")}".*?</div>', page, re.S).group(0)]
    assert custom == ["text.ask"]
    assert "tier light, 1 custom" in section(_CLIENT["c"], "settings")      # the row's answer
    # Off: every text purpose none, the apps keep working (contract §10 accepts none always).
    _post("/_hmc/admin/models/tier", {"tier": "off"})
    assert bi.values["ai_text_extract"]["value"] == {"backend": "none", "model": None, "endpoint": None}
    assert _holdings()[("bi", "ai_text_extract")] == "ok"


def test_local_tier_without_an_endpoint_takes_the_catalogue_ollama(apps, host, _no_ai_engine):
    r = _post("/_hmc/admin/models/tier", {"tier": "light"})
    assert r.status_code == 200 and "Tier light set." in r.text
    con = _con()
    try:
        assert settings.get("ai.ollama", con) == "http://host.containers.internal:11434"   # ops.upstream
    finally:
        con.close()
    assert apps[1].values["ai_text_extract"]["value"]["endpoint"] == "http://host.containers.internal:11434"
    assert _no_ai_engine == [("light", "http://host.containers.internal:11434", ADMIN)]


def test_local_tier_is_refused_when_ai_is_someone_elses(apps, host, _no_ai_engine):
    con = _con()
    try:   # deployed under that name, not by the catalogue: no adapter row
        con.execute("INSERT INTO app_ops(app, manifest) VALUES ('ai', '{}')")
    finally:
        con.close()
    r = _post("/_hmc/admin/models/tier", {"tier": "full"})
    assert r.status_code == 400 and "HMC cannot deploy one here" in r.text
    assert _no_ai_engine == []


def test_sizing_page_shows_facts_proposal_and_missing_model(apps, host):
    _post("/_hmc/admin/models", {"ollama": OLLAMA})
    page = _CLIENT["c"].get("/_hmc/admin/sizing").text
    assert "67 GB total, 49 GB available" in page and "intel" in page
    assert "Proposed: <strong>full</strong>" in page
    assert f"Needs <code>{models.QWEN3}</code> pulled." in page       # Ollama holds only qwen2.5
    host["mem_available"] = 20 * 10**9
    agent.forget()
    r = _post("/_hmc/admin/sizing", {"tier": "full", "ollama": OLLAMA})
    assert r.status_code == 200 and "full is above the proposal (light" in r.text   # warned, allowed


def test_purpose_setting_is_not_on_the_app_page(apps):
    """4.02.0: a purpose is set in HMC Settings › Models only; the app's page does not repeat it."""
    _post("/_hmc/admin/models", _form({"text.extract": ("ollama", models.QWEN25, False)}))
    page = _CLIENT["c"].get("/_hmc/admin/apps/bi").text
    assert "ai_text_extract" not in page and "ai/text.extract" not in page


def test_ai_refs_are_not_saved_through_the_single_ref_form(apps):
    assert _post("/_hmc/admin/refs/ai/text.extract", {"value": "x"}).status_code == 404


# --- the agent ---------------------------------------------------------------

def test_host_facts_reads_meminfo_and_drm_cards(tmp_path, monkeypatch):
    (tmp_path / "meminfo").write_text("MemTotal:       65623820 kB\nMemFree: 1 kB\nMemAvailable:   47856000 kB\n")
    drm = tmp_path / "drm"
    for card, vendor in (("card0", "0x8086"), ("card1", "0x10de")):
        (drm / card / "device").mkdir(parents=True)
        (drm / card / "device" / "vendor").write_text(vendor + "\n")
    (drm / "card0-HDMI-A-1").mkdir()
    monkeypatch.setattr(hmc_agent, "PROC_MEMINFO", tmp_path / "meminfo")
    monkeypatch.setattr(hmc_agent, "SYS_DRM", drm)
    out = hmc_agent.handle({}, {}, None, {"verb": "host_facts"})
    assert out["ok"] and out["out"]["mem_total"] == 65623820 * 1024
    assert out["out"]["mem_available"] == 47856000 * 1024 and out["out"]["gpus"] == ["intel", "nvidia"]
    monkeypatch.setattr(hmc_agent, "PROC_MEMINFO", Path("/nonexistent"))
    assert hmc_agent.handle({}, {}, None, {"verb": "host_facts"})["out"]["mem_total"] is None


# --- the engine (S7a D5b) ------------------------------------------------------

class FakeOllama(http.server.BaseHTTPRequestHandler):
    """`/api/tags` from `server.held`; `/api/pull` streams layer progress like Ollama 0.40,
    or Ollama's error for a name in `server.unknown`."""
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = json.dumps({"models": [{"name": m} for m in self.server.held]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path in ("/api/show", "/api/create"):   # a model's defaults: `server.threads`
            name = req["model"]
            if self.path == "/api/create":
                self.server.threads[name] = req["parameters"]["num_thread"]
                self.server.creates.append(name)
                doc = {"status": "success"}
            else:
                n = self.server.threads.get(name)
                doc = {"parameters": f'num_thread                     {n}\nstop "<|im_end|>"' if n
                       else 'stop "<|im_end|>"'}
            body = json.dumps(doc).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        name = req["model"]
        if name in self.server.unknown:
            lines = [{"status": "pulling manifest"}, {"error": "pull model manifest: file does not exist"}]
        else:
            lines = [{"status": "pulling manifest"},
                     {"status": "pulling 6a0746a1ec1a", "digest": "sha256:6a07", "total": 4_000_000_000,
                      "completed": 1_000_000_000},
                     {"status": "pulling 6a0746a1ec1a", "digest": "sha256:6a07", "total": 4_000_000_000,
                      "completed": 4_000_000_000},
                     {"status": "verifying sha256 digest"}, {"status": "success"}]
        for line in lines:
            self.wfile.write(json.dumps(line).encode() + b"\n")
            self.wfile.flush()
        if name not in self.server.unknown:
            self.server.held.append(name)


@pytest.fixture
def ollama():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
    srv.held, srv.unknown, srv.threads, srv.creates = [], set(), {}, []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_needs_names_the_ollama_models_of_each_tier():
    assert models.needs("full") == sorted([models.QWEN3, models.VLM, models.BGE_M3])
    assert models.needs("light") == [models.QWEN25]
    assert models.needs("external") == models.needs("off") == []


def test_pull_reports_progress_and_ollamas_error(ollama):
    srv, ep = ollama
    seen = []
    assert models.pull(ep, models.QWEN25, lambda *a: seen.append(a)) == ""
    assert ("pulling 6a0746a1ec1a", 1_000_000_000, 4_000_000_000) in seen and seen[-1][0] == "success"
    srv.unknown.add("nope:1b")
    assert models.pull(ep, "nope:1b", lambda *a: None) == "pull model manifest: file does not exist"
    assert models.pull("http://127.0.0.1:9", "x", lambda *a: None).startswith("the pull broke off")


def test_engine_pulls_only_what_the_tier_lacks_and_audits_each(admin, ollama):
    srv, ep = ollama
    srv.held = [models.QWEN3, models.BGE_M3 + ":latest"]   # an untagged pull, as /api/tags lists it
    srv.unknown.add(models.VLM)
    models.run_engine("full", ep, ADMIN)       # an endpoint that is not HMC's: nothing deployed
    st = models.engine_state()
    assert st["engine"] == "" and set(st["pulls"]) == {models.VLM}
    assert st["pulls"][models.VLM]["state"] == "failed"
    page = pages.models_fold("full", {}, models.current(_con()), engine=st, missing=[models.VLM])
    assert f"<code>{models.VLM}</code>: failed: pull model manifest" in page
    assert 'action="/_hmc/admin/models/pull"' in page          # nothing runs: offered again
    srv.unknown.clear()
    models.run_engine("full", ep, ADMIN)
    assert models.engine_state()["pulls"][models.VLM]["state"] == "done"
    con = _con()
    try:
        rows = [r["detail"] for r in con.execute("SELECT detail FROM audit WHERE action='ai-pull' ORDER BY id")]
    finally:
        con.close()
    assert rows == ["failed: pull model manifest: file does not exist", "pulled"]
    # every held model then runs with the household's threads, the one pulled last included
    assert srv.threads == {m: models.threads_auto() for m in srv.held}


def test_threads_are_written_into_each_model_once(admin, ollama):
    """the model's default threads fought the apps for the CPU (0.17 against
    3.41 tokens a second with 3). A changed default reloads a model once, so a value already
    written is not written again."""
    srv, ep = ollama
    srv.held = [models.QWEN3, models.BGE_M3]
    settings.put(_con(), ADMIN, "ai.threads", "3")
    models.apply_threads(ep, ADMIN)
    assert srv.threads == {models.QWEN3: 3, models.BGE_M3: 3} and len(srv.creates) == 2
    models.apply_threads(ep, ADMIN)
    assert len(srv.creates) == 2                     # already so: nothing written, nothing reloaded
    con = _con()
    try:
        rows = [r["detail"] for r in con.execute("SELECT detail FROM audit WHERE action='ai-threads'")]
    finally:
        con.close()
    assert rows == ["3 threads", "3 threads"]


def test_empty_threads_are_half_the_cores(admin, monkeypatch):
    monkeypatch.setattr(models.os, "cpu_count", lambda: 6)
    settings.put(_con(), ADMIN, "ai.threads", "")
    assert models.threads(_con()) == 3
    monkeypatch.setattr(models.os, "cpu_count", lambda: 1)
    assert models.threads(_con()) == 1


def test_the_local_fold_saves_threads_and_refuses_a_bad_one(admin, ollama):
    srv, ep = ollama
    srv.held = [models.QWEN3]
    assert admin.post("/_hmc/admin/ai-tokens", data={"ollama": ep, "threads": "4"}).status_code in (200, 303)
    assert settings.get("ai.threads") == "4"
    deadline = time.monotonic() + 5
    while srv.threads.get(models.QWEN3) != 4 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert srv.threads[models.QWEN3] == 4
    assert admin.post("/_hmc/admin/ai-tokens", data={"ollama": ep, "threads": "0"}).status_code == 400
    assert settings.get("ai.threads") == "4"
    page = section(admin, "settings")
    assert 'name="threads"' in page and "half the cores" in page


def test_pulling_line_shows_bytes_of_total():
    st = {"engine": "", "running": True, "pulls": {models.QWEN3: {
        "state": "pulling", "status": "pulling 6a07", "completed": 7_600_000_000, "total": 18_600_000_000}}}
    page = pages.engine_lines(st, [models.QWEN3])
    assert "pulling 6a07: 7.6 of 18.6 GB (40%)" in page and "reload for progress" in page
    assert "Pull missing models" not in page                   # one run at a time


def test_engine_deploys_the_catalogue_ollama_with_the_light_cap(admin, ollama, monkeypatch):
    from app import catalogue
    srv, ep = ollama
    up = {"answers": False}
    real_tags = models.ollama_models
    monkeypatch.setattr(models, "ollama_models",
                        lambda e, timeout=3.0: real_tags(ep) if up["answers"] else (None, "no answer"))
    monkeypatch.setattr(models, "engine_endpoint", lambda con: "http://192.168.15.10:11434")
    monkeypatch.setattr(models, "ENGINE_WAIT_S", 1)
    installs = []

    def install(product, who, patch=None):
        installs.append((product, patch))
        up["answers"] = True
        return "ollama: installed (ai)"
    monkeypatch.setattr(catalogue, "install_waiting", install)
    monkeypatch.setattr(models, "pull", lambda e, m, progress: "")
    models.run_engine("light", "http://192.168.15.10:11434", ADMIN)
    assert installs == [("ollama", models.LIGHT_PATCH)]
    assert models.LIGHT_PATCH["ai"]["limits"]["memory"] == "8Gi"
    st = models.engine_state()
    assert st["engine"] == "ollama: installed (ai)" and st["pulls"][models.QWEN25]["state"] == "done"
    # A failed install stops there: nothing pulled from an engine that is not up.
    up["answers"] = False
    monkeypatch.setattr(catalogue, "install_waiting", lambda p, w, patch=None: "ollama: not installed: port 11434 for ai is in use")
    models.run_engine("full", "http://192.168.15.10:11434", ADMIN)
    st = models.engine_state()
    assert st["engine"].endswith("is in use") and st["pulls"] == {}


def test_install_entry_patch_is_stored_as_the_operators_override(admin, monkeypatch):
    from app import catalogue, ops
    deployed = {}
    monkeypatch.setattr(catalogue, "_preflight", lambda doc, who: None)
    monkeypatch.setattr(catalogue, "_tz", lambda: "Europe/Berlin")
    monkeypatch.setattr(ops, "deploy", lambda app, m, secrets, who, baseline=None, **kw:
                        deployed.update(m=m, baseline=baseline) or ops._start(app, "deploy", who, None, m["image"]))
    catalogue.install_entry("ollama", ADMIN, patch=models.LIGHT_PATCH)
    assert deployed["m"]["limits"]["memory"] == "8Gi" and deployed["baseline"]["limits"]["memory"] == "28Gi"
    assert deployed["m"]["env"]["OLLAMA_MAX_LOADED_MODELS"] == "1"
    assert deployed["baseline"]["env"]["OLLAMA_MAX_LOADED_MODELS"] == "2"


def test_pull_button_starts_the_engine_for_a_local_tier(apps, host, _no_ai_engine):
    _post("/_hmc/admin/models", {"ollama": OLLAMA})
    r = _post("/_hmc/admin/models/pull", {})
    assert r.status_code == 409                               # no tier yet
    _post("/_hmc/admin/models/tier", {"tier": "full"})
    assert _no_ai_engine == [("full", OLLAMA, ADMIN)]
    r = _post("/_hmc/admin/models/pull", {})
    assert r.status_code == 200 and "reload for progress" in r.text
    assert _no_ai_engine[-1] == ("full", OLLAMA, ADMIN)
    page = section(_CLIENT["c"], "settings")       # the fake Ollama holds only qwen2.5
    assert f"<code>{models.QWEN3}</code>" in page and "Pull missing models" in page


def test_an_app_installed_after_the_models_were_set_gets_a_give_button(apps):
    """HMC#511: keys and models set, then an app installed that needs one; no
    alert, the person learned it from the app's errors. Attention lists it, and its button gives
    the household's model to that app alone; a purpose with nothing set opens the Models page."""
    trip, bi = apps
    rows = {"text.extract": ("ollama", models.QWEN25, False)}
    assert _post("/_hmc/admin/models", _form(rows, link=False)).status_code == 200   # set, never linked
    page = _CLIENT["c"].get("/_hmc/attention").text
    assert "Give HMbi the model" in page and "Give HMtrip the model" in page
    con = _con()
    try:
        items = {i["key"]: i for i in models.attention_items(con)}
    finally:
        con.close()
    assert items["model-missing:trip:ocr"]["severity"] == "red" and "give" not in items["model-missing:trip:ocr"]
    for i in items.values():      # Open is a GET: /_hmc/admin/models is the form's POST (405 on the phone)
        assert _CLIENT["c"].get(i["href"].split("#")[0]).status_code == 200, i["href"]
    r = _post("/_hmc/admin/models/give", {"app": "bi", "purpose": "text.extract"})
    assert r.status_code == 200 and "Model given" in r.text
    assert _holdings() == {("bi", "ai_text_extract"): "ok"}
    assert bi.values["ai_text_extract"]["value"]["model"] == models.QWEN25 and trip.values["ai_text_extract"]["value"]["backend"] == "none"
    page = _CLIENT["c"].get("/_hmc/attention").text
    assert "Give HMbi the model" not in page and "Give HMtrip the model" in page
    con = _con()
    try:
        assert models.give(con, "admin", "bi", "ocr").startswith("failed")
    finally:
        con.close()


def test_a_backend_the_app_does_not_list_is_not_served_and_attention_says_so(apps):
    """Contract 2.0: nothing is pushed, so no app refuses a value any more. A household backend
    outside a purpose's `choices` would reach the app through app/state; HMC serves the app's
    own value instead and shows the refusal on Attention."""
    from app import appstate, attention
    trip, bi = apps
    r = _post("/_hmc/admin/models", _form({"text.extract": ("openai", "gpt-4.1-mini", False)}))
    assert r.status_code == 200, r.text
    assert trip.values["ai_text_extract"]["value"]["backend"] == "openai"
    assert bi.values["ai_text_extract"]["value"] == {"backend": "none", "model": None}
    with db.connect() as con:
        assert [(a, k) for a, k, _, _ in appstate.refused(con)] == [("bi", "ai_text_extract")]
        keys = [i["key"] for i in attention.items(con)]
    assert "holding:bi/ai_text_extract" in keys and "holding:trip/ai_text_extract" not in keys
