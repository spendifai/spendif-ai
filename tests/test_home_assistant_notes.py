"""The expense notes read from Home Assistant (spec 39): the contract, the
client and what the ledger does with each note."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import create_engine

from core.home_assistant_notes import CONTRACT_VERSION, HomeAssistantNote, NewerContractError, parse_notes, read_note
from core.siri_inbox import SiriReceipt
from db.models import Transaction, create_tables, get_session
from services.expense_confirm_service import ExpenseConfirmService
from services.home_assistant_service import HomeAssistantClient, HomeAssistantError

TODAY = date(2027, 1, 3)
PAIRS = [("Ristorazione", "Bar e caffè"), ("Trasporti", "Carburante")]


def _note(text: str, written_at: str = "2026-12-30 16:44", expense_date: str | None = None, uid: str = "u1") -> HomeAssistantNote:
    """A note as Home Assistant returns it.

    Args:
        text: the user's words.
        written_at: the moment the note was written, "YYYY-MM-DD HH:MM".
        expense_date: the item's date, "YYYY-MM-DD", or None.
        uid: the note's identifier.
    """
    return HomeAssistantNote(uid=uid, text=text, written_at=written_at, expense_date=expense_date)


# ── The contract ─────────────────────────────────────────────────────────────

def test_parse_notes_reads_the_fields_of_the_contract():
    payload = {"version": 1, "notes": [{"uid": "a", "text": "12 caffè", "written_at": "2026-12-30 16:44", "expense_date": None}]}
    assert parse_notes(payload) == [_note("12 caffè", uid="a")]


def test_a_newer_contract_is_refused_not_guessed():
    with pytest.raises(NewerContractError):
        parse_notes({"version": CONTRACT_VERSION + 1, "notes": []})


def test_yesterday_is_the_day_before_the_note_was_written_not_before_it_is_read():
    got = read_note(_note("ieri 12,50 caffè contanti"), PAIRS, TODAY)
    assert isinstance(got, SiriReceipt)
    assert (got.day, got.amount, got.cash) == (date(2026, 12, 29), Decimal("12.50"), True)


def test_a_note_without_a_day_is_of_the_day_it_was_written():
    assert read_note(_note("40 euro benzina"), PAIRS, TODAY).day == date(2026, 12, 30)


def test_the_item_date_wins_over_the_words():
    assert read_note(_note("ieri 40 euro benzina", expense_date="2026-12-20"), PAIRS, TODAY).day == date(2026, 12, 20)


def test_a_note_without_cash_in_it_is_not_cash():
    assert read_note(_note("12 caffè"), PAIRS, TODAY).cash is False


def test_a_note_without_an_amount_is_a_sentence_to_complete():
    assert read_note(_note("caffè al bar"), PAIRS, TODAY) == "caffè al bar"


# ── The client ───────────────────────────────────────────────────────────────

def _client(handler) -> HomeAssistantClient:
    """A client whose requests are answered by handler instead of the network.

    Args:
        handler: takes the httpx.Request and returns the httpx.Response.
    """
    return HomeAssistantClient("http://ha.local:8123/", "secret-key", transport=httpx.MockTransport(handler))


def test_get_notes_asks_the_integration_with_its_key_and_returns_the_notes():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"], seen["url"], seen["key"] = request.method, str(request.url), request.headers["x-spendifai-key"]
        seen["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json={"version": 1, "notes": [{"uid": "a", "text": "12 caffè", "written_at": "2026-12-30 16:44", "expense_date": None}]})

    assert _client(handler).get_notes() == [_note("12 caffè", uid="a")]
    assert seen == {"method": "GET", "url": "http://ha.local:8123/api/spendifai/notes", "key": "secret-key", "authorization": None}


def test_remove_note_deletes_the_note_by_uid():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"], seen["path"] = request.method, request.url.path
        return httpx.Response(200, json={})

    _client(handler).remove_note("a")
    assert seen == {"method": "DELETE", "path": "/api/spendifai/notes/a"}


def test_removing_a_note_already_gone_is_not_an_error():
    _client(lambda request: httpx.Response(404)).remove_note("a")


@pytest.mark.parametrize(("status", "reason"), [(401, "unauthorized"), (404, "not_installed"), (500, "unreachable")])
def test_each_failure_has_its_reason(status, reason):
    with pytest.raises(HomeAssistantError) as raised:
        _client(lambda request: httpx.Response(status, text="x")).get_notes()
    assert raised.value.reason == reason


def test_a_refused_key_stops_the_removal_too():
    with pytest.raises(HomeAssistantError) as raised:
        _client(lambda request: httpx.Response(401)).remove_note("a")
    assert raised.value.reason == "unauthorized"


def test_no_answer_is_unreachable_and_the_key_is_never_in_the_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(HomeAssistantError) as raised:
        _client(handler).get_notes()
    assert raised.value.reason == "unreachable"
    assert "secret-key" not in str(raised.value)


def test_a_newer_contract_is_its_own_reason():
    with pytest.raises(HomeAssistantError) as raised:
        _client(lambda request: httpx.Response(200, json={"version": 99, "notes": []})).get_notes()
    assert raised.value.reason == "newer_version"


# ── What the ledger does with the notes ──────────────────────────────────────

class _FakeHomeAssistant:
    """Stands for Home Assistant: holds notes, records the removals, can refuse them.

    Attributes:
        notes: the notes get_notes returns, until removed.
        removed: the uids remove_note was called with, in order.
        refuse_removal: True to make remove_note fail as an unreachable instance does.
    """

    def __init__(self, notes: list[HomeAssistantNote], refuse_removal: bool = False) -> None:
        self.notes, self.removed, self.refuse_removal = list(notes), [], refuse_removal

    def get_notes(self) -> list[HomeAssistantNote]:
        return list(self.notes)

    def remove_note(self, uid: str) -> None:
        if self.refuse_removal:
            raise HomeAssistantError("unreachable")
        self.removed.append(uid)
        self.notes = [note for note in self.notes if note.uid != uid]


@pytest.fixture(autouse=True)
def _no_model(monkeypatch):
    """The words decide; no model is called."""
    monkeypatch.setattr(ExpenseConfirmService, "model_pick", lambda self, text, labels: None)


@pytest.fixture
def engine(tmp_path):
    return create_tables(create_engine(f"sqlite:///{tmp_path / 'e.db'}"))


def _cash_rows(engine) -> list[tuple]:
    """The cash movements of the ledger, as (date, amount, description).

    Args:
        engine: the test ledger.
    """
    with get_session(engine) as s:
        return [(t.date, float(t.amount), t.description) for t in s.query(Transaction).filter(Transaction.doc_type == "cash")]


def test_a_cash_note_becomes_a_cash_movement_and_leaves_home_assistant(engine, tmp_path):
    svc = ExpenseConfirmService(engine, today=TODAY)
    svc.create_cash_account()
    home = _FakeHomeAssistant([_note("ieri 4 euro giornale contanti")])
    report = svc.collect_home_assistant(home, tmp_path / "ha" / "spese-da-siri.txt")
    assert (report.saved, report.unclear) == (1, 0)
    assert len(_cash_rows(engine)) == 1 and str(_cash_rows(engine)[0][0])[:10] == "2026-12-29"
    assert home.removed == ["u1"] and home.notes == []


def test_a_card_note_waits_for_the_statement(engine, tmp_path):
    svc = ExpenseConfirmService(engine, today=TODAY)
    home = _FakeHomeAssistant([_note("9 euro viti")])
    report = svc.collect_home_assistant(home, tmp_path / "ha" / "spese-da-siri.txt")
    assert report.saved == 1 and len(svc.pending_receipts()) == 1 and _cash_rows(engine) == []
    assert home.removed == ["u1"]


def test_a_note_without_amount_is_kept_to_complete_and_leaves_home_assistant(engine, tmp_path):
    svc = ExpenseConfirmService(engine, today=TODAY)
    inbox = tmp_path / "ha" / "spese-da-siri.txt"
    home = _FakeHomeAssistant([_note("viti")])
    report = svc.collect_home_assistant(home, inbox)
    assert (report.saved, report.unclear) == (0, 1)
    assert ExpenseConfirmService.unclear_sentences([inbox]) == ["viti"]
    assert home.removed == ["u1"]


def test_a_note_whose_removal_failed_is_not_saved_twice(engine, tmp_path):
    svc = ExpenseConfirmService(engine, today=TODAY)
    inbox = tmp_path / "ha" / "spese-da-siri.txt"
    home = _FakeHomeAssistant([_note("9 euro viti")], refuse_removal=True)
    assert svc.collect_home_assistant(home, inbox).saved == 1
    assert svc.collect_home_assistant(home, inbox).saved == 0
    assert len(svc.pending_receipts()) == 1
    home.refuse_removal = False
    assert svc.collect_home_assistant(home, inbox).saved == 0
    assert home.removed == ["u1"] and len(svc.pending_receipts()) == 1


def test_the_note_text_never_reaches_the_log(engine, tmp_path, caplog):
    svc = ExpenseConfirmService(engine, today=TODAY)
    with caplog.at_level("DEBUG"):
        svc.collect_home_assistant(_FakeHomeAssistant([_note("9 euro viti")]), tmp_path / "ha" / "spese-da-siri.txt")
    assert "viti" not in caplog.text
