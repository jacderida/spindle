"""`spindle backfill`, on a fake archive with a scripted Discogs."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import respx
from conftest import MakeFlac
from mutagen.flac import FLAC, Picture
from typer.testing import CliRunner

from spindle import db
from spindle.backfill import BackfillStopped, Report, backfill
from spindle.cli import app
from spindle.discogs import BASE_URL, DiscogsError

WARP = "Warp Records/[WARP CD 30] Aphex Twin - ...I Care Because You Do (1995)"
NONE = "Not On Label/[none] Some Artist - Home Tape (Unknown)"
PLACEHOLDER = "Submerge/[SVE-8] Drexciya - The Quest (1997)"
SPACED = "Warp Records/[WARPCD  79] Boards Of Canada - Music Has The Right To Children (1998)"
# A record whose digital reissue was pressed long after the original the directory is named from.
ACID = "Acid Planet/[ACID PLANET 1] Unit Moebius - Acid Planet 1 (1994)"
ACID_TRACKS = ("Acid Planet", "Dreckige Hure", "Rampenfest")

Json = dict[str, Any]


def release_json(
    release_id: int,
    *,
    formats: tuple[str, ...] = ("CD",),
    label: str = "Warp Records",
    catno: str = "WARP CD 30",
    artist: str = "Aphex Twin",
    title: str = "...I Care Because You Do",
    year: int = 1995,
    tracks: tuple[str, ...] = ("Acrid Avid Jam Shred", "The Waxen Pith"),
    master_id: int = 5,
) -> Json:
    return {
        "id": release_id,
        "master_id": master_id,
        "title": title,
        "year": year,
        "country": "UK",
        "artists": [{"name": artist, "anv": "", "join": ""}],
        "labels": [{"name": label, "catno": catno}],
        "formats": [{"name": name, "qty": "1"} for name in formats],
        "tracklist": [
            {"position": str(n), "type_": "track", "title": t} for n, t in enumerate(tracks, 1)
        ],
    }


def search_item(data: Json) -> Json:
    """The search result Discogs gives for a release."""
    return {
        "id": data["id"],
        "title": f"{data['artists'][0]['name']} - {data['title']}",
        "label": [label["name"] for label in data["labels"]],
        "catno": data["labels"][0]["catno"],
        "year": str(data["year"]),
        "country": data["country"],
        "master_id": data["master_id"],
        "formats": data["formats"],
    }


class FakeDiscogs:
    def __init__(self) -> None:
        self.releases: dict[int, Json] = {}
        self.master_years: dict[int, int] = {}
        self.searches: dict[tuple[tuple[str, str], ...], list[int]] = {}
        self.calls: list[str] = []

    def add(self, data: Json, **search: str) -> None:
        self.releases[data["id"]] = data
        key = tuple(sorted(search.items()))
        self.searches.setdefault(key, []).append(data["id"])

    def search(self, *, max_pages: int | None = None, **params: str) -> list[Json]:
        assert max_pages == 1
        self.calls.append(f"search {sorted(params.items())}")
        ids = self.searches.get(tuple(sorted(params.items())), [])
        return [search_item(self.releases[i]) for i in ids]

    def release(self, release_id: int) -> Json:
        self.calls.append(f"release {release_id}")
        if release_id not in self.releases:
            raise DiscogsError("Discogs returned 404", 404)
        return self.releases[release_id]

    def master(self, master_id: int) -> Json:
        """A master's year. One that was never given has gone from Discogs, as 404s do happen."""
        self.calls.append(f"master {master_id}")
        if master_id not in self.master_years:
            raise DiscogsError("Discogs returned 404", 404)
        return {"id": master_id, "year": self.master_years[master_id]}


class Harness:
    def __init__(self, root: Path, connection: sqlite3.Connection) -> None:
        self.archive = root
        self.connection = connection
        self.discogs = FakeDiscogs()
        self.answers: list[str] = []
        self.prompts: list[str] = []
        self.output: list[str] = []

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.answers:
            pytest.fail(f"unexpected question: {prompt}")
        return self.answers.pop(0)

    def run(self, **options: Any) -> Report:
        return backfill(
            self.connection,
            self.archive,
            self.discogs,
            ask=self.ask,
            echo=self.output.append,
            **options,
        )

    def row(self, path: str) -> db.ReleaseRow | None:
        return db.get_release_by_path(self.connection, path)

    def tags(self, path: Path) -> dict[str, list[str]]:
        tags = FLAC(path).tags
        result: dict[str, list[str]] = {}
        for key, value in tags or []:
            result.setdefault(key.upper(), []).append(value)
        return result


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[Harness]:
    root = tmp_path / "archive"
    root.mkdir()
    connection = db.connect(tmp_path / "spindle.db")
    yield Harness(root, connection)
    connection.close()


def make_warp(harness: Harness, make_flac: MakeFlac) -> list[Path]:
    common = {
        "ARTIST": "Aphex Twin",
        "ALBUMARTIST": "Aphex Twin",
        "ALBUM": "...I Care Because You Do",
        "DATE": "1995",
        "GENRE": "Electronic",
        "DESCRIPTION": "Warp Records (WARP CD 30)",
    }
    return [
        make_flac(
            harness.archive / WARP / f"{n:02} - {title}.flac",
            TITLE=title,
            TRACKNUMBER=f"{n:02}/02",
            DISCNUMBER="01/01",
            **common,
        )
        for n, title in enumerate(("Acrid Avid Jam Shred", "The Waxen Pith"), 1)
    ]


