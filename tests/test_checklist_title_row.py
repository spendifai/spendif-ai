"""The check list keeps its totals on the title row, and the dates to download stand out.

Three metric boxes under the title pushed the month map down a whole band: on
a 27" monitor the founder had to scroll to reach it (UX spec, section 1.2). The
totals now sit in one short line beside the title, and in the guidance the
dates to bring to the bank's site are in bold.
"""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from streamlit.testing.v1 import AppTest

from db.models import Transaction, create_tables, get_session

I18N_DIR = Path(__file__).resolve().parent.parent / "ui" / "i18n"
LANGUAGES = ("it", "en", "fr", "de", "es")


@pytest.fixture
def db(tmp_path):
    """An empty ledger in a temporary SQLite file.

    Args:
        tmp_path: pytest's per-test directory.
    """
    path = tmp_path / "checklist.db"
    create_tables(create_engine(f"sqlite:///{path}"))
    return path


def _page(db_path: str) -> None:  # pragma: no cover - AppTest runs a copy of it
    """The check list page in Italian on the given ledger, as AppTest runs it.

    Args:
        db_path: path of the SQLite file to open.
    """
    from sqlalchemy import create_engine
    from ui.checklist_page import render_checklist_page
    from ui.i18n import set_language
    set_language("it")
    render_checklist_page(create_engine(f"sqlite:///{db_path}"))


def _add_movement(db, movement_id: str, movement_date: str) -> None:
    """Store one expense on account "a".

    Args:
        db: path of the SQLite file.
        movement_id: primary key of the movement.
        movement_date: ISO date of the movement.
    """
    with get_session(create_engine(f"sqlite:///{db}")) as session:
        session.add(Transaction(id=movement_id, date=movement_date, amount=Decimal("-5"), description="BAR",
                                source_file="f", account_label="a", tx_type="expense"))
        session.commit()


def test_totals_sit_on_the_title_row_without_metric_boxes(db):
    _add_movement(db, "t1", "2026-10-01")
    _add_movement(db, "t2", "2026-11-03")
    app = AppTest.from_function(_page, args=(str(db),), default_timeout=60)
    app.run()
    assert not app.exception
    assert len(app.metric) == 0
    assert any("2 movimenti · 1 conto · 2 mesi" in block.value for block in app.markdown)


def test_an_empty_ledger_shows_the_title_without_totals(db):
    app = AppTest.from_function(_page, args=(str(db),), default_timeout=60)
    app.run()
    assert not app.exception
    assert not any("movimenti ·" in block.value for block in app.markdown)


@pytest.mark.parametrize("language", LANGUAGES)
def test_dates_to_download_are_bold(language):
    strings = json.loads((I18N_DIR / f"{language}.json").read_text(encoding="utf-8"))
    assert "**{date_from}**" in strings["guided.checklist.never_loaded"]
    assert "**{date_to}**" in strings["guided.checklist.never_loaded"]
    assert "**{date_from}**" in strings["guided.checklist.behind"]


@pytest.mark.parametrize("language", LANGUAGES)
def test_summary_has_singular_and_plural_in_every_language(language):
    strings = json.loads((I18N_DIR / f"{language}.json").read_text(encoding="utf-8"))
    for unit in ("movements", "accounts", "months"):
        for form in ("one", "other"):
            assert "{n}" in strings[f"checklist.summary.{unit}_{form}"]
