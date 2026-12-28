"""agent.read: the page-read cache in front of the serial agent (2026-10-07)."""
import threading
import time

import pytest

from app import agent


@pytest.fixture
def calls(client, monkeypatch):
    seen = []

    def transport(req, timeout):
        seen.append(req["verb"])
        if req["verb"] == "status":
            time.sleep(0.05)
        return {"ok": True, "out": {"n": len(seen)}}
    monkeypatch.setattr(agent, "transport", transport)
    return seen


def test_repeat_read_is_one_call(calls):
    a = agent.read("u", "status", "hmdemo")
    b = agent.read("u", "status", "hmdemo")
    assert a == b and calls == ["status"]


def test_concurrent_reads_wait_for_the_one_in_flight(calls):
    out = []
    ts = [threading.Thread(target=lambda: out.append(agent.read("u", "status", "hmdemo"))) for _ in range(5)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert calls == ["status"] and len({o["n"] for o in out}) == 1


def test_a_write_drops_the_apps_reads(calls):
    agent.read("u", "status", "hmdemo")
    agent.read("u", "status", "other")
    agent.call("u", "restart", "hmdemo")
    agent.read("u", "status", "hmdemo")
    agent.read("u", "status", "other")
    assert calls == ["status", "status", "restart", "status"]


def test_dry_run_is_a_read(calls):
    agent.read("u", "status", "hmdemo")
    agent.call("u", "move", "hmdemo", dry_run=True)
    agent.read("u", "status", "hmdemo")
    assert calls == ["status", "move"]


def test_expires(calls, monkeypatch):
    agent.read("u", "status", "hmdemo")
    monkeypatch.setattr(agent, "READ_TTL", 0)
    agent.read("u", "status", "hmdemo")
    assert calls == ["status", "status"]


def test_unreachable_is_not_cached(client, monkeypatch):
    n = []

    def gone(req, timeout):
        n.append(1)
        raise agent.Unreachable("agent unreachable: gone")
    monkeypatch.setattr(agent, "transport", gone)
    for _ in range(2):
        with pytest.raises(agent.Unreachable):
            agent.read("u", "status", "hmdemo")
    assert len(n) == 2