def make_acid_planet(harness: Harness, make_flac: MakeFlac) -> list[Path]:
    """The `(1994)` directory of a record whose only digital edition was published in 2015."""
    common = {
        "ARTIST": "Unit Moebius",
        "ALBUMARTIST": "Unit Moebius",
        "ALBUM": "Acid Planet 1",
        "DATE": "1994",
        "GENRE": "Electronic",
        "DESCRIPTION": "Acid Planet (ACID PLANET 1)",
    }
    return [
        make_flac(
            harness.archive / ACID / f"{n:02} - {title}.flac",
            TITLE=title,
            TRACKNUMBER=f"{n:02}/03",
            DISCNUMBER="01/01",
            **common,
        )
        for n, title in enumerate(ACID_TRACKS, 1)
    ]


def acid_json(release_id: int, *, formats: tuple[str, ...], year: int, master_id: int) -> Json:
    """An edition of Acid Planet 1. A `master_id` of 0 means Discogs has it in no master."""
    return release_json(
        release_id,
        formats=formats,
        label="Acid Planet",
        catno="ACID PLANET 1",
        artist="Unit Moebius",
        title="Acid Planet 1",
        year=year,
        tracks=ACID_TRACKS,
        master_id=master_id,
    )


def add_acid(harness: Harness, *releases: Json) -> None:
    for data in releases:
        harness.discogs.add(data, catno="ACID PLANET 1")


def test_unique_match_is_automatic(harness: Harness, make_flac: MakeFlac) -> None:
    make_warp(harness, make_flac)
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    # Same catalogue number, but a vinyl with another tracklist.
    vinyl = release_json(101, formats=("Vinyl",), tracks=("A", "B", "C", "D"))
    harness.discogs.add(vinyl, catno="WARP CD 30")
    db.upsert_collection_item(harness.connection, db.CollectionRow(discogs_id=100))
    harness.answers = ["c"]

    report = harness.run()

    assert (report.auto, report.manual, report.skipped, report.remaining) == (1, 0, 0, 0)
    assert harness.prompts == [harness.prompts[0]]  # only the batch confirmation
    row = harness.row(WARP)
    assert row is not None
    assert (row.discogs_id, row.master_id) == (100, 5)
    assert row.origin is db.Origin.CD
    assert row.match_method is db.MatchMethod.AUTO
    assert row.match_explanation == (
        "label + catno + artist + title + year + 2/2 track titles; sole CD candidate; in collection"
    )


def test_cd_and_file_with_one_catno_asks_and_the_answer_sets_origin(
    harness: Harness, make_flac: MakeFlac
) -> None:
    make_warp(harness, make_flac)
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    harness.discogs.add(release_json(102, formats=("File",)), catno="WARP CD 30")
    harness.answers = ["2", "c"]

    report = harness.run()

    assert harness.prompts[0].startswith("Number, s to skip")
    shown = "\n".join(harness.output)
    assert "candidates differ in format: CD, File" in shown
    assert (report.auto, report.manual) == (0, 1)
    row = harness.row(WARP)
    assert row is not None
    assert row.discogs_id == 102
    assert row.origin is db.Origin.DIGITAL
    assert row.match_method is db.MatchMethod.MANUAL
    assert row.match_explanation.endswith("chosen from 2 candidates; not in collection")


def test_a_release_id_can_be_typed_by_hand(harness: Harness, make_flac: MakeFlac) -> None:
    make_warp(harness, make_flac)
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    harness.discogs.add(release_json(102, formats=("File",)), catno="WARP CD 30")
    harness.discogs.releases[555555] = release_json(555555, formats=("CD", "DVD"))
    harness.answers = ["r999", "555555", "c"]

    harness.run()

    assert any("Cannot fetch release 999" in line for line in harness.output)
    row = harness.row(WARP)
    assert row is not None
    assert row.discogs_id == 555555
    assert row.origin is db.Origin.CD
    assert "release ID given by hand" in row.match_explanation


def test_skip_leaves_the_release_for_later(harness: Harness, make_flac: MakeFlac) -> None:
    make_warp(harness, make_flac)
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    harness.discogs.add(release_json(102, formats=("File",)), catno="WARP CD 30")
    harness.answers = ["s"]

    report = harness.run()

    assert (report.skipped, report.remaining) == (1, 1)
    assert harness.row(WARP) is None


def test_second_run_skips_matched_releases_without_calling_discogs(
    harness: Harness, make_flac: MakeFlac
) -> None:
    make_warp(harness, make_flac)
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    harness.answers = ["c"]
    harness.run()
    harness.discogs.calls.clear()

    report = harness.run()

    assert harness.discogs.calls == []
    assert (report.already, report.auto, report.remaining) == (1, 0, 0)


def test_tags_without_a_row_count_as_matched(harness: Harness, make_flac: MakeFlac) -> None:
    files = make_warp(harness, make_flac)
    for path in files:
        audio = FLAC(path)
        audio["DISCOGS_RELEASE_ID"] = "100"
        audio.save()

    report = harness.run()

    assert harness.discogs.calls == []
    assert report.already == 1
    row = harness.row(WARP)
    assert row is not None and row.discogs_id == 100


