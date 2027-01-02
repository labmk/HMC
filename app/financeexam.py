"""The finance jobs of the model test (modeltest.py): bank, card and depot papers whose rows add up to
printed totals. An app that reads them declares `ai.reads: finance` (contract 2.37, spec.md §10).

The instructions have the shape a finance app sends: one long JSON shape for every kind of paper. Names,
numbers and figures are invented; the ISINs are made up. `tests/draw_modeltest.py` draws the two scanned
pages from `scan_lines` and `depot_rows`, so the pictures and the answers have one source."""
from __future__ import annotations

import datetime
import random

SHAPE = """You read one household finance document and answer one JSON object, nothing else.
The documents are German or English. In a German one dates are day-first (31.01.2026) and amounts use a comma for decimals and a
dot for thousands (1.234,56); Soll or a minus is money out, Haben, a plus or no sign is money in; Buchungstag is the booking date,
Wertstellung (Valuta) the value date. The opening balance is the Anfangssaldo or alter Kontostand, the closing balance the Endsaldo
or neuer Kontostand. A carried-over subtotal (Übertrag) is no booking.

Answer this shape. Use null for anything the document does not show; never invent a value.
{
  "kind": one of "statement", "invoice", "contract", "payslip", "tax_notice", "broker_statement", "other",
  "account": {"institution", "iban", "number": the account or depot number as printed, digits only,
             "kind": one of "bank", "card", "depot", "loan", "currency"},
  "period": {"from": "YYYY-MM-DD", "to": "YYYY-MM-DD"}, or null when the document states one day,
  "balances": for a statement {"opening": signed number, "closing": signed number}: the balance at the start and at the end, a
             credit balance positive, an overdraft or a card's debt negative, else null,
  "transactions": for a statement, every booking in order: [{"booking_date": "YYYY-MM-DD", "value_date": "YYYY-MM-DD" or null,
             "amount": signed number, money in positive and money out negative, always in the account's currency,
             "counterparty", "purpose"}], else [],
  "positions": for a broker_statement that lists holdings, one row per security: [{"isin", "name", "quantity": number of units,
             "price": per unit, "value": the value of the position, "currency"}], else [],
  "total": for a broker_statement, the printed value of all holdings together, else null,
  "confidence": {"kind", "amounts", "dates"}: each 0 to 1, how sure you are
}
"""
WHO = [("Kestrel Lamp Works", "Rechnung {n} Tischleuchte"), ("Birkenhof Markt", "Kartenzahlung {n} Musterstadt"),
       ("Stadtwerke Nord", "Abschlag Strom Vertrag {n}"), ("Cafe Mirabel", "Kartenzahlung Terminal {n}"),
       ("Tram & Bus", "Abo Monatskarte {n}"), ("Orchard Rent", "Miete Wohnung 12 Objekt {n}"),
       ("Larkspur Books", "Bestellung {n}"), ("Dr. Ahornblatt", "Honorar Rechnung {n}"),
       ("Fenwick Insurance", "Beitrag Police {n}"), ("Hofladen Linden", "Kartenzahlung {n}")]
SHARES = [("XX0004471003", "Kestrel Lamp AG", "EUR"), ("XX0009981217", "Birkenhof Handels SE", "EUR"),
          ("XX0001600451", "Larkspur World ETF Acc", "EUR"), ("XX0003344908", "Nordlicht Energie AG", "EUR"),
          ("XX0007712340", "Mirabel Foods Inc.", "EUR"), ("XX0005503126", "Ahornblatt Europe Bond ETF", "EUR"),
          ("XX0002218765", "Fenwick Holdings PLC", "EUR"), ("XX0008830094", "Lumen Optics Inc.", "EUR"),
          ("XX0006120457", "Linden Immobilien REIT", "EUR"), ("XX0000457811", "Tramway Infrastructure Fund", "EUR")]


def _de(cents: int, places: int = 2) -> str:
    """1234567 as 12.345,67."""
    whole, rest = divmod(abs(cents), 10 ** places)
    return f"{whole:,}".replace(",", ".") + "," + str(rest).zfill(places)


def _bookings(seed: int, n: int, start: datetime.date, low: int, high: int, income: float) -> list[tuple]:
    """[(booking day, value day, who, what, cents)]: working days only, as a bank books."""
    r, day, out = random.Random(seed), start, []
    for _ in range(n):
        day += datetime.timedelta(days=r.choice((0, 0, 0, 1, 1, 2)))
        while day.weekday() > 4:
            day += datetime.timedelta(days=1)
        who, what = r.choice(WHO)
        cents = r.randint(low, high) if r.random() < income else -r.randint(low, high)
        out.append((day, day - datetime.timedelta(days=r.choice((0, 0, 1))), who, what.format(n=r.randint(10_000, 99_999)), cents))
    return out


def _want(rows: list[tuple], opening: int, account: dict, period: tuple, value_dates: bool = True) -> dict:
    return {"kind": "statement", "account": account, "period": {"from": period[0], "to": period[1]},
            "balances": {"opening": opening / 100, "closing": (opening + sum(x[4] for x in rows)) / 100},
            "transactions": [{"booking_date": d.isoformat(), **({"value_date": v.isoformat()} if value_dates else {}), "amount": c / 100}
                             for d, v, _, _, c in rows]}


