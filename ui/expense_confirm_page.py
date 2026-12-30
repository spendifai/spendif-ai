"""Confirming an expense from a receipt in hand (spec 32).

Chat turns: the user types, or dictates with the operating system's own
dictation (the text field fills by itself, no audio reaches Spendif.ai), and
the bot follows the fixed flow of spec 32, 4. The flow and its writes are in
ExpenseConfirmService; this page only shows the turns.
"""
from __future__ import annotations

import json
import re
import time
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import streamlit as st
import streamlit.components.v1 as components

from services.expense_confirm_service import ExpenseConfirmService
from services.home_assistant_service import HomeAssistantClient, HomeAssistantError
from services.rule_service import RuleService
from services.settings_service import SettingsService
from services.transaction_service import TransactionService
from services.voice_service import VoiceService
from support.formatting import format_amount_display
from support.logging import setup_logging
from ui.i18n import get_language, t
from ui.widgets.voice_turn import answer_for, turn_args, voice_turn
from ui.widgets.written_rules import write_and_apply

logger = setup_logging()

_STATE = "_expense_state"
_CHAT = "_expense_chat"
_LIST = "pick_list"          # core.expense_confirm.PICK_LIST, without importing core
_CLOSED = "closed"           # core.expense_confirm.CLOSED
_SPOKEN = "_expense_spoken"  # the last reply read aloud, None with the voice off
_VOICE = "_expense_voice"
_SENT = "_expense_sent"           # the answers given, for the dictation's repeats
_TURN = "_expense_turn"           # one number per bot reply, never reset: the recorder runs each turn once
_TAKEN = "_expense_taken"         # the last turn whose answer was taken
_VT_KEY = "expense_voice_turn"    # the app's own recorder; its answer is read from here
_SIRI_NOTES = "_expense_siri_notes"   # what arrived from Siri, shown until closed
_SIRI_NEW = "_expense_siri_new"       # ids of the receipts that came from Siri, marked new below
_CHAT_HEIGHT = 420                # px: the conversation scrolls inside, the page does not grow
# The voice of the operating system for the user's language (spec 32, 3.2).
_VOICES = {"it": "it-IT", "en": "en-US", "fr": "fr-FR", "de": "de-DE", "es": "es-ES"}


def spoken_amount(v: Decimal) -> str:
    """An amount as people say it (spec 32, 3.2): "24 e 90", "90 centesimi",
    "24 euro", never "24 virgola 90"."""
    cents_total = int((abs(v) * 100).quantize(Decimal("1")))
    euros, cents = divmod(cents_total, 100)
    if euros == 0:
        return t("expense.spoken_cents", cents=cents)
    if cents == 0:
        return t("expense.spoken_euros", euros=euros)
    return t("expense.spoken_amount", euros=euros, cents=f"{cents:02d}")


def spoken_text(markdown: str) -> str:
    """A reply as it is read aloud: no markdown, list items as sentences."""
    text = markdown.replace("**", "").replace("*", "")
    lines = [re.sub(r"^\s*-\s+", "", line).strip() for line in text.splitlines()]
    sentences = [line.rstrip(".") for line in lines if line]
    out = ""
    for i, sentence in enumerate(sentences):
        out += sentence
        if i < len(sentences) - 1:
            out += " " if sentence.endswith(":") else ". "
    return out + ("." if text.rstrip().endswith(".") else "")


def _rule_writer(engine):
    """The rule after a yes to "Sempre cosi'?", written as the Registry
    writes it (spec 18, 5.2): the note says what the product wrote."""
    rule_svc, tx_svc = RuleService(engine), TransactionService(engine)

    def write(q: dict) -> str | None:
        pattern, match_type = rule_svc.write_rules([q["description"]])[q["description"]]
        n, note = write_and_apply(rule_svc, tx_svc, q["description"], pattern, match_type,
                                  q["category"], q["subcategory"], origin="expense_always")
        logger.info(f"expense_confirm_page: always-like-this rule written, applied to {n} movements")
        return note

    return write