def test_redo_reprocesses_one_release(harness: Harness, make_flac: MakeFlac) -> None:
    files = make_warp(harness, make_flac)
    make_flac(harness.archive / SPACED / "01 - Wildlife Analysis.flac")
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    harness.discogs.add(release_json(102, formats=("File",)), catno="WARP CD 30")
    db.upsert_release(
        harness.connection,
        db.ReleaseRow(path=WARP, discogs_id=7, origin=db.Origin.CD, match_method="auto"),
    )
    harness.answers = ["2", "c"]

    report = harness.run(redo=harness.archive / WARP)

    assert (report.manual, report.already) == (1, 0)
    # Only the release named was searched for.
    assert harness.discogs.calls[0] == "search [('catno', 'WARP CD 30')]"
    assert not any("WARPCD" in call for call in harness.discogs.calls)
    row = harness.row(WARP)
    assert row is not None
    assert (row.discogs_id, row.origin) == (102, db.Origin.DIGITAL)
    assert harness.tags(files[0])["DISCOGS_RELEASE_ID"] == ["102"]


def test_redo_accepts_a_path_relative_to_the_archive(harness: Harness, make_flac: MakeFlac) -> None:
    make_warp(harness, make_flac)
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    harness.answers = ["c"]
    report = harness.run(redo=Path(WARP))
    assert report.auto == 1


def test_dry_run_writes_neither_tags_nor_rows(harness: Harness, make_flac: MakeFlac) -> None:
    files = make_warp(harness, make_flac)
    (harness.archive / PLACEHOLDER).mkdir(parents=True)
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    before = [path.read_bytes() for path in files]

    report = harness.run(dry_run=True)

    assert report.auto == 1
    assert harness.prompts == []
    assert [path.read_bytes() for path in files] == before
    assert db.list_releases(harness.connection) == []
    assert "Dry run: nothing written." in harness.output


def test_backfill_adds_exactly_three_tags(harness: Harness, make_flac: MakeFlac) -> None:
    path = make_flac(
        harness.archive / SPACED / "01 - Wildlife Analysis.flac",
        ARTIST="Boards Of Canada",
        ALBUMARTIST="Boards Of Canada",
        TITLE="Wildlife Analysis",
        ALBUM="Music Has The Right To Children",
        DATE="1998",
        GENRE="Electronic",
        DESCRIPTION="Warp Records (WARPCD  79)",
        TRACKNUMBER="01/01",
        DISCNUMBER="01/01",
        COMMENT="kept",
    )
    audio = FLAC(path)
    picture = Picture()
    picture.type = 3
    picture.mime = "image/jpeg"
    picture.data = b"\xff\xd8\xff a picture"
    audio.add_picture(picture)
    audio.save()
    tags_before = harness.tags(path)
    pictures_before = [p.write() for p in FLAC(path).pictures]
    names_before = sorted(p.relative_to(harness.archive) for p in harness.archive.rglob("*"))

    data = release_json(
        300,
        catno="WARPCD 79",
        artist="Boards Of Canada",
        title="Music Has The Right To Children",
        year=1998,
        tracks=("Wildlife Analysis",),
    )
    harness.discogs.add(data, catno="WARPCD 79")
    harness.answers = ["c"]
    harness.run()

    after = harness.tags(path)
    added = {key: after.pop(key) for key in ("DISCOGS_RELEASE_ID", "LABEL", "CATALOGNUMBER")}
    assert after == tags_before
    # Taken from DESCRIPTION, spacing and all, so the file agrees with itself.
    assert added == {
        "DISCOGS_RELEASE_ID": ["300"],
        "LABEL": ["Warp Records"],
        "CATALOGNUMBER": ["WARPCD  79"],
    }
    assert [p.write() for p in FLAC(path).pictures] == pictures_before
    names_after = sorted(p.relative_to(harness.archive) for p in harness.archive.rglob("*"))
    assert names_after == names_before


def test_a_later_master_year_is_never_written_as_date(
    harness: Harness, make_flac: MakeFlac
) -> None:
    """The backfill builds its metadata through the same path, which never uses such a year."""
    directory = "Big Label/[BL 1] An Artist - An Album (2004)"
    path = make_flac(
        harness.archive / directory / "01 - One.flac",
        ARTIST="An Artist",
        ALBUMARTIST="An Artist",
        TITLE="One",
        ALBUM="An Album",
        DATE="2004",
        GENRE="Rock",
        DESCRIPTION="Big Label (BL 1)",
        TRACKNUMBER="01/01",
        DISCNUMBER="01/01",
    )
    data = release_json(
        400,
        label="Big Label",
        catno="BL 1",
        artist="An Artist",
        title="An Album",
        year=2004,
        tracks=("One",),
        master_id=7,
    )
    harness.discogs.add(data, catno="BL 1")
    harness.discogs.master_years[7] = 2018  # a reissue edited into the master
    harness.answers = ["c"]

    harness.run()

    assert harness.tags(path)["DATE"] == ["2004"]
    assert harness.row(directory).year == 2004
    assert "2018" not in "\n".join(harness.output)


