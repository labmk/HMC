"""tests/load/loadrun.py: the judging, and one short run against a stub
HMC that serves the shapes the real apps do, so the harness is known to work before the real run."""
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app import loadrun as lr


def rows(action, seconds, t=0.0, depth=0, ok=True, status=200):
    return [{"t": t + i, "label": "a", "action": action, "s": s, "ok": ok, "status": status, "depth": depth}
            for i, s in enumerate(seconds)]


def result(verdict, prefix):
    return [c["result"] for c in verdict["checks"] if c["check"].startswith(prefix)]


def test_percentile_is_nearest_rank():
    assert lr.pct(list(range(1, 101)), 95) == 95
    assert lr.pct([3.0], 99) == 3.0
    assert lr.pct([], 50) is None


def test_fast_run_passes_and_slow_pictures_fail():
    fast = rows("page", [0.1] * 40) + rows("picture", [0.1] * 40)
    v = lr.judge(fast, [], minutes=20, warmup=120)
    assert v["pass"]
    assert result(v, "document p95") == ["n/a"]           # too few samples: reported, not judged
    slow = fast + rows("picture", [0.9] * 10)
    assert result(lr.judge(slow, [], 20, 120), "picture p95") == ["fail"]


def test_an_error_streak_or_a_401_fails_even_under_the_rate():
    ok = rows("page", [0.1] * 5000)
    bad = rows("page", [0.1] * 3, t=6000, ok=False, status=502)
    v = lr.judge(ok + bad, [], 20, 120)
    assert result(v, "errors") == ["pass"] and result(v, "error streak") == ["fail"]
    v = lr.judge(ok + rows("page", [0.1], t=7000, ok=False, status=401), [], 20, 120)
    assert result(v, "auth") == ["fail"]
    v = lr.judge(ok, [{"t": 900, "ok": False, "s": 0.1, "why": "HTTPError"}], 20, 120)
    assert result(v, "auth") == ["fail"]


def test_drift_and_depth_compare_the_end_with_the_start():
    first = rows("page", [0.1] * 30, t=130)
    last = rows("page", [0.3] * 30, t=1000)
    assert result(lr.judge(first + last, [], 20, 120), "page drift") == ["fail"]
    shallow = rows("scroll", [1.0] * 25, depth=3)
    deep = rows("scroll", [1.2] * 25, depth=22)
    assert result(lr.judge(shallow + deep, [], 20, 120), "scroll depth") == ["pass"]
    deep = rows("scroll", [2.0] * 25, depth=22)
    assert result(lr.judge(shallow + deep, [], 20, 120), "scroll depth") == ["fail"]


# ------------------------------------------------------------------ stub HMC
class Stub(BaseHTTPRequestHandler):
    seen: list = []
    refreshes = 0

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n))
        if self.path == "/_hmc/api/refresh":
            Stub.refreshes += 1
            assert body["refresh_token"].startswith("r")
        elif body.get("passphrase") != "pw":
            return self._send(401, b"{}")
        self._send(200, json.dumps({"access_token": "a", "refresh_token": "r1",
                                    "expires_in": 121}).encode())    # inside the margin: refresh each call

    def do_GET(self):
        Stub.seen.append(self.path)
        if self.headers.get("Authorization") != "Bearer a":
            return self._send(401)
        p = self.path
        if p == "/_hmc/api/apps":
            apps = [{"app": a, "base_path": f"/{a}"} for a in ("hmfoto", "hmtrip", "hmbi")]
            return self._send(200, json.dumps({"apps": apps}).encode())
        if p.startswith("/hmfoto/api/memes/?"):
            cur = int(p.split("cursor=")[1]) if "cursor=" in p else 0
            memes = [{"id": cur * 24 + i} for i in range(24)]
            return self._send(200, json.dumps({"memes": memes, "next_cursor": str(cur + 1) if cur < 3 else None}).encode())
        if p == "/hmtrip/":
            return self._send(200, b'<a href="/hmtrip/files/d1/view">x</a><img src="/hmtrip/files/d2/page/1.jpg">', "text/html")
        self._send(200, b"x" * 100, "image/jpeg")


@pytest.fixture()
def stub():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    Stub.seen, Stub.refreshes = [], 0
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_a_short_run_covers_every_action_and_refreshes(stub, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HMC_LOAD_USER", "t")
    monkeypatch.setenv("HMC_LOAD_PASSPHRASE", "pw")
    # This test is about coverage and the verdict's shape, not latency: on the busy CI runner
    # one stub picture took 1.006 s against the 1.0 s p99 budget and failed main (2026-10-21).
    monkeypatch.setattr(lr, "BUDGETS", {a: (60.0, 60.0) for a in lr.BUDGETS})
    code = lr.main(["--base", stub, "--minutes", "0.05", "--clients", "2", "--think", "0,0.01",
                    "--warmup", "0", "--seed", "1", "--out", str(tmp_path),
                    "--standalone", f"hmbi={stub}/hmbi"])
    out = json.loads((tmp_path / "verdict.json").read_text())
    assert {r["action"] for r in out["rows"]} == {"page", "picture", "document", "scroll"}
    assert all(r["ok"] for r in out["rows"]), [r for r in out["rows"] if not r["ok"]][:3]
    assert "hmbi@standalone" in out["meta"]["apps"]
    assert any("cursor=" in s for s in Stub.seen)                 # the scroll went past page one
    assert {"/hmtrip/files/d1/view", "/hmtrip/files/d2/page/1.jpg"} & set(Stub.seen)
    assert Stub.refreshes > 0 and out["auths"] and all(a["ok"] for a in out["auths"])
    assert code == 0
    text = (tmp_path / "summary.txt").read_text()
    assert "PASS" in text and "x" * 100 not in text               # no body in the record