def _giro() -> tuple[str, dict]:
    """A current account over four pages: two lines a booking, and a subtotal at each page's foot and head."""
    rows, opening = _bookings(7712, 84, datetime.date(2031, 1, 1), 250, 189_900, 0.14), 5_384_217
    sign = lambda c: "+" if c >= 0 else "-"
    out, run = ["Nordbank eG   Kontoauszug 1/2031   Blatt 1", "Kontonummer 4471 009 981   IBAN nicht angegeben   Währung EUR",
                "Zeitraum 01.01.2031 bis 31.03.2031", "", f"Alter Kontostand vom 31.12.2030  {_de(opening)}+", "",
                "Buchungstag  Wertstellung  Vorgang / Verwendungszweck      Betrag"], opening
    for i, (d, v, who, what, c) in enumerate(rows):
        if i and i % 21 == 0:
            out += [f"Übertrag auf Blatt {i // 21 + 1}  {_de(run)}{sign(run)}", "", f"Nordbank eG   Kontoauszug 1/2031   Blatt {i // 21 + 1}",
                    f"Übertrag von Blatt {i // 21}  {_de(run)}{sign(run)}"]
        out += [f"{d:%d.%m.}  {v:%d.%m.}  {'Gutschrift' if c > 0 else 'Lastschrift'} {who}  {_de(c)}{sign(c)}", f"                {what} vom {v:%d.%m.%Y}"]
        run += c
    out += ["", f"Neuer Kontostand vom 31.03.2031  {_de(run)}{sign(run)}"]
    return "\n".join(out), _want(rows, opening, {"iban": None, "number": "4471009981", "kind": "bank"}, ("2031-01-01", "2031-03-31"))


def _card() -> tuple[str, dict]:
    """A card: the debt is negative, charges abroad print the foreign amount first, a refund and a payment go the other way."""
    rows, opening = _bookings(3391, 34, datetime.date(2031, 4, 2), 380, 24_900, 0.08), -61_240
    r = random.Random(12)
    out = ["Larkspur Card Services   Statement 04/2031", "Card number ending 5503   Account 80316553   Currency EUR",
           "Period 1 April 2031 to 30 April 2031", "", f"Previous balance owed   EUR {-opening / 100:,.2f}", "",
           "Posted | Merchant | Original amount | Amount in EUR (CR = credit to you)"]
    rows = [(min(d, datetime.date(2031, 4, 30)), v, w, t, c) for d, v, w, t, c in rows]
    rows[20] = (*rows[20][:2], "Payment received, thank you", "", 61_240)
    for d, _, who, _, c in rows:
        abroad = f"USD {abs(c) * r.randint(104, 112) / 10_000:,.2f}" if r.random() < 0.3 else ""
        out.append(f"{d:%d %b} | {who} | {abroad} | {abs(c) / 100:,.2f}{' CR' if c > 0 else ''}")
    out += ["", f"New balance owed   EUR {-(opening + sum(x[4] for x in rows)) / 100:,.2f}"]
    return "\n".join(out), _want(rows, opening, {"iban": None, "number": ["80316553", "5503"], "kind": "card"}, ("2031-04-01", "2031-04-30"), False)


def depot_rows(seed: int, n: int) -> list[tuple]:
    """[(isin, name, units in thousandths, price in cents, value in cents)]"""
    r = random.Random(seed)
    out = []
    for isin, name, _ in SHARES[:n]:
        units = r.choice((r.randint(3, 240) * 1000, r.randint(1_200, 95_999)))
        price = r.randint(812, 41_950)
        out.append((isin, name, units, price, round(units * price / 1000)))
    return out


def depot_want(rows: list[tuple], number: str) -> dict:
    return {"kind": "broker_statement", "account": {"number": number, "kind": "depot"}, "total": sum(x[4] for x in rows) / 100,
            "positions": [{"isin": i, "name": n, "quantity": u / 1000, "price": p / 100, "value": v / 100} for i, n, u, p, v in rows]}


def _depot() -> tuple[str, dict]:
    rows = depot_rows(905, 10)
    out = ["Nordbank eG   Depotauszug zum 31.03.2031", "Depotnummer 7004 471 220", "", "Nominale/Stück | Wertpapier | ISIN | Kurs EUR | Kurswert EUR | Anteil"]
    total = sum(x[4] for x in rows)
    for i, n, u, p, v in rows:
        out += [f"{_de(u, 3)} Stück | {n} | {i} | {_de(p)} | {_de(v)} | {_de(round(v * 1000 / total), 1)} %", "  Girosammelverwahrung, Kurs vom 31.03.2031"]
    out += ["", f"Kurswert gesamt EUR {_de(total)}", f"Kurswert am 31.12.2030 EUR {_de(total - 181_922)}"]
    return "\n".join(out), depot_want(rows, "7004471220")


def scan_lines() -> tuple[list[tuple], dict]:
    """The rows of the scanned page (statement.png), Soll and Haben in columns of their own, and its answer."""
    rows, opening = _bookings(5120, 22, datetime.date(2031, 5, 2), 690, 148_000, 0.2), 129_055
    lines = [(f"{d:%d.%m.%y}", f"{v:%d.%m.%y}", who, _de(c) if c < 0 else "", _de(c) if c > 0 else "") for d, v, who, _, c in rows]
    closing = opening + sum(x[4] for x in rows)
    lines = [("", "", "Anfangssaldo 01.05.2031", "", _de(opening)), *lines,
             ("", "", "Endsaldo 31.05.2031", _de(closing) if closing < 0 else "", _de(closing) if closing >= 0 else "")]
    return lines, _want(rows, opening, {"iban": None, "number": "2209016045", "kind": "bank"}, ("2031-05-01", "2031-05-31"))


DEPOT_SCAN = depot_rows(318, 7)
JOBS = {
    "text.extract": [(f"{SHAPE}\nThe document's text:\n{text}", want, None) for text, want in (_giro(), _card(), _depot())],
    "vision.extract": [(SHAPE, scan_lines()[1], "statement.png"), (SHAPE, depot_want(DEPOT_SCAN, "3180077123"), "depot.png")],
}
