"""`spindle retag`, on a fake archive with a scripted review."""

import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import MakeFlac
from mutagen.flac import FLAC, Picture

from spindle import db
from spindle.config import Config
from spindle.model import Disc, Release, Track
from spindle.normalise import release_from_json
from spindle.retag import RetagError, retag_release
from spindle.review import ReviewAborted

RELEASE = 777
OLD = "Dj Records/[DJ 1] Dj Stingray - Aqua Team (2000)"
NEW = "DJ Records/[DJ 1] DJ Stingray - Aqua Team (2000)"
JPEG = b"\xff\xd8\xff new cover"
OLD_JPEG = b"\xff\xd8\xff old cover"


def release(*titles: str, artist: str = "Dj Stingray", label: str = "Dj Records") -> Release:
    return Release(
        discogs_id=RELEASE,
        master_id=9,
        label=label,
        catno="DJ 1",
        album_artist=artist,
        title="Aqua Team",
        year=2000,
        original_year=1999,
        genres=["Electro"],
        cover_url="https://i.discogs.com/c.jpg",
        discs=[
            Disc(
                number=1,
                tracks=[
                    Track(number=n, artist=artist, title=title)
                    for n, title in enumerate(titles or ("One", "Two"), 1)
                ],
            )
        ],
    )


class Harness:
    def __init__(self, config: Config, connection: sqlite3.Connection, make_flac: MakeFlac):
        self.config = config
        self.archive = config.archive_dir
        self.connection = connection
        self.make_flac = make_flac
        self.fetched = release()
        self.answers: list[str] = ["a"]
        self.confirmations: list[bool] = [True]
        self.edits: list[Callable[[str], str]] = []
        self.output: list[str] = []
        self.questions: list[str] = []

    def editor(self, path: Path) -> None:
        path.write_text(self.edits.pop(0)(path.read_text()))

    def ask(self, prompt: str) -> str:
        self.questions.append(prompt)
        return self.answers.pop(0)

    def confirm(self, question: str) -> bool:
        self.questions.append(question)
        return self.confirmations.pop(0)

    def retag(self, path: str | Path = OLD, **options: Any) -> Path:
        options.setdefault("discogs_id", None)
        return retag_release(
            self.config,
            self.connection,
            self.archive / path,
            fetch=lambda number: self.fetched,
            download=lambda url: JPEG,
            editor=self.editor,
            ask=self.ask,
            confirm=self.confirm,
            echo=self.output.append,
            **options,
        )

    def flac(self, name: str, **tags: str) -> Path:
        return self.make_flac(self.archive / OLD / name, **tags)

    def tagged(self, *titles: str, **extra: str) -> list[Path]:
        files = []
        for n, title in enumerate(titles, 1):
            path = self.flac(
                f"{n:02} - {title}.flac",
                TITLE=title,
                TRACKNUMBER=f"{n:02}/{len(titles):02}",
                DISCNUMBER="01/01",
                DISCOGS_RELEASE_ID=str(RELEASE),
                **extra,
            )
            files.append(path)
        return files

    def names(self) -> list[str]:
        return sorted(p.relative_to(self.archive).as_posix() for p in self.archive.rglob("*"))


@pytest.fixture
def harness(tmp_path: Path, make_flac: MakeFlac) -> Iterator[Harness]:
    config = Config(
        path=tmp_path / "config.toml",
        archive_dir=tmp_path / "archive",
        staging_dir=tmp_path / "staging",
        database=tmp_path / "spindle.db",
    )
    config.archive_dir.mkdir()
    connection = db.connect(config.database)
    yield Harness(config, connection, make_flac)
    connection.close()


def add_picture(path: Path, data: bytes) -> None:
    audio = FLAC(path)
    picture = Picture()
    picture.type = 3
    picture.mime = "image/jpeg"
    picture.data = data
    audio.add_picture(picture)
    audio.save()


def fix_names(text: str) -> str:
    return text.replace("Dj Stingray", "DJ Stingray").replace("Dj Records", "DJ Records")


