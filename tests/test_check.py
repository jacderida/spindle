"""The duplicate check, against a temporary archive and database."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
import respx
from typer.testing import CliRunner

from spindle import db
from spindle.check import CheckError, CheckResult, Outcome, check_release
from spindle.cli import app
from spindle.discogs import BASE_URL
from spindle.model import Release

PATH = "Label/[CAT 1] Artist - Title (2000)"


def release(**changes: object) -> Release:
    values = {
        "discogs_id": 1,
        "master_id": 50,
        "label": "Label",
        "catno": "CAT 1",
        "album_artist": "Artist",
        "title": "Title",
    }
    return Release(**(values | changes))


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    path = tmp_path / "archive"
    path.mkdir()
    return path


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(db.connect(tmp_path / "spindle.db")) as connection:
        yield connection


def row(connection: sqlite3.Connection, path: str | None = PATH, **values: object) -> None:
    db.upsert_release(connection, db.ReleaseRow(path=path, **values))


def directory(archive: Path, *, flac: bool, path: str = PATH) -> Path:
    target = archive / path
    target.mkdir(parents=True)
    if flac:
        (target / "CD1").mkdir()
        (target / "CD1" / "01 - Song.flac").write_bytes(b"flac")
    return target


def test_present(connection: sqlite3.Connection, archive: Path) -> None:
    row(connection, discogs_id=1)
    target = directory(archive, flac=True)
    assert check_release(connection, archive, release()) == CheckResult(Outcome.PRESENT, (target,))


def test_placeholder(connection: sqlite3.Connection, archive: Path) -> None:
    row(connection, discogs_id=1)
    target = directory(archive, flac=False)
    result = check_release(connection, archive, release())
    assert result == CheckResult(Outcome.PLACEHOLDER, (target,))


def test_other_pressing(connection: sqlite3.Connection, archive: Path) -> None:
    row(connection, discogs_id=2, master_id=50)
    target = directory(archive, flac=True)
    result = check_release(connection, archive, release())
    assert result == CheckResult(Outcome.OTHER_PRESSING, (target,))


def test_no_master_matches_nothing(connection: sqlite3.Connection, archive: Path) -> None:
    row(connection, discogs_id=2, master_id=None)
    directory(archive, flac=True)
    result = check_release(connection, archive, release(master_id=None))
    assert result == CheckResult(Outcome.ABSENT)


@pytest.mark.parametrize("outcome_row", [{"discogs_id": 1}, {"discogs_id": 2, "master_id": 50}])
def test_vanished_directory_is_absent(
    connection: sqlite3.Connection, archive: Path, outcome_row: dict
) -> None:
    row(connection, **outcome_row)
    result = check_release(connection, archive, release())
    assert result.outcome is Outcome.ABSENT
    assert result.paths == ()
    assert "does not exist" in result.warnings[0]


def test_staging_row_is_not_in_the_archive(connection: sqlite3.Connection, archive: Path) -> None:
    row(connection, None, discogs_id=1, state=db.State.STAGING)
    assert check_release(connection, archive, release()) == CheckResult(Outcome.ABSENT)


def test_possible_match(connection: sqlite3.Connection, archive: Path) -> None:
    row(connection, label="LABEL", catno="cat1")
    target = directory(archive, flac=True)
    result = check_release(connection, archive, release())
    assert result == CheckResult(Outcome.POSSIBLE_MATCH, (target,))


def test_a_matched_row_is_not_a_possible_match(
    connection: sqlite3.Connection, archive: Path
) -> None:
    row(connection, discogs_id=2, label="Label", catno="CAT 1")
    directory(archive, flac=True)
    assert check_release(connection, archive, release()).outcome is Outcome.ABSENT


def test_unmounted_archive(connection: sqlite3.Connection, tmp_path: Path) -> None:
    with pytest.raises(CheckError, match="No archive directory"):
        check_release(connection, tmp_path / "nowhere", release())


@pytest.mark.parametrize(
    ("flac", "outcome", "code"), [(True, "present", 1), (False, "placeholder", 0)]
)
def test_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flac: bool, outcome: str, code: int
) -> None:
    archive = tmp_path / "archive"
    target = directory(archive, flac=flac)
    config = tmp_path / "config.toml"
    config.write_text(f'archive_dir = "{archive}"\ndatabase = "{tmp_path / "spindle.db"}"\n')
    with closing(db.connect(tmp_path / "spindle.db")) as connection:
        row(connection, discogs_id=1)
    monkeypatch.setenv("SPINDLE_CONFIG", str(config))
    monkeypatch.setenv("DISCOGS_TOKEN", "secret-token")
    with respx.mock:
        respx.get(f"{BASE_URL}/releases/1").respond(json={"id": 1, "title": "Title"})
        result = CliRunner().invoke(app, ["check", "1"])
    assert result.exit_code == code, result.output
    assert result.output == f"{outcome}\n{target}\n"


def test_command_failure_is_not_taken_for_present() -> None:
    result = CliRunner().invoke(app, ["check", "1"])  # the isolated config has no token
    assert result.exit_code == 2
