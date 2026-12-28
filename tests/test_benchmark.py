"""Measuring local cost (docs/architecture.md): the RAPL read, the energy arithmetic, and the
job that times the Ollama rows and fills the catalogue. Ollama and the agent are fakes."""
import base64
import json
import sys

from conftest import ADMIN, ROOT, section
from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import agent, benchmark, db, jobs, modelcat, models, routing, settings, tasks

sys.path.insert(0, str(ROOT / "agent"))
import hmc_agent  # noqa: E402


def test_the_agent_reads_package_counters_only(tmp_path, monkeypatch):
    for zone, name, uj in (("intel-rapl:0", "package-0", "123456"), ("intel-rapl:0:0", "core", "99"),
                           ("intel-rapl:1", "package-1", "7")):
        (tmp_path / zone).mkdir()
        (tmp_path / zone / "name").write_text(name + "\n")
        (tmp_path / zone / "energy_uj").write_text(uj + "\n")
        (tmp_path / zone / "max_energy_range_uj").write_text("262143328850\n")
    monkeypatch.setattr(hmc_agent, "SYS_POWERCAP", tmp_path)
    out = hmc_agent.handle({}, {}, None, {"verb": "host_power"})
    assert out["ok"] and [d["zone"] for d in out["out"]["domains"]] == ["intel-rapl:0", "intel-rapl:1"]
    assert out["out"]["domains"][0] == {"zone": "intel-rapl:0", "name": "package-0", "energy_uj": 123456,
                                        "max_uj": 262143328850}
    monkeypatch.setattr(hmc_agent, "SYS_POWERCAP", tmp_path / "none")
    assert hmc_agent.handle({}, {}, None, {"verb": "host_power"})["out"] == {"domains": []}


def test_joules_sum_packages_and_survive_a_wrap():
    a = {"intel-rapl:0": (1_000_000, 10_000_000), "intel-rapl:1": (9_500_000, 10_000_000)}
    b = {"intel-rapl:0": (3_000_000, 10_000_000), "intel-rapl:1": (500_000, 10_000_000)}
    assert benchmark.joules(a, b) == 2.0 + 1.0
    assert benchmark.joules(None, b) is None and benchmark.joules(a, {"intel-rapl:0": (1, 1)}) is None


def test_the_sample_is_sized_by_the_cost_column_and_invented():
    prompt, cap = benchmark.sample("text.extract")
    tin, tout = modelcat.TOKENS["text.extract"]
    assert cap == tout and tin * 4 * 0.9 < len(prompt) < tin * 4 + 200
    assert "Kestrel Lamp Works" in prompt
    png = base64.b64decode(benchmark.picture())
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) < 40000


class Fake:
    """Ollama that holds Qwen3 only, and RAPL that rises 30 J per second of fake time."""
    def __init__(self, monkeypatch, rapl=True):
        self.now, self.calls, self.rapl = 100.0, [], rapl
        monkeypatch.setattr(models, "ollama_models", lambda ep: ([models.QWEN3], ""))
        monkeypatch.setattr(benchmark, "generate", self.generate)
        monkeypatch.setattr(benchmark.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(agent, "call", self.agent)

    def generate(self, endpoint, model, prompt, predict, image, timeout):
        self.calls.append((model, predict))
        self.now += 0.5 if predict == benchmark.WARM_PREDICT else 12.0
        return {"eval_count": predict, "prompt_eval_count": 1500}

    def agent(self, who, verb, app=None, **kw):
        assert verb == "host_power"
        if not self.rapl:
            raise agent.Error("unknown verb host_power")
        return {"domains": [{"zone": "intel-rapl:0", "energy_uj": int(self.now * 30e6), "max_uj": 2**40}]}


def _run(con):
    jid = tasks.start(con, ADMIN, "benchmark", {})
    assert jobs.run_one(lambda _: None)
    return jobs.get(con, jid)


def test_the_job_fills_the_ollama_rows_and_the_cost(admin, monkeypatch):
    fake = Fake(monkeypatch)
    con = db.connect()
    try:
        settings.put(con, ADMIN, "ai.ollama", "http://ollama.invalid:11434")
        settings.put(con, ADMIN, "ai.kwh_price", "0.3860")
        job = _run(con)
        assert job["state"] == "succeeded", job["error"]
        rows = {r["model"]: r for r in job["result"]["rows"]}
        assert rows[models.QWEN3]["s_per_job"] == 12.0 and rows[models.QWEN3]["watts"] == 30.0
        assert rows[models.QWEN25]["skipped"] and rows[models.VLM]["skipped"]
        assert fake.calls == [(models.QWEN3, benchmark.WARM_PREDICT), (models.QWEN3, modelcat.TOKENS["text.extract"][1])]
        view = {r["model"]: r for r in modelcat.view(con)["rows"]}
        q = view[models.QWEN3]
        assert q["watts_source"] == "RAPL, whole CPU package" and q["cost_measured_at"]
        assert abs(q["cost"]["text.extract"][0] - 12.0 * 30 * 0.386 / 3.6e6 * 1000) < 1e-9
        assert view[models.QWEN25]["cost"]["text.extract"] == (None, "not measured")
        assert view[models.PPOCR]["cost"]["ocr"] == (None, "not measured")      # inside the apps
    finally:
        con.close()


def test_without_rapl_the_declared_figure_is_used_and_said(admin, monkeypatch):
    Fake(monkeypatch, rapl=False)
    con = db.connect()
    try:
        settings.put(con, ADMIN, "ai.ollama", "http://ollama.invalid:11434")
        settings.put(con, ADMIN, "ai.host_watts", "65")
        job = _run(con)
        q = {r["model"]: r for r in modelcat.view(con)["rows"]}[models.QWEN3]
        assert job["state"] == "succeeded" and q["watts"] == 65 and q["watts_source"] == "declared host figure"
    finally:
        con.close()


def test_no_endpoint_fails_with_a_reason_and_changes_nothing(admin):
    con = db.connect()
    try:
        job = _run(con)
        assert job["state"] == "failed" and "No Ollama endpoint" in job["error"]
        assert not [r for r in modelcat.view(con)["rows"] if r["backend"] == "ollama" and r["watts"]]
    finally:
        con.close()


def _timed_app(con, app, purposes):
    doc = {"admin": {"benchmark": "api/v1/admin/benchmark"}, "ai": {"purposes": purposes, "benchmark": purposes}}
    con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                "VALUES (?,?,?,?,?,'enrolled','{}',0)", (app, app, f"http://{app}.invalid/", "/" + app, json.dumps(doc)))
    con.commit()


