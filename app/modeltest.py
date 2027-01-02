"""The model test: what a recommendation of the catalogue review rests on (docs/admin.md).

Every model that could serve a function does the same invented jobs with known answers, through the
call the apps' requests take (aigate), and its answers are graded by code. The recommendation is
arithmetic over the results: the cheapest model that passes, and the cheapest one that did better.
No model's opinion of another is shown.

A job's score is the share of its facts that are right; a function's score is the mean over its
jobs. An answer that cannot be used (no JSON, cut, empty) scores 0 and fails the model. A provider
that refuses or does not answer says nothing about the model: it stays untested, with the reason.

Cloud models are tested once for every household: the hmmodels repository runs `measure` with its own
keys and publishes the results in the model feed (modelfeed.py), which `take` writes to `model_test`.
HMC spends nothing on them. A local model depends on the machine, so the review tests the ones a
function is set to or limited to here; that result is asked again when the test changes or after
FRESH_DAYS. A cloud model takes every job twice, a local one once: a local job takes minutes.

A function's test may come in a second kind, for apps that read other papers than documents (contract 2.37,
`ai.reads`): `text.extract@finance` is its key in EXAM, in the feed and in the results. In a finance job the
rows add up to a printed total, and an answer whose rows do not is worth nothing: an app refuses it too.

hmmodels imports this module from main: EXAM, PASS, REPEATS, FRESH_DAYS, `exam_id`, `_pictures`,
`measure`, `passed` and `split` are its interface."""
from __future__ import annotations

import concurrent.futures
import datetime
import hashlib
import json
import math
import pathlib
import random
import re
import time

from . import financeexam, models

PASS = 0.95              # the share of facts right a recommended model needs, with no unusable answer
REPEATS = 2              # times a cloud model does each job
FRESH_DAYS = 90          # a provider changes a model under its name: older results are asked again
PARALLEL = 6             # cloud calls at once
LOCAL_RESERVE = 15 * 60  # seconds a local model's turn needs left in the job
PICTURES = pathlib.Path(__file__).parent / "modelexam"
SYSTEM = "Answer with one JSON object and nothing else. Dates are YYYY-MM-DD, numbers are plain JSON numbers. " \
         "Use null for what the source does not say; never guess."


# --- the jobs (every name and figure is invented) -------------------------------------------

def _statement() -> tuple[str, list]:
    """A bank statement of 60 lines: long answers are where small models lose lines or break the JSON."""
    r = random.Random(4471)
    who = ["Kestrel Lamp Works", "Birkenhof Markt", "Stadtwerke Nord", "Cafe Mirabel", "Tram & Bus", "Orchard Rent",
           "Pinewood Gym", "Larkspur Books", "Dr. Ahornblatt", "Fenwick Insurance"]
    day, text, rows = datetime.date(2030, 12, 3), [], []
    for i in range(60):
        day += datetime.timedelta(days=r.choice((0, 0, 1, 1, 2)))
        credit = r.random() < 0.15
        amount = r.randint(199, 189_999) / 100
        shown = f"{amount:,.2f}".replace(",", " ").replace(".", ",").replace(" ", ".")
        payee = r.choice(who)
        text.append(f"{day:%d.%m.} {day + datetime.timedelta(days=1):%d.%m.} {payee} REF{r.randint(10_000, 99_999)}  {shown}{'+' if credit else '-'}")
        rows.append({"date": day.isoformat(), "payee": payee, "amount": amount if credit else -amount})
    return f"Kontoauszug 03.12.2030 bis {day:%d.%m.%Y}, Betraege in EUR\n" + "\n".join(text), rows


_ROWS_TEXT, _ROWS = _statement()
_LEDGER = """date | category | shop | amount EUR | paid by
2031-01-04 | groceries | Birkenhof | 62.40 | Ada
2031-01-09 | fuel | Nordtank | 71.15 | Bo
2031-01-11 | groceries | Birkenhof | 48.05 | Bo
2031-01-19 | pharmacy | Linden | 12.90 | Ada
2031-01-27 | groceries | Hofladen | 23.55 | Ada
2031-02-02 | groceries | Birkenhof | 57.30 | Ada
2031-02-08 | fuel | Nordtank | 66.85 | Ada
2031-02-14 | restaurant | Mirabel | 84.00 | Bo
2031-02-15 | groceries | Birkenhof (refund) | -9.80 | Ada
2031-02-21 | pharmacy | Linden | 31.20 | Bo
2031-03-01 | groceries | Hofladen | 40.10 | Bo"""
_LABELS = "invoice, receipt, contract, bank statement, medical report, payslip, insurance policy, travel ticket, warranty, tax notice"


