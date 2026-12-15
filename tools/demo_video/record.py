#!/usr/bin/env python3
"""Record one of the three product videos (documents/03_marketing/10_video_flussi.md, 3-5).

Drives the app with Playwright on a demo database and records the window,
one scenario per video:

- A, an expense confirmed ("Gestione vocale operazioni"): a receipt found on
  yesterday's statement, then a coffee paid cash;
- B, the import and the tidy-up ("Carica l'estratto conto"): the two
  statements loaded and imported together, a category given once per shop,
  the card bill on the account marked as money between the user's own
  accounts, the income, the picture of the period;
- C, the first use: the onboarding from the language to the first page of
  the import.

Each scene's start is written to scenes.json, so the edit (make_video.py)
knows where to cut, what to speed up and where the subtitles go.

Usage: python record.py VIDEO APP_URL OUT_DIR LANG [STATEMENT.csv ...]
The app must already run on APP_URL on the video's demo database
(prepare_demo_db.py; make_videos.py does all of it).
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

# The page at 1:1 in a 1920x1080 window: scaling it up made the text too
# big for the frame (founder, 2026-10-26).
VIEWPORT = {"width": 1920, "height": 1080}
LOCALES = {"it": "it-IT", "en": "en-GB"}

# What the user types or says, per language. "this morning" is not a word the
# expense page knows in English, "today" is.
SPOKEN = {
    "it": {"expense": "ieri, 23 e 40", "yes": "sì", "coffee": "stamattina, 1 e 50", "what": "caffè al bar", "category": "pasti"},
    "en": {"expense": "yesterday, 23.40", "yes": "yes", "coffee": "today, 1.50", "what": "coffee at the bar", "category": "meals"},
}
# Video B: the shop whose category is given by hand, the category typed in
# the grid, the card bill on the current account (make_demo_statement.py).
TIDY = {
    "it": {"shop": "corso", "category": "Pasti", "bill": "addebito saldo"},
    "en": {"shop": "corner", "category": "Meals", "bill": "balance payment"},
}
# Video C: the onboarding's own buttons (ui/onboarding_page.py, _ui), the
# invented owner and the accounts.
ONBOARDING = {
    "it": {"language": "Italiano", "next": "Avanti →", "start": "🚀 Inizia!", "owner": "Mario Rossi", "bank": "Banca del Borgo",
           "accounts": ("Conto corrente", "Carta di credito")},
    "en": {"language": "English", "next": "Next →", "start": "🚀 Let's go!", "owner": "Mario Rossi", "bank": "Banca del Borgo",
           "accounts": ("Current account", "Credit card")},
}
# Where the columns of the counterparts grid are, as a share of its width
# (ui/counterparts_page.py): the grid is a canvas, its cells have no element.
CATEGORY_COLUMN_X = 0.62
GIROCONTO_COLUMN_X = 0.773
ALWAYS_COLUMN_X = 0.953
FIRST_ROW_Y = 54          # px from the grid's top to the middle of its first row


def labels_for(lang: str) -> dict[str, str]:
    """The app's own strings in *lang*, so the clicks follow the interface
    instead of a copy of it.

    Args:
        lang: the language code of the demo database ("it", "en").
    """
    i18n = Path(__file__).resolve().parents[2] / "ui" / "i18n" / f"{lang}.json"
    return json.loads(i18n.read_text(encoding="utf-8"))


def plain(label: str) -> str:
    """A label without its leading emoji and its placeholders, as it can be
    matched on the page: the completed-import line gives "Completato".

    Args:
        label: the i18n string.
    """
    head = label.split("{")[0]
    return re.sub(r"^\W+|[\W_]+$", "", head)


class Recorder:
    """The recorded page with the gestures the scenarios are made of, and
    the clock that marks where each scene starts.

    Attributes:
        page: the Playwright page being recorded.
        lang: the language of the demo database.
        labels: the app's strings in that language.
        scenes: scene name -> seconds from the start of the recording.
    """

    def __init__(self, page: Page, lang: str) -> None:
        """Start the clock.

        Args:
            page: the Playwright page being recorded.
            lang: "it" or "en".
        """
        self.page = page
        self.lang = lang
        self.labels = labels_for(lang)
        self.scenes: dict[str, float] = {}
        self._t0 = time.monotonic()

    def mark(self, name: str) -> None:
        """Note that the scene *name* starts now.

        Args:
            name: the scene mark, as make_video.py refers to it.
        """
        self.scenes[name] = round(time.monotonic() - self._t0, 2)

    def settle(self, seconds: float = 1.5) -> None:
        """Streamlit reruns after each action: wait for it to stop running,
        then keep the settled screen still for a moment.

        Args:
            seconds: how long the settled screen stays still afterwards.
        """
        time.sleep(0.6)
        self.page.wait_for_selector("[data-testid='stStatusWidget']", state="detached", timeout=900_000)
        time.sleep(seconds)

    def click(self, text: str, exact: bool = False, hold: float = 1.5, mark: str | None = None) -> None:
        """Click the first button named *text*, the way a person does: the
        pointer goes there first.

        Args:
            text: the button's label.
            exact: True when another button's label contains this one ("Avanti" in "Salva e vai avanti").
            hold: seconds the screen stays still after the page settles.
            mark: when given, the scene mark set right after the click, before
                the wait for the app: what follows is a wait to speed up.
        """
        button = self.page.get_by_role("button", name=text, exact=exact).first
        button.hover()
        time.sleep(0.25)
        button.click()
        # The pointer leaves at once: the menu's tooltips name Siri and the
        # iPhone, and a frame must not show a brand.
        self.page.mouse.move(VIEWPORT["width"] - 15, VIEWPORT["height"] * 0.45)
        if mark:
            self.mark(mark)
        self.settle(hold)

    def scroll_to_top(self) -> None:
        """Back to the top of the page: a new step can open where the last
        one was scrolled to."""
        self.page.mouse.move(VIEWPORT["width"] * 0.6, VIEWPORT["height"] * 0.5)
        self.page.mouse.wheel(0, -5000)
        time.sleep(0.8)

    def wait_text(self, text: str, timeout_s: float = 900) -> None:
        """Wait until *text* is on the page, then until the page settles.

        Args:
            text: a piece of text that only the awaited screen shows.
            timeout_s: how long to wait at most, in seconds.
        """
        self.page.get_by_text(text, exact=False).first.wait_for(timeout=timeout_s * 1000)
        self.settle(1.0)

    def type_slowly(self, locator, text: str) -> None:
        """Type as a person would, and make sure a rerun did not eat a key.

        Args:
            locator: the text field.
            text: what to type.
        """
        locator.click()
        locator.type(text, delay=95)
        if locator.input_value() != text:
            locator.fill(text)

    # ── The expense page (video A) ──────────────────────────────────────────

    def _messages(self) -> list[str]:
        """The texts of the chat messages on screen, oldest first."""
        return self.page.locator("[data-testid='stChatMessage']").all_inner_texts()

    def say(self, text: str, hold: float = 2.0, sent_mark: str | None = None) -> str:
        """Answer in the chat and wait for the bot's reply.

        Args:
            text: the answer.
            hold: seconds the reply stays on screen before the next action.
            sent_mark: when given, the scene mark set as the answer is sent,
                so the wait for the reply can be sped up on its own.

        Returns:
            The bot's reply.
        """
        before = len(self._messages())
        box = self.page.get_by_test_id("stChatInputTextArea")
        self.type_slowly(box, text)
        box.press("Enter")
        if sent_mark:
            self.mark(sent_mark)
        deadline = time.monotonic() + 600
        while len(self._messages()) < before + 2 and time.monotonic() < deadline:
            time.sleep(0.2)
        self.settle(hold)
        return self._messages()[-1]

    # ── The counterparts grid (video B) ─────────────────────────────────────

    def grid_cell(self, column_x: float) -> tuple[float, float]:
        """The middle of the first row's cell in a column of the grid.

        Args:
            column_x: the column's position as a share of the grid's width.
        """
        box = self.page.locator("[data-testid='stDataFrame']").first.bounding_box()
        return box["x"] + box["width"] * column_x, box["y"] + FIRST_ROW_Y

    def search_counterpart(self, text: str) -> None:
        """Filter the counterparts grid by name.

        Args:
            text: part of the counterpart's name.
        """
        search = self.page.get_by_placeholder(self.labels["counterparts.search_placeholder"])
        self.type_slowly(search, text)
        search.press("Enter")
        self.settle(1.0)

    def save_and_next(self, next_step: int) -> None:
        """The bar's save button: it writes the rules, which takes the model
        a while, and opens the next step.

        Args:
            next_step: the number of the step it opens (1-based).
        """
        self.click(self.labels["flow.save_and_next"], hold=0.5)
        self.wait_step(next_step)

    def wait_step(self, number: int) -> None:
        """Wait until the guided flow shows its step *number*.

        Args:
            number: the step, 1-based.
        """
        caption = self.labels["guided.step_of"].split("{name}")[0].format(n=number, total=7)
        self.wait_text(caption.rstrip(": "))


def scenario_a(rec: Recorder, files: list[Path]) -> None:
    """Video A: a receipt in hand, found on the statement and checked; a
    coffee paid cash, recorded in the cash account.

    Args:
        rec: the recorder on the app's start page.
        files: unused; the statement is imported before the recording.
    """
    spoken, labels = SPOKEN[rec.lang], rec.labels
    rec.mark("intro")
    time.sleep(1.5)
    rec.click(labels["nav.expense_confirm"], hold=2.5)
    rec.mark("ask")
    rec.say(spoken["expense"], hold=1.0)
    rec.mark("found")
    time.sleep(1.5)
    rec.say(spoken["yes"], hold=2.5)
    rec.mark("checked")
    rec.mark("coffee")
    for text in (spoken["coffee"], spoken["yes"]):
        rec.say(text, hold=1.5)
    rec.say(spoken["yes"], hold=1.5)          # in cash
    rec.mark("what")
    reply = rec.say(spoken["what"], hold=1.5, sent_mark="what_sent")
    rec.mark("what_reply")
    if plain(labels["expense.ask_category"]) in reply:     # the words did not name a category
        rec.say(spoken["category"], hold=1.5)
    rec.say(spoken["yes"], hold=3.0)
    rec.mark("cash_done")
    rec.mark("list")
    time.sleep(3.0)
    rec.mark("end")


def scenario_b(rec: Recorder, files: list[Path]) -> None:
    """Video B: the two statements loaded and imported together, then the
    guided flow up to the picture of the period.

    Args:
        rec: the recorder on the app's start page.
        files: the current account's statement, then the credit card's.
    """
    labels, tidy, page = rec.labels, TIDY[rec.lang], rec.page
    accounts = ONBOARDING[rec.lang]["accounts"]
    rec.mark("intro")
    time.sleep(1.0)
    rec.click(labels["nav.guided"], hold=3.0)
    rec.mark("stage")
    for account, statement in zip(accounts, files):
        row = page.locator("[data-testid='stHorizontalBlock']").filter(has_text=account).filter(
            has=page.get_by_role("button", name=labels["guided.checklist.go_import"])).last
        row.get_by_role("button", name=labels["guided.checklist.go_import"]).click()
        time.sleep(1.0)
        page.locator("input[type='file']").last.set_input_files(str(statement))
        rec.settle(1.0)
        rec.click(labels["guided.checklist.stage_add"], hold=0.5)
        page.keyboard.press("Escape")
        time.sleep(0.8)
    time.sleep(1.0)
    rec.click(plain(labels["guided.checklist.import_n"]), hold=0.5)
    rec.mark("import")
    rec.wait_text(plain(labels["upload.completed_tx"]), timeout_s=1800)
    time.sleep(2.0)
    rec.mark("import_done")

    # The expenses: one shop's category by hand, "always like this".
    rec.click(labels["guided.next"], exact=True, hold=1.0)
    rec.wait_step(3)
    rec.mark("expenses")
    time.sleep(1.5)
    rec.search_counterpart(tidy["shop"])
    x, y = rec.grid_cell(CATEGORY_COLUMN_X)
    page.mouse.move(x, y)
    time.sleep(0.5)
    page.mouse.dblclick(x, y)
    time.sleep(0.8)
    page.keyboard.type(tidy["category"], delay=110)
    time.sleep(1.0)
    page.keyboard.press("Enter")
    time.sleep(1.0)
    x, y = rec.grid_cell(ALWAYS_COLUMN_X)
    page.mouse.move(x, y)
    time.sleep(0.5)
    page.mouse.click(x, y)
    time.sleep(2.0)
    rec.mark("expenses_save")
    rec.save_and_next(4)
    rec.mark("expenses_saved")
    # Back to the expenses for the card bill: edits in the grid follow the
    # row's position, so a second search before saving moves the first edit
    # onto another counterpart.
    rec.click(labels["guided.back"], exact=True, hold=0.5)
    rec.wait_step(3)
    rec.mark("bill")
    rec.search_counterpart(tidy["bill"])
    x, y = rec.grid_cell(GIROCONTO_COLUMN_X)
    page.mouse.move(x, y)
    time.sleep(0.5)
    page.mouse.click(x, y)
    time.sleep(2.0)
    rec.mark("bill_save")
    rec.save_and_next(4)
    rec.mark("bill_saved")
    rec.click(labels["guided.next"], exact=True, hold=0.5)     # the mixed categories: nothing to look at
    rec.wait_step(5)
    rec.mark("transfers")
    time.sleep(3.0)
    rec.click(labels["guided.next"], exact=True, hold=0.5)
    rec.wait_step(6)
    rec.mark("income")
    time.sleep(3.5)
    rec.click(labels["guided.next"], exact=True, hold=0.5)
    rec.wait_step(7)
    rec.mark("report")
    time.sleep(3.0)
    page.mouse.move(VIEWPORT["width"] * 0.6, VIEWPORT["height"] * 0.6)
    for _ in range(4):
        page.mouse.wheel(0, 260)
        time.sleep(0.9)
    time.sleep(3.0)
    rec.mark("end")


def scenario_c(rec: Recorder, files: list[Path]) -> None:
    """Video C: the onboarding, from the language to the first page of the
    import.

    Args:
        rec: the recorder on the onboarding's first page.
        files: unused.
    """
    labels, words, page = rec.labels, ONBOARDING[rec.lang], rec.page
    rec.mark("intro")
    time.sleep(3.0)
    rec.mark("language")
    # The language already chosen from the browser's, confirmed with a click.
    radio = page.locator("[data-testid='stRadio'] label").filter(has_text=words["language"]).first
    radio.hover()
    time.sleep(0.6)
    radio.click()
    rec.settle(1.5)
    rec.click(words["next"])
    rec.mark("owners")
    rec.type_slowly(page.get_by_role("textbox").first, words["owner"])
    page.keyboard.press("Enter")
    rec.settle(0.8)
    rec.click(words["next"])
    rec.mark("accounts")
    for i, account in enumerate(words["accounts"]):
        if i:
            rec.click(labels["onboarding.step2.add_account"], hold=0.5)
        boxes = page.get_by_role("textbox")
        rec.type_slowly(boxes.nth(2 * i), account)
        rec.type_slowly(boxes.nth(2 * i + 1), words["bank"])
        page.keyboard.press("Enter")
        rec.settle(0.5)
    time.sleep(1.0)
    rec.click(words["next"], hold=0.5)
    # The caption, not the title: the step bar shows the title's words from the first step.
    rec.wait_text(labels["onboarding.step_taxonomy.caption"].split(".")[0])
    rec.scroll_to_top()
    rec.mark("taxonomy")
    time.sleep(2.0)
    for _ in range(6):               # down the list to the button, as a person scrolls
        page.mouse.wheel(0, 300)
        time.sleep(0.35)
    time.sleep(0.5)
    # The model prepares the categories: a wait, sped up.
    rec.click(words["next"], hold=0.5, mark="prep")
    rec.wait_text(plain(labels["onboarding.step3.title"]), timeout_s=900)
    rec.mark("summary")
    time.sleep(3.0)
    rec.click(words["start"], hold=0.5)
    rec.wait_text(plain(labels["onboarding.first_import.title"]))
    time.sleep(2.0)
    rec.click(labels["onboarding.first_import.upload_now"], hold=0.5)
    rec.wait_step(1)
    time.sleep(3.0)
    rec.mark("end")


SCENARIOS = {"A": scenario_a, "B": scenario_b, "C": scenario_c}


def main() -> None:
    """Command line: record one video in one language."""
    video, url, out, lang = sys.argv[1], sys.argv[2], Path(sys.argv[3]), sys.argv[4]
    files = [Path(p) for p in sys.argv[5:]]
    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.webkit.launch()      # the engine of the desktop window on macOS
        ctx = browser.new_context(viewport=VIEWPORT, record_video_dir=str(out), record_video_size=VIEWPORT,
                                  locale=LOCALES[lang], color_scheme="dark")
        page = ctx.new_page()
        rec = Recorder(page, lang)        # the clock starts with the recording
        page.goto(url)
        rec.settle(1.0)
        try:
            SCENARIOS[video](rec, files)
        finally:
            page.screenshot(path=str(out / "last.png"))
            video_file = page.video.path()
            ctx.close()
            browser.close()
            (out / "scenes.json").write_text(json.dumps(rec.scenes, indent=2) + "\n", encoding="utf-8")
    Path(video_file).rename(out / "raw.webm")
    print(out / "raw.webm")


if __name__ == "__main__":
    main()
