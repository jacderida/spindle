"""`spindle import`, on tiny FLACs tagged in a temporary staging directory."""

import errno
import os
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing
from pathlib import Path

import pytest
from conftest import MakeFlac

from spindle import db, importer
from spindle.config import Config
from spindle.discogs import DiscogsError
from spindle.grading import GradingError, PendingGrades, UnclearCopy
from spindle.importer import ImportFailed, finish_collection, import_release
from spindle.model import Disc, Release, Track
from spindle.staging import StagingError
from spindle.tag import tag_release

RELEASE = 12345
JPEG = b"\xff\xd8\xff\xe0 not really a picture"
TARGET = "Label/[CAT 1] Artist - Title (2000)"
# A placeholder as an older, title-casing tool left it: the same release, a name the naming rules
# would no longer produce.
OLD = "Label/[CAT 1] Artist - Title Ep   (2000)"


def release(*track_counts: int, **changes: object) -> Release:
    values = {
        "discogs_id": RELEASE,
        "master_id": 50,
        "label": "Label",
        "catno": "CAT 1",
        "album_artist": "Artist",
        "title": "Title",
        "year": 2000,
        "cover_url": "https://i.discogs.com/cover.jpg",
        "discs": [
            Disc(
                number=disc,
                tracks=[
                    Track(number=n, artist="Artist", title=f"Song {n}") for n in range(1, count + 1)
                ],
            )
            for disc, count in enumerate(track_counts or (2,), 1)
        ],
    }
    return Release(**(values | changes))


class Harness:
    def __init__(self, config: Config, connection: sqlite3.Connection, make_flac: MakeFlac):
        self.config = config
        self.connection = connection
        self.make_flac = make_flac
        self.staging = config.staging_dir / str(RELEASE)
        self.target = config.archive_dir / TARGET
        self.questions: list[str] = []
        self.answer = False
        self.added: list[int] = []
        self.new_instance: int | None = None  # what adding to the collection returns
        self.add_error: BaseException | None = None
        self.copies: list[db.CollectionInstanceRow] = []  # what a live read of the collection finds
        self.copies_error: Exception | None = None
        self.saved: list[tuple[int, int | None, dict[str, str]]] = []
        self.save_error: Exception | None = None
        self.output: list[str] = []

    def wavs(self, disc: int, count: int) -> Path:
        directory = self.staging / f"CD{disc}"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "rip.json").write_text("{}")
        for number in range(1, count + 1):
            (directory / f"{number:02}.wav").write_bytes(b"wav")
        return directory

    def stage(self, metadata: Release | None = None) -> None:
        """Stage and tag a release as `rip`, `encode` and `tag` leave it."""
        metadata = metadata or release()
        for disc in metadata.discs:
            directory = self.wavs(disc.number, len(disc.tracks))
            for track in disc.tracks:
                self.make_flac(directory / f"{track.number:02}.flac")
        tag_release(
            self.config,
            self.connection,
            RELEASE,
            fetch=lambda number: metadata,
            download=lambda url: JPEG,
            editor=lambda path: pytest.fail("the editor was opened"),
            ask=lambda prompt: "a",
            echo=lambda line: None,
        )

    def confirm(self, question: str) -> bool:
        self.questions.append(question)
        return self.answer

    def add_to_collection(self, release_id: int) -> int | None:
        if self.add_error is not None:
            raise self.add_error
        self.added.append(release_id)
        return self.new_instance

    def collection_copies(self, release_id: int) -> list[db.CollectionInstanceRow]:
        if self.copies_error is not None:
            raise self.copies_error
        return self.copies

    def finish(self) -> bool:
        """`add --resume` on the release, once it is imported."""
        return finish_collection(
            self.connection,
            RELEASE,
            add_to_collection=self.add_to_collection,
            collection_copies=self.collection_copies,
            save_grades=self.save_grades,
            echo=self.output.append,
        )

    def owed(self) -> db.PendingCollectionRow | None:
        return db.get_pending_collection(self.connection, RELEASE)

    def save_grades(
        self, release_id: int, instance_id: int | None, changes: Mapping[str, str]
    ) -> None:
        if self.save_error is not None:
            raise self.save_error
        self.saved.append((release_id, instance_id, dict(changes)))

    def run(self, **options: object) -> Path:
        return import_release(
            self.config,
            self.connection,
            RELEASE,
            add_to_collection=self.add_to_collection,
            save_grades=self.save_grades,
            confirm=self.confirm,
            echo=self.output.append,
            **options,
        )

    def archived(self) -> list[str]:
        root = self.config.archive_dir
        return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())

    def row(self) -> db.ReleaseRow:
        return db.get_release_by_discogs_id(self.connection, RELEASE)

    def placeholder(self, path: str) -> Path:
        """An empty release directory with the release's own row, as the backfill leaves one."""
        directory = self.config.archive_dir / path
        directory.mkdir(parents=True)
        db.upsert_release(
            self.connection,
            db.ReleaseRow(discogs_id=RELEASE, path=path, state=db.State.PLACEHOLDER),
        )
        return directory

    def said(self, text: str) -> bool:
        return any(text in line for line in self.output)


