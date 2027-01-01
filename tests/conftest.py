import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("HMC_ORIGIN", "http://testserver")
os.environ.setdefault("HMC_INSECURE_COOKIE", "1")
# the folds a module gates show, as on a host set up before modules; test_modules.py unsets it
os.environ.setdefault("HMC_MODULES", "backup,monitoring,updates")
os.environ.setdefault("HMC_AI_MODEL_FEED", "")   # the default is on GitHub: no test reads the network
os.environ.pop("HMC_ADMIN_USER", None)
os.environ.pop("HMC_ADMIN_HASH", None)
os.environ.pop("HMC_SECRETS_KEY", None)  # a test opts in by patching config.SECRETS_KEY
sys.path.insert(0, str(ROOT))

ADMIN, ADMIN_PW = "mikolas", "cedar willow quartz meadow"


@pytest.fixture(autouse=True, scope="session")
def _cheap_passphrase_hash():
    """scrypt at the production cost (n=2**14, ~50 ms) was 1750 calls and nearly half of the
    suite's CPU (HMC#424, 2026-11-14): every test that signs in pays it. No test asserts the
    cost, only that a right passphrase verifies and a wrong one does not, and a stored hash
    carries no cost, so hashing and checking inside one test agree. The dict is changed in
    place because the callers spread it (`**SCRYPT`)."""
    from app import accounts
    saved = dict(accounts.SCRYPT)
    accounts.SCRYPT.update(n=2 ** 4)
    yield
    accounts.SCRYPT.update(saved)


@pytest.fixture(autouse=True)
def _fresh_agent_reads():
    """agent.read caches page reads process-wide; a test must not see the last one's."""
    from app import agent
    agent.forget()
    yield
    agent.forget()


@pytest.fixture(autouse=True)
def _fresh_bootstrap_status(monkeypatch):
    from app import attention
    monkeypatch.setattr(attention, 'BOOTSTRAP', {'state': 'unchecked', 'files': [], 'seen': None})


@pytest.fixture(autouse=True)
def _fresh_offsite_watch(monkeypatch):
    """offsite.WATCH is the tick's last look, process-wide: a failed copy one test planted would
    be an attention item and a metric in the next."""
    from app import offsite
    monkeypatch.setattr(offsite, "WATCH", {"at": 0.0, "copies": None})


@pytest.fixture(autouse=True)
def _fresh_household_clock(monkeypatch):
    """pages keeps the household's timezone for a minute: one test's city moved a planned time in
    the next one's page (CI run 1555)."""
    from app import pages
    monkeypatch.setattr(pages, "_TZ", {"until": 0.0, "tz": None})


@pytest.fixture(autouse=True)
def _no_periodic_loop(monkeypatch):
    """The lifespan's periodic loop takes HMC's daily snapshot in a thread at once, racing the
    test: test_no_database_reads_as_unset_and_creates_nothing removed the DB and the snapshot's
    connect made it again (CI run 1040, "snapshot failed: no such table: users"). A test that
    needs a snapshot calls backup.snapshot() itself."""
    from app import backup

    async def idle(also=()):
        return None
    monkeypatch.setattr(backup, "loop", idle)


@pytest.fixture(autouse=True)
def _no_attention_tick(monkeypatch):
    """The lifespan loop would run a real tick, whose hmc_status call lands in a test's patched
    agent and its call counts. A test that needs the tick drives it itself."""
    from app import attention
    monkeypatch.setattr(attention, "tick", lambda now=None: None)


@pytest.fixture(autouse=True)
def _no_update_check(monkeypatch):
    """The lifespan starts selfupdate's check thread when the agent's socket exists, which it
    does on homesrv: the thread outlived the test's database ("no such table: audit") and once
    crashed the interpreter at exit (2026-10-10). test_selfupdate drives check_at_start itself."""
    from app import selfupdate
    monkeypatch.setattr(selfupdate, "start_check", lambda: None)


@pytest.fixture(autouse=True)
def _no_jobs_loop(monkeypatch):
    """Queue tests drive run_one explicitly; unrelated tests never call real apps."""
    from app import jobs
    async def idle(issue, lane="main", first=None):
        return None
    monkeypatch.setattr(jobs, 'loop', idle)


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import agent, config, web
    monkeypatch.setattr(config, "DATA", tmp_path)
    monkeypatch.setattr(web, "SIGNER", None)

    def no_agent(req, timeout):
        # Never the host's real socket: on homesrv it answers (root and HMC's uid may call), and
        # startup's self-update check recorded the live update's outcome into every test's DB
        # (2026-10-07, after the first live update). A test that needs an agent patches its own.
        raise agent.Unreachable("agent unreachable: no agent in tests")
    monkeypatch.setattr(agent, "transport", no_agent)
    with TestClient(web.app, headers={"Origin": "http://testserver"}) as c:
        yield c


