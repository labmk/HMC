"""The spend items of HMC#713 (app/aiprofile.py), each raised and cleared from seeded `ai_call` rows."""
import calendar

import pytest

NOW = calendar.timegm((2026, 11, 16, 0, 0, 0))      # mid-month: 15 days gone, 15 left
HOUR, DAY = 3600, 86400


@pytest.fixture
def con(admin):
    from app import db
    c = db.connect()
    c.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
              "VALUES ('hmfin','HMFin','http://127.0.0.1:9/hmfin/','/hmfin','{}','enrolled','{}',0)")
    yield c
    c.close()


def call(con, job, rung="basic", outcome="ok", cost=0.0, at=NOW - 2 * DAY, backend="anthropic", why=""):
    from app import aigate
    run = aigate.meter(con, "hmfin", "text.extract", job, rung, backend, "m", 10, 10,
                       None if outcome == "error" else cost, "" if outcome == "error" else "USD", outcome, 5, why)
    con.execute("UPDATE ai_call SET at=? WHERE run=?", (at, run))


def keys(con, now=NOW):
    from app import aiprofile, ladder
    return {i["key"]: i for i in aiprofile.attention_items(con, now) + ladder.attention_items(con, now)}


def test_escalation_names_a_purpose_whose_first_rung_rarely_suffices(con):
    for n in range(3):
        call(con, f"up{n}", outcome="unusable", cost=0.1)
        call(con, f"up{n}", "advanced", cost=0.2)
    call(con, "one")
    assert not keys(con)                                         # four jobs say nothing
    call(con, "two")
    item = keys(con)["ai-escalation:hmfin/text.extract"]
    assert item["severity"] == "yellow" and "3 of 5" in item["text"] and "$0.3" in str(item["facts"])
    call(con, "three")
    assert not keys(con)                                         # half is not above half
    assert not keys(con, NOW + 8 * DAY)


def test_a_job_that_failed_on_every_rung_is_not_an_escalation(con):
    for n in range(6):
        for rung in ("basic", "advanced", "best"):
            call(con, f"j{n}", rung, "error", why="HTTP 400: credit")
    assert not keys(con)


def test_waste_counts_unusable_and_replaced_answers(con):
    call(con, "used", cost=6)
    call(con, "cut", outcome="unusable", cost=1)
    call(con, "again", cost=0.4, at=NOW - 2 * DAY)
    call(con, "again", "advanced", "error", at=NOW - 2 * DAY + 60)   # replaced nothing
    assert not keys(con)
    call(con, "again", "best", cost=0.1, at=NOW - 2 * DAY + 90)
    call(con, "cut2", outcome="unusable", cost=0.5)
    item = keys(con)["ai-waste:anthropic"]                       # 1.9 of 8.0
    assert "1.90" in item["text"] and "8.00" in item["text"]
    call(con, "used2", cost=2)
    assert not keys(con)                                         # 19 % of 10


def test_waste_below_one_unit_is_silent(con):
    call(con, "cut", outcome="unusable", cost=0.99)
    assert not keys(con)


def test_a_repeated_job_is_a_loop_until_it_is_quiet_for_an_hour(con):
    for n in range(10):
        call(con, "folder:x", ("basic", "advanced")[n % 2], "error", at=NOW - 1800 + n, why=f"HTTP 400 {n}")
    assert not keys(con)
    call(con, "folder:x", "best", "error", at=NOW - 1700, why="HTTP 400 last")
    item = keys(con)["ai-loop:hmfin/folder:x"]
    facts = str(item["facts"])
    assert "HTTP 400 last" in facts and "basic, advanced, best" in facts and "11" in facts
    assert "ai-loop:hmfin/folder:x" in keys(con, NOW - 1700 + HOUR - 1)
    assert not keys(con, NOW - 1700 + HOUR)


def test_many_calls_spread_over_a_day_are_no_loop(con):
    for n in range(20):
        call(con, "slow", at=NOW - n * 600)
    assert not keys(con)


def test_the_forecast_warns_before_the_limit_and_the_limit_takes_over(con):
    from app import aiprofile
    con.execute("INSERT INTO ai_limit (backend, amount, set_by, set_at) VALUES ('anthropic', 24, 'x', 0)")
    call(con, "early", cost=1, at=NOW - 10 * DAY)
    call(con, "week", cost=7)
    assert aiprofile.forecast(con, NOW)["anthropic"] == (pytest.approx(8 + 15), "USD")
    assert not keys(con)
    con.execute("UPDATE ai_limit SET amount=22")
    assert set(keys(con)) == {"ai-forecast:anthropic"}
    con.execute("UPDATE ai_limit SET amount=8.01")               # just below the limit
    assert set(keys(con)) == {"ai-forecast:anthropic"}
    con.execute("UPDATE ai_limit SET amount=8")                  # at it
    assert set(keys(con)) == {"ai-limit:anthropic"}
    con.execute("UPDATE ai_limit SET amount=7")                  # above it
    assert set(keys(con)) == {"ai-limit:anthropic"}
    con.execute("UPDATE ai_limit SET amount=30")                 # raised
    assert not keys(con)


def test_ai_tokens_shows_the_forecast(admin, con):
    import time

    from conftest import section
    call(con, "a", cost=7, at=int(time.time()))
    assert "this week&#x27;s pace" in section(admin, "settings") or "this week&#39;s pace" in section(admin, "settings")


def test_items_reach_attention(con):
    import time

    from app import attention
    now = int(time.time())
    for n in range(11):
        call(con, "folder:x", outcome="error", at=now - n)
    assert "ai-loop:hmfin/folder:x" in {i["key"] for i in attention.items(con)}


def test_the_count_stays_cheap_in_a_month_of_20000_calls(con, monkeypatch):
    """HMC#733: every page's bar counts Attention. Steps of SQLite's machine, not milliseconds: a
    read of the whole month per call was 20,000 times 20,000 of them."""
    from app import attention
    con.executemany(
        "INSERT INTO ai_call(run, at, app, purpose, job, rung, backend, model, cost, currency, outcome, ms) "
        "VALUES (?, ?, 'hmfin', 'text.extract', ?, ?, 'anthropic', 'm', 0.01, 'USD', 'ok', 1)",
        [(f"r{n}", NOW - 14 * DAY + n * 60, f"j{n // 2}", "advanced" if n % 2 else "basic") for n in range(20000)])
    ticks = [0]

    def count():
        ticks[0] += 1

    con.set_progress_handler(count, 1000)
    first = attention.items(con, NOW)
    cold, ticks[0] = ticks[0], 0
    again = attention.items(con, NOW + 30)
    con.set_progress_handler(None, 0)
    assert any(i["key"] == "ai-waste:anthropic" for i in first) and [i["key"] for i in again] == [i["key"] for i in first]
    assert cold < 10_000, cold         # about 200 steps for a call, all queries together
    assert ticks[0] < 20, ticks[0]     # within the minute the month is not read again


def test_a_new_limit_shows_at_once(con):
    from app import attention, ladder
    call(con, "a", cost=5)
    assert not [i for i in attention.items(con, NOW) if i["key"].startswith("ai-limit")]
    ladder.set_limit(con, "mikolas", "anthropic", 1)
    assert [i for i in attention.items(con, NOW) if i["key"] == "ai-limit:anthropic"]
