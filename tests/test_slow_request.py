"""A slow page is measured where it is served: every response says its time (Server-Timing),
and one past SLOW_REQUEST is a log line with its path, never its query."""
from app import web


def test_every_response_says_its_time_and_a_slow_one_is_logged(client, monkeypatch, capsys):
    r = client.get("/_hmc/version?token=secret")
    assert r.headers["Server-Timing"].startswith("app;dur=")
    assert "slow request" not in capsys.readouterr().out
    monkeypatch.setattr(web, "SLOW_REQUEST", 0)
    client.get("/_hmc/version?token=secret")
    out = capsys.readouterr().out
    assert "hmc: slow request GET /_hmc/version " in out and "secret" not in out
