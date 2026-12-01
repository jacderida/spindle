"""What is said about the tracks AccurateRip could not confirm, and its colours.

The distinction that matters is whether AccurateRip knew the disc: an unknown one held no entries,
so `self-verified` is the best its tracks can reach and there is nothing to warn about.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from spindle import db
from spindle.model import Disc, Release, Track
from spindle.unconfirmed import HEADING, release_block, style

RELEASE = 1819069
YELLOW = "\x1b[33m"
RED = "\x1b[31m"
RESET = "\x1b[0m"

SELF_VERIFIED_ADVICE = (
    "A self-verified track read the same way twice, but no AccurateRip entry agrees."
)
UNCONFIRMED_ADVICE = (
    "A self-verified track read the same way twice, but AccurateRip has not confirmed it."
)
UNVERIFIED_ADVICE = "An unverified track never read the same way twice at all."


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(db.connect(tmp_path / "spindle.db")) as connection:
        yield connection


@pytest.fixture
def plain(monkeypatch: pytest.MonkeyPatch) -> None:
    """NO_COLOR, so that a test can read the layout with no escape codes in the way."""
    monkeypatch.setenv("NO_COLOR", "1")


def seed(connection: sqlite3.Connection, *discs: tuple[bool | None, list[str]]) -> None:
    """Record a release, one `(what AccurateRip's answer settled, its track results)` per disc.

    `True` is an entry held, `False` is an answer that there is none, and `None` is no answer at
    all: a lookup that failed, one that was skipped, or a disc ripped before it was recorded.
    """
    row = db.upsert_release(connection, db.ReleaseRow(discogs_id=RELEASE, origin="cd"))
    for number, (known, results) in enumerate(discs, 1):
        disc = db.upsert_disc(
            connection, db.DiscRow(release_id=row.id, number=number, ar_known=known)
        )
        for track, result in enumerate(results, 1):
            db.upsert_track(connection, db.TrackRow(disc_id=disc.id, number=track, result=result))


def release(*discs: list[tuple[str, str]], album_artist: str = "Various") -> Release:
    """A reviewed release whose tracks are `(artist, title)`, one list per disc."""
    return Release(
        discogs_id=RELEASE,
        album_artist=album_artist,
        title="Compilation",
        discs=[
            Disc(
                number=number,
                tracks=[
                    Track(number=position, artist=artist, title=title)
                    for position, (artist, title) in enumerate(tracks, 1)
                ],
            )
            for number, tracks in enumerate(discs, 1)
        ],
    )


# A disc AccurateRip knows


def test_every_known_disc_of_the_release_is_listed(
    connection: sqlite3.Connection, plain: None
) -> None:
    seed(
        connection,
        (True, ["verified", "self-verified"]),
        (True, ["verified"]),
        (True, ["unverified", "verified"]),
    )
    reviewed = release(
        [("Williams & Lee", "E.I.O."), ("Holmes", "Total Eclipse")],
        [("Blue", "One")],
        [("Green", "Two"), ("Red", "Three")],
    )

    block = release_block(connection, RELEASE, reviewed)

    assert block.splitlines() == [
        HEADING,
        "  CD1 track 2  Holmes - Total Eclipse  self-verified",
        "  CD3 track 1  Green - Two             unverified",
        SELF_VERIFIED_ADVICE,
        UNVERIFIED_ADVICE,
        "Consider cleaning each disc and re-ripping with:",
        f"  spindle rip {RELEASE} --disc 1 --force",
        f"  spindle rip {RELEASE} --disc 3 --force",
    ]


def test_one_affected_disc_keeps_the_single_suggestion(
    connection: sqlite3.Connection, plain: None
) -> None:
    seed(connection, (True, ["verified", "self-verified"]), (True, ["verified"]))

    block = release_block(connection, RELEASE, None)

    assert block.splitlines() == [
        HEADING,
        "  CD1 track 2  self-verified",
        SELF_VERIFIED_ADVICE,
        f"Consider cleaning the disc and re-ripping with `spindle rip {RELEASE} --disc 1 --force`.",
    ]


def test_nothing_is_said_when_every_track_is_verified(connection: sqlite3.Connection) -> None:
    seed(connection, (True, ["verified", "verified"]), (True, ["verified"]))
    assert release_block(connection, RELEASE, release([("A", "B"), ("A", "C")], [("A", "D")])) == ""


def test_an_unknown_release_says_nothing(connection: sqlite3.Connection) -> None:
    assert release_block(connection, RELEASE, None) == ""


def test_a_disc_with_no_recorded_answer_keeps_its_tracks_listed(
    connection: sqlite3.Connection, plain: None
) -> None:
    """Null covers a failed lookup, a skipped one, and a disc ripped before the column existed.

    All three leave the tracks genuinely unconfirmed, so they stay listed — but nothing may claim
    that AccurateRip has no entry, or that one was looked at and disagreed.
    """
    seed(connection, (None, ["self-verified"]))

    block = release_block(connection, RELEASE, None)

    assert block.splitlines() == [
        HEADING,
        "  CD1 track 1  self-verified",
        UNCONFIRMED_ADVICE,
        f"Consider cleaning the disc and re-ripping with `spindle rip {RELEASE} --disc 1 --force`.",
    ]
    assert "AccurateRip does not know" not in block
    assert SELF_VERIFIED_ADVICE not in block


def test_both_advice_sentences_appear_where_the_discs_differ(
    connection: sqlite3.Connection, plain: None
) -> None:
    # CD1's entry was looked at and disagreed; CD2 was never answered for. Both are true, and
    # neither sentence may be told of the other's disc.
    seed(connection, (True, ["self-verified"]), (None, ["self-verified"]))

    advice = release_block(connection, RELEASE, None).splitlines()[3:5]

    assert advice == [SELF_VERIFIED_ADVICE, UNCONFIRMED_ADVICE]


# A disc AccurateRip does not know


def test_an_unknown_disc_gives_one_line_of_fact(
    connection: sqlite3.Connection, plain: None
) -> None:
    seed(connection, (False, ["self-verified"] * 13))
    assert release_block(connection, RELEASE, None) == (
        "AccurateRip does not know CD1; all 13 tracks were self-verified by two passes."
    )


def test_an_unknown_disc_is_never_coloured(connection: sqlite3.Connection) -> None:
    seed(connection, (False, ["self-verified"] * 13))
    block = release_block(connection, RELEASE, None)
    assert "\x1b" not in block
    assert HEADING not in block
    assert "--force" not in block


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        (["self-verified"], "its one track was"),
        (["unverified"], "its one track was not"),
        (["self-verified", "self-verified"], "all 2 tracks were"),
        (["self-verified", "unverified"], "1 of its 2 tracks were"),
        (["unverified", "unverified"], "none of its 2 tracks were"),
    ],
)
def test_the_line_of_fact_counts_the_tracks(
    connection: sqlite3.Connection, plain: None, results: list[str], expected: str
) -> None:
    seed(connection, (False, results))
    assert release_block(connection, RELEASE, None).splitlines()[0] == (
        f"AccurateRip does not know CD1; {expected} self-verified by two passes."
    )


def test_an_unverified_track_on_an_unknown_disc_is_still_listed(
    connection: sqlite3.Connection, plain: None
) -> None:
    # Giving up on a track is worth shouting about whether or not AccurateRip knows the disc.
    seed(connection, (False, ["self-verified", "unverified", "self-verified"]))

    block = release_block(
        connection, RELEASE, release([("A", "One"), ("A", "Two"), ("A", "Three")])
    )

    assert block.splitlines() == [
        "AccurateRip does not know CD1; 2 of its 3 tracks were self-verified by two passes.",
        HEADING,
        "  CD1 track 2  A - Two  unverified",
        UNVERIFIED_ADVICE,
        f"Consider cleaning the disc and re-ripping with `spindle rip {RELEASE} --disc 1 --force`.",
    ]


def test_an_unverified_track_on_an_unknown_disc_is_red(connection: sqlite3.Connection) -> None:
    seed(connection, (False, ["self-verified", "unverified"]))
    lines = release_block(connection, RELEASE, None).splitlines()
    assert "\x1b" not in lines[0]  # the line of fact stays plain
    assert lines[1] == f"{RED}{HEADING}{RESET}"
    assert lines[2] == f"{RED}  CD1 track 2  unverified{RESET}"


def test_a_release_whose_discs_differ_reports_each_one(
    connection: sqlite3.Connection, plain: None
) -> None:
    seed(connection, (True, ["verified", "self-verified"]), (False, ["self-verified"] * 2))

    block = release_block(
        connection,
        RELEASE,
        release([("Blue", "One"), ("Green", "Two")], [("Red", "A"), ("Red", "B")]),
    )

    # The known disc's unmatched track is named; the unknown disc contributes only its fact, and
    # the suggestion names the one disc that re-ripping could help.
    assert block.splitlines() == [
        "AccurateRip does not know CD2; all 2 tracks were self-verified by two passes.",
        HEADING,
        "  CD1 track 2  Green - Two  self-verified",
        SELF_VERIFIED_ADVICE,
        f"Consider cleaning the disc and re-ripping with `spindle rip {RELEASE} --disc 1 --force`.",
    ]


# How a track is named


def test_the_album_artist_is_not_repeated_on_every_line(
    connection: sqlite3.Connection, plain: None
) -> None:
    seed(connection, (True, ["self-verified", "self-verified"]))
    reviewed = release(
        [("Godspeed You! Black Emperor", "Sleep"), ("Efrim Menuck", "Blaise Bailey")],
        album_artist="Godspeed You! Black Emperor",
    )

    block = release_block(connection, RELEASE, reviewed)

    assert block.splitlines()[1:3] == [
        "  CD1 track 1  Sleep                         self-verified",
        "  CD1 track 2  Efrim Menuck - Blaise Bailey  self-verified",
    ]


def test_a_track_without_a_title_gets_its_number_alone(
    connection: sqlite3.Connection, plain: None
) -> None:
    seed(connection, (True, ["self-verified"]))
    assert release_block(connection, RELEASE, None).splitlines()[1] == (
        "  CD1 track 1  self-verified"
    )


def test_only_the_known_titles_are_shown(connection: sqlite3.Connection, plain: None) -> None:
    seed(connection, (True, ["self-verified", "self-verified"]))
    # The review lists one track; the second was ripped but is not in it.
    block = release_block(connection, RELEASE, release([("Williams & Lee", "E.I.O.")]))
    assert block.splitlines()[1:3] == [
        "  CD1 track 1  Williams & Lee - E.I.O.  self-verified",
        "  CD1 track 2                           self-verified",
    ]


# Colour


def test_a_self_verified_track_is_yellow(connection: sqlite3.Connection) -> None:
    seed(connection, (True, ["self-verified"]))
    lines = release_block(connection, RELEASE, None).splitlines()
    assert lines[0] == f"{YELLOW}{HEADING}{RESET}"
    assert lines[1] == f"{YELLOW}  CD1 track 1  self-verified{RESET}"


def test_an_unverified_track_makes_the_heading_red(connection: sqlite3.Connection) -> None:
    seed(connection, (True, ["self-verified", "unverified"]))
    lines = release_block(connection, RELEASE, None).splitlines()
    assert lines[0] == f"{RED}{HEADING}{RESET}"
    assert lines[1].startswith(YELLOW)  # the self-verified track stays yellow
    assert lines[2].startswith(RED)


def test_no_color_leaves_no_escape_codes(
    connection: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    seed(connection, (True, ["self-verified", "unverified"]))
    assert "\x1b" not in release_block(connection, RELEASE, None)


@pytest.mark.parametrize("value", ["", None])
def test_an_empty_no_color_still_colours(
    connection: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv("NO_COLOR", raising=False)
    else:
        monkeypatch.setenv("NO_COLOR", value)
    seed(connection, (True, ["self-verified"]))
    assert YELLOW in release_block(connection, RELEASE, None)


def test_a_verified_result_is_never_styled() -> None:
    assert style("verified: 3", db.TrackResult.VERIFIED) == "verified: 3"
