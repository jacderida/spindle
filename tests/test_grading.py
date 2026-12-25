"""The grading scale and the questions `grade` asks, with scripted answers."""

from collections.abc import Iterator

import pytest

from spindle import db
from spindle.discogs import DiscogsError
from spindle.grading import ask_grades, choose_copy, field_ids, find_grade, short_code


class Script:
    """Answers prompts in order, and records them and everything echoed."""

    def __init__(self, *answers: str) -> None:
        self._answers: Iterator[str] = iter(answers)
        self.prompts: list[str] = []
        self.echoed: list[str] = []

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return next(self._answers)

    def echo(self, text: str) -> None:
        self.echoed.append(text)


def grades(script: Script, **current: str | None) -> dict[str, str]:
    values = {"media_condition": None, "sleeve_condition": None, "notes": None} | current
    return ask_grades(script.ask, script.echo, **values)


@pytest.mark.parametrize(
    ("typed", "value"),
    [
        ("vg+", "Very Good Plus (VG+)"),
        (" NM ", "Near Mint (NM or M-)"),
        ("m-", "Near Mint (NM or M-)"),
        ("not graded", "Not Graded"),
        ("NO COVER", "No Cover"),
        ("X", None),
        ("", None),
    ],
)
def test_find_grade(typed: str, value: str | None) -> None:
    grade = find_grade(typed)
    assert (grade.value if grade else None) == value


@pytest.mark.parametrize(
    ("value", "shown"),
    [("Very Good Plus (VG+)", "VG+"), ("Generic", "Generic"), ("Shrink-wrapped", "Shrink-wrapped")],
)
def test_short_code(value: str, shown: str) -> None:
    assert short_code(value) == shown
    assert short_code(None) == "-"


def test_field_ids() -> None:
    fields = [
        {"id": 3, "name": "Notes"},
        {"id": 1, "name": "Media Condition"},
        {"id": 2, "name": "Sleeve Condition"},
        {"id": 4, "name": "Bought at"},
    ]
    assert field_ids(fields) == {"media_condition": 1, "sleeve_condition": 2, "notes": 3}


def test_field_ids_names_a_missing_field() -> None:
    with pytest.raises(DiscogsError, match="no field named `Sleeve Condition`, `Notes`"):
        field_ids([{"id": 1, "name": "Media Condition"}, {"id": 2, "name": "Sleeve condition"}])


def test_prompts_show_the_current_values_and_the_codes() -> None:
    script = Script("", "", "")
    current = {"media_condition": "Very Good Plus (VG+)", "notes": "Cracked case"}
    assert grades(script, **current) == {}
    assert script.prompts == [
        "Media condition [VG+] (M NM VG+ VG G+ G F P; Enter keeps, - clears)",
        "Sleeve condition [-] (M NM VG+ VG G+ G F P, Generic, Not Graded, No Cover; "
        "Enter keeps, - clears)",
        "Notes [Cracked case] (Enter keeps, - clears)",
    ]


def test_only_changed_fields_are_returned() -> None:
    script = Script("nm", "vg+", "  Small scratch  ")
    current = {"media_condition": "Near Mint (NM or M-)", "sleeve_condition": "Good (G)"}
    assert grades(script, **current) == {
        "sleeve_condition": "Very Good Plus (VG+)",
        "notes": "Small scratch",
    }


def test_a_dash_clears() -> None:
    script = Script("-", "-", "-")
    current = {"media_condition": "Mint (M)", "sleeve_condition": None, "notes": "Old note"}
    # The sleeve was not set, so clearing it is no change.
    assert grades(script, **current) == {"media_condition": "", "notes": ""}


def test_an_unknown_code_is_asked_again() -> None:
    script = Script("VG++", "g+", "", "")
    assert grades(script) == {"media_condition": "Good Plus (G+)"}
    assert script.echoed == ["Unknown grade: VG++"]
    assert script.prompts[0] == script.prompts[1]


def test_a_sleeve_only_code_is_refused_for_the_media() -> None:
    script = Script("generic", "VG", "Generic", "")
    assert grades(script) == {"media_condition": "Very Good (VG)", "sleeve_condition": "Generic"}
    assert script.echoed == ["Generic grades a sleeve, not the media."]


def copy(instance_id: int, folder_id: int, **values: str) -> db.CollectionInstanceRow:
    return db.CollectionInstanceRow(
        instance_id=instance_id, discogs_id=42, folder_id=folder_id, **values
    )


def test_one_copy_is_chosen_without_asking() -> None:
    script = Script()
    only = copy(1, 1)
    assert choose_copy([only], script.ask, script.echo) is only
    assert script.prompts == script.echoed == []


def test_several_copies_are_listed_and_picked_by_number() -> None:
    script = Script("3", "x", "2")
    first = copy(1, 1, media_condition="Mint (M)", notes="Sealed")
    second = copy(2, 5, sleeve_condition="Not Graded")
    assert choose_copy([first, second], script.ask, script.echo) is second
    assert script.echoed == [
        "You have more than one copy of this release:",
        "  1  folder 1  media: M, sleeve: -  notes: Sealed",
        "  2  folder 5  media: -, sleeve: Not Graded",
    ]
    assert script.prompts == ["Copy [1-2]"] * 3