def test_untagged_files_take_label_and_catno_from_discogs(
    harness: Harness, make_flac: MakeFlac
) -> None:
    path = make_flac(harness.archive / WARP / "01_Acrid_Avid_Jam_Shred.flac")
    make_flac(harness.archive / WARP / "02_The_Waxen_Pith.flac")
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    harness.answers = ["c"]

    report = harness.run()

    assert report.auto == 1
    row = harness.row(WARP)
    assert row is not None
    # Titles from the file names count.
    assert "2/2 track titles" in row.match_explanation
    assert harness.tags(path) == {
        "DISCOGS_RELEASE_ID": ["100"],
        "LABEL": ["Warp Records"],
        "CATALOGNUMBER": ["WARP CD 30"],
    }


def test_placeholder_gets_a_cd_row_and_no_files(harness: Harness) -> None:
    directory = harness.archive / PLACEHOLDER
    directory.mkdir(parents=True)
    # A File release, so that the origin is plainly not taken from the format.
    data = release_json(
        400,
        formats=("File",),
        label="Submerge",
        catno="SVE-8",
        artist="Drexciya",
        title="The Quest",
        year=1997,
    )
    harness.discogs.add(data, catno="SVE-8")
    harness.answers = ["c"]

    report = harness.run()

    assert report.auto == 1
    assert list(directory.iterdir()) == []
    row = harness.row(PLACEHOLDER)
    assert row is not None
    assert (row.discogs_id, row.origin, row.state) == (400, db.Origin.CD, db.State.PLACEHOLDER)
    assert row.match_explanation.startswith("label + catno + artist + title + year;")


def test_placeholder_needs_artist_and_title_to_match(harness: Harness) -> None:
    (harness.archive / PLACEHOLDER).mkdir(parents=True)
    data = release_json(400, label="Submerge", catno="SVE-8", artist="Someone Else")
    harness.discogs.add(data, catno="SVE-8")

    report = harness.run(auto_only=True)

    assert (report.auto, report.left) == (0, 1)
    assert harness.row(PLACEHOLDER) is None


def test_no_catno_searches_by_artist_and_title(harness: Harness, make_flac: MakeFlac) -> None:
    make_flac(harness.archive / NONE / "01 - Side A.flac", TITLE="Side A")
    data = release_json(
        500,
        label="Not On Label",
        catno="none",
        artist="Some Artist",
        title="Home Tape",
        tracks=("Side A",),
    )
    harness.discogs.add(data, artist="Some Artist", release_title="Home Tape")
    harness.answers = ["c"]

    report = harness.run()

    assert harness.discogs.calls[0] == (
        "search [('artist', 'Some Artist'), ('release_title', 'Home Tape')]"
    )
    assert report.auto == 1
    row = harness.row(NONE)
    assert row is not None and row.discogs_id == 500


def test_auto_only_never_asks(harness: Harness, make_flac: MakeFlac) -> None:
    make_warp(harness, make_flac)
    (harness.archive / PLACEHOLDER).mkdir(parents=True)
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    harness.discogs.add(release_json(102, formats=("File",)), catno="WARP CD 30")
    placeholder = release_json(
        400, label="Submerge", catno="SVE-8", artist="Drexciya", title="The Quest", year=1997
    )
    harness.discogs.add(placeholder, catno="SVE-8")

    report = harness.run(auto_only=True)

    assert harness.prompts == []
    assert (report.auto, report.left, report.remaining) == (1, 1, 1)
    assert harness.row(WARP) is None
    row = harness.row(PLACEHOLDER)
    assert row is not None and row.discogs_id == 400


def test_several_cd_pressings_are_decided_by_year(harness: Harness, make_flac: MakeFlac) -> None:
    make_warp(harness, make_flac)
    harness.discogs.add(release_json(100, year=2001), catno="WARP CD 30")
    harness.discogs.add(release_json(103), catno="WARP CD 30")

    report = harness.run(auto_only=True)

    assert report.auto == 1
    row = harness.row(WARP)
    assert row is not None and row.discogs_id == 103
    assert "year decides between 2 CD candidates" in row.match_explanation


def test_a_file_candidates_year_is_compared_against_its_master(
    harness: Harness, make_flac: MakeFlac
) -> None:
    make_acid_planet(harness, make_flac)
    add_acid(
        harness,
        # The reissue bought as files: published in 2015, from the 1994 master.
        acid_json(2564095, formats=("File",), year=2015, master_id=1000),
        # Another digital edition, with neither a year of its own nor a master.
        acid_json(3080131, formats=("File",), year=0, master_id=0),
    )
    harness.discogs.master_years[1000] = 1994

    report = harness.run(auto_only=True)

    assert report.auto == 1
    row = harness.row(ACID)
    assert row is not None
    assert (row.discogs_id, row.origin) == (2564095, db.Origin.DIGITAL)
    # The pressing year differing from the directory's does not stop the year matching.
    assert row.match_explanation.startswith(
        "label + catno + artist + title + year + 3/3 track titles; "
        "year decides between 2 File candidates"
    )


