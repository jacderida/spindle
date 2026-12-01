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
        """Offered in case the backfill ever asks; today it has no use for a master's year."""
        self.calls.append(f"master {master_id}")
        return {"id": master_id, "year": self.master_years.get(master_id, 0)}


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