def test_edit_renames_files_and_directory(harness: Harness) -> None:
    files = harness.tagged("One", "Two")
    add_picture(files[0], OLD_JPEG)
    (harness.archive / OLD / "cover.jpg").write_bytes(OLD_JPEG)
    harness.fetched = release("One", "Second")
    harness.answers = ["e", "a"]
    harness.edits = [fix_names]

    target = harness.retag()

    assert target == harness.archive / NEW
    assert harness.names() == [
        "DJ Records",
        NEW,
        f"{NEW}/01 - One.flac",
        f"{NEW}/02 - Second.flac",
        f"{NEW}/cover.jpg",
    ]  # the old label directory is gone
    tags = FLAC(harness.archive / NEW / "02 - Second.flac")
    assert tags["TITLE"] == ["Second"]
    assert tags["ALBUMARTIST"] == ["DJ Stingray"]
    assert tags["DESCRIPTION"] == ["DJ Records (DJ 1)"]
    assert tags["LABEL"] == ["DJ Records"]
    # Without --cover the pictures and cover.jpg are left alone.
    assert [p.data for p in FLAC(harness.archive / NEW / "01 - One.flac").pictures] == [OLD_JPEG]
    assert (harness.archive / NEW / "cover.jpg").read_bytes() == OLD_JPEG

    shown = "\n".join(harness.output)
    assert f"  {OLD}\n    -> {NEW}" in shown
    assert f"  {NEW}/02 - Two.flac\n    -> {NEW}/02 - Second.flac" in shown

    rows = db.list_releases(harness.connection)
    assert len(rows) == 1
    assert (rows[0].path, rows[0].discogs_id) == (NEW, RELEASE)
    assert (rows[0].album_artist, rows[0].label) == ("DJ Stingray", "DJ Records")
    assert "DJ Stingray" in rows[0].review_toml


def test_a_master_year_later_than_the_pressing_year_does_not_reach_date(
    harness: Harness,
) -> None:
    """Retag takes the shared metadata path, so the rule applies to it as well."""
    harness.fetched = release_from_json(
        {
            "id": RELEASE,
            "master_id": 9,
            "title": "Aqua Team",
            "year": 2000,
            "artists": [{"name": "Dj Stingray", "anv": "", "join": ""}],
            "labels": [{"name": "Dj Records", "catno": "DJ 1"}],
            "tracklist": [
                {"position": "1", "type_": "track", "title": "One"},
                {"position": "2", "type_": "track", "title": "Two"},
            ],
        },
        2018,  # the master's year, later than the 2000 pressing
    )
    harness.tagged("One", "Two", DATE="2018")

    target = harness.retag()

    assert FLAC(target / "01 - One.flac")["DATE"] == ["2000"]
    assert "Note: the Discogs master gives 2018" in "\n".join(harness.output)


def test_id_is_put_on_the_row_by_path_before_review(harness: Harness) -> None:
    harness.flac("01 - One.flac", TITLE="One")
    harness.flac("02 - Two.flac", TITLE="Two")
    # A row from `db rebuild` or the backfill, keyed on path, without an ID.
    db.upsert_release(
        harness.connection, db.ReleaseRow(path=OLD, origin=db.Origin.DIGITAL, label="Dj Records")
    )

    harness.retag(discogs_id=RELEASE)

    rows = db.list_releases(harness.connection)
    assert len(rows) == 1, "the review made a second row"
    assert rows[0].discogs_id == RELEASE
    assert rows[0].origin is db.Origin.DIGITAL
    assert rows[0].review_accepted_at is not None
    assert rows[0].state is db.State.PRESENT


def test_asks_for_an_id_when_there_is_none(harness: Harness) -> None:
    harness.flac("01 - One.flac")
    harness.flac("02 - Two.flac")
    harness.answers = ["r777", "a"]

    harness.retag()

    row = db.get_release_by_discogs_id(harness.connection, RELEASE)
    assert row is not None and row.match_method is db.MatchMethod.MANUAL


def test_given_id_must_agree_with_the_known_one(harness: Harness) -> None:
    harness.tagged("One", "Two")
    with pytest.raises(RetagError, match="is release 777, not 5"):
        harness.retag(discogs_id=5)


def test_untagged_outliers_are_mapped_by_file_name_number(harness: Harness) -> None:
    titles = [f"Song {n}" for n in range(1, 11)]
    # Sorted, `10_` would come second; the number in the name decides.
    for n in range(1, 11):
        harness.flac(f"{n}_song_{n}.flac")
    harness.fetched = release(*titles)

    harness.retag(discogs_id=RELEASE)

    target = harness.archive / OLD
    for n in range(1, 11):
        path = target / f"{n:02} - Song {n}.flac"
        assert FLAC(path)["TRACKNUMBER"] == [f"{n:02}/10"]
    assert not list(target.glob("*_song_*"))


def test_tracks_can_swap_names(harness: Harness) -> None:
    # Each file's name belongs to the other's track, so neither can be renamed first.
    holds_two = harness.flac("01 - One.flac", TRACKNUMBER="2", DISCNUMBER="1")
    harness.flac("02 - Two.flac", TRACKNUMBER="1", DISCNUMBER="1")
    add_picture(holds_two, b"track two")

    harness.retag(discogs_id=RELEASE)

    two = FLAC(harness.archive / OLD / "02 - Two.flac")
    assert [p.data for p in two.pictures] == [b"track two"]
    assert two["TITLE"] == ["Two"]
    assert FLAC(harness.archive / OLD / "01 - One.flac")["TITLE"] == ["One"]
    assert not list((harness.archive / OLD).glob(".spindle-*"))