def _ask(q: str, answer) -> tuple:
    return (f'{_LEDGER}\n\nQuestion: {q}\nAnswer as {{"answer": ...}}, null when the table does not say.', {"answer": answer}, None)


def _label(text: str, label: str) -> tuple:
    return (f'Labels: {_LABELS}\n\nDocument, read by OCR:\n{text}\n\nChoose the one label that fits: {{"label": ...}}',
            {"label": label}, None)


# {function: [(prompt, expected, picture)]}. expected: a dict graded by `grade`, or for prose a list
# of word groups of which the answer names at least one each.
EXAM = {
    "text.extract": [
        ("""Extract {"supplier", "invoice_no", "invoice_date", "due_date", "order_no", "net", "vat", "total", "currency", "iban"}.

Kestrel Lamp Works GmbH, Wacholderweg 14
Rechnung Nr. 4471-B vom 02.03.2031 zu Lieferschein 99812
2 Tischleuchte Messing   à 1.048,50      2.097,00
3 Leinenschirm           à    12,20         36,60
Zwischensumme                             2.133,60
5 % Treuerabatt                            -106,68
Netto                                     2.026,92
USt. 19 %                                   385,11
Rechnungsbetrag EUR                       2.412,03
Zahlbar innerhalb von 14 Tagen nach Rechnungsdatum ohne Abzug. Ihre Auftragsnummer: nicht angegeben.""",
         {"supplier": "Kestrel Lamp Works GmbH", "invoice_no": "4471-B", "invoice_date": "2031-03-02", "due_date": "2031-03-16",
          "order_no": None, "net": 2026.92, "vat": 385.11, "total": 2412.03, "currency": "EUR", "iban": None}, None),
        ("""Extract the appointment that is valid now: {"date", "start", "end", "place", "bring", "phone"}. Times are HH:MM.

From: Praxis Ahornblatt
Liebe Frau Muster, Ihr Termin zur Kontrolle am Dienstag, 04.03.2031 um 9:30 Uhr in der Lindenallee 2 muss leider entfallen.
Neuer Termin: Donnerstag der darauffolgenden Woche, 13.03.2031, 14:15 Uhr, Dauer etwa 45 Minuten. Achtung, wir sind umgezogen:
Birkenweg 7, 2. Stock. Bitte bringen Sie den Impfpass mit, die Versichertenkarte brauchen wir nicht.""",
         {"date": "2031-03-13", "start": "14:15",
          "end": "15:00", "place": ["Birkenweg 7, 2. Stock", "Birkenweg 7"], "bring": ["Impfpass", "den Impfpass"], "phone": None}, None),
        ("""Extract {"provider", "customer_no", "contract_no", "start", "minimum_months", "notice_months", "monthly_price", "price_after_minimum", "setup_fee"}.

Договор на услуги связи. Оператор: Северный Луч. Абонент № 80-316-553, договор № СЛ-2031/07.
Услуга предоставляется с 1 апреля 2031 г. Минимальный срок договора: два года, затем договор бессрочный
и расторгается с уведомлением за один месяц. Плата: 24,90 EUR в месяц, по окончании минимального срока 34,90 EUR.
Подключение бесплатно (обычно 49,00 EUR).""",
         {"provider": "Северный Луч", "customer_no": "80-316-553", "contract_no": "СЛ-2031/07", "start": "2031-04-01", "minimum_months": 24,
          "notice_months": 1, "monthly_price": 24.9, "price_after_minimum": 34.9, "setup_fee": 0}, None),
        ("""Extract every booking: {"bookings": [{"date", "payee", "amount"}]}. The date is the first one of a line (booking day), the payee
has no reference number, and the amount is negative for a line ending in - and positive for one ending in +.

""" + _ROWS_TEXT, {"bookings": _ROWS}, None),
    ],
    "text.label": [
        _label("Lumen & Sohn  Datum 03.02.2031 18:42  SUMME EUR 9,88  Bar 20,00  Rueckgeld 10,12  Vielen Dank", "receipt"),
        _label("Zahlbar bis 16.03.2031 auf unser Konto. Rechnungsbetrag 2.412,03 EUR. Lieferschein 99812 liegt bei.", "invoice"),
        _label("Brutto 4.210,00  Lohnsteuer 611,20  KV 307,33  Auszahlung 2.744,18  Abrechnungsmonat 01/2031", "payslip"),
        _label("Страховой полис. Страховая сумма 50 000. Срок действия с 01.01.2031. Франшиза 150. Застрахованные риски: вода, пожар", "insurance policy"),
        _label("Alter Saldo 1.204,11+  Neuer Saldo 988,40+  Blatt 2 von 3  Lastschrift Orchard Rent 840,00-", "bank statement"),
        _label("Befund: Roentgen Thorax in zwei Ebenen. Kein Nachweis von Infiltraten. Herz normal gross. MfG Dr. Ahornblatt", "medical report"),
        _label("B e s c h e i d  ueber Einkommen5teuer 2030. Festgesetzt werden 3.118 EUR. Erstattung 402,16. Rechtsbehelfsbelehrung", "tax notice"),
        _label("Keep this card with your proof of purchase. We repair or replace the product free of charge for 36 months if it is defective.", "warranty"),
    ],
    "text.ask": [
        _ask("How much was spent on groceries in January 2031?", 134.0),
        _ask("How much did groceries cost in February 2031 after the refund?", 47.5),
        _ask("Who paid more for fuel, and by how much? Answer with the difference in EUR only.", 4.3),
        _ask("Сколько всего заплатила Ada в феврале 2031 года, с учётом возврата?", 114.35),
        _ask("An welchem Datum war der teuerste Einkauf?", "2031-02-14"),
        _ask("How much was spent on electricity?", None),
    ],
    "vision.extract": [
        ('Read this receipt: {"shop", "date", "time", "total", "cash", "change", "receipt_no", "items": [{"name", "amount"}]}. Items are '
         'every line between the time and the total, discounts and deposits included, with the amount at the line\'s end.',
         {"shop": "Lumen & Sohn", "date": "2031-02-03", "time": "18:42", "total": 9.88, "cash": 20, "change": 10.12, "receipt_no": "4471",
          "items": [{"name": ["Hafermilch", "2 x 1,49 Hafermilch"], "amount": 2.98}, {"name": ["Tomaten", "Tomaten 0,486 kg"], "amount": 1.7},
                    {"name": "Spülmittel", "amount": 2.25}, {"name": "Brot", "amount": 3.4}, {"name": "Rabatt Brot", "amount": -0.7},
                    {"name": "Pfand", "amount": 0.25}]}, "receipt.png"),
        ('Read this timetable: {"lessons": [{"class", "day", "time"}]}, one entry per filled cell, the day as in the header.',
         {"lessons": [{"class": c, "day": d, "time": t} for c, d, t in (
             ("Judo", "Mon", "16:30"), ("Judo", "Wed", "17:15"), ("Judo", "Fri", "15:45"), ("Choir", "Tue", "18:00"), ("Choir", "Thu", "18:20"),
             ("Chess", "Mon", "17:10"), ("Chess", "Thu", "16:05"), ("Pottery", "Tue", "15:35"), ("Pottery", "Fri", "18:50"))]}, "timetable.png"),
        ('Read this letter: {"company", "customer_no", "reading_date", "reading_kwh", "previous_kwh", "new_payment", "first_due", "iban"}.',
         {"company": "Nordlicht Energy", "customer_no": "80-316-553", "reading_date": "2030-11-28", "reading_kwh": 48817, "previous_kwh": 45938,
          "new_payment": 94.5, "first_due": "2031-01-01", "iban": None}, "letter.png"),
    ],
    "vision.describe": [
        ("Describe this picture in three sentences: what there is, how many of each, and the colours.",
         [["red"], ["house", "barn", "cottage", "building"], ["blue"], ["car", "vehicle"], ["three", "3"], ["tree"], ["sun"], ["yellow", "gold"]], "house.png"),
        ("Describe this picture in three sentences: what there is, how many of each, and the colours.",
         [["clock"], ["blue"], ["mug", "cup"], ["two", "2", "pair"], ["green"], ["apple"], ["table", "desk"], ["brown", "wood"]], "table.png"),
    ],
}

