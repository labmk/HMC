"""install/hmc-setup (docs/architecture.md), against a stub installer and a stub HMC.

The headless run and the terminal run get the same answers, one from a file and one typed
through a pty, and must send the installer and HMC the same things. That it sets up a real
host is Part C's test VM pair.
"""
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "install/hmc-setup"
IMAGE = "forge.example/labmk/hmc:v2330"
TOKEN = "tok-never-in-argv-1234"
CODE = "abcd-ef01-2345-6789"
DOC = {"settings": {"hm/declared": "1"}}
ANSWERS = {
    "image": IMAGE, "registry_token": TOKEN, "origin": "https://hmc.lan",
    "admin": {"handle": "admin", "display": "Admin", "passphrase": "a long admin passphrase"},
    "policy_passphrase": "policy passphrase 12",
    "household": {"language": "de", "timezone": "Europe/Berlin"},
    "location": {"city": "Berlin"}, "openai_key": "sk-test",
    "sizing": {"tier": "auto"}, "apps": ["hmtree"], "modules": ["backup"],
}
INSTALLER = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
S = Path(os.environ["HMC_INSTALL_SYSROOT"])
with open(S / "installer.log", "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "token": os.environ.get("HMC_REGISTRY_TOKEN"),
                        "cf": os.environ.get("HMC_CF_TOKEN")}) + "\n")
if os.environ.get("STUB_REFUSE") and "--dry-run" in sys.argv:
    print("hmc-install: openSUSE Leap 16 only", file=sys.stderr); sys.exit(1)
if "--dry-run" in sys.argv:
    print("hmc-install: would create the users"); sys.exit(0)
(S / "etc").mkdir(exist_ok=True)
(S / "etc/hmc-install.env").write_text(
    "# hmc-install answers\nIMAGE=%s\nORIGIN=%s\nROOT=%s\n" % tuple(sys.argv[i] for i in (2, 4, 6))
    + ("DEMO=1\n" if "--demo" in sys.argv else ""))
key = S / "root/hmc-secrets-key.backup"
if not (S / "coded").exists():
    key.parent.mkdir(exist_ok=True); key.write_text("not-a-real-key")
print("hmc-install: HMC 2.33.0 at %s (12 changes)" % sys.argv[4])
if "--new-setup-code" in sys.argv or not (S / "coded").exists():
    (S / "coded").write_text("")
    print("hmc-install: setup code: %s   (open .../_hmc/setup)" % os.environ["STUB_CODE"])