def _formatter(settings: dict):
    dec = settings.get("amount_decimal_sep", ",")
    thou = settings.get("amount_thousands_sep", ".")

    def amount(v: Decimal, spoken: bool = False) -> str:
        if spoken:
            return spoken_amount(v)
        return format_amount_display(float(v), decimal_sep=dec, thousands_sep=thou)

    def day(d: date) -> str:
        month = t(f"common.month.{d.month}")
        if d.year == date.today().year:
            return t("expense.day", d=d.day, month=month)
        return t("expense.day_year", d=d.day, month=month, y=d.year)

    def cat(pair) -> str:
        c, s = pair
        return f"{c} / {s}" if s else c

    def items(values, spoken: bool) -> str:
        lines = []
        for i, v in enumerate(values, 1):
            if isinstance(v, tuple):
                lines.append(f"{i}) {cat(v)}")
            else:
                lines.append(t("expense.item", i=i, name=v.counterpart, day=day(v.day),
                               amount=amount(v.amount, spoken)))
        return "\n".join(f"- {line}" for line in lines)

    def value(k: str, v, spoken: bool):
        if k == "items":
            return items(v, spoken)
        if isinstance(v, Decimal):
            return amount(v, spoken)
        if isinstance(v, date):
            return day(v)
        if isinstance(v, tuple):
            return cat(v)
        return v

    def say(msgs, spoken: bool = False) -> str:
        """The reply as shown, or with *spoken* as it is read aloud."""
        parts = []
        for m in msgs:
            parts.append(t(m.key, **{k: value(k, v, spoken) for k, v in m.params.items()}))
            if m.note and not spoken:     # the detail stays on screen, the voice keeps the pace
                parts.append(m.note)
        return "\n\n".join(parts)

    return say


def speak_script(text: str, lang: str) -> str:
    """Read *text* aloud with a voice made for this reply (spec 32, 3.2)."""
    return (
        "<script>const s = window.speechSynthesis; if (s) { s.cancel();"
        f" const u = new SpeechSynthesisUtterance({json.dumps(text)}); u.lang = {json.dumps(lang)};"
        " s.speak(u); }</script>"
    )


def _bot_says(say, msgs) -> None:
    st.session_state[_CHAT].append(("assistant", say(msgs)))
    st.session_state[_TURN] = st.session_state.get(_TURN, 0) + 1
    voice_on = st.session_state.get("expense_speak", True)
    st.session_state[_SPOKEN] = spoken_text(say(msgs, spoken=True)) if voice_on else None


def _speak() -> None:
    """Read the last reply aloud with the speech synthesis of the operating
    system, inside the app window: nothing goes to the network (spec 32,
    3.2)."""
    text = st.session_state.get(_SPOKEN)
    if not text:
        return
    voice = _VOICES.get(get_language(), "it-IT")
    st.session_state[_VOICE] = voice
    components.html(speak_script(text, voice), height=0)


def _reset(svc: ExpenseConfirmService, say, siri: list | None = None) -> None:
    """A new conversation; *siri* are the expenses from Siri whose category
    it confirms first (spec 32, 4.9)."""
    msgs, state = svc.start(siri or ())
    st.session_state[_STATE] = state
    st.session_state[_CHAT] = []
    st.session_state[_SENT] = []
    _bot_says(say, msgs)


def _names_on_screen(state) -> list[str]:
    """Counterparts and categories the user may say next: given to the ears
    so they are heard as written."""
    names = [c.counterpart.title() for c in getattr(state, "candidates", ())]
    names += [f"{c} {s}".strip() for c, s in list(getattr(state, "nearest", ()))]
    return names


def _own_turn(voice_svc: VoiceService) -> None:
    """The bot's turn with the app's own recorder (EXPERIMENTAL): the reply
    read aloud, then the recorder listens for the answer."""
    text = st.session_state.get(_SPOKEN) if st.session_state.get("expense_speak", True) else None
    wav = None
    if text and get_language() == "it" and voice_svc.can_speak():
        try:
            t0 = time.perf_counter()
            wav = voice_svc.say(text)
            logger.info(f"expense_confirm_page: reply voiced in {(time.perf_counter() - t0) * 1000:.0f} ms")
        except Exception as exc:     # never lose the reply: the system voice reads it
            logger.warning(f"expense_confirm_page: own voice failed, system voice instead: {exc}")
    labels = {k: t(f"expense.vt.{k}") for k in
              ("start", "idle", "speaking", "listening", "hearing", "thinking", "denied")}
    labels["closed"] = t("expense.closed_hint")
    closed = st.session_state[_STATE].step == _CLOSED
    voice_turn(_VT_KEY, **turn_args(st.session_state.get(_TURN, 0), wav, None if wav else text,
                                    _VOICES.get(get_language(), "it-IT"), labels, last=closed))