def test_the_year_separates_a_digital_reissue_from_another_pressing(
    harness: Harness, make_flac: MakeFlac
) -> None:
    """The year may resolve a format split: which edition is right is what decides the origin."""
    make_acid_planet(harness, make_flac)
    add_acid(
        harness,
        acid_json(104855, formats=("Vinyl",), year=1996, master_id=1000),
        acid_json(2564095, formats=("File",), year=2015, master_id=1000),
    )
    harness.discogs.master_years[1000] = 1994

    report = harness.run(auto_only=True)

    assert report.auto == 1
    row = harness.row(ACID)
    assert row is not None
    assert (row.discogs_id, row.origin) == (2564095, db.Origin.DIGITAL)
    assert "year decides between 2 candidates" in row.match_explanation


def test_the_unit_moebius_shape_is_decided_by_the_collection(
    harness: Harness, make_flac: MakeFlac
) -> None:
    """One vinyl carrying the original year, and three digital editions; one of them is owned.

    The vinyl's own year is the directory's as well, so the year singles nothing out here and the
    collection is what settles it.
    """
    make_acid_planet(harness, make_flac)
    add_acid(
        harness,
        acid_json(104854, formats=("Vinyl",), year=1994, master_id=1000),
        acid_json(3080131, formats=("File",), year=0, master_id=0),
        acid_json(2564095, formats=("File",), year=2015, master_id=1000),
        acid_json(3080128, formats=("File",), year=0, master_id=0),
    )
    harness.discogs.master_years[1000] = 1994
    db.upsert_collection_item(harness.connection, db.CollectionRow(discogs_id=2564095))

    report = harness.run(auto_only=True)

    assert report.auto == 1
    row = harness.row(ACID)
    assert row is not None
    assert (row.discogs_id, row.origin) == (2564095, db.Origin.DIGITAL)
    assert "in your collection decides between 4 candidates" in row.match_explanation


def test_a_master_year_later_than_the_pressing_is_not_an_original_year(
    harness: Harness, make_flac: MakeFlac
) -> None:
    """Task 17's rule holds on this path too: such a candidate does not become `+year`."""
    directory = "Big Label/[BL 2] An Artist - A Reissue (2018)"
    make_flac(
        harness.archive / directory / "01 - One.flac",
        ARTIST="An Artist",
        ALBUMARTIST="An Artist",
        TITLE="One",
        ALBUM="A Reissue",
        DATE="2018",
        GENRE="Rock",
        DESCRIPTION="Big Label (BL 2)",
        TRACKNUMBER="01/01",
        DISCNUMBER="01/01",
    )
    common = {
        "formats": ("File",),
        "label": "Big Label",
        "catno": "BL 2",
        "artist": "An Artist",
        "title": "A Reissue",
        "tracks": ("One",),
    }
    harness.discogs.add(release_json(600, year=2004, master_id=7, **common), catno="BL 2")
    harness.discogs.add(release_json(601, year=2001, master_id=0, **common), catno="BL 2")
    harness.discogs.master_years[7] = 2018  # a later reissue edited into the master

    report = harness.run(auto_only=True)

    assert "master 7" in harness.discogs.calls
    assert (report.auto, report.left) == (0, 1)
    assert harness.row(directory) is None
    assert any("2 File candidates match" in line for line in harness.output)


def test_a_cd_candidates_year_is_still_the_pressing_year(
    harness: Harness, make_flac: MakeFlac
) -> None:
    """Cream's Fresh Cream stays `(1997)` with `DATE=1966`, so the repress must win."""
    directory = "Polydor/[531 810-2] Cream - Fresh Cream (1997)"
    make_flac(
        harness.archive / directory / "01 - I Feel Free.flac",
        ARTIST="Cream",
        ALBUMARTIST="Cream",
        TITLE="I Feel Free",
        ALBUM="Fresh Cream",
        DATE="1966",
        GENRE="Rock",
        DESCRIPTION="Polydor (531 810-2)",
        TRACKNUMBER="01/01",
        DISCNUMBER="01/01",
    )
    common = {
        "label": "Polydor",
        "catno": "531 810-2",
        "artist": "Cream",
        "title": "Fresh Cream",
        "tracks": ("I Feel Free",),
        "master_id": 9,
    }
    harness.discogs.add(release_json(700, year=1997, **common), catno="531 810-2")
    harness.discogs.add(release_json(701, year=1966, **common), catno="531 810-2")
    harness.discogs.master_years[9] = 1966

    report = harness.run(auto_only=True)

    assert report.auto == 1
    row = harness.row(directory)
    assert row is not None and row.discogs_id == 700
    assert "year decides between 2 CD candidates" in row.match_explanation
    # A CD's year needs no master, so none is asked for.
    assert not any(call.startswith("master") for call in harness.discogs.calls)


def test_an_unknown_year_does_not_decide_a_format_split(
    harness: Harness, make_flac: MakeFlac
) -> None:
    """The dominant shape in the archive: a vinyl with a year, a digital edition with none.

    `-year` here means Discogs does not say, not that the edition is wrong, and the edition is
    what decides the origin. The owner is asked rather than told these files came off vinyl.
    """
    make_acid_planet(harness, make_flac)
    add_acid(
        harness,
        acid_json(104854, formats=("Vinyl",), year=1994, master_id=1000),
        acid_json(3080131, formats=("File",), year=0, master_id=0),
    )
    harness.discogs.master_years[1000] = 1994

    report = harness.run(auto_only=True)

    assert (report.auto, report.left) == (0, 1)
    assert harness.row(ACID) is None
    assert any("candidates differ in format: File, Vinyl" in line for line in harness.output)