'''


class StubHMC:
    """The four routes hmc-setup calls, with what web.py answers."""

    def __init__(self, set_up=False, code=CODE):
        self.set_up, self.code, self.calls = set_up, code, []
        self.setup_body, self.applied, self.admin = None, None, ANSWERS["admin"]
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, status, doc=None, headers=()):
                raw = json.dumps(doc or {}).encode()
                self.send_response(status)
                for k, x in headers:
                    self.send_header(k, x)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                stub.calls.append(("GET", self.path, None, None))
                if self.path == "/_hmc/setup":
                    return self._reply(303, headers=[("Location", "/_hmc/login")]) if stub.set_up \
                        else self._reply(200)
                self._reply(404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                auth = self.headers.get("Authorization")
                stub.calls.append(("POST", self.path, body, auth))
                assert self.headers.get("Origin") is None and self.headers.get("Cookie") is None
                if self.path == "/_hmc/setup/api":
                    if not stub.set_up and body.get("code") != stub.code:
                        return self._reply(403, {"error": "setup code does not match"})
                    if stub.set_up:
                        return self._reply(409, {"error": "already set up"})
                    stub.setup_body, stub.set_up = body, True
                    steps = {k: "skipped" for k in ("policy", "household", "location", "alarm", "ai",
                                                     "sizing", "apps", "modules", "declarations")}
                    return self._reply(201, {"recovery_code": "rec-1111-2222", "steps": {**steps, "apps": "started"},
                                             "next": None})
                if self.path == "/_hmc/api/login":
                    if body != {"user": stub.admin["handle"], "passphrase": stub.admin["passphrase"]}:
                        return self._reply(401, {"error": "invalid credentials"})
                    return self._reply(200, {"access_token": "acc-1", "token_type": "Bearer"})
                if auth != "Bearer acc-1":
                    return self._reply(401, {"error": "sign in"})
                if self.path == "/_hmc/api/declarations/plan":
                    return self._reply(200, {"changes": [
                        {"part": "settings", "key": "hm/declared", "from": None, "to": "1",
                         "apply": stub.applied is None},
                        {"part": "secrets", "key": "llm/openai", "from": "unset", "to": "set", "apply": False,
                         "why": "a secret is typed, not declared"}]})
                if self.path == "/_hmc/api/declarations/apply":
                    stub.applied = body
                    return self._reply(200, {"applied": ["hm/declared"], "failed": {}, "changes": []})
                self._reply(404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"


@pytest.fixture
def env(tmp_path):
    sysroot = tmp_path / "sys"
    sysroot.mkdir()
    inst = tmp_path / "hmc-install"
    inst.write_text(INSTALLER)
    inst.chmod(0o755)
    (tmp_path / "doc.json").write_text(json.dumps(DOC))
    hmc = StubHMC()
    e = {"PATH": os.environ["PATH"], "HMC_INSTALL_SYSROOT": str(sysroot), "HMC_SETUP_INSTALLER": str(inst),
         "HMC_SETUP_URL": hmc.url, "STUB_CODE": CODE}
    yield type("Env", (), {"sysroot": sysroot, "hmc": hmc, "env": e, "doc": tmp_path / "doc.json",
                           "tmp": tmp_path})
    hmc.server.shutdown()


def installer_calls(env):
    log = env.sysroot / "installer.log"
    return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []


def headless(env, answers, **extra):
    f = env.tmp / "answers.json"
    f.write_text(json.dumps(answers))
    return subprocess.run([sys.executable, str(SETUP), "--answers", str(f)], env={**env.env, **extra},
                          capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)


# ------------------------------------------------------------ headless

def test_headless_sets_up_the_host_and_imports_declarations(env):
    r = headless(env, {**ANSWERS, "declarations": str(env.doc)})
    assert r.returncode == 0, r.stderr
    calls = installer_calls(env)
    assert [c["argv"][8:] for c in calls] == [["--dry-run"], []]
    assert calls[1]["argv"][:8] == ["--image", IMAGE, "--origin", "https://hmc.lan", "--root", "/srv/hm",
                                    "--access", "local"]
    # the token reaches the installer in its environment only
    assert all(c["token"] == TOKEN and TOKEN not in c["argv"] for c in calls)
    assert TOKEN not in r.stdout + r.stderr
    assert env.hmc.setup_body == {
        "code": CODE, "handle": "admin", "display": "Admin", "passphrase": "a long admin passphrase",
        "policy_passphrase": "policy passphrase 12",
        "household": {"language": "de", "timezone": "Europe/Berlin"},
        "location": {"city": "Berlin"}, "openai_key": "sk-test", "sizing": {"tier": "auto"},
        "apps": [{"name": "hmtree"}], "modules": ["backup"]}
    assert "declarations" not in env.hmc.setup_body   # planned, shown, then applied signed in
    assert env.hmc.applied == DOC
    assert "rec-1111-2222" in r.stdout
    assert "declarations: applied: 1, plan after: no changes" in r.stdout
    assert "secrets key backup still at /root/hmc-secrets-key.backup" in r.stdout


def test_cloudflare_access_reaches_the_installer(env):
    r = headless(env, {**ANSWERS, "access": "cloudflare", "origin": "https://demo.example.org",
                       "cloudflare_token": "cf-token-1234"})
    assert r.returncode == 0, r.stderr
    calls = installer_calls(env)
    assert all(c["argv"][6:8] == ["--access", "cloudflare"] and c["cf"] == "cf-token-1234" for c in calls)
    assert "cf-token-1234" not in r.stdout + r.stderr + json.dumps([c["argv"] for c in calls])
    r = headless(env, {**ANSWERS, "access": "wan"})
    assert r.returncode == 1 and "access is one of local, cloudflare" in r.stderr


def test_a_missing_required_answer_is_named(env):
    r = headless(env, {k: x for k, x in ANSWERS.items() if k != "image"})
    assert r.returncode == 1 and "image: required" in r.stderr
    assert installer_calls(env) == []
    r = headless(env, {k: x for k, x in ANSWERS.items() if k != "admin"})
    assert r.returncode == 1 and "admin: required to set up" in r.stderr


def test_no_module_ticked_is_sent(env):
    # Sent empty, the setting is saved and the next start leaves it; not sent, that start would
    # read the host as one from before modules and turn every module on
    assert headless(env, {**ANSWERS, "modules": []}).returncode == 0
    assert env.hmc.setup_body["modules"] == []


def test_a_skipped_modules_page_sends_nothing(env):
    assert headless(env, {k: x for k, x in ANSWERS.items() if k != "modules"}).returncode == 0
    assert "modules" not in env.hmc.setup_body


def test_preflight_refusal_stops_before_the_install(env):
    r = headless(env, ANSWERS, STUB_REFUSE="1")
    assert r.returncode == 1 and "preflight: hmc-install: openSUSE Leap 16 only" in r.stderr
    assert [c["argv"][8:] for c in installer_calls(env)] == [["--dry-run"]]


def test_a_rejected_answer_names_its_key(env):
    r = headless(env, {**ANSWERS, "policy_passphrase": "short"})
    assert r.returncode == 1 and "policy_passphrase: at least 12 characters" in r.stderr
    assert env.hmc.setup_body is None


def test_a_lost_setup_code_is_replaced(env):
    (env.sysroot / "coded").write_text("")       # an earlier run printed the code
    r = headless(env, ANSWERS)
    assert r.returncode == 0, r.stderr
    assert [c["argv"][8:] for c in installer_calls(env)] == [["--dry-run"], [], ["--new-setup-code"]]
    assert env.hmc.setup_body["code"] == CODE


def test_second_run_keeps_the_answers_and_imports_into_a_set_up_host(env):
    assert headless(env, ANSWERS).returncode == 0
    (env.sysroot / "root/hmc-secrets-key.backup").unlink()
    first = env.hmc.setup_body
    r = headless(env, {"admin": {"handle": "admin", "passphrase": "a long admin passphrase"},
                       "declarations": DOC}, HMC_REGISTRY_TOKEN="")
    assert r.returncode == 0, r.stderr
    # the host answers come from /etc/hmc-install.env; HMC is not set up a second time
    assert installer_calls(env)[-1]["argv"] == ["--image", IMAGE, "--origin", "https://hmc.lan",
                                                "--root", "/srv/hm", "--access", "local"]
    assert env.hmc.setup_body is first
    assert [c[1] for c in env.hmc.calls if c[1] == "/_hmc/setup/api"] == ["/_hmc/setup/api"]
    assert env.hmc.applied == DOC
    assert "first setup: done before this run" in r.stdout and "secrets key" not in r.stdout


def test_no_terminal_and_no_answers_stops(env):
    r = subprocess.run([sys.executable, str(SETUP)], env=env.env, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=30)
    assert r.returncode == 1 and "no terminal: pass --answers" in r.stderr


def test_the_choices_are_hmcs():
    sys.path.insert(0, str(ROOT))
    from app import catalogue, models, modules, pages
    src = SETUP.read_text()
    ns = {}
    for name in ("LANGUAGES", "THEMES", "TIERS", "APPS", "MODULES"):
        exec(re.search(rf"^{name} = .*$", src, re.M)[0], ns)
    assert ns["LANGUAGES"] == tuple(c for c, _ in pages.LANGUAGES)
    assert ns["THEMES"] == tuple(c for c, _ in pages.THEMES)
    assert ns["TIERS"] == ("auto",) + models.TIER_NAMES
    assert ns["APPS"] == catalogue.NAMES
    assert ns["MODULES"] == modules.NAMES


# ------------------------------------------------------------ the terminal

ENTER, RIGHT, DOWN = "\r", "\x1bOC", "\x1bOB"


class Pty:
    def __init__(self, args, env):
        import fcntl
        import termios
        self.fd, tty = pty.openpty()
        fcntl.ioctl(tty, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        self.proc = subprocess.Popen([sys.executable, *args], env=env, stdin=tty, stdout=tty, stderr=tty,
                                     start_new_session=True)
        os.close(tty)
        self.out = b""

    def _read(self, secs):
        end = time.monotonic() + secs
        while time.monotonic() < end:
            r, _, _ = select.select([self.fd], [], [], 0.1)
            if r:
                try:
                    chunk = os.read(self.fd, 65536)
                except OSError:
                    return False
                if not chunk:
                    return False
                self.out += chunk
                return True
        return True

    def screen(self):
        text = re.sub(rb"\x1b(\[[0-9;?]*[A-Za-z]|[()][A-Z0-9]|[=>]|O[A-Z])", b"", self.out)
        return re.sub(r"\s+", "", text.decode(errors="replace"))

    def wait(self, text, secs=20):
        """Until `text` (whitespace ignored: curses moves the cursor over blanks) is on screen."""
        want, end = re.sub(r"\s+", "", text), time.monotonic() + secs
        while want not in self.screen():
            if time.monotonic() > end or not self._read(0.5) and want not in self.screen():
                raise AssertionError(f"not on screen: {text!r}; last: {self.screen()[-400:]!r}")

    def send(self, *keys):
        self.out = b""     # what is waited for next is what these keys bring
        for k in keys:
            os.write(self.fd, k.encode())
            time.sleep(0.05)

    def exit_code(self):
        while self._read(0.5) and self.proc.poll() is None:
            pass
        return self.proc.wait(timeout=20)


def test_terminal_run_sends_what_the_headless_run_does(env, tmp_path):
    a = ANSWERS
    t = Pty([str(SETUP)], {**env.env, "TERM": "xterm"})
    t.wait("1/17 Production or demo")
    t.send(ENTER)
    t.wait("2/17 Data root")
    t.send(ENTER)                                               # /srv/hm, the default
    t.wait("3/17 Registry and image")
    t.send(a["image"], ENTER, TOKEN, ENTER)
    t.wait("4/17 Origin")
    t.send(ENTER, a["origin"], ENTER, ENTER)                    # local, the default; no token
    t.wait("5/17 Edge")
    t.wait("self-signed certificate for hmc.lan")
    t.send(ENTER)
    t.wait("6/17 Preflight")
    t.send(ENTER)
    t.wait("7/17 Secrets key")
    t.send(ENTER)
    t.wait("8/17 Administrator")
    adm = a["admin"]
    t.send(adm["handle"], ENTER, adm["display"], ENTER, adm["passphrase"], ENTER, adm["passphrase"], ENTER)
    t.wait("9/17 Host policy")
    t.send(a["policy_passphrase"], ENTER)
    t.wait("10/17 Household")
    t.send(*[RIGHT] * 5, ENTER, "Europe/Berlin", ENTER)    # de
    t.wait("11/17 Location, alarm, AI")
    t.send(ENTER, "Berlin", *[ENTER] * 7, "sk-test", ENTER)
    t.wait("12/17 Sizing")
    t.send(RIGHT, ENTER, ENTER)
    t.wait("13/17 Apps")
    # hmtree ticked; Enter walks the remaining rows, one per catalogue app
    from app import catalogue
    t.send(DOWN, " ", *[ENTER] * (len(catalogue.NAMES) - 1))
    t.wait("14/17 Modules")
    t.send(" ", ENTER, ENTER, ENTER)    # three switches: backup ticked
    t.wait("15/17 Recovery code")
    t.wait("rec-1111-2222")
    t.send(ENTER)
    t.wait("16/17 Declarations import")
    t.send(str(env.doc), ENTER)
    t.wait("16/17 Declarations plan")
    t.wait("settings hm/declared: None -> 1")
    t.send(ENTER)
    t.wait("17/17 Summary")
    t.wait("plan after: no changes")
    t.send(ENTER)
    assert t.exit_code() == 0
    tui_body, tui_applied, tui_calls = env.hmc.setup_body, env.hmc.applied, installer_calls(env)

    # the same answers headless, on a fresh host and a fresh HMC
    sysroot = tmp_path / "sys2"
    sysroot.mkdir()
    hmc = StubHMC()
    try:
        r = headless(env, {**a, "declarations": str(env.doc)}, HMC_INSTALL_SYSROOT=str(sysroot),
                     HMC_SETUP_URL=hmc.url)
        assert r.returncode == 0, r.stderr
        assert hmc.setup_body == tui_body and hmc.applied == tui_applied
        assert [c["argv"] for c in installer_calls(type("E", (), {"sysroot": sysroot}))] == \
            [c["argv"] for c in tui_calls]
    finally:
        hmc.server.shutdown()


def test_terminal_back_and_a_rejected_answer(env):
    t = Pty([str(SETUP)], {**env.env, "TERM": "xterm"})
    t.wait("1/17 Production or demo")
    t.send(ENTER)
    t.wait("2/17 Data root")
    t.send(ENTER)
    t.wait("3/17 Registry and image")
    t.send(ENTER, ENTER)
    t.wait("required: <registry>/<repo>:<tag>")
    t.send(IMAGE, ENTER, ENTER)
    t.wait("4/17 Origin")
    t.send("\x1b")
    t.wait("3/17 Registry and image")
    t.send(ENTER, ENTER)
    t.wait("4/17 Origin")
    t.send(ENTER, "http://plain", ENTER, ENTER)
    t.wait("required: https://<host>")
    t.proc.send_signal(signal.SIGINT)     # Ctrl-C; the pty is not its controlling terminal
    assert t.exit_code() == 130
    assert installer_calls(env) == []


def test_the_image_in_the_environment_fills_the_image_page(env):
    t = Pty([str(SETUP)], {**env.env, "TERM": "xterm", "HMC_IMAGE": IMAGE})
    t.wait("1/17 Production or demo")
    t.send(ENTER)
    t.wait("2/17 Data root")
    t.send(ENTER)
    t.wait("3/17 Registry and image")
    t.wait(IMAGE)
    t.send(ENTER, ENTER)
    t.wait("4/17 Origin")
    t.proc.send_signal(signal.SIGINT)
    assert t.exit_code() == 130


def test_a_demo_asks_for_the_passphrase_only(env):
    r = headless(env, {"demo": True, "image": IMAGE, "origin": "https://hmc.lan",
                       "admin": {"passphrase": "a long admin passphrase"}})
    assert r.returncode == 0, r.stderr
    assert all("--demo" in c["argv"] for c in installer_calls(env))
    assert env.hmc.setup_body == {"code": CODE, "passphrase": "a long admin passphrase"}
    assert "demo1 and demo2" in r.stdout and env.hmc.applied is None
    # a second run keeps what the host is, and does not turn it into the other
    r = headless(env, {"demo": False, "image": IMAGE, "origin": "https://hmc.lan"})
    assert r.returncode == 1 and "already installed as demo" in r.stderr


def test_terminal_demo_skips_the_predefined_pages(env):
    t = Pty([str(SETUP)], {**env.env, "TERM": "xterm", "HMC_IMAGE": IMAGE})
    t.wait("1/17 Production or demo")
    t.send(RIGHT, ENTER)
    t.wait("2/17 Data root")
    t.send(ENTER)
    t.wait("3/17 Registry and image")
    t.send(ENTER, ENTER)
    t.wait("4/17 Origin")
    t.send(ENTER, "https://hmc.lan", ENTER, ENTER)
    t.wait("5/17 Edge")
    t.send(ENTER)
    t.wait("6/17 Preflight")
    t.send(ENTER)
    t.wait("7/17 Secrets key")
    t.send(ENTER)
    t.wait("8/17 Administrator")
    t.send("a long admin passphrase", ENTER, "a long admin passphrase", ENTER)
    t.wait("15/17 Recovery code")
    t.send(ENTER)
    t.wait("17/17 Summary")
    t.send(ENTER)
    assert t.exit_code() == 0
    assert env.hmc.setup_body == {"code": CODE, "passphrase": "a long admin passphrase"}