def setup_admin(c, flow_done=True):
    """The first admin, as /_hmc/setup makes it. flow_done: also mark the first-setup flow
    finished, which is what every test of a set-up instance wants (tests/test_onboard.py
    drives the flow itself)."""
    r = c.post("/_hmc/setup", data={"handle": ADMIN, "display": "Mikolas", "passphrase": ADMIN_PW},
               follow_redirects=False)
    assert r.status_code == 200 and "Recovery code" in r.text, r.text
    if flow_done:
        from app import db, onboard
        con = db.connect()
        try:
            onboard.finish(con, ADMIN)
        finally:
            con.close()
    return r


def login(c, user=ADMIN, pw=ADMIN_PW):
    r = c.post("/_hmc/api/login", json={"user": user, "passphrase": pw})
    assert r.status_code == 200, r.text
    return r.json()


def enroll_app(app, upstream, actor=ADMIN):
    """An installed app in the registry without the App Store: the install gate itself, which is
    the only door there is (HMC is managed-only; the manual Enroll page and routes are gone)."""
    from app import db, registry
    con = db.connect()
    try:
        return registry.enroll(con, actor, app, upstream)
    finally:
        con.close()


@pytest.fixture
def admin(client):
    setup_admin(client)
    login(client)
    return client


@pytest.fixture(scope="session")
def mock_hmc():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    p = subprocess.Popen([sys.executable, str(ROOT / "vendor/hmkit/tools/mock-hmc"), "--port", str(port)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    yield f"http://127.0.0.1:{port}"
    p.terminate()


def pytest_addoption(parser):
    parser.addoption("--live", action="store_true",
                     help="run the live drill against the real hmc-agent (tests/test_ops_drill.py)")


def pytest_configure(config):
    config.addinivalue_line("markers", "live: needs the real hmc-agent; run with --live")


def pytest_collection_modifyitems(config, items):
    if config.getoption("--live"):
        return
    skip = pytest.mark.skip(reason="live drill: run with --live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _no_release_fetch(monkeypatch):
    """The updates tick reads a catalogue app's release text from GitHub; no test reaches it.
    test_releasenotes passes its own fetch. The caches are per test."""
    from app import images, releasenotes
    monkeypatch.setattr(releasenotes, "_fetch", lambda url: None)
    monkeypatch.setattr(releasenotes, "_CACHE", {})
    monkeypatch.setattr(images, "_failed", {})


@pytest.fixture(autouse=True)
def _no_ai_engine(monkeypatch):
    """A local tier starts models.start_engine, which would deploy Ollama through the agent and
    pull gigabytes from whatever endpoint the test names (homesrv's real one, often). Each call is
    recorded instead; test_models drives run_engine itself against a fake Ollama."""
    from app import models
    calls = []

    def start(tier, endpoint, who):
        if tier not in models.LOCAL_TIERS or not endpoint:
            return False
        calls.append((tier, endpoint, who))
        return True
    monkeypatch.setattr(models, "start_engine", start)
    return calls


@pytest.fixture(autouse=True)
def _every_app_sized(monkeypatch):
    """HMC#258: an app without a row in app/sizing-grades.txt is refused at every apply, and the tests'
    apps (hmdemo, ...) have none. They get the smallest row; the real rows stay as written.
    test_sizing puts `sizing.table.real` back to see the refusal."""
    from app import sizing
    real = sizing.table
    small = {g: {"memory": "256Mi", "storage": "1Gi"} for g in sizing.GRADES}

    def table(text=None):
        rows = real(text)

        class Any(dict):
            def get(self, app, default=None):
                return dict.get(self, app, small)
        return Any(rows)
    table.real = real
    monkeypatch.setattr(sizing, "table", table)


class Text(str):
    """A page's text where a test reads `.text` and `.status_code` of a response."""
    text = property(lambda self: str(self))
    status_code = 200


def section(client, name, **query):
    """Settings or System as one text: the list of rows and the page of every node below it (a menu
    node is a page at its own path, so what a section holds is spread over them). Nodes that are
    rows to a page elsewhere (`/_hmc/audit`) are not followed; a page filled in later is read whole."""
    import re
    seen, todo, out = set(), [f"/_hmc/{name}"], []
    while todo:
        path = todo.pop(0)
        if path in seen:
            continue
        seen.add(path)
        r = client.get(path, params=query if path == f"/_hmc/{name}" else None)
        out.append(r.text)
        todo += [h for h in re.findall(rf'href="(/_hmc/{name}/[^"#?]*)"', r.text)
                 if h not in seen and "/web-access" not in h and h != "/_hmc/system/radio"]
        todo += re.findall(rf'data-fallback="(/_hmc/{name}/[^"]*)"', r.text)
    return Text("\n".join(out))


def catalogue_pin(product, app):
    """The entry's own tag: it moves every week (tools/catalogue-bump), so no test names one."""
    from app import catalogue
    return next(a["manifest"]["image"].rpartition(":")[2]
                for a in catalogue.entries()[product]["apps"] if a["name"] == app)
