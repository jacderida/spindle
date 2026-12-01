"""The block that names the tracks AccurateRip could not confirm, and its colours."""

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


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(db.connect(tmp_path / "spindle.db")) as connection:
        yield connection


@pytest.fixture
def plain(monkeypatch: pytest.MonkeyPatch) -> None:
    """NO_COLOR, so that a test can read the layout with no escape codes in the way."""
    monkeypatch.setenv("NO_COLOR", "1")


def seed(connection: sqlite3.Connection, *discs: list[str]) -> None:
    """Record a release whose discs hold the given results, one list of results per disc."""
    row = db.upsert_release(connection, db.ReleaseRow(discogs_id=RELEASE, origin="cd"))
    for number, results in enumerate(discs, 1):
        disc = db.upsert_disc(connection, db.DiscRow(release_id=row.id, number=number))
        for track, result in enumerate(results, 1):
            db.upsert_track(connection, db.TrackRow(disc_id=disc.id, number=track, result=result))


def release(*discs: list[tuple[str, str]]) -> Release:
    """A reviewed release whose tracks are `(artist, title)`, one list per disc."""
    return Release(
        discogs_id=RELEASE,
        album_artist="Various",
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


def test_every_disc_of_the_release_is_listed(connection: sqlite3.Connection, plain: None) -> None:
    seed(connection, ["verified", "self-verified"], ["verified"], ["unverified", "verified"])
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
        "A self-verified track read the same way twice, but no AccurateRip entry agrees.",
        "An unverified track never read the same way twice at all.",
        f"Consider cleaning the disc and re-ripping with `spindle rip {RELEASE} --disc 1 --force`.",
    ]


def test_nothing_is_said_when_every_track_is_verified(connection: sqlite3.Connection) -> None:
    seed(connection, ["verified", "verified"], ["verified"])
    assert release_block(connection, RELEASE, release([("A", "B"), ("A", "C")], [("A", "D")])) == ""


def test_an_unknown_release_says_nothing(connection: sqlite3.Connection) -> None:
    assert release_block(connection, RELEASE, None) == ""


def test_a_track_without_a_title_gets_its_number_alone(
    connection: sqlite3.Connection, plain: None
) -> None:
    seed(connection, ["self-verified"])
    assert release_block(connection, RELEASE, None).splitlines()[1] == (
        "  CD1 track 1  self-verified"
    )


def test_only_the_known_titles_are_shown(connection: sqlite3.Connection, plain: None) -> None:
    seed(connection, ["self-verified", "self-verified"])
    # The review lists one track; the second was ripped but is not in it.
    block = release_block(connection, RELEASE, release([("Williams & Lee", "E.I.O.")]))
    assert block.splitlines()[1:3] == [
        "  CD1 track 1  Williams & Lee - E.I.O.  self-verified",
        "  CD1 track 2                           self-verified",
    ]


def test_a_self_verified_track_is_yellow(connection: sqlite3.Connection) -> None:
    seed(connection, ["self-verified"])
    lines = release_block(connection, RELEASE, None).splitlines()
    assert lines[0] == f"{YELLOW}{HEADING}{RESET}"
    assert lines[1] == f"{YELLOW}  CD1 track 1  self-verified{RESET}"


def test_an_unverified_track_makes_the_heading_red(connection: sqlite3.Connection) -> None:
    seed(connection, ["self-verified", "unverified"])
    lines = release_block(connection, RELEASE, None).splitlines()
    assert lines[0] == f"{RED}{HEADING}{RESET}"
    assert lines[1].startswith(YELLOW)  # the self-verified track stays yellow
    assert lines[2].startswith(RED)


def test_no_color_leaves_no_escape_codes(
    connection: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    seed(connection, ["self-verified", "unverified"])
    assert "\x1b" not in release_block(connection, RELEASE, None)


@pytest.mark.parametrize("value", ["", None])
def test_an_empty_no_color_still_colours(
    connection: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv("NO_COLOR", raising=False)
    else:
        monkeypatch.setenv("NO_COLOR", value)
    seed(connection, ["self-verified"])
    assert YELLOW in release_block(connection, RELEASE, None)


def test_a_verified_result_is_never_styled() -> None:
    assert style("verified: 3", db.TrackResult.VERIFIED) == "verified: 3"