@pytest.fixture
def harness(tmp_path: Path, make_flac: MakeFlac) -> Iterator[Harness]:
    config = Config(
        path=tmp_path / "config.toml",
        archive_dir=tmp_path / "archive",
        staging_dir=tmp_path / "staging",
        database=tmp_path / "spindle.db",
    )
    config.archive_dir.mkdir()
    with closing(db.connect(config.database)) as connection:
        yield Harness(config, connection, make_flac)


def mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def test_single_disc(harness: Harness) -> None:
    harness.stage()
    assert harness.run() == harness.target
    assert harness.archived() == [
        f"{TARGET}/01 - Song 1.flac",
        f"{TARGET}/02 - Song 2.flac",
        f"{TARGET}/cover.jpg",
    ]
    assert all(mode(harness.config.archive_dir / name) == 0o644 for name in harness.archived())
    assert mode(harness.target) == mode(harness.target.parent) == 0o755
    assert list(harness.config.staging_dir.iterdir()) == []
    row = harness.row()
    assert (row.path, row.origin, row.state, row.match_method) == (TARGET, "cd", "present", "rip")
    assert (row.master_id, row.label, row.catno, row.year) == (50, "Label", "CAT 1", 2000)


def test_two_discs(harness: Harness) -> None:
    harness.stage(release(2, 1))
    harness.run()
    assert harness.archived() == [
        f"{TARGET}/CD1/01 - Song 1.flac",
        f"{TARGET}/CD1/02 - Song 2.flac",
        f"{TARGET}/CD2/01 - Song 1.flac",
        f"{TARGET}/cover.jpg",
    ]
    assert mode(harness.target / "CD2") == 0o755
    assert not harness.staging.exists()


def test_fills_a_placeholder_replacing_an_unmatched_row(harness: Harness) -> None:
    harness.target.mkdir(parents=True)
    harness.target.chmod(0o775)
    db.upsert_release(harness.connection, db.ReleaseRow(path=TARGET, state=db.State.PLACEHOLDER))
    harness.stage()
    harness.run()
    assert len(harness.archived()) == 3
    assert mode(harness.target) == 0o755
    assert [row.discogs_id for row in db.list_releases(harness.connection)] == [RELEASE]


def test_an_existing_label_directory_with_a_trailing_dot(harness: Harness) -> None:
    label = harness.config.archive_dir / "diametric."
    label.mkdir()
    label.chmod(0o775)
    harness.stage(release(label="diametric."))
    target = harness.run()
    assert target.parent == label
    assert list(harness.config.archive_dir.iterdir()) == [label]
    assert mode(label) == 0o775  # left as it was


