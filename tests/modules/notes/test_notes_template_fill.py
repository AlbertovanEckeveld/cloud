"""Filling in a template (N6b): pure, no database."""

from datetime import datetime
from zoneinfo import ZoneInfo

from cloud.modules.notes import note_templates

NOW = datetime(2026, 3, 7, 9, 5, tzinfo=ZoneInfo("Europe/Amsterdam"))


def test_the_three_are_filled_in() -> None:
    text = "# {{titel}}\nOp {{datum}} om {{tijd}}, en nog eens {{datum}}."

    filled = note_templates.fill(text, title="Overleg", now=NOW)

    assert filled == "# Overleg\nOp 2026-03-07 om 09:05, en nog eens 2026-03-07."


def test_anything_else_stays_as_it_is() -> None:
    text = "{{onbekend}} {{ titel }} {{TITEL}} {titel} {{{titel}}}"

    filled = note_templates.fill(text, title="X", now=NOW)

    assert filled == "{{onbekend}} {{ titel }} {{TITEL}} {titel} {X}"


def test_what_is_filled_in_is_not_filled_in_again() -> None:
    """A title may itself say {{datum}}: it stays a title."""
    filled = note_templates.fill("{{titel}}", title="{{datum}}", now=NOW)

    assert filled == "{{datum}}"