DOCUMENTS = "documents"
EXAM |= {f"{p}@finance": jobs for p, jobs in financeexam.JOBS.items()}


def split(function: str) -> tuple[str, str]:
    """(purpose, kind) of a key of EXAM."""
    p, _, kind = function.partition("@")
    return p, kind or DOCUMENTS


def named(p: str, kind: str) -> str:
    """The key of EXAM for a purpose and what an app reads: the documents' where the kind has no test."""
    return f"{p}@{kind}" if f"{p}@{kind}" in EXAM else p


def _pictures() -> dict:
    return {c[2]: (PICTURES / c[2]).read_bytes() for cases in EXAM.values() for c in cases if c[2]}


def exam_id(p: str) -> str:
    """The test of one function as a short hash: a result of another test is not comparable."""
    pics = [hashlib.sha256((PICTURES / c[2]).read_bytes()).hexdigest() for c in EXAM[p] if c[2]]
    return hashlib.sha256(json.dumps([SYSTEM, EXAM[p], pics]).encode()).hexdigest()[:12]


# --- grading (pure) -------------------------------------------------------------------------

def _plain(v) -> str:
    return re.sub(r"[\W_]+", "", str(v)).casefold()


def _same(want, got) -> bool:
    if isinstance(want, list):                     # any of these spellings
        return any(_same(w, got) for w in want)
    if want is None or got is None:
        return want is None and got is None
    if isinstance(want, (int, float)):
        try:
            return not isinstance(got, bool) and abs(float(got) - want) < 0.005
        except (TypeError, ValueError):
            return False
    return not isinstance(got, (dict, list)) and _plain(want) == _plain(got)