def test_a_differently_named_placeholder_is_renamed_and_filled(harness: Harness) -> None:
    old = harness.placeholder(OLD)
    harness.stage()
    assert harness.run() == harness.target
    assert not old.exists()
    assert harness.archived() == [
        f"{TARGET}/01 - Song 1.flac",
        f"{TARGET}/02 - Song 2.flac",
        f"{TARGET}/cover.jpg",
    ]
    assert harness.said(f"Renaming the placeholder {old} to {harness.target}")
    row = harness.row()
    assert (row.path, row.state) == (TARGET, "present")


def test_a_placeholder_with_the_computed_name_is_filled_without_a_rename(harness: Harness) -> None:
    harness.placeholder(TARGET)
    harness.stage()
    assert harness.run() == harness.target
    assert len(harness.archived()) == 3
    assert not harness.said("Renaming")
    assert harness.row().path == TARGET


def test_a_placeholder_under_another_label_moves_and_its_label_goes(harness: Harness) -> None:
    old = harness.placeholder("Old Label/[CAT 1] Artist - Title (2000)")
    harness.stage()
    harness.run()
    assert not old.parent.exists()
    assert len(harness.archived()) == 3
    assert mode(harness.target.parent) == 0o755  # the rename created it
    assert harness.row().path == TARGET


def test_a_label_directory_holding_another_release_is_kept(harness: Harness) -> None:
    old = harness.placeholder("Old Label/[CAT 1] Artist - Title (2000)")
    other = old.parent / "[CAT 2] Other - Release (2001)"
    other.mkdir()
    old.parent.chmod(0o775)
    harness.stage()
    harness.run()
    assert list(old.parent.iterdir()) == [other]
    assert mode(old.parent) == 0o775  # left as it was
    assert len(harness.archived()) == 3


def test_an_existing_target_leaves_the_placeholder_behind(harness: Harness) -> None:
    old = harness.placeholder(OLD)
    harness.target.mkdir(parents=True)
    harness.stage()
    assert harness.run() == harness.target
    assert list(old.iterdir()) == []
    assert len(harness.archived()) == 3
    assert harness.said(f"{harness.target} already exists, so the placeholder {old} is left behind")
    assert harness.row().path == TARGET


def test_a_directory_holding_a_flac_is_not_a_placeholder(harness: Harness) -> None:
    old = harness.placeholder(OLD)
    kept = harness.make_flac(old / "CD1" / "01 - Song 1.flac")
    harness.stage()
    with pytest.raises(ImportFailed, match="already in the archive at"):
        harness.run()

    harness.run(force=True)
    assert kept.is_file()
    assert not harness.said("placeholder")
    assert len(harness.archived()) == 4
    assert harness.row().path == TARGET


