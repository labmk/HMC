"""What the metered AI calls say about the money (HMC#713; docs/architecture.md): four yellow
Attention items read from `ai_call`, and the month's forecast Settings › AI tokens shows.

`escalation`: a purpose whose first rung rarely suffices. `waste`: a provider's money spent on
answers nobody used. `loops`: one job asked again and again. `forecast`: the month will pass its
limit. The item for a limit already reached is `ladder.attention_items`.
"""
from __future__ import annotations

import datetime as dt
import time

from . import ladder

DAY = 86400
ESCALATION_DAYS = 7       # long enough for a purpose used a few times a day
ESCALATION_JOBS = 5       # fewer jobs say nothing about a purpose
ESCALATION_SHARE = 0.5    # above it, starting a rung higher is the cheaper ladder
WASTE_SHARE = 0.2         # some waste is the ladder working as meant
WASTE_MIN = 1.0           # in the provider's currency: below it a share is not worth a notice
LOOP_CALLS = 10           # in LOOP_SPAN; a long document climbing three rungs stays under it
LOOP_SPAN = 3600          # also how long a job must be quiet for its item to clear
MEAN_DAYS = 7             # the forecast's daily mean: a week holds the household's rhythm
HREF = "/_hmc/settings/ai-tokens#ai-spend"
LIMITS = "/_hmc/settings/ai-tokens#ai-limits"

# A row whose answer a higher rung of the same job replaced. A failed higher call replaced nothing.
_SUPERSEDED = ("EXISTS (SELECT 1 FROM ai_call h WHERE h.app=c.app AND h.purpose=c.purpose AND h.job=c.job "
               "AND h.at >= c.at AND h.at >= ? AND h.outcome <> 'error' AND " +
               "{h} > {c})".format(h="CASE h.rung WHEN 'basic' THEN 0 WHEN 'advanced' THEN 1 ELSE 2 END",
                                   c="CASE c.rung WHEN 'basic' THEN 0 WHEN 'advanced' THEN 1 ELSE 2 END"))


def escalation(con, now: int) -> list[dict]:
    """[{app, purpose, jobs, escalated, wasted: {currency: cost}}] over the limits above. A job
    escalated when a rung above basic answered; one whose every rung failed is the provider's
    trouble, not the first model's."""
    since = now - ESCALATION_DAYS * DAY
    out = []
    for r in con.execute(
            "SELECT app, purpose, COUNT(*) AS jobs, SUM(up) AS escalated FROM (SELECT app, purpose, job, "
            "MAX(rung <> 'basic') AS up FROM ai_call WHERE at >= ? AND outcome <> 'error' GROUP BY app, purpose, job) "
            "GROUP BY app, purpose ORDER BY app, purpose", (since,)).fetchall():
        if r["jobs"] < ESCALATION_JOBS or r["escalated"] <= r["jobs"] * ESCALATION_SHARE:
            continue
        lost = {w["cur"]: w["c"] for w in con.execute(
            "SELECT COALESCE(currency, '') AS cur, SUM(cost) AS c FROM ai_call c WHERE at >= ? AND app=? AND purpose=? "
            f"AND cost IS NOT NULL AND {_SUPERSEDED} GROUP BY 1", (since, r["app"], r["purpose"], since))}
        out.append({**dict(r), "wasted": lost})
    return out


def waste(con, now: int) -> dict:
    """{backend: (unused, spent, currency)} this month: unusable answers (one cut at the output
    limit is one), and usable ones a higher rung of the same job replaced."""
    m = ladder.month_start(now)
    lost = {r["backend"]: r["c"] or 0.0 for r in con.execute(
        f"SELECT backend, SUM(cost) AS c FROM ai_call c WHERE at >= ? AND (outcome = 'unusable' OR (outcome = 'ok' AND {_SUPERSEDED})) "
        "GROUP BY backend", (m, m))}
    return {b: (lost.get(b, 0.0), cost, cur) for b, (cost, cur) in ladder.spent(con, now).items()}