def _row_same(want: dict, got) -> bool:
    return isinstance(got, dict) and all(k in got and _same(v, got[k]) for k, v in want.items())


def grade(want, text: str) -> float:
    """The share of the facts `text` has right. A list of rows counts one fact per row, in any order,
    and a row too many counts as a wrong one; a missing key is wrong even where null is right."""
    if isinstance(want, list):
        words = set(re.findall(r"\w+", text.casefold()))
        return sum(any(w in words or w + "s" in words or w + "en" in words for w in group) for group in want) / len(want)
    try:
        got = json.loads(text)
    except ValueError:
        return 0.0
    if not isinstance(got, dict):
        return 0.0
    if not _adds_up(want, got):
        return 0.0
    right, total = _count(want, got)
    return right / total


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return math.nan                 # equal to nothing: a sum with it is wrong


def _adds_up(want: dict, got: dict) -> bool:
    """The rows read come to the printed total: bookings from the opening to the closing balance, holdings to
    their value. True for an answer that has neither."""
    rows = lambda k, f: sum(_num(r.get(f)) if isinstance(r, dict) else math.nan for r in got[k]) if isinstance(got.get(k), list) else math.nan
    if "balances" in want:
        b = got.get("balances") if isinstance(got.get("balances"), dict) else {}
        return abs(_num(b.get("opening")) + rows("transactions", "amount") - want["balances"]["closing"]) < 0.005
    if "positions" in want:
        return abs(rows("positions", "value") - want["total"]) < 0.005
    return True


def _count(want: dict, got: dict) -> tuple[int, int]:
    """(facts right, facts) of an object, one inside another included."""
    right = total = 0
    for k, v in want.items():
        if isinstance(v, dict):
            r, n = _count(v, got[k] if isinstance(got.get(k), dict) else {})
            right, total = right + r, total + n
        elif isinstance(v, list) and v and isinstance(v[0], dict):
            rows = list(got[k]) if isinstance(got.get(k), list) else []
            total += max(len(v), len(rows))
            for w in v:
                hit = next((i for i, g in enumerate(rows) if _row_same(w, g)), None)
                if hit is not None:
                    rows.pop(hit)
                    right += 1
        else:
            total += 1
            right += k in got and _same(v, got[k])
    return right, total