def test_the_collection_decides_a_format_split_no_year_can(
    harness: Harness, make_flac: MakeFlac
) -> None:
    """The same shape, but the digital edition is owned, so the collection settles it."""
    make_acid_planet(harness, make_flac)
    add_acid(
        harness,
        acid_json(104854, formats=("Vinyl",), year=1994, master_id=1000),
        acid_json(3080131, formats=("File",), year=0, master_id=0),
    )
    harness.discogs.master_years[1000] = 1994
    db.upsert_collection_item(harness.connection, db.CollectionRow(discogs_id=3080131))

    report = harness.run(auto_only=True)

    assert report.auto == 1
    row = harness.row(ACID)
    assert row is not None
    assert (row.discogs_id, row.origin) == (3080131, db.Origin.DIGITAL)
    assert "in your collection decides between 2 candidates" in row.match_explanation


def test_the_question_shows_the_year_that_was_compared(
    harness: Harness, make_flac: MakeFlac
) -> None:
    make_acid_planet(harness, make_flac)
    add_acid(
        harness,
        acid_json(104854, formats=("Vinyl",), year=1994, master_id=1000),
        acid_json(2564095, formats=("File",), year=2015, master_id=1000),
    )
    harness.discogs.master_years[1000] = 1994
    harness.answers = ["s"]

    report = harness.run()

    assert report.skipped == 1
    shown = "\n".join(harness.output)
    # Both years, so that `+year` beside a year that is not the directory's reads as it should.
    assert "1994 (2015)" in shown
    note = next(line for line in shown.splitlines() if "the master's year" in line)
    assert len(note) <= 84  # prose spindle prints fits a terminal; see `review.year_note`


def test_no_master_is_fetched_when_one_candidate_passes(
    harness: Harness, make_flac: MakeFlac
) -> None:
    make_acid_planet(harness, make_flac)
    add_acid(harness, acid_json(2564095, formats=("File",), year=2015, master_id=1000))
    harness.discogs.master_years[1000] = 1994

    report = harness.run(auto_only=True)

    assert not any(call.startswith("master") for call in harness.discogs.calls)
    assert report.auto == 1
    row = harness.row(ACID)
    assert row is not None and row.discogs_id == 2564095
    assert "sole File candidate" in row.match_explanation


def test_editions_sharing_a_master_cost_one_fetch(harness: Harness, make_flac: MakeFlac) -> None:
    make_acid_planet(harness, make_flac)
    add_acid(
        harness,
        acid_json(2564095, formats=("File",), year=2015, master_id=1000),
        acid_json(2564096, formats=("File",), year=2016, master_id=1000),
    )
    harness.discogs.master_years[1000] = 1994

    report = harness.run(auto_only=True)

    assert harness.discogs.calls.count("master 1000") == 1
    # Both now carry the master's year, so the year separates nothing and nothing is matched.
    assert (report.auto, report.left) == (0, 1)


def test_a_missing_master_leaves_the_pressing_year(harness: Harness, make_flac: MakeFlac) -> None:
    make_acid_planet(harness, make_flac)
    add_acid(
        harness,
        # The master has gone from Discogs; this edition keeps its own year, which fits.
        acid_json(2564095, formats=("File",), year=1994, master_id=1000),
        acid_json(3080131, formats=("File",), year=2015, master_id=0),
    )

    report = harness.run(auto_only=True)

    assert harness.discogs.calls.count("master 1000") == 1
    assert report.auto == 1
    row = harness.row(ACID)
    assert row is not None and row.discogs_id == 2564095
    assert "year decides between 2 File candidates" in row.match_explanation


def test_the_collection_breaks_a_tie_the_year_cannot(harness: Harness, make_flac: MakeFlac) -> None:
    make_warp(harness, make_flac)
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    harness.discogs.add(release_json(104), catno="WARP CD 30")  # the same year and tracklist
    db.upsert_collection_item(harness.connection, db.CollectionRow(discogs_id=104))

    report = harness.run(auto_only=True)

    assert report.auto == 1
    row = harness.row(WARP)
    assert row is not None and row.discogs_id == 104
    assert "in your collection decides between 2 CD candidates" in row.match_explanation


def test_two_candidates_in_the_collection_are_asked_about(
    harness: Harness, make_flac: MakeFlac
) -> None:
    make_warp(harness, make_flac)
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    harness.discogs.add(release_json(104), catno="WARP CD 30")
    for release_id in (100, 104):
        db.upsert_collection_item(harness.connection, db.CollectionRow(discogs_id=release_id))

    report = harness.run(auto_only=True)

    assert (report.auto, report.left) == (0, 1)
    assert any("2 CD candidates match" in line for line in harness.output)


def test_the_year_and_the_collection_disagreeing_is_asked_about(
    harness: Harness, make_flac: MakeFlac
) -> None:
    make_warp(harness, make_flac)
    harness.discogs.add(release_json(100), catno="WARP CD 30")  # the directory's year
    harness.discogs.add(release_json(104, year=2001), catno="WARP CD 30")
    db.upsert_collection_item(harness.connection, db.CollectionRow(discogs_id=104))

    report = harness.run(auto_only=True)

    assert (report.auto, report.left) == (0, 1)
    assert harness.row(WARP) is None
    assert any(
        "the year and your collection disagree between 2 CD candidates" in line
        for line in harness.output
    )