def loops(con, now: int) -> list[dict]:
    """[{app, job, calls, rungs, why}]: a job called more than LOOP_CALLS times within LOOP_SPAN in
    the last day and not quiet for LOOP_SPAN since. `calls` is the last day's."""
    jobs: dict[tuple[str, str], list] = {}
    for r in con.execute("SELECT app, job, at, rung, why FROM ai_call WHERE at >= ? ORDER BY at, rowid", (now - DAY,)):
        jobs.setdefault((r["app"], r["job"]), []).append(r)
    out = []
    for (app, job), rows in sorted(jobs.items()):
        if now - rows[-1]["at"] >= LOOP_SPAN or not any(
                b["at"] - a["at"] < LOOP_SPAN for a, b in zip(rows, rows[LOOP_CALLS:])):
            continue
        seen = {r["rung"] for r in rows}
        out.append({"app": app, "job": job, "calls": len(rows), "rungs": [r for r in ladder.RUNGS if r in seen],
                    "why": next((r["why"] for r in reversed(rows) if r["why"]), "")})
    return out


def forecast(con, now: int) -> dict:
    """{backend: (amount, currency)} by the month's end: `ladder.spent`, plus the daily mean of the
    last MEAN_DAYS for the days left (UTC, as the limit counts)."""
    first = dt.datetime.fromtimestamp(ladder.month_start(now), dt.timezone.utc)
    end = (first + dt.timedelta(days=32)).replace(day=1).timestamp()
    week = {r["backend"]: r["c"] or 0.0 for r in con.execute(
        "SELECT backend, SUM(cost) AS c FROM ai_call WHERE at >= ? GROUP BY backend", (now - MEAN_DAYS * DAY,))}
    return {b: (cost + week.get(b, 0.0) / MEAN_DAYS * (end - now) / DAY, cur)
            for b, (cost, cur) in ladder.spent(con, now).items()}


def attention_items(con, now: float | None = None) -> list[dict]:
    from . import attention, modelcat, pages
    now, item, fact, money = int(now or time.time()), attention._item, attention.fact, modelcat.money
    apps = {r["app"]: r["name"] for r in con.execute("SELECT app, name FROM apps")}
    out = []
    for r in escalation(con, now):
        name = apps.get(r["app"], r["app"])
        facts = [fact("Jobs", r["jobs"]), fact("Needed a higher rung", r["escalated"])]
        facts += [fact("Spent on replaced answers", money(c, cur)) for cur, c in sorted(r["wasted"].items()) if cur]
        out.append(item(
            f"ai-escalation:{r['app']}/{r['purpose']}", "yellow",
            f"{name}: {r['escalated']} of {r['jobs']} {r['purpose']} jobs in {ESCALATION_DAYS} days needed a stronger model.",
            HREF, name, "First AI model rarely suffices",
            f"Start {r['purpose']} on a higher rung, or fix the check that refuses the first answer.", facts))
    for b, (lost, cost, cur) in sorted(waste(con, now).items()):
        if lost < WASTE_MIN or lost <= cost * WASTE_SHARE:
            continue
        name = pages.SPEND_NAMES.get(b, b)
        out.append(item(
            f"ai-waste:{b}", "yellow", f"{name}: {money(lost, cur)} of {money(cost, cur)} this month paid for answers nobody used.",
            HREF, name, "AI money spent on unused answers",
            "Answers were unusable, or a stronger model replaced them. The table by app and rung shows where.",
            [fact("Unused", money(lost, cur)), fact("Spent this month", money(cost, cur)), fact("Share", f"{lost / cost:.0%}")]))
    for r in loops(con, now):
        name = apps.get(r["app"], r["app"])
        facts = [fact("Job", r["job"]), fact("Calls in a day", r["calls"]), fact("Rungs", ", ".join(r["rungs"]))]
        out.append(item(
            f"ai-loop:{r['app']}/{r['job']}", "yellow", f"{name} keeps asking AI for the same job: {r['calls']} calls in a day.",
            HREF, name, "An AI job repeats", "It clears once the job is quiet for an hour.",
            facts + ([fact("Last error", r["why"])] if r["why"] else [])))
    limits, spent = ladder.limits(con), ladder.spent(con, now)
    for b, (amount, cur) in sorted(forecast(con, now).items()):
        lim = limits.get(b)
        if lim is None or amount <= lim or spent[b][0] >= lim:
            continue
        name = pages.SPEND_NAMES.get(b, b)
        out.append(item(
            f"ai-forecast:{b}", "yellow", f"{name} is on course for {money(amount, cur)} this month, above its limit of {money(lim, cur)}.",
            LIMITS, name, "Monthly limit will be passed", "Raise the limit, or use the provider less until the month turns.",
            [fact("Spent", money(spent[b][0], cur)), fact("Forecast", money(amount, cur)), fact("Limit", money(lim, cur))]))
    return out
