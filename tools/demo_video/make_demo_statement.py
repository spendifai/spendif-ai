#!/usr/bin/env python3
"""Bank statements with invented movements, for the product videos
(documents/03_marketing/10_video_flussi.md, 7).

Two kinds of statement, both three months up to yesterday, with merchants
that do not exist:

- ``account``: the current account. A salary, the everyday spending, and
  each month the settlement of the credit card, equal to what the card spent
  the month before: the movement that must not count twice (video B).
  Yesterday a 23.40 at the supermarket: the receipt video A confirms.
- ``card``: the credit card. Restaurants, books, clothes. No line for the
  repayment: the import cannot pair a card movement with the account, and a
  repayment read as income showed up as salary (2026-12-12).

Every name exists in Italian and in English, so the English video shows no
Italian word. Same seed, same statement: the video can be made again.

Usage: python tools/demo_video/make_demo_statement.py OUT.csv [--kind account|card] [--lang it|en] [--today YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import csv
import random
from datetime import date, timedelta

# (Italian name, English name, lowest amount, highest amount, times per month).
# Invented names only: no real brand on screen.
ACCOUNT_SPENDING = [
    ("SUPERMERCATO CENTRALE", "CENTRAL SUPERMARKET", 18, 95, 6),
    ("BAR DEL CORSO", "CORNER CAFE", 1.2, 6, 8),
    ("FORNO SAN MARCO", "ST MARK BAKERY", 2, 9, 4),
    ("FARMACIA DEL PONTE", "BRIDGE PHARMACY", 6, 35, 2),
    ("CARBURANTI NORD", "NORTH FUEL STATION", 35, 70, 3),
    ("RICARICA TELEFONO", "PHONE TOP-UP", 9.99, 9.99, 1),
    ("PALESTRA FORMA", "FORMA GYM", 39, 39, 1),
]
CARD_SPENDING = [
    ("TRATTORIA DA GINO", "GINO'S TRATTORIA", 22, 60, 3),
    ("LIBRERIA PAGINA", "PAGE BOOKSHOP", 9, 30, 1),
    ("CINEMA ARCOBALENO", "RAINBOW CINEMA", 8, 20, 2),
    ("ABBIGLIAMENTO VIA ROMA", "HIGH STREET CLOTHING", 25, 90, 1),
    ("ELETTRONICA LAMPO", "LIGHTNING ELECTRONICS", 15, 120, 1),
]
# The fixed lines, per language.
WORDS = {
    "it": {"salary": "STIPENDIO OFFICINE AURORA", "settlement": "ADDEBITO SALDO CARTA DI CREDITO",
           "supermarket": "SUPERMERCATO CENTRALE",
           "header": ["Data", "Descrizione", "Importo"]},
    "en": {"salary": "SALARY AURORA WORKS", "settlement": "CREDIT CARD BALANCE PAYMENT",
           "supermarket": "CENTRAL SUPERMARKET",
           "header": ["Date", "Description", "Amount"]},
}
# The day of the month the card is settled on the current account.
SETTLEMENT_DAY = 10
SALARY = 1850.00
RECEIPT_AMOUNT = 23.40


def _months(today: date) -> list[date]:
    """The first day of each month the statements cover: the two before the
    previous one, the previous one and the current one.

    Args:
        today: the day the statements are made on; they stop the day before.
    """
    first = (today.replace(day=1) - timedelta(days=62)).replace(day=1)
    months, month = [], first
    while month <= today:
        months.append(month)
        month = (month + timedelta(days=32)).replace(day=1)
    return months


def _spending(table: list[tuple], lang: str, today: date, rng: random.Random) -> list[tuple[date, str, float]]:
    """Random everyday spending from *table*, every month, before yesterday.

    Args:
        table: rows of (Italian name, English name, lowest, highest, times per month).
        lang: "it" or "en", which name to write.
        today: the day the statement is made on.
        rng: the seeded generator, so the same seed gives the same rows.
    """
    rows = []
    for month in _months(today):
        for name_it, name_en, low, high, per_month in table:
            for _ in range(per_month):
                day = month + timedelta(days=rng.randrange(0, 28))
                if day < today - timedelta(days=1):
                    rows.append((day, name_it if lang == "it" else name_en, -round(rng.uniform(low, high), 2)))
    return rows


def card_statement(today: date, lang: str = "it", seed: int = 11) -> list[tuple[date, str, float]]:
    """The credit card: its purchases.

    Args:
        today: the day the statement is made on.
        lang: "it" or "en".
        seed: the random seed of the purchases.
    """
    return sorted(_spending(CARD_SPENDING, lang, today, random.Random(seed)))


def settlements(card_rows: list[tuple[date, str, float]], today: date) -> list[tuple[date, float]]:
    """Each month's settlement of the card: on SETTLEMENT_DAY, what the card
    spent in the month before, when that day is already past.

    Args:
        card_rows: the card's purchases (negative amounts).
        today: the day the statements are made on.
    """
    out = []
    for month in _months(today)[1:]:
        day = month.replace(day=SETTLEMENT_DAY)
        previous = (month - timedelta(days=1)).replace(day=1)
        spent = -sum(amount for d, _, amount in card_rows if amount < 0 and previous <= d < month)
        if day < today and spent > 0:
            out.append((day, round(spent, 2)))
    return out


def account_statement(today: date, lang: str = "it", seed: int = 7) -> list[tuple[date, str, float]]:
    """The current account: salary, everyday spending, the card's monthly
    settlement and yesterday's 23.40 at the supermarket.

    Args:
        today: the day the statement is made on.
        lang: "it" or "en".
        seed: the random seed of the spending.
    """
    words = WORDS[lang]
    rows = _spending(ACCOUNT_SPENDING, lang, today, random.Random(seed))
    # Nothing else of 23.40 or near it, so the receipt finds one movement only.
    rows = [r for r in rows if abs(abs(r[2]) - RECEIPT_AMOUNT) > 1.0]
    for month in _months(today):
        salary_day = month.replace(day=27)
        if salary_day < today:
            rows.append((salary_day, words["salary"], SALARY))
    card_rows = _spending(CARD_SPENDING, lang, today, random.Random(11))
    for day, amount in settlements(card_rows, today):
        rows.append((day, words["settlement"], -amount))
    rows.append((today - timedelta(days=1), words["supermarket"], -RECEIPT_AMOUNT))
    return sorted(rows)


def write_csv(out: str, rows: list[tuple[date, str, float]], lang: str) -> None:
    """Write the statement as banks export it: semicolons, the amount with
    the decimal separator of the language.

    Args:
        out: the CSV path.
        rows: (day, description, signed amount).
        lang: "it" writes 23,40, "en" writes 23.40.
    """
    with open(out, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh, delimiter=";")
        writer.writerow(WORDS[lang]["header"])
        for day, description, amount in rows:
            text = f"{amount:.2f}"
            writer.writerow([day.strftime("%d/%m/%Y"), description, text.replace(".", ",") if lang == "it" else text])


def main() -> None:
    """Command line: one statement per call."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("out", help="the CSV to write")
    parser.add_argument("--kind", choices=("account", "card"), default="account")
    parser.add_argument("--lang", choices=("it", "en"), default="it")
    parser.add_argument("--today", type=date.fromisoformat, default=date.today(), help="the day the statement is made on")
    args = parser.parse_args()
    maker = account_statement if args.kind == "account" else card_statement
    write_csv(args.out, maker(args.today, args.lang), args.lang)
    print(args.out)


if __name__ == "__main__":
    main()