# --- the results ----------------------------------------------------------------------------

def init(con) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS model_test (
        model TEXT NOT NULL, backend TEXT NOT NULL, purpose TEXT NOT NULL, exam TEXT NOT NULL,
        score REAL NOT NULL, jobs INTEGER NOT NULL, unusable INTEGER NOT NULL,
        tokens_in REAL NOT NULL, tokens_out REAL NOT NULL, seconds REAL NOT NULL, at INTEGER NOT NULL,
        PRIMARY KEY (model, backend, purpose))""")


def results(con, now: float | None = None) -> dict:
    """{(model, backend, function): row} of the results that still count. The feed's count as published:
    hmmodels decides when to test again, and its test may be newer than this HMC's."""
    cut, exams = (now or time.time()) - FRESH_DAYS * 86400, {p: exam_id(p) for p in EXAM}
    return {(r["model"], r["backend"], r["purpose"]): dict(r)
            for r in con.execute("SELECT * FROM model_test")
            if r["backend"] in models.CLOUD or r["at"] >= cut and exams.get(r["purpose"]) == r["exam"]}


def passed(r: dict) -> bool:
    return r["score"] >= PASS and not r["unusable"]


def _usd(price, tin: float, tout: float) -> float:
    return (price[0] * tin + price[1] * tout) / 1_000_000


def _job(con, value: dict, key: str | None, case: tuple, pics: dict) -> dict:
    """One job through the apps' own call: {score, unusable, tin, tout, s}, or {error}."""
    from . import aigate, ailane            # late: aigate reaches modelreview through the ladder
    prompt, want, pic = case
    js = isinstance(want, dict)
    inp = {"system": SYSTEM if js else "", "prompt": prompt, "images": [pics[pic]] if pic else [], "format": "json" if js else "text"}
    url, headers, body = aigate._call(value["backend"], value, key, inp, value.get("endpoint") or "")
    try:
        out, why, ms, _ = aigate._engine(con, "hmc", url, headers, body, ("hmc", "modeltest", prompt[:40]), ailane.WAIT)
    except aigate.Refused as e:
        return {"error": str(e)}
    if out is None:
        if value["backend"] == "ollama" and ms >= aigate.TIMEOUT * 1000:      # its own slowness, not a refusal
            return {"score": 0.0, "unusable": True, "tin": 0, "tout": 0, "s": ms / 1000}
        return {"error": why or "no answer"}
    text, cut, tin, tout = aigate._read(value["backend"], out)
    text, bad = aigate._unfence(text), cut
    if js and not bad and text:
        text, bad = aigate._json(text)
    bad = bool(bad) or not text
    return {"score": 0.0 if bad else grade(want, text), "unusable": bad, "tin": tin, "tout": tout, "s": ms / 1000}


def measure(con, value: dict, key: str | None, p: str, pics: dict) -> dict:
    """One model's test for one function: the row to keep, or {error} when the provider did not serve it."""
    cloud = value["backend"] in models.CLOUD
    cases = EXAM[p] * (REPEATS if cloud else 1)
    done = [_job(con, value, key, cases[0], pics)]       # alone first: a refused key costs one call, not all
    if "error" not in done[0]:
        if cloud:
            with concurrent.futures.ThreadPoolExecutor(PARALLEL) as pool:     # no database in a cloud call
                done += pool.map(lambda c: _job(None, value, key, c, pics), cases[1:])
        else:
            done += [_job(con, value, key, c, pics) for c in cases[1:]]
    ok = [d for d in done if "error" not in d]
    mean = lambda k: sum(d[k] for d in ok) / len(ok)
    spent = {"tokens": (sum(d["tin"] for d in ok), sum(d["tout"] for d in ok))}
    if len(ok) < len(done):
        return {"error": next(d["error"] for d in done if "error" in d)[:160], **spent}
    return {"score": round(mean("score"), 4), "jobs": len(ok), "unusable": sum(d["unusable"] for d in ok),
            "tokens_in": round(mean("tin"), 1), "tokens_out": round(mean("tout"), 1), "seconds": round(mean("s"), 2), **spent}


