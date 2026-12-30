"""The expense notes written in Home Assistant, as the desktop reads them (spec 39).

A note is the same sentence the iPhone app writes, with the moment it was
written: it is read by the reader of the iPhone lines, so that "ieri" means
the day before the note was written and not the day before it is read. Pure:
the network is the service's.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date

from core.siri_inbox import SiriReceipt, read_line

# The highest version of the Home Assistant integration's answer this code understands (spec 39, 4.3).
CONTRACT_VERSION = 1


class NewerContractError(Exception):
    """The integration answers with a version this desktop does not know: nothing is read, rather than guessed."""


@dataclass(frozen=True)
class HomeAssistantNote:
    """One note of the Home Assistant list.

    Attributes:
        uid: the note's identifier in Home Assistant, used to remove it once saved.
        text: the user's own words, such as "ieri 12,50 caffè contanti".
        written_at: local date and time the note was written, "YYYY-MM-DD HH:MM", stamped by Home Assistant.
        expense_date: the day set on the to-do item, "YYYY-MM-DD", or None when the user set none.
    """
    uid: str
    text: str
    written_at: str
    expense_date: str | None = None


def parse_notes(payload: dict) -> list[HomeAssistantNote]:
    """The notes in the integration's answer.

    Args:
        payload: the answer of the get_notes action: {"version": int, "notes": [{"uid", "text", "written_at", "expense_date"}]}.

    Raises:
        NewerContractError: the answer's version is higher than CONTRACT_VERSION.
    """
    if int(payload.get("version", 1)) > CONTRACT_VERSION:
        raise NewerContractError(str(payload.get("version")))
    return [HomeAssistantNote(uid=str(item["uid"]), text=str(item.get("text") or ""), written_at=str(item.get("written_at") or ""),
                              expense_date=item.get("expense_date") or None) for item in payload.get("notes", [])]


def read_note(note: HomeAssistantNote, pairs: list[tuple[str, str]], today: date) -> SiriReceipt | str | None:
    """What a note says: a SiriReceipt, the sentence itself when it lacks an amount, or None when empty.

    Args:
        note: the note as Home Assistant returned it.
        pairs: the expense categories of the taxonomy, as (category, subcategory).
        today: the day used when the note carries no readable written_at.
    """
    got = read_line(f"{note.written_at} | {note.text}" if note.written_at else note.text, pairs, today)
    if isinstance(got, SiriReceipt) and note.expense_date:
        try:
            return replace(got, day=date.fromisoformat(note.expense_date))    # the item's date wins over the words (spec 39, 5.2)
        except ValueError:
            return got
    return got