def add_pressings(harness: Harness, release_ids: range | tuple[int, ...]) -> None:
    """The `WARP CD 30` shape: one catalogue number over many identical pressings."""
    for release_id in release_ids:
        harness.discogs.add(release_json(release_id), catno="WARP CD 30")


def fetched_releases(harness: Harness) -> list[str]:
    return [call for call in harness.discogs.calls if call.startswith("release")]


def test_the_collection_decides_where_the_fetch_limit_gave_up(
    harness: Harness, make_flac: MakeFlac
) -> None:
    """Ten pressings share the catalogue number and only the first five are fetched.

    The owned one is not among them, so it was never ruled in or out and the owner used to be
    asked to squint at ten pressings. Membership costs no request, so it decides, and the one
    release it needs is the only extra fetch.
    """
    make_warp(harness, make_flac)
    add_pressings(harness, range(200, 210))
    db.upsert_collection_item(harness.connection, db.CollectionRow(discogs_id=207))

    report = harness.run(auto_only=True)

    assert (report.auto, report.left) == (1, 0)
    row = harness.row(WARP)
    assert row is not None and row.discogs_id == 207
    assert row.match_explanation == (
        "label + catno + artist + title + year + 2/2 track titles; "
        "in your collection decides between 10 candidates; in collection"
    )
    assert fetched_releases(harness) == [f"release {i}" for i in range(200, 205)] + ["release 207"]


def test_a_dry_run_writes_nothing_when_the_collection_decides(
    harness: Harness, make_flac: MakeFlac
) -> None:
    files = make_warp(harness, make_flac)
    add_pressings(harness, range(200, 210))
    db.upsert_collection_item(harness.connection, db.CollectionRow(discogs_id=207))
    before = [path.read_bytes() for path in files]

    report = harness.run(dry_run=True)

    assert (report.auto, report.remaining) == (1, 1)
    assert harness.prompts == []
    assert [path.read_bytes() for path in files] == before
    assert db.list_releases(harness.connection) == []


def test_an_owned_candidate_among_the_fetched_costs_no_extra_fetch(
    harness: Harness, make_flac: MakeFlac
) -> None:
    make_warp(harness, make_flac)
    add_pressings(harness, range(200, 210))
    db.upsert_collection_item(harness.connection, db.CollectionRow(discogs_id=202))

    report = harness.run(auto_only=True)

    assert (report.auto, report.left) == (1, 0)
    row = harness.row(WARP)
    assert row is not None and row.discogs_id == 202
    assert "in your collection decides between 10 candidates" in row.match_explanation
    assert fetched_releases(harness) == [f"release {i}" for i in range(200, 205)]


def test_two_candidates_in_play_in_the_collection_are_asked_about(
    harness: Harness, make_flac: MakeFlac
) -> None:
    """One fetched and one not: the collection singles out neither, so nothing is decided."""
    make_warp(harness, make_flac)
    add_pressings(harness, range(200, 210))
    for release_id in (202, 207):
        db.upsert_collection_item(harness.connection, db.CollectionRow(discogs_id=release_id))

    report = harness.run(auto_only=True)

    assert (report.auto, report.left) == (0, 1)
    assert harness.row(WARP) is None
    assert any("10 candidates may match" in line for line in harness.output)
    assert fetched_releases(harness) == [f"release {i}" for i in range(200, 205)]


def test_no_candidate_in_the_collection_is_still_asked_about(
    harness: Harness, make_flac: MakeFlac
) -> None:
    """The three the owner must still look at: a catalogue number with nothing owned under it."""
    make_warp(harness, make_flac)
    add_pressings(harness, range(200, 210))

    report = harness.run(auto_only=True)

    assert (report.auto, report.left) == (0, 1)
    assert harness.row(WARP) is None
    assert any("10 candidates may match" in line for line in harness.output)
    assert fetched_releases(harness) == [f"release {i}" for i in range(200, 205)]


def test_an_owned_candidate_failing_core_once_fetched_is_asked_about(
    harness: Harness, make_flac: MakeFlac
) -> None:
    """Membership breaks a tie; it does not lower the bar the fetched release has to clear."""
    make_warp(harness, make_flac)
    add_pressings(harness, range(200, 209))
    # A third track, which only the full release tells: the directory holds two.
    harness.discogs.add(
        release_json(209, tracks=("Acrid Avid Jam Shred", "The Waxen Pith", "Wax The Nip")),
        catno="WARP CD 30",
    )
    db.upsert_collection_item(harness.connection, db.CollectionRow(discogs_id=209))
    harness.answers = ["s"]

    report = harness.run()

    assert (report.auto, report.skipped) == (0, 1)
    assert harness.row(WARP) is None
    assert harness.discogs.calls.count("release 209") == 1
    assert any("10 candidates may match" in line for line in harness.output)


def test_the_count_names_every_candidate_in_play(harness: Harness, make_flac: MakeFlac) -> None:
    """Five fetched and matching, and two unfetched and close. A wrong label is in play for
    neither, fetched or not.
    """
    make_warp(harness, make_flac)
    add_pressings(harness, range(200, 207))
    for release_id in (300, 301):
        harness.discogs.add(release_json(release_id, label="Nothing Records"), catno="WARP CD 30")

    report = harness.run(auto_only=True)

    assert (report.auto, report.left) == (0, 1)
    assert any("7 candidates may match" in line for line in harness.output)