def _take_answer(svc: ExpenseConfirmService, say, voice_svc: VoiceService) -> None:
    """The answer just recorded, if any (EXPERIMENTAL), taken before the chat
    is drawn so it shows in this same run: the app's own ears turn it into
    text, and the text goes the same way as a typed answer."""
    turn = st.session_state.get(_TURN, 0)
    wav = answer_for(st.session_state.get(_VT_KEY), turn, st.session_state.get(_TAKEN, -1))
    if wav is None:
        return
    st.session_state[_TAKEN] = turn
    t0 = time.perf_counter()
    heard = voice_svc.hear(wav, _names_on_screen(st.session_state[_STATE]))
    if not heard.text:
        st.toast(t("expense.not_heard"))
        st.session_state[_TURN] = turn + 1       # a turn that only listens
        st.session_state[_SPOKEN] = None
        return
    _answer(svc, say, heard.text, dictated=False)
    logger.info(f"expense_confirm_page: answer heard and replied in {(time.perf_counter() - t0) * 1000:.0f} ms")


def _answer(svc: ExpenseConfirmService, say, text: str, dictated: bool = True) -> None:
    sent = st.session_state.setdefault(_SENT, [])
    # The answer is sent with Enter, dictated or typed. The dictation writes
    # again the answers already given (spec 32, 3.2); an answer given again
    # on its own ("si'", then "si'") stays as it is.
    if dictated:       # our own ears hear one answer at a time: nothing to strip
        text = svc.new_part(text, sent) or text
    sent.append(text)
    st.session_state[_CHAT].append(("user", text))
    with st.spinner(t("expense.thinking")):
        msgs, state = svc.reply(st.session_state[_STATE], text)
    st.session_state[_STATE] = state
    _bot_says(say, msgs)


def _offer_listening(voice_svc: VoiceService, cfg: SettingsService) -> None:
    """The question that downloads the listening model (spec 32, 3): asked
    in full until the user answers no, then a small button asks again. The
    download runs in the background; the page follows it."""
    state = voice_svc.listening_download_state()
    if state["running"]:
        _follow_download()
        return
    if state["error"]:
        st.warning(t("expense.ears.failed"))
    if cfg.get("voice_listen_declined") == "true":
        if st.button(t("expense.ears.again"), key="expense_ears_again"):
            cfg.set("voice_listen_declined", "false")
            st.rerun()
        return
    with st.container(border=True):
        st.write(t("expense.ears.ask"))
        c_yes, c_no = st.columns(2)
        if c_yes.button(t("expense.ears.yes"), key="expense_ears_yes", type="primary", width="stretch"):
            voice_svc.start_listening_download()
            st.rerun()
        if c_no.button(t("expense.ears.no"), key="expense_ears_no", width="stretch"):
            cfg.set("voice_listen_declined", "true")
            st.rerun()


@st.fragment(run_every=1)
def _follow_download() -> None:
    """The download's progress, redrawn every second; when it ends the page
    runs again and finds the ears."""
    state = VoiceService.listening_download_state()
    if not state["running"]:
        st.rerun(scope="app")
    st.progress(float(state["progress"]), text=t("expense.ears.progress"))


