"""`spindle status`, from a small seeded database, archive and staging directory."""

from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from spindle import db
from spindle.cli import app


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "config.toml"
    config.write_text(
        f'archive_dir = "{tmp_path / "archive"}"\nstaging_dir = "{tmp_path / "staging"}"\n'
        f'database = "{tmp_path / "spindle.db"}"\n'
    )
    monkeypatch.setenv("SPINDLE_CONFIG", str(config))
    (tmp_path / "archive").mkdir()
    return tmp_path


def seed(root: Path) -> None:
    with closing(db.connect(root / "spindle.db")) as connection:

        def release(**values: object) -> db.ReleaseRow:
            return db.upsert_release(connection, db.ReleaseRow(**values))

        def disc(row: db.ReleaseRow, number: int, *results: str) -> None:
            stored = db.upsert_disc(connection, db.DiscRow(release_id=row.id, number=number))
            for track, result in enumerate(results, 1):
                db.upsert_track(
                    connection, db.TrackRow(disc_id=stored.id, number=track, result=result)
                )

        ripped = release(discogs_id=1, path="L/one", origin="cd")
        disc(ripped, 1, "verified", "verified")
        disc(ripped, 2, "verified", "self-verified")
        release(discogs_id=2, path="L/two", origin="digital")
        release(path="L/three")
        release(discogs_id=4, path="L/empty", state="placeholder")
        release(path="L/filled", state="placeholder")
        waiting = release(discogs_id=5, state="staging", origin="cd", album_artist="A", title="T")
        disc(waiting, 1, "unverified", "verified")
        for number, formats in [(1, "CD, Album"), (4, "CD"), (6, "CDr"), (7, "Vinyl, LP")]:
            db.upsert_collection_item(
                connection,
                db.CollectionRow(
                    discogs_id=number, artist="A", title=f"T{number}", formats=formats
                ),
            )
    (root / "archive" / "L" / "empty").mkdir(parents=True)
    (root / "archive" / "L" / "filled").mkdir()
    (root / "archive" / "L" / "filled" / "01.flac").write_bytes(b"flac")
    staged = root / "staging" / "5" / "CD1"
    staged.mkdir(parents=True)
    (staged / "rip.json").write_text("{}")
    (staged / "01.wav").write_bytes(b"wav")
    (root / "staging" / "8").mkdir()  # nothing ripped, so not work in progress


def status(*args: str) -> str:
    result = CliRunner().invoke(app, ["status", *args])
    assert result.exit_code == 0, result.output
    return result.output


def test_status(root: Path) -> None:
    seed(root)
    expected = f"""\
Releases by origin:
  cd: 1
  digital: 1
  unknown: 1
Discs by verification:
  verified: 1
  self-verified: 1
  unverified: 1
Rip times (median): none recorded yet
Work in progress:
  5 A - T: ripped CD1; next: encode
Empty placeholders: 1
  {root / "archive" / "L" / "empty"}
Collection CDs not yet in the archive: 2 (list them with --missing)
Releases without a Discogs ID: 2 (match them with `spindle backfill`)
"""
    assert status() == expected
    assert "  4  [none] A - T4\n  6  [none] A - T6\n" in status("--missing")


def test_a_non_zero_unconfirmed_count_is_coloured(root: Path) -> None:
    with closing(db.connect(root / "spindle.db")) as connection:
        release = db.upsert_release(connection, db.ReleaseRow(discogs_id=1, path="L/one"))
        disc = db.upsert_disc(connection, db.DiscRow(release_id=release.id, number=1))
        db.upsert_track(connection, db.TrackRow(disc_id=disc.id, number=1, result="self-verified"))

    result = CliRunner().invoke(app, ["status"], color=True)

    assert result.exit_code == 0, result.output
    assert "\x1b[33m  self-verified: 1\x1b[0m" in result.output
    # A zero count stays plain, and `verified` is never coloured at all.
    assert "  verified: 0\n" in result.output
    assert "  unverified: 0\n" in result.output
    assert "\x1b[31m" not in result.output


def test_no_color_leaves_the_counts_plain(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    seed(root)
    result = CliRunner().invoke(app, ["status"], color=True)
    assert result.exit_code == 0, result.output
    assert "\x1b" not in result.output


def timed_discs(root: Path, *discs: tuple[float, bool]) -> None:
    """Add a release with one disc per `(seconds, two_passes)`, plus one disc with no time."""
    with closing(db.connect(root / "spindle.db")) as connection:
        release = db.upsert_release(connection, db.ReleaseRow(discogs_id=99, path="L/timed"))
        for number, (seconds, two_passes) in enumerate(discs, 1):
            disc = db.upsert_disc(
                connection, db.DiscRow(release_id=release.id, number=number, seconds=seconds)
            )
            db.upsert_track(
                connection,
                db.TrackRow(
                    disc_id=disc.id,
                    number=1,
                    crc32_pass1=1,
                    crc32_pass2=2 if two_passes else None,
                ),
            )
        db.upsert_disc(connection, db.DiscRow(release_id=release.id, number=len(discs) + 1))


def rip_times(output: str) -> str:
    (line,) = [line for line in output.splitlines() if line.startswith("Rip times")]
    return line


def test_no_rip_times_recorded(root: Path) -> None:
    seed(root)  # its discs were ripped before times were recorded
    assert rip_times(status()) == "Rip times (median): none recorded yet"


def test_rip_time_medians(root: Path) -> None:
    timed_discs(
        root,
        (724.0, False),
        (600.0, False),
        (900.0, False),
        (1471.0, True),
        (1500.0, True),
    )
    # The one-pass discs are 600, 724 and 900, so the median is the middle one.
    assert rip_times(status()) == (
        "Rip times (median): one pass 12m04s over 3 discs, two passes 24m46s over 2 discs"
    )


def test_an_even_number_of_discs_takes_the_middle_two(root: Path) -> None:
    timed_discs(root, (60.0, False), (100.0, False), (140.0, False), (200.0, False))
    assert rip_times(status()) == "Rip times (median): one pass 2m00s over 4 discs"


def test_one_timed_disc(root: Path) -> None:
    timed_discs(root, (90.0, True))
    assert rip_times(status()) == "Rip times (median): two passes 1m30s over 1 disc"


def test_reading_does_not_create_the_database(root: Path) -> None:
    assert "Work in progress:\n  none" in status()
    assert not (root / "spindle.db").exists()
    assert not (root / "staging").exists()
