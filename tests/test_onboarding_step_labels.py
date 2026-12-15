"""The setup wizard uses the category vocabulary approved for the whole app.

Exists because the step bar kept "Tassonomia" after menu, pages and chat had
moved to "Schema categorie": its labels are written in the page module, not
in the translation files the rename went through (giro M4, 2026-12-12).
"""

import re

from ui.onboarding_page import _UI


def test_no_taxonomy_word_in_any_language():
    for language, labels in _UI.items():
        joined = " ".join(labels["step_labels"])
        assert not re.search(r"ta[xs]onom", joined, re.IGNORECASE), (language, joined)


def test_italian_steps_match_the_approved_names():
    labels = _UI["it"]["step_labels"]
    assert "Schema categorie" in labels
    assert "Conferma categorie" in labels