def test_an_emptied_disc_directory_is_removed(harness: Harness) -> None:
    harness.flac("CD1/01 - One.flac", TITLE="One")
    harness.flac("CD1/02 - Two.flac", TITLE="Two")

    harness.retag(discogs_id=RELEASE)

    assert harness.names() == [
        "Dj Records",
        OLD,
        f"{OLD}/01 - One.flac",
        f"{OLD}/02 - Two.flac",
    ]


def test_refuses_to_overwrite_an_existing_directory(harness: Harness) -> None:
    files = harness.tagged("One", "Two")
    (harness.archive / NEW).mkdir(parents=True)
    harness.answers = ["e", "a"]
    harness.edits = [fix_names]
    before = files[0].read_bytes()

    with pytest.raises(RetagError, match="already exists"):
        harness.retag()

    assert files[0].read_bytes() == before
    assert harness.confirmations == [True], "it asked to go ahead"


def test_refuses_to_overwrite_an_existing_file(harness: Harness) -> None:
    harness.tagged("One", "Two")
    # Not a FLAC, so not a track, but in the way of one.
    (harness.archive / OLD / "02 - Second.flac").mkdir()
    harness.fetched = release("One", "Second")

    with pytest.raises(RetagError, match="already exists"):
        harness.retag()


def unmatched(harness: Harness) -> list[Path]:
    """Two untagged files, and the row `db rebuild` or the backfill would leave: no ID."""
    files = [harness.flac("01 - One.flac"), harness.flac("02 - Two.flac")]
    db.upsert_release(
        harness.connection, db.ReleaseRow(path=OLD, origin=db.Origin.DIGITAL, label="Dj Records")
    )
    return files


def test_declining_changes_nothing(harness: Harness) -> None:
    files = unmatched(harness)
    harness.fetched = release("One", "Second")
    harness.confirmations = [False]
    before = [path.read_bytes() for path in files]
    rows = db.list_releases(harness.connection)

    with pytest.raises(RetagError, match="Nothing was written, including the review"):
        harness.retag(discogs_id=RELEASE)

    assert [path.read_bytes() for path in files] == before
    assert db.list_releases(harness.connection) == rows
    assert rows[0].discogs_id is None


def test_quitting_the_review_leaves_the_row_unchanged(harness: Harness) -> None:
    files = unmatched(harness)
    harness.answers = ["q"]
    before = [path.read_bytes() for path in files]
    rows = db.list_releases(harness.connection)

    with pytest.raises(ReviewAborted):
        harness.retag(discogs_id=RELEASE)

    assert [path.read_bytes() for path in files] == before
    assert db.list_releases(harness.connection) == rows


def test_declining_keeps_an_earlier_review(harness: Harness) -> None:
    harness.tagged("One", "Two")
    harness.answers = ["a"]
    harness.retag()  # accepted and written once
    rows = db.list_releases(harness.connection)
    harness.answers = ["e", "a"]
    harness.edits = [fix_names]
    harness.confirmations = [False]

    with pytest.raises(RetagError):
        harness.retag()

    # The edited review is discarded along with everything else.
    assert db.list_releases(harness.connection) == rows
    assert "DJ Stingray" not in rows[0].review_toml


def test_a_refused_overwrite_leaves_the_row_unchanged(harness: Harness) -> None:
    unmatched(harness)
    (harness.archive / OLD / "02 - Second.flac").mkdir()
    harness.fetched = release("One", "Second")
    rows = db.list_releases(harness.connection)

    with pytest.raises(RetagError, match="already exists"):
        harness.retag(discogs_id=RELEASE)

    assert db.list_releases(harness.connection) == rows


def test_ambiguous_track_numbers_stop(harness: Harness) -> None:
    for name in ("a.flac", "b.flac"):
        harness.flac(name, TRACKNUMBER="1", DISCNUMBER="1", DISCOGS_RELEASE_ID=str(RELEASE))

    with pytest.raises(RetagError, match="both a.flac and b.flac are disc 1, track 1"):
        harness.retag()


def test_cover_option_rewrites_the_cover(harness: Harness) -> None:
    files = harness.tagged("One", "Two")
    add_picture(files[0], OLD_JPEG)

    harness.retag(cover=True)

    assert [p.data for p in FLAC(files[0]).pictures] == [JPEG]
    assert (harness.archive / OLD / "cover.jpg").read_bytes() == JPEG


def test_a_placeholder_cannot_be_retagged(harness: Harness) -> None:
    (harness.archive / OLD).mkdir(parents=True)
    with pytest.raises(RetagError, match="no FLAC files"):
        harness.retag(discogs_id=RELEASE)


def test_a_path_outside_the_archive_is_refused(harness: Harness, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere" / "Label" / "Release"
    elsewhere.mkdir(parents=True)
    with pytest.raises(RetagError, match="Not a release directory"):
        harness.retag(elsewhere, discogs_id=RELEASE)
