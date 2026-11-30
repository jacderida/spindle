import shutil
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import MakeFlac
from typer.testing import CliRunner

from spindle import db
from spindle.cli import app
from spindle.rebuild import rebuild

TAGGED = "Warp Records/[WARP CD 30] Aphex Twin - ...I Care Because You Do (1995)"
PLAIN = "Trunk Records/[PD217] Various - Dr. No (2013)"
EMPTY = "Not On Label/[none] Artist - Empty (Unknown)"


@pytest.fixture
def archive(tmp_path: Path, make_flac: MakeFlac) -> Path:
    root = tmp_path / "archive"
    make_flac(
        root / TAGGED / "01 - Acrid.flac",
        DISCOGS_RELEASE_ID="42",
        DESCRIPTION="Warp Records (WARP CD 30)",
        ALBUMARTIST="Aphex Twin",
        ALBUM="...I Care Because You Do",
        DATE="1994",
    )
    make_flac(root / PLAIN / "01 - James Bond Theme.flac")
    (root / EMPTY).mkdir(parents=True)
    return root


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = db.connect(tmp_path / "spindle.db")
    yield connection
    connection.close()


def row(connection: sqlite3.Connection, path: str) -> db.ReleaseRow:
    found = db.get_release_by_path(connection, path)
    assert found is not None
    return found


def test_rebuild_records_every_directory(connection: sqlite3.Connection, archive: Path) -> None:
    report = rebuild(connection, archive)
    assert (report.present, report.placeholder, report.with_id, report.without_id) == (2, 1, 1, 2)
    assert report.warnings == []

    tagged = row(connection, TAGGED)
    assert tagged.discogs_id == 42
    assert tagged.match_method is db.MatchMethod.TAGS
    assert (tagged.label, tagged.catno) == ("Warp Records", "WARP CD 30")
    assert (tagged.album_artist, tagged.title) == ("Aphex Twin", "...I Care Because You Do")
    assert tagged.year == 1995  # the pressing year, not DATE
    assert tagged.origin is db.Origin.UNKNOWN

    plain = row(connection, PLAIN)
    assert plain.discogs_id is None
    assert plain.match_method is None
    assert (plain.label, plain.catno, plain.title) == ("Trunk Records", "PD217", "Dr. No")

    empty = row(connection, EMPTY)
    assert empty.state is db.State.PLACEHOLDER
    assert (empty.catno, empty.year) == ("", None)


def test_second_run_changes_nothing(connection: sqlite3.Connection, archive: Path) -> None:
    first = rebuild(connection, archive)
    rows = db.list_releases(connection)
    changes = connection.total_changes
    assert rebuild(connection, archive) == first
    assert db.list_releases(connection) == rows
    assert connection.total_changes == changes


def test_keeps_what_other_commands_recorded(connection: sqlite3.Connection, archive: Path) -> None:
    rebuild(connection, archive)
    for path, discogs_id in [(TAGGED, 42), (PLAIN, 7), (EMPTY, 8)]:
        db.upsert_release(
            connection,
            replace(
                row(connection, path),
                discogs_id=discogs_id,
                master_id=discogs_id + 100,
                label="Discogs Label",
                title="Discogs: Title",
                origin=db.Origin.CD,
                match_method=db.MatchMethod.MANUAL,
                match_explanation="chosen by hand",
                review_toml="x = 1",
            ),
        )
    disc = db.upsert_disc(
        connection, db.DiscRow(release_id=row(connection, TAGGED).id, number=1, rip_log="log")
    )
    track = db.upsert_track(connection, db.TrackRow(disc_id=disc.id, number=1))

    rebuild(connection, archive)

    for path, discogs_id in [(TAGGED, 42), (PLAIN, 7), (EMPTY, 8)]:
        kept = row(connection, path)
        assert kept.discogs_id == discogs_id
        assert kept.master_id == discogs_id + 100
        assert kept.origin is db.Origin.CD
        assert kept.match_method is db.MatchMethod.MANUAL
        assert kept.match_explanation == "chosen by hand"
        assert kept.review_toml == "x = 1"
    # Tags win over the database; without a tag the stored value beats the directory name.
    assert row(connection, TAGGED).title == "...I Care Because You Do"
    assert row(connection, PLAIN).title == "Discogs: Title"
    assert row(connection, EMPTY).label == "Discogs Label"
    assert db.list_discs(connection, disc.release_id) == [disc]
    assert db.list_tracks(connection, disc.id) == [track]


def test_state_follows_the_files(
    connection: sqlite3.Connection, archive: Path, make_flac: MakeFlac
) -> None:
    rebuild(connection, archive)
    make_flac(archive / EMPTY / "01 - New.flac")
    rebuild(connection, archive)
    assert row(connection, EMPTY).state is db.State.PRESENT


def test_changed_id_tag_wins(
    connection: sqlite3.Connection, archive: Path, make_flac: MakeFlac
) -> None:
    rebuild(connection, archive)
    db.upsert_release(connection, replace(row(connection, TAGGED), master_id=5))
    make_flac(archive / TAGGED / "01 - Acrid.flac", DISCOGS_RELEASE_ID="43")
    rebuild(connection, archive)
    assert row(connection, TAGGED).discogs_id == 43
    assert row(connection, TAGGED).master_id is None


def test_duplicate_and_invalid_ids_are_warned_about(
    connection: sqlite3.Connection, archive: Path, make_flac: MakeFlac
) -> None:
    shutil.copytree(archive / TAGGED, archive / "Warp Records" / "[X] A - Copy (1995)")
    make_flac(archive / PLAIN / "01 - James Bond Theme.flac", DISCOGS_RELEASE_ID="r12")
    report = rebuild(connection, archive)
    assert (report.with_id, report.without_id) == (1, 3)
    assert len(report.warnings) == 2
    assert "not an ID" in report.warnings[0]
    assert "already belongs to" in report.warnings[1]
    assert rebuild(connection, archive) == report


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        f'archive_dir = "{tmp_path / "archive"}"\ndatabase = "{tmp_path / "spindle.db"}"\n'
    )
    monkeypatch.setenv("SPINDLE_CONFIG", str(path))
    return path


def test_command(config: Path, archive: Path) -> None:
    for _ in range(2):
        result = CliRunner().invoke(app, ["db", "rebuild"])
        assert result.exit_code == 0, result.output
        assert result.output == "present: 2\nplaceholder: 1\nwith ID: 1\nwithout ID: 2\n"


def test_command_with_no_archive_creates_nothing(config: Path, tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["db", "rebuild"])
    assert result.exit_code == 1
    assert "No archive directory" in result.output
    assert not (tmp_path / "spindle.db").exists()