def _render_waiting(svc: ExpenseConfirmService, say, siri_files) -> None:
    """The receipts saved for the next import (spec 32, 4.4bis) and the
    sentences dictated to Siri that were not understood (4.9): how many, and
    in the expander each one with a button to forget it."""
    # A receipt whose category the chat is still asking shows only there (4.9).
    state = st.session_state.get(_STATE)
    asking = [i for i in (*getattr(state, "siri", ()), getattr(state, "siri_current", None)) if i is not None]
    in_chat = {i.ref for i in asking if i.kind == "receipt"}
    waiting = [r for r in svc.pending_receipts() if r["id"] not in in_chat]
    new = st.session_state.get(_SIRI_NEW, set())
    unclear = svc.unclear_sentences(siri_files)
    n = len(waiting) + len(unclear)
    if not n:
        return
    title = t("expense.receipts_waiting_one") if n == 1 else t("expense.receipts_waiting", n=n)
    with st.expander(f"🧾 {title}"):
        for r in waiting:
            c_line, c_forget = st.columns([5, 1], vertical_alignment="center")
            line = SimpleNamespace(key="expense.receipt_line", note=None, params={
                "what": r["what"], "day": r["day"], "amount": r["amount"],
                "cat": (r["category"], r["subcategory"]) if r["category"] else t("expense.receipt_no_cat")})
            text = say([line]) + (f" · {t('expense.receipt_cash_tag')}" if r["cash"] else "")
            text += f" · {t('expense.receipt_new_tag')}" if r["id"] in new else ""
            c_line.write(text)
            if c_forget.button(t("expense.receipt_forget"), key=f"expense_receipt_forget_{r['id']}"):
                svc.delete_receipt(r["id"])
                st.rerun()
        for i, sentence in enumerate(unclear):
            c_line, c_forget = st.columns([5, 1], vertical_alignment="center")
            c_line.write(t("expense.siri_unclear_line", text=sentence))
            if c_forget.button(t("expense.receipt_forget"), key=f"expense_siri_forget_{i}"):
                svc.forget_unclear(siri_files, sentence)
                st.rerun()


def _collect_siri(svc: ExpenseConfirmService, files) -> tuple[str | None, list]:
    """The expenses dictated to Siri since the last look (spec 32, 4.9),
    read at every run of the page: they become cash movements or saved
    receipts before the conversation starts, so the ones with a movement are
    offered at once. Returns the summary line for the box above the chat, or
    None, and the expenses whose category the user still has to confirm.
    Each expense itself shows only where there is something to do: the chat,
    the receipts below, or the sentences to complete."""
    try:
        report = svc.collect_siri(files)
    except OSError as exc:
        logger.warning(f"expense_confirm_page: the Siri file could not be read: {exc}")
        report = None
    # Cash receipts saved before there was a cash account join it now (spec 32, 4.4).
    if not st.session_state.get("_expense_cash_flushed"):
        st.session_state["_expense_cash_flushed"] = True
        moved = svc.flush_cash_receipts()
        if moved:
            st.toast(t("expense.cash_flushed", n=moved, account=svc.cash_account()))
    if not report:
        return None, []
    st.session_state.setdefault(_SIRI_NEW, set()).update(report.receipts)
    return _siri_summary(report), list(report.confirm)


def _collect_home_assistant(svc: ExpenseConfirmService, settings: dict) -> tuple[str | None, list]:
    """The expense notes written in Home Assistant since the last look (spec
    39, 5.2), read at every run of the page when an address and a token are
    set. Returns the line for the box above the chat, or None, and the
    expenses whose category the user still has to confirm. A failure is one
    line in the same box and never stops the page: the notes stay in Home
    Assistant (spec 39, 5.4).

    Args:
        svc: the expense confirm service of the page.
        settings: the current settings, as SettingsService.get_all returns.
    """
    url, token = (settings.get("ha_url") or "").strip(), (settings.get("ha_token") or "").strip()
    if not (url and token):
        return None, []
    try:
        report = svc.collect_home_assistant(HomeAssistantClient(url, token), svc.home_assistant_inbox())
    except HomeAssistantError as failure:
        logger.warning(f"expense_confirm_page: Home Assistant could not be read ({failure.reason})")
        # Said once per session and reason: the page runs again at every answer.
        said = st.session_state.setdefault("_expense_ha_failures", set())
        if failure.reason in said:
            return None, []
        said.add(failure.reason)
        return t(f"expense.ha_{failure.reason}"), []
    st.session_state.pop("_expense_ha_failures", None)
    st.session_state.setdefault(_SIRI_NEW, set()).update(report.receipts)
    summary = _siri_summary(report, key="expense.ha_summary")
    return summary, list(report.confirm)


def _siri_summary(report, key: str = "expense.siri_summary") -> str | None:
    """One line for what arrived from Siri: how many, and how many wait for
    the user, by what they wait for; None when nothing arrived.

    Args:
        report: the SiriReport of the reading.
        key: the i18n key of the line, which names where the expenses came from.
    """
    arrived = report.saved + report.unclear
    if not arrived:
        return None
    parts = [t("expense.siri_arrived_one") if arrived == 1 else t("expense.siri_arrived", n=arrived)]
    if report.confirm:
        parts.append(t("expense.siri_to_confirm", n=len(report.confirm)))
    if report.unclear:
        parts.append(t("expense.siri_to_complete", n=report.unclear))
    return t(key, parts=", ".join(parts))


