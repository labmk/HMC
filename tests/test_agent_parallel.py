"""The agent serves connections in threads (updates run in parallel):
one lock per app, the host lock held alone by a write that names no app, reads unlocked."""
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
import hmc_agent as A  # noqa: E402


class Drv:
    Failed = RuntimeError


def _run(monkeypatch, reqs, hold=0.2, meet=0):
    """Run `reqs` at once through handle(); each verb sleeps `hold`. (start, end) per request.
    With `meet`, each verb first waits (2 s at most) until `meet` verbs are inside at once: a test
    that asserts an overlap then holds on a loaded runner too, where a thread started 0.02 s later
    could begin after a 0.2 s sleep had ended (CI, 2026-11-28); run one after the other, the wait
    times out and the spans still do not overlap."""
    spans = {}
    together = threading.Barrier(meet, timeout=2) if meet else None

    def slow(name):
        def v(cfg, allow, drv, req):
            t = time.monotonic()
            if together:
                try:
                    together.wait()
                except threading.BrokenBarrierError:
                    pass
            time.sleep(hold)
            spans[req["id"]] = (t, time.monotonic())
            return {}
        return v
    for verb in {r["verb"] for r in reqs}:
        monkeypatch.setitem(A.VERBS, verb, slow(verb))
    threads = [threading.Thread(target=A.handle, args=({}, {}, Drv, r)) for r in reqs]
    for t in threads:
        t.start()
        time.sleep(0.02)        # in this order
    for t in threads:
        t.join(5)
    return spans


def _overlap(a, b):
    return a[0] < b[1] and b[0] < a[1]


def test_two_apps_update_at_once(monkeypatch):
    s = _run(monkeypatch, [{"id": 1, "verb": "pull", "app": "hmfoto"}, {"id": 2, "verb": "pull", "app": "hmtrip"}], meet=2)
    assert _overlap(s[1], s[2])


def test_one_app_stays_in_order(monkeypatch):
    s = _run(monkeypatch, [{"id": 1, "verb": "pull", "app": "hmfoto"}, {"id": 2, "verb": "apply", "app": "hmfoto"}])
    assert s[1][1] <= s[2][0]


def test_a_host_wide_write_runs_alone(monkeypatch):
    s = _run(monkeypatch, [{"id": 1, "verb": "pull", "app": "hmfoto"}, {"id": 2, "verb": "policy_set"},
                           {"id": 3, "verb": "pull", "app": "hmtrip"}])
    assert s[1][1] <= s[2][0] and not _overlap(s[2], s[3])


def test_reads_wait_for_nothing(monkeypatch):
    s = _run(monkeypatch, [{"id": 1, "verb": "apply", "app": "hmfoto"}, {"id": 2, "verb": "status", "app": "hmfoto"}], meet=2)
    assert _overlap(s[1], s[2])


def test_serve_answers_two_connections_side_by_side(monkeypatch):
    import json
    import os
    import socket
    monkeypatch.setattr(A, "load", lambda path, default: default)

    together = threading.Barrier(2, timeout=5)   # both inside at once, however loaded the runner

    def slow(cfg, allow, drv, req):
        together.wait()
        return {"app": req["app"]}
    monkeypatch.setitem(A.VERBS, "pull", slow)
    pairs = [socket.socketpair() for _ in range(2)]
    threads = [threading.Thread(target=A.serve, args=({}, Drv, {os.getuid()}, srv)) for srv, _ in pairs]
    for t in threads:
        t.start()
    for i, (_, cli) in enumerate(pairs):
        cli.sendall((json.dumps({"verb": "pull", "app": f"a{i}"}) + "\n").encode())
    answers = [json.loads(cli.makefile().readline()) for _, cli in pairs]
    assert [a["out"]["app"] for a in answers] == ["a0", "a1"]
    assert not together.broken                   # side by side: one after the other, the first waits alone
