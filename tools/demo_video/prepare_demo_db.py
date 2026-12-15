#!/usr/bin/env python3
"""A demo database for the product videos (documents/03_marketing/10_video_flussi.md):
nothing of the user's, an invented owner, the local model given on the
command line.

One shape per video:
- video C (first use): an empty database, the onboarding NOT done (``--fresh``);
- video B (import): onboarding done, the current account and the credit
  card already named, nothing imported (``--account`` twice);
- video A (an expense confirmed): as B, plus a cash account and the current
  account's statement already imported, off camera (``--cash --import``).

Usage:
  python tools/demo_video/prepare_demo_db.py DB_PATH MODEL.gguf [--lang it|en] [--fresh]
      [--account NAME:USAGE ...] [--cash] [--import ACCOUNT=FILE.csv ...]
USAGE is "in_and_out" (money comes in and goes out) or "payments" (a card).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import create_engine

from db.models import create_tables
from services.settings_service import SettingsService

OWNER_NAME = "Mario Rossi"         # invented: the import asks for one
BANK_NAME = "Banca del Borgo"      # invented
# The formats the onboarding writes for the language (ui/onboarding_page.py, _LOCALE).
LOCALE = {
    "it": {"date_display_format": "%d/%m/%Y", "amount_decimal_sep": ",", "amount_thousands_sep": "."},
    "en": {"date_display_format": "%d/%m/%Y", "amount_decimal_sep": ".", "amount_thousands_sep": ","},
}


def import_statement(engine, account: str, statement: Path) -> int:
    """Import *statement* into *account* the way the import page does, with
    the local model: for the videos that start after an import.

    Args:
        engine: the demo database's engine.
        account: the account the file belongs to, as named in the database.
        statement: the CSV made by make_demo_statement.py.

    Returns:
        The number of movements saved.
    """
    from services.import_service import ImportService
    importer = ImportService(engine)
    raw = statement.read_bytes()
    importer.learn_intermediaries([(statement.name, raw)])
    analysis = importer.analyze_file(raw, statement.name)
    result = importer.process_file_single(raw, statement.name, importer.build_config(), known_schema=analysis.known_schema,
                                          account_label_override=account)
    if result.needs_schema_review:
        print(f"warning: {statement.name} asked for a review of its columns; saved as read", file=sys.stderr)
    importer.persist_result(result)
    return len(result.transactions)


def main() -> None:
    """Command line: build the database, then print its path."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("db", type=Path, help="the database file, replaced if it exists")
    parser.add_argument("model", help="the local model (.gguf)")
    parser.add_argument("--lang", choices=sorted(LOCALE), default="it", help="the language of the interface and of the categories")
    parser.add_argument("--fresh", action="store_true", help="leave the onboarding to do (video C)")
    parser.add_argument("--account", action="append", default=[], metavar="NAME:USAGE", help="an account to create")
    parser.add_argument("--cash", action="store_true", help="create the cash account in the language (video A)")
    parser.add_argument("--import", dest="imports", action="append", default=[], metavar="ACCOUNT=FILE", help="a statement to import")
    args = parser.parse_args()

    if args.db.exists():
        args.db.unlink()
    engine = create_tables(create_engine(f"sqlite:///{args.db}"))
    cfg = SettingsService(engine)
    # Offers that are not the story of any video: Siri's shortcut, and the
    # download of the listening model (the storyboard keeps it out, 3).
    cfg.set_bulk({"siri_offer_seen": "true", "voice_listen_declined": "true"})
    if args.fresh:
        # Only what the launcher sets before the first window: the model on disk.
        cfg.set_bulk({"llm_backend": "local_llama_cpp", "llama_cpp_model_path": args.model})
        print(args.db)
        return
    cfg.set_bulk({
        "onboarding_done": "true",
        "ui_language": args.lang,
        "description_language": args.lang,
        "llm_backend": "local_llama_cpp",
        "cat_llm_backend": "local_llama_cpp",
        "llama_cpp_model_path": args.model,
        "guided_welcome_seen": "true",
        "owner_names": OWNER_NAME,
        "use_owner_names_giroconto": "true",
        **LOCALE[args.lang],
    })
    cfg.apply_default_taxonomy(args.lang)    # the categories in the video's language, as the onboarding does
    for spec in args.account:
        name, _, usage = spec.partition(":")
        cfg.create_account(name, BANK_NAME, usage=usage or None)
    if args.cash:
        from services.expense_confirm_service import ExpenseConfirmService
        ExpenseConfirmService(engine).create_cash_account()
    for spec in args.imports:
        account, _, path = spec.partition("=")
        print(f"{path}: {import_statement(engine, account, Path(path))} movements")
    print(args.db)


if __name__ == "__main__":
    main()