def _keep(con, model: str, backend: str, p: str, exam: str, r: dict, at: int) -> None:
    con.execute("INSERT OR REPLACE INTO model_test(model, backend, purpose, exam, score, jobs, unusable, tokens_in, tokens_out, "
                "seconds, at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (model, backend, p, exam, r["score"], r["jobs"], r["unusable"], r["tokens_in"], r["tokens_out"], r["seconds"], at))


def take(con, tests: list) -> int:
    """Replace the cloud results with the feed's `tests`. A row that is not a result is skipped."""
    rows = []
    for t in tests:
        try:
            r = {k: float(t[k]) for k in ("score", "tokens_in", "tokens_out", "seconds")}
            r |= {k: int(t[k]) for k in ("jobs", "unusable")}
            at = int(datetime.datetime.fromisoformat(t["at"]).timestamp())
            ok = (t["provider"] in models.CLOUD and t["function"] in EXAM and isinstance(t["id"], str)
                  and 0 <= r["score"] <= 1 and r["jobs"] > 0 and min(r.values()) >= 0)
            row = (t["id"], t["provider"], t["function"], str(t["test"]), r, at)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if ok:
            rows.append(row)
    con.execute(f"DELETE FROM model_test WHERE backend IN ({','.join('?' * len(models.CLOUD))})", tuple(models.CLOUD))
    for row in rows:
        _keep(con, *row)
    return len(rows)


def run(ctx, wanted: list[dict], endpoint: str, first: int = 0, total: int | None = None) -> dict:
    """Test the local models of `wanted` ([{model, backend, function}]) that have no result yet.
    Returns {(model, backend, function): why it was not tested}."""
    con, have, why, pics = ctx.con, results(ctx.con), {}, _pictures()
    dead: dict = {}                                       # a model its engine refused: not asked for the next function
    for w in sorted(wanted, key=lambda w: (w["model"], w["function"])):
        m, b, p = k = (w["model"], w["backend"], w["function"])
        if k in have or b in models.CLOUD:
            continue
        ctx.progress(f"Testing {m}", first, total)
        if m in dead:
            why[k] = dead[m]
        elif ctx.ends - time.monotonic() < LOCAL_RESERVE:
            why[k] = "left for the next review: no time"
        elif "error" in (r := measure(con, models._row(b, m, endpoint), None, p, pics)):
            why[k] = dead[m] = r["error"]
        else:
            _keep(con, m, b, p, exam_id(p), r, int(time.time()))
    return why


def recommend(wanted: list[dict], have: dict, why: dict, local_cost) -> dict:
    """{function: {pick, stronger, tested, untested}} over the results. pick: the cheapest cloud model
    that passes, else the fastest local one; stronger: the cheapest that passes with a higher score.
    Cost is the test's own, per 1000 jobs: a model that thinks longer costs more than its price says.
    A local model's cost is in the household's currency, so it is not ranked against a cloud price."""
    out: dict = {}
    for w in wanted:
        k = (w["model"], w["backend"], w["function"])
        f = out.setdefault(w["function"], {"pick": None, "stronger": None, "tested": [], "untested": []})
        r = have.get(k)
        if not r:
            f["untested"].append({"model": k[0], "backend": k[1], "why": why.get(k, "no result")})
            continue
        usd = _usd(w["price"], r["tokens_in"], r["tokens_out"]) * 1000 if w["price"] else None
        f["tested"].append({"model": k[0], "backend": k[1], "score": r["score"], "jobs": r["jobs"], "unusable": r["unusable"],
                            "seconds": r["seconds"], "usd": usd, "cost": None if w["price"] else local_cost(k[0], r["seconds"]),
                            "passed": passed(r), "at": time.strftime("%Y-%m-%d", time.localtime(r["at"]))})
    for f in out.values():
        f["tested"].sort(key=lambda r: (not r["passed"], r["usd"] is None, r["usd"] or 0, r["seconds"]))
        good = [r for r in f["tested"] if r["passed"]]
        if good:
            f["pick"] = good[0]
            f["stronger"] = next((r for r in good[1:] if r["score"] > good[0]["score"]), None)
    return out