def test_an_app_times_the_models_it_runs_and_hmc_reads_the_watts(admin, monkeypatch):
    # HMC#364: no Ollama at all; two apps time embed.image and ocr, one model each, watts from RAPL.
    fake, asked = Fake(monkeypatch), []
    runs = {"embed.image": (models.SIGLIP2, 0.8), "ocr": (models.PPOCR, 2.0)}

    def call(method, url, token, body=None, ctype=None, timeout=30, **kw):
        purpose = json.loads(body)["purpose"]
        asked.append((url, purpose, timeout))
        model, took = runs[purpose]
        fake.now += took
        return 200, {"purpose": purpose, "backend": "onnx", "model": model, "s_per_job": took, "jobs": 1}
    monkeypatch.setattr(routing, "_call", call)
    con = db.connect()
    try:
        _timed_app(con, "photos", ["embed.image", "ocr"])
        _timed_app(con, "memes", ["embed.image"])
        _timed_app(con, "plain", [])
        con.execute("UPDATE apps SET contract=? WHERE app='plain'", (json.dumps({"ai": {"purposes": ["ocr"]}}),))
        con.commit()
        job = _run(con)
        assert job["state"] == "succeeded", job["error"]
        assert {(u.split("/")[2], p) for u, p, _ in asked} == {("photos.invalid", "embed.image"), ("photos.invalid", "ocr"),
                                                               ("memes.invalid", "embed.image")}
        assert all(t == benchmark.CALL_MAX_S for _, _, t in asked)
        rows = [r for r in job["result"]["rows"] if r.get("app")]
        assert [r["skipped"] for r in rows if r.get("skipped")] == ["measured already"]   # one app per model
        view = {r["model"]: r for r in modelcat.view(con)["rows"]}
        assert view[models.SIGLIP2]["s_per_job"] == 0.8 and view[models.SIGLIP2]["watts"] == 30.0
        assert view[models.PPOCR]["s_per_job"] == 2.0 and view[models.PPOCR]["watts_source"] == "RAPL, whole CPU package"
        assert view[models.CLIP]["s_per_job"] is None                                   # no app runs it now
        assert not fake.calls                                                            # no Ollama touched
    finally:
        con.close()


def test_an_answer_outside_the_contract_fills_nothing(admin, monkeypatch):
    Fake(monkeypatch)
    monkeypatch.setattr(routing, "_call", lambda *a, **kw: (200, {"purpose": "ocr", "backend": "onnx",
                                                                  "model": models.PPOCR, "s_per_job": 0, "jobs": 1}))
    con = db.connect()
    try:
        _timed_app(con, "photos", ["ocr"])
        job = _run(con)
        assert job["state"] == "succeeded" and "contract" in job["result"]["rows"][0]["skipped"]
        assert {r["model"]: r for r in modelcat.view(con)["rows"]}[models.PPOCR]["s_per_job"] is None
    finally:
        con.close()


def test_the_page_offers_it_and_says_why_the_apps_models_are_not_measured(admin):
    page = section(admin, "settings")
    assert 'href="/_hmc/admin/tasks/benchmark"' in page and "runs inside the apps" in page
    page = admin.get("/_hmc/admin/tasks/benchmark").text
    assert "Measure local models" in page and 'name="ai.host_watts"' in page
    r = admin.post("/_hmc/admin/tasks/benchmark/watts", data={"ai.host_watts": "70"}, follow_redirects=False)
    assert r.status_code == 303
    con = db.connect()
    assert settings.get("ai.host_watts", con) == "70"
    con.close()