def test_a_failed_rename_still_imports_to_the_computed_path(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = harness.placeholder(OLD)
    harness.stage()
    rename = Path.rename

    def refuse(self: Path, target: str | Path) -> Path:
        if self == old:
            raise OSError("Permission denied")
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", refuse)
    assert harness.run() == harness.target
    assert list(old.iterdir()) == []
    assert len(harness.archived()) == 3
    assert harness.said(f"could not rename the placeholder {old}: Permission denied")
    assert harness.row().path == TARGET


def test_running_again_after_an_interruption_does_not_rename_twice(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = harness.placeholder(OLD)
    harness.stage()
    record = importer._record

    def fail(*args: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(importer, "_record", fail)
    with pytest.raises(sqlite3.OperationalError):
        harness.run()
    assert not old.exists()
    assert harness.row().path == OLD  # the row still names the directory that has moved

    monkeypatch.setattr(importer, "_record", record)
    harness.output.clear()
    harness.run()
    assert not harness.said("Renaming") and not harness.said("left behind")
    assert len(harness.archived()) == 3
    assert not harness.staging.exists()
    assert harness.row().path == TARGET


def test_refuses_when_flacs_exist(harness: Harness) -> None:
    harness.stage()
    other = harness.target / "01 - Old.flac"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"old")
    with pytest.raises(ImportFailed, match="already holds FLAC files"):
        harness.run()
    assert harness.archived() == [f"{TARGET}/01 - Old.flac"]
    assert (harness.staging / "CD1" / "01 - Song 1.flac").is_file()
    assert harness.row().path is None

    harness.run(force=True)
    assert other.read_bytes() == b"old"
    assert len(harness.archived()) == 4


def test_refuses_a_second_copy_elsewhere(harness: Harness) -> None:
    harness.stage()
    harness.run()
    db.save_review(harness.connection, harness.row(), release(title="Renamed").to_toml())
    harness.stage(release(title="Renamed"))
    with pytest.raises(ImportFailed, match="already in the archive at"):
        harness.run()


def test_database_failure_keeps_staging_and_can_be_run_again(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.stage()
    upsert = db.upsert_release

    def fail(connection: sqlite3.Connection, row: db.ReleaseRow) -> db.ReleaseRow:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "upsert_release", fail)
    with pytest.raises(sqlite3.OperationalError):
        harness.run()
    assert (harness.staging / "CD1" / "01.wav").is_file()
    assert harness.questions == []

    monkeypatch.setattr(db, "upsert_release", upsert)
    harness.run()
    assert not harness.staging.exists()
    assert harness.row().path == TARGET


def test_interrupted_move_can_be_run_again(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.stage()
    move = importer._move

    def fail_on_second(source: Path, destination: Path) -> None:
        if source.name.startswith("02"):
            raise OSError("disk fell off")
        move(source, destination)

    monkeypatch.setattr(importer, "_move", fail_on_second)
    with pytest.raises(OSError):
        harness.run()
    monkeypatch.setattr(importer, "_move", move)
    harness.run()
    assert len(harness.archived()) == 3
    assert not harness.staging.exists()


def test_resuming_does_not_overwrite_someone_elses_files(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.stage()

    def fail(source: Path, destination: Path) -> None:
        raise OSError("disk fell off")

    monkeypatch.setattr(importer, "_move", fail)
    with pytest.raises(OSError):
        harness.run()
    other = harness.target / "01 - Song 1.flac"
    other.write_bytes(b"another pressing")
    with pytest.raises(ImportFailed, match="already holds FLAC files"):
        harness.run()
    assert other.read_bytes() == b"another pressing"


def test_a_disc_ripped_again_is_not_taken_for_imported(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.stage()

    def fail(*args: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(importer, "_record", fail)
    with pytest.raises(sqlite3.OperationalError):
        harness.run()
    later = (harness.staging / importer.IMPORT_MARKER).stat().st_mtime_ns + 1_000_000_000
    wav = harness.staging / "CD1" / "01.wav"
    os.utime(wav, ns=(later, later))
    with pytest.raises(ImportFailed, match="not tagged"):
        harness.run()
    assert wav.is_file()


def test_copies_across_filesystems(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    harness.stage()
    rename = Path.replace

    def replace_within_one(self: Path, target: Path) -> Path:
        if self.is_relative_to(harness.staging):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return rename(self, target)

    monkeypatch.setattr(Path, "replace", replace_within_one)
    harness.run()
    assert len(harness.archived()) == 3
    assert not harness.staging.exists()


def test_requires_every_disc(harness: Harness) -> None:
    harness.stage()
    two = release(2, 1)
    db.save_review(harness.connection, harness.row(), two.to_toml())
    with pytest.raises(ImportFailed, match="CD2 is not ripped"):
        harness.run()


def test_refuses_a_disc_the_release_does_not_list(harness: Harness) -> None:
    harness.stage()
    harness.wavs(2, 1)
    with pytest.raises(ImportFailed, match="does not list"):
        harness.run()
    assert (harness.staging / "CD2" / "01.wav").is_file()


def test_requires_tags_that_match_the_review(harness: Harness) -> None:
    harness.stage()
    db.save_review(harness.connection, harness.row(), release(year=1999).to_toml())
    with pytest.raises(ImportFailed, match="spindle tag"):
        harness.run()
    assert harness.archived() == []


def test_requires_an_accepted_review_and_staging(harness: Harness) -> None:
    with pytest.raises(ImportFailed, match="No accepted review"):
        harness.run()
    harness.stage()
    harness.run()
    with pytest.raises(StagingError, match="Nothing is staged"):
        harness.run()


@pytest.mark.parametrize(
    ("options", "answer", "asked", "added"),
    [
        ({}, False, 1, []),
        ({}, True, 1, [RELEASE]),
        ({"yes": True}, True, 0, []),
        ({"collection_answer": True}, False, 0, [RELEASE]),
        ({"collection_answer": False}, True, 0, []),
    ],
)
def test_collection_question(
    harness: Harness, options: dict, answer: bool, asked: int, added: list[int]
) -> None:
    harness.stage()
    harness.answer = answer
    harness.run(**options)
    assert (len(harness.questions), harness.added) == (asked, added)


def test_a_release_in_the_collection_is_not_asked_about(harness: Harness) -> None:
    harness.stage()
    db.upsert_collection_item(harness.connection, db.CollectionRow(discogs_id=RELEASE))
    harness.run(collection_answer=True)
    assert (harness.questions, harness.added) == ([], [])


def test_failing_to_add_to_the_collection_is_a_warning(harness: Harness) -> None:
    harness.stage()

    def refuse(release_id: int) -> None:
        raise DiscogsError("Discogs returned 500")

    import_release(
        harness.config,
        harness.connection,
        RELEASE,
        add_to_collection=refuse,
        save_grades=harness.save_grades,
        confirm=lambda question: True,
        echo=harness.output.append,
    )
    assert harness.row().path == TARGET
    assert any("could not add" in line for line in harness.output)


def test_a_row_with_rip_results_keeps_them(harness: Harness) -> None:
    other = db.upsert_release(harness.connection, db.ReleaseRow(discogs_id=7, path=TARGET))
    db.upsert_disc(harness.connection, db.DiscRow(release_id=other.id, number=1))
    harness.target.mkdir(parents=True)
    harness.stage(release())
    harness.run()
    kept = db.get_release_by_discogs_id(harness.connection, 7)
    assert (kept.path, kept.state) == (None, "staging")
    assert harness.row().path == TARGET


MEDIA = {"media_condition": "Very Good Plus (VG+)"}


@pytest.mark.parametrize("options", [{}, {"yes": True}])
def test_stored_grades_are_saved_to_the_copy_named(harness: Harness, options: dict) -> None:
    harness.stage()
    db.upsert_collection_item(harness.connection, db.CollectionRow(discogs_id=RELEASE))
    harness.run(grades=PendingGrades(7, MEDIA), **options)
    assert harness.saved == [(RELEASE, 7, MEDIA)]
    assert harness.output[-1] == "Grades saved to your Discogs collection."


def test_grades_for_the_new_copy_go_to_the_instance_just_added(harness: Harness) -> None:
    harness.stage()
    harness.new_instance = 555
    harness.run(collection_answer=True, grades=PendingGrades(None, MEDIA))
    assert harness.added == [RELEASE]
    assert harness.saved == [(RELEASE, 555, MEDIA)]


@pytest.mark.parametrize("answer", [True, False])
def test_grades_for_the_new_copy_without_a_new_instance_go_to_the_only_copy(
    harness: Harness, answer: bool
) -> None:
    # Either the add was declined, or Discogs did not say which instance it made. The saver then
    # grades the only copy, if there is exactly one.
    harness.stage()
    harness.run(collection_answer=answer, grades=PendingGrades(None, MEDIA))
    assert harness.saved == [(RELEASE, None, MEDIA)]


def test_an_unclear_copy_is_a_warning(harness: Harness) -> None:
    harness.stage()
    harness.save_error = UnclearCopy("two copies")
    target = harness.run(collection_answer=False, grades=PendingGrades(None, MEDIA))
    assert target == harness.target
    assert harness.output[-1] == (
        "Warning: the grades were not saved, because it is not clear which copy in your Discogs "
        f"collection to grade. Run: spindle grade {RELEASE}"
    )


@pytest.mark.parametrize(
    "error",
    [
        DiscogsError("Discogs returned 500 for api.discogs.com/somewhere."),
        GradingError("Copy 7 of release 12345 is not in your Discogs collection."),
    ],
)
def test_failing_to_save_the_grades_is_a_warning(harness: Harness, error: Exception) -> None:
    harness.stage()
    harness.save_error = error
    target = harness.run(collection_answer=False, grades=PendingGrades(7, MEDIA))
    assert target == harness.target
    assert harness.row().path == TARGET
    assert not harness.staging.exists()
    message = str(error).rstrip(".")
    assert harness.output[-1] == (
        f"Warning: could not save the grades to Discogs: {message}. Run: spindle grade {RELEASE}"
    )


@pytest.mark.parametrize("grades", [None, PendingGrades(7, {}), PendingGrades(None, {})])
def test_nothing_is_saved_without_changes(harness: Harness, grades: PendingGrades | None) -> None:
    harness.stage()
    harness.run(collection_answer=False, grades=grades)
    assert harness.saved == []
    assert not harness.said("Grades")


@pytest.mark.parametrize(
    "error", [sqlite3.OperationalError("database is locked"), db.DatabaseError("no database")]
)
def test_failing_to_cache_the_saved_grades_is_a_warning(harness: Harness, error: Exception) -> None:
    harness.stage()
    harness.save_error = error
    target = harness.run(collection_answer=False, grades=PendingGrades(7, MEDIA))
    assert target == harness.target
    assert harness.row().path == TARGET
    assert harness.output[-1] == (
        "Warning: the grades were saved to your Discogs collection, but the local cache could not "
        f"be updated: {error}. Run: spindle collection sync"
    )


class Interrupted(BaseException):
    """The process stopping, as Ctrl-C or a power cut would stop it."""


def interrupted_import(harness: Harness, **options: object) -> None:
    with pytest.raises(Interrupted):
        harness.run(**options)
    # The release is imported and staging, with `add.json`, has gone.
    assert not harness.staging.exists()
    assert harness.row().path == TARGET
    harness.add_error = harness.save_error = None


@pytest.mark.parametrize(
    ("grades", "new_instance", "kept"),
    [(PendingGrades(7, MEDIA), None, 7), (PendingGrades(None, MEDIA), 555, 555)],
)
def test_grades_survive_an_interruption_in_the_grade_write(
    harness: Harness, grades: PendingGrades, new_instance: int | None, kept: int
) -> None:
    harness.stage()
    harness.new_instance = new_instance
    harness.save_error = Interrupted()
    interrupted_import(harness, collection_answer=True, grades=grades)
    added = list(harness.added)

    assert harness.finish()
    assert harness.added == added  # not added a second time
    assert harness.saved == [(RELEASE, kept, MEDIA)]
    assert harness.output[-1] == "Grades saved to your Discogs collection."
    assert harness.owed() is None


@pytest.mark.parametrize("grades", [PendingGrades(None, MEDIA), None])
def test_an_add_interrupted_before_discogs_has_it_is_made_on_resume(
    harness: Harness, grades: PendingGrades | None
) -> None:
    harness.stage()
    harness.add_error = Interrupted()
    interrupted_import(harness, collection_answer=True, grades=grades)
    assert harness.owed().add_to_collection

    harness.new_instance = 555
    assert harness.finish()
    assert harness.added == [RELEASE]
    assert harness.saved == ([(RELEASE, 555, MEDIA)] if grades else [])
    assert "Added to your Discogs collection." in harness.output
    assert harness.owed() is None


def test_an_add_that_reached_discogs_is_not_made_again(harness: Harness) -> None:
    harness.stage()
    harness.add_error = Interrupted()
    interrupted_import(harness, collection_answer=True, grades=PendingGrades(None, MEDIA))

    # The request was in flight: Discogs made the copy, but its ID never came back.
    harness.copies = [db.CollectionInstanceRow(instance_id=555, discogs_id=RELEASE, folder_id=1)]
    assert harness.finish()
    assert harness.added == []
    assert harness.saved == [(RELEASE, None, MEDIA)]  # the only copy
    assert harness.owed() is None


def test_an_unreadable_collection_keeps_what_is_owed(harness: Harness) -> None:
    harness.stage()
    harness.add_error = Interrupted()
    interrupted_import(harness, collection_answer=True, grades=PendingGrades(None, MEDIA))

    harness.copies_error = DiscogsError("Discogs returned 500.")
    assert harness.finish()
    assert (harness.added, harness.saved) == ([], [])
    assert f"Run: spindle add --id {RELEASE} --resume" in harness.output[-1]
    assert harness.owed() is not None

    harness.copies_error = None
    harness.new_instance = 555
    assert harness.finish()
    assert harness.saved == [(RELEASE, 555, MEDIA)]
    assert harness.owed() is None


@pytest.mark.parametrize("error", [None, DiscogsError("Discogs returned 500.")])
@pytest.mark.parametrize("grades", [PendingGrades(None, MEDIA), None])
def test_nothing_is_owed_once_done_or_reported(
    harness: Harness, error: Exception | None, grades: PendingGrades | None
) -> None:
    harness.stage()
    harness.add_error = harness.save_error = error
    harness.run(collection_answer=True, grades=grades)
    assert harness.owed() is None
    assert not harness.finish()


def test_an_answer_asked_at_import_is_not_kept(harness: Harness) -> None:
    harness.stage()
    harness.answer = True
    harness.add_error = Interrupted()
    interrupted_import(harness)
    assert harness.owed() is None


def test_an_add_never_sent_is_made_even_when_a_copy_is_there(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The cache missed copy 7, which was graded. Interrupted before the add was sent, the resume
    # makes it, as the import would have, without reading the collection.
    harness.stage()

    def stop(*args: object) -> None:
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(importer, "_start_add", stop)
        interrupted_import(harness, collection_answer=True, grades=PendingGrades(7, MEDIA))
    assert not harness.owed().add_started

    harness.copies = [db.CollectionInstanceRow(instance_id=7, discogs_id=RELEASE, folder_id=1)]
    harness.copies_error = AssertionError("the collection was read")
    harness.new_instance = 555
    assert harness.finish()
    assert harness.added == [RELEASE]
    assert harness.saved == [(RELEASE, 7, MEDIA)]
    assert harness.owed() is None


@pytest.mark.parametrize("grades", [PendingGrades(7, MEDIA), PendingGrades(7, {}), None])
def test_an_add_in_flight_beside_a_copy_already_there_is_reported(
    harness: Harness, grades: PendingGrades | None
) -> None:
    # The cache missed copy 7. The add was sent, so copy 7 may or may not be all there is.
    harness.stage()
    harness.add_error = Interrupted()
    interrupted_import(harness, collection_answer=True, grades=grades)
    assert harness.owed().add_started

    harness.copies = [db.CollectionInstanceRow(instance_id=7, discogs_id=RELEASE, folder_id=1)]
    assert harness.finish()
    assert harness.added == []
    assert any(
        "interrupted while adding the release to your Discogs collection, which now holds 1 copy"
        in line
        and "Check your collection" in line
        for line in harness.output
    )
    assert harness.saved == ([(RELEASE, 7, MEDIA)] if grades and grades.changes else [])
    assert harness.owed() is None