def _render_siri_notes() -> None:
    """What arrived from Siri, in a box above the conversation that stays
    until the user closes it (spec 32, 4.9): inside the conversation, which
    scrolls by itself to the last message, it went out of sight."""
    notes = st.session_state.get(_SIRI_NOTES)
    if not notes:
        return
    with st.container(border=True, key="expense_siri_box"):
        c_text, c_ok = st.columns([6, 1], vertical_alignment="center")
        c_text.markdown("\n\n".join(f"🎙️ {note}" for note in notes))
        if c_ok.button(t("expense.siri_ok"), key="expense_siri_ok"):
            st.session_state.pop(_SIRI_NOTES, None)
            st.rerun()


def render_expense_confirm_page(engine) -> None:
    st.header(t("expense.title"))
    # Under the title, not beside it: beside it the top bar of the app hid them.
    c_intro, c_speak, c_restart = st.columns([4, 1, 1], vertical_alignment="center")
    c_intro.caption(t("expense.intro"))
    c_speak.toggle(t("expense.speak"), value=True, key="expense_speak", help=t("expense.speak_help"))
    settings = SettingsService(engine).get_all()
    say = _formatter(settings)
    svc = ExpenseConfirmService(engine, rule_writer=_rule_writer(engine))
    siri_files = svc.siri_files(settings.get("siri_enabled") == "true", settings.get("siri_folder") or "Spendif.ai",
                                settings.get("siri_app_folder") or "")
    from_siri, to_confirm = _collect_siri(svc, siri_files)
    if from_siri:
        st.session_state.setdefault(_SIRI_NOTES, []).append(from_siri)
    # The notes written in Home Assistant join the same path (spec 39, 5.2); their
    # folder is in the list so that the sentences to complete kept there show below.
    siri_files = [*siri_files, svc.home_assistant_inbox()]
    from_home, home_to_confirm = _collect_home_assistant(svc, settings)
    if from_home:
        st.session_state.setdefault(_SIRI_NOTES, []).append(from_home)
    to_confirm = [*to_confirm, *home_to_confirm]
    # New expenses from Siri to confirm start the conversation again from them (spec 32, 4.9).
    if (c_restart.button(t("expense.restart"), key="expense_restart") or _STATE not in st.session_state
            or to_confirm):
        _reset(svc, say, to_confirm)
    _render_siri_notes()
    voice_svc = VoiceService()
    if voice_svc.can_offer_listening(get_language()):
        _offer_listening(voice_svc, SettingsService(engine))
    own_voice = st.session_state.get("expense_own_voice", True) and voice_svc.can_listen()
    if own_voice:
        if not st.session_state.get("_expense_warm"):
            st.session_state["_expense_warm"] = True
            voice_svc.warm_up()
        _take_answer(svc, say, voice_svc)
        # Above the chat, always in the same place: below it every new
        # message would move it, the page would make it again and the
        # microphone would be lost.
        _own_turn(voice_svc)

    # A box of fixed height that scrolls by itself to the last message: the
    # recorder above and the input below stay where they are.
    with st.container(height=_CHAT_HEIGHT, key="expense_chat_box"):
        for role, text in st.session_state[_CHAT]:
            with st.chat_message(role):
                st.markdown(text)
    if not own_voice and st.session_state.get("expense_speak", True):
        _speak()

    state = st.session_state[_STATE]
    if state.step == _LIST:
        # The whole list after three rounds (spec 32, 4.3): a menu, not a
        # list to read aloud.
        labels = [f"{c} / {s}" if s else c for c, s in state.options]
        choice = st.selectbox(t("expense.list_label"), labels, key="expense_list")
        if st.button(t("expense.list_pick"), key="expense_list_pick", type="primary"):
            _answer(svc, say, choice)
            st.rerun()

    if voice_svc.can_listen():
        st.toggle(t("expense.own_voice"), value=True, key="expense_own_voice", help=t("expense.own_voice_help"))
    _render_waiting(svc, say, siri_files)

    closed = state.step == _CLOSED
    if closed:
        st.caption(t("expense.closed_hint"))
    if text := st.chat_input(t("expense.placeholder"), key="expense_input", disabled=closed):
        _answer(svc, say, text)
        st.rerun()