def test_nothing_extra_is_fetched_when_one_candidate_passes(
    harness: Harness, make_flac: MakeFlac
) -> None:
    make_warp(harness, make_flac)
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    db.upsert_collection_item(harness.connection, db.CollectionRow(discogs_id=100))

    report = harness.run(auto_only=True)

    assert report.auto == 1
    assert harness.discogs.calls == ["search [('catno', 'WARP CD 30')]", "release 100"]
    row = harness.row(WARP)
    assert row is not None and "sole CD candidate" in row.match_explanation


def test_batch_rows_can_be_dropped_and_origins_changed(
    harness: Harness, make_flac: MakeFlac
) -> None:
    make_warp(harness, make_flac)
    (harness.archive / PLACEHOLDER).mkdir(parents=True)
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    placeholder = release_json(
        400, label="Submerge", catno="SVE-8", artist="Drexciya", title="The Quest", year=1997
    )
    harness.discogs.add(placeholder, catno="SVE-8")
    harness.answers = ["o 2 unknown", "d 1", "c"]

    report = harness.run()

    assert (report.auto, report.skipped) == (1, 1)
    assert harness.row(PLACEHOLDER) is None  # the first row, in path order
    row = harness.row(WARP)
    assert row is not None and row.origin is db.Origin.UNKNOWN


def test_quitting_a_batch_writes_nothing(harness: Harness, make_flac: MakeFlac) -> None:
    files = make_warp(harness, make_flac)
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    harness.answers = ["q"]
    before = files[0].read_bytes()

    with pytest.raises(BackfillStopped):
        harness.run()

    assert files[0].read_bytes() == before
    assert harness.row(WARP) is None


def test_batches_are_confirmed_separately(harness: Harness, make_flac: MakeFlac) -> None:
    make_warp(harness, make_flac)
    (harness.archive / PLACEHOLDER).mkdir(parents=True)
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    placeholder = release_json(
        400, label="Submerge", catno="SVE-8", artist="Drexciya", title="The Quest", year=1997
    )
    harness.discogs.add(placeholder, catno="SVE-8")
    harness.answers = ["c", "q"]

    with pytest.raises(BackfillStopped):
        harness.run(batch_size=1)

    # The first batch was written before the second was abandoned.
    assert harness.row(PLACEHOLDER) is not None
    assert harness.row(WARP) is None


def test_limit_and_only(harness: Harness, make_flac: MakeFlac) -> None:
    make_warp(harness, make_flac)
    (harness.archive / PLACEHOLDER).mkdir(parents=True)

    report = harness.run(auto_only=True, only="warp  records")
    assert [call.split()[0] for call in harness.discogs.calls] == ["search"]
    assert report.remaining == 1

    harness.discogs.calls.clear()
    harness.run(auto_only=True, limit=1)
    assert len(harness.discogs.calls) == 1


def test_an_unreadable_file_leaves_the_release_unwritten(
    harness: Harness, make_flac: MakeFlac
) -> None:
    files = make_warp(harness, make_flac)
    files[1].write_bytes(b"not a flac")
    harness.discogs.add(release_json(100), catno="WARP CD 30")
    before = files[0].read_bytes()

    report = harness.run(auto_only=True, redo=Path(WARP))

    assert files[0].read_bytes() == before
    assert harness.row(WARP) is None
    assert report.auto == 0
    assert "not written" in report.warnings[0]


def test_an_id_already_in_use_is_not_matched_again(harness: Harness, make_flac: MakeFlac) -> None:
    make_warp(harness, make_flac)
    db.upsert_release(
        harness.connection, db.ReleaseRow(path="Other/[X] Y - Z (2000)", discogs_id=100)
    )
    harness.discogs.add(release_json(100), catno="WARP CD 30")

    report = harness.run(auto_only=True)

    assert report.skipped == 1
    assert "already belongs to Other/[X] Y - Z (2000)" in report.warnings[0]
    assert harness.row(WARP) is None


def test_command_line_dry_run(
    tmp_path: Path, make_flac: MakeFlac, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "archive"
    make_flac(archive / WARP / "01 - Acrid Avid Jam Shred.flac", TITLE="Acrid Avid Jam Shred")
    make_flac(archive / WARP / "02 - The Waxen Pith.flac", TITLE="The Waxen Pith")
    config = tmp_path / "config.toml"
    config.write_text(f'archive_dir = "{archive}"\ndatabase = "{tmp_path / "spindle.db"}"\n')
    monkeypatch.setenv("SPINDLE_CONFIG", str(config))
    monkeypatch.setenv("DISCOGS_TOKEN", "secret-token")
    data = release_json(100)

    with respx.mock(base_url=BASE_URL) as router:
        router.get("/database/search", params={"catno": "WARP CD 30"}).respond(
            json={"pagination": {"page": 1, "pages": 1}, "results": [search_item(data)]}
        )
        router.get("/releases/100").respond(json=data)
        result = CliRunner().invoke(app, ["backfill", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "would match automatically: 1" in result.output
    assert "remaining: 1" in result.output
