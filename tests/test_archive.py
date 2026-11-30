from pathlib import Path

import pytest
from conftest import MakeFlac

from spindle.archive import ReleaseTags, parse_description, scan
from spindle.db import State


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("Warp Records (WARP CD 30)", ("Warp Records", "WARP CD 30")),
        (
            "Not On Label (Ceephax Acid Crew Self-released) (none)",
            ("Not On Label (Ceephax Acid Crew Self-released)", ""),
        ),
        ("FXHE Records (AOS (5000))", ("FXHE Records", "AOS (5000)")),
        ("No catalogue number", None),
        ("(CAT)", None),
        ("Label(CAT)", None),
        ("unbalanced)", None),
    ],
)
def test_parse_description(description: str, expected: tuple[str, str] | None) -> None:
    assert parse_description(description) == expected


def test_scans_an_irregular_archive(tmp_path: Path, make_flac: MakeFlac) -> None:
    (tmp_path / "get_covers.sh").write_text("#!/bin/sh\n")
    (tmp_path / "list.html").write_text("<html>")
    label = tmp_path / "Label"

    tagged = label / "[CAT 1] Artist - Tagged (2000)"
    make_flac(
        tagged / "01 - One.flac",
        DISCOGS_RELEASE_ID="42",
        LABEL="The Label",
        CATALOGNUMBER="CAT 1",
        DESCRIPTION="The Label (CAT 1)",
        ALBUMARTIST="Artist",
        ALBUM="Tagged?",
    )
    make_flac(tagged / "02 - Two.flac")
    for extra in ("cover.jpg", "back.png", "booklet.pdf"):
        (tagged / extra).touch()

    multi = label / "[CAT 2] Artist - Set (Unknown)"
    make_flac(multi / "CD2" / "01 - Second.flac", DESCRIPTION="Wrong (X)")
    make_flac(multi / "CD1" / "01 - First.flac", DESCRIPTION="Label (CAT 2)")

    untagged = label / "[none] Artist - Untagged (2001)"
    make_flac(untagged / "01_Fun_With_Fractals.flac")
    make_flac(untagged / "01-020-When I Fall in Love.flac")

    placeholder = label / "[CAT 3] Artist - Empty (2002)"
    (placeholder / "CD1").mkdir(parents=True)
    (placeholder / "cover.jpg").touch()
    (label / "stray.txt").touch()

    broken = tmp_path / "Other" / "not a release name"
    broken.mkdir(parents=True)
    (broken / "01 - Broken.flac").write_bytes(b"not a flac")

    nested = tmp_path / "Other" / "unexpected layout"
    make_flac(nested / "Bonus" / "01 - Hidden.flac", ALBUM="Nested")

    records = {record.path.name: record for record in scan(tmp_path)}
    assert [record.relative_path for record in records.values()] == [
        "Label/[CAT 1] Artist - Tagged (2000)",
        "Label/[CAT 2] Artist - Set (Unknown)",
        "Label/[CAT 3] Artist - Empty (2002)",
        "Label/[none] Artist - Untagged (2001)",
        "Other/not a release name",
        "Other/unexpected layout",
    ]

    first = records[tagged.name]
    assert first.state is State.PRESENT
    assert first.has_cover
    assert first.parsed.title == "Tagged"
    assert [path.name for path in first.discs[1]] == ["01 - One.flac", "02 - Two.flac"]
    assert first.tags == ReleaseTags(
        discogs_release_id="42",
        label="The Label",
        catno="CAT 1",
        description_label="The Label",
        description_catno="CAT 1",
        album_artist="Artist",
        album="Tagged?",
    )

    second = records[multi.name]
    assert list(second.discs) == [1, 2]
    assert not second.has_cover
    assert second.tags.description_catno == "CAT 2"  # from the first track of disc 1

    third = records[untagged.name]
    assert third.tags == ReleaseTags()
    assert third.tag_error is None
    assert len(third.discs[1]) == 2

    empty = records[placeholder.name]
    assert empty.state is State.PLACEHOLDER
    assert empty.discs == {}
    assert empty.has_cover

    unreadable = records[broken.name]
    assert unreadable.parsed is None
    assert unreadable.state is State.PRESENT
    assert unreadable.tags == ReleaseTags()
    assert "01 - Broken.flac" in unreadable.tag_error

    odd = records[nested.name]
    assert odd.state is State.PRESENT
    assert odd.discs == {}
    assert odd.tags.album == "Nested"
