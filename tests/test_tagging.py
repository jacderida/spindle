"""Tag writing and `spindle tag`, on tiny FLACs in a temporary staging directory."""

import sqlite3
import zlib
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
import respx
from conftest import MakeFlac
from mutagen.flac import FLAC, Picture
from typer.testing import CliRunner

from spindle import db, tagging, tools
from spindle.cli import app
from spindle.config import Config
from spindle.discogs import BASE_URL
from spindle.model import Disc, Release, Track
from spindle.review import ReviewError
from spindle.staging import StagingError
from spindle.tag import tag_release
from spindle.tagging import image_size, write_tags

RELEASE = 12345
COVER_URL = "https://i.discogs.com/cover.jpg"

# The size of the cover on the first disc that went through the real pipeline.
WIDTH, HEIGHT = 600, 597

UNMEASURABLE = b"\xff\xd8\xff\xe0 not really a picture"


def _segment(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + (len(payload) + 2).to_bytes(2, "big") + payload


def jpeg(
    width: int = WIDTH,
    height: int = HEIGHT,
    *,
    frame: int | None = 0xC0,
    exif: bool = True,
    padding: bool = False,
) -> bytes:
    """A JPEG shaped like the ones Discogs serves, Exif segment and all.

    `frame` is the start-of-frame marker, `0xC2` for a progressive image and None for a
    file whose frame never arrives. `padding` puts fill bytes before the frame.
    """
    data = b"\xff\xd8" + _segment(0xE0, b"JFIF\x00\x01\x02\x01\x00\x00\x01\x00\x01\x00\x00")
    if exif:
        data += _segment(0xE1, b"Exif\x00\x00MM\x00*\x00\x00\x00\x08\x00\x00")
    data += _segment(0xDB, b"\x00" + bytes(range(64)))  # A quantisation table.
    if padding:
        data += b"\xff\xff"
    if frame is not None:
        components = b"".join(bytes([number, 0x11, 0]) for number in (1, 2, 3))
        data += _segment(
            frame,
            b"\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x03" + components,
        )
    data += _segment(0xC4, b"\x00" + bytes(16) + b"\x00")  # A Huffman table.
    return data + _segment(0xDA, b"\x01\x01\x00\x00\x3f\x00") + b"\x5a\xff\xd9"


def _chunk(kind: bytes, payload: bytes) -> bytes:
    return (
        len(payload).to_bytes(4, "big")
        + kind
        + payload
        + zlib.crc32(kind + payload).to_bytes(4, "big")
    )


def png(width: int = WIDTH, height: int = HEIGHT) -> bytes:
    """A real greyscale PNG of the given size, written without an imaging library."""
    header = width.to_bytes(4, "big") + height.to_bytes(4, "big") + b"\x08\x00\x00\x00\x00"
    raster = (b"\x00" + b"\xff" * width) * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(raster))
        + _chunk(b"IEND", b"")
    )


JPEG = jpeg()


def single() -> Release:
    return Release(
        discogs_id=RELEASE,
        label="Warp Records",
        catno="WARP CD 30",
        album_artist="Aphex Twin",
        title="...I Care Because You Do",
        year=1997,
        original_year=1995,
        genres=["Electronic", "IDM", "Techno"],
        cover_url=COVER_URL,
        discs=[
            Disc(
                number=1,
                tracks=[
                    Track(number=1, artist="Aphex Twin", title="Acrid Avid Jam Shred"),
                    Track(number=2, artist="Aphex Twin", title="The Waxen Pith"),
                ],
            )
        ],
    )


def double() -> Release:
    return replace(
        single(),
        discs=[
            single().discs[0],
            Disc(number=2, tracks=[Track(number=1, artist="Aphex Twin", title="What / Next?")]),
        ],
    )


def various() -> Release:
    return Release(
        discogs_id=RELEASE,
        album_artist="Various",
        title="Compilation",
        discs=[
            Disc(
                number=1,
                tracks=[
                    Track(number=1, artist="First Artist", title="One"),
                    Track(number=2, artist="Second Artist", title="Two"),
                ],
            )
        ],
    )


class Harness:
    def __init__(self, config: Config, connection: sqlite3.Connection, make_flac: MakeFlac):
        self.config = config
        self.connection = connection
        self.make_flac = make_flac
        self.release = single()
        self.answers: list[str] = []
        self.prompts: list[str] = []
        self.output: list[str] = []
        self.downloads: list[str] = []
        self.root = config.staging_dir / str(RELEASE)

    def stage(self, *counts: int, first: int = 1) -> None:
        """Stage discs 1.. as `rip` and `encode` leave them."""
        for disc, count in enumerate(counts, 1):
            directory = self.root / f"CD{disc}"
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "rip.json").write_text("{}")
            for number in range(first, first + count):
                (directory / f"{number:02}.wav").write_bytes(b"wav")
                # An unwanted tag, to see it removed.
                self.make_flac(directory / f"{number:02}.flac", COMMENT="old")

    def download(self, url: str) -> bytes:
        self.downloads.append(url)
        return JPEG

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.answers.pop(0)

    def tag(self, **options) -> Path:
        return tag_release(
            self.config,
            self.connection,
            RELEASE,
            fetch=lambda number: self.release,
            download=self.download,
            editor=lambda path: pytest.fail("the editor was opened"),
            ask=self.ask,
            echo=self.output.append,
            **options,
        )

    def files(self) -> list[str]:
        return sorted(
            path.relative_to(self.root).as_posix()
            for path in self.root.rglob("*")
            if path.suffix in (".flac", ".jpg")
        )

    def tags(self, name: str) -> dict[str, str]:
        tags = FLAC(self.root / name).tags
        assert len(tags.keys()) == len(tags), "a tag is repeated"
        return {key.upper(): value for key, value in tags}


@pytest.fixture
def harness(tmp_path: Path, make_flac: MakeFlac) -> Iterator[Harness]:
    config = Config(
        path=tmp_path / "config.toml",
        archive_dir=tmp_path / "archive",
        staging_dir=tmp_path / "staging",
        database=tmp_path / "spindle.db",
    )
    connection = db.connect(config.database)
    yield Harness(config, connection, make_flac)
    connection.close()


def test_single_disc(harness: Harness) -> None:
    harness.stage(2)
    harness.answers = ["a"]
    target = harness.tag()
    assert target == harness.config.archive_dir / (
        "Warp Records/[WARP CD 30] Aphex Twin - ...I Care Because You Do (1997)"
    )
    assert not harness.config.archive_dir.exists()
    assert harness.files() == [
        "CD1/01 - Acrid Avid Jam Shred.flac",
        "CD1/02 - The Waxen Pith.flac",
        "cover.jpg",
    ]
    assert harness.tags("CD1/01 - Acrid Avid Jam Shred.flac") == {
        "ARTIST": "Aphex Twin",
        "ALBUMARTIST": "Aphex Twin",
        "TITLE": "Acrid Avid Jam Shred",
        "ALBUM": "...I Care Because You Do",
        "DATE": "1995",
        "GENRE": "Electronic, IDM, Techno",
        "DESCRIPTION": "Warp Records (WARP CD 30)",
        "TRACKNUMBER": "01/02",
        "DISCNUMBER": "01/01",
        "DISCOGS_RELEASE_ID": "12345",
        "LABEL": "Warp Records",
        "CATALOGNUMBER": "WARP CD 30",
    }
    [picture] = FLAC(harness.root / "CD1/02 - The Waxen Pith.flac").pictures
    assert (picture.type, picture.desc, picture.mime, picture.data) == (3, "", "image/jpeg", JPEG)
    assert (picture.width, picture.height) == (WIDTH, HEIGHT)
    assert (picture.depth, picture.colors) == (0, 0)
    assert (harness.root / "cover.jpg").read_bytes() == JPEG
    assert harness.downloads == [COVER_URL]


def test_two_discs(harness: Harness) -> None:
    harness.release = double()
    harness.stage(2, 1)
    harness.answers = ["a"]
    harness.tag()
    assert harness.files() == [
        "CD1/01 - Acrid Avid Jam Shred.flac",
        "CD1/02 - The Waxen Pith.flac",
        "CD2/01 - What   Next .flac",
        "cover.jpg",
    ]
    first = harness.tags("CD1/02 - The Waxen Pith.flac")
    second = harness.tags("CD2/01 - What   Next .flac")
    assert (first["TRACKNUMBER"], first["DISCNUMBER"]) == ("02/02", "01/02")
    assert (second["TRACKNUMBER"], second["DISCNUMBER"]) == ("01/01", "02/02")
    assert second["TITLE"] == "What / Next?"
    assert len(harness.downloads) == 1


def test_various_artists_without_label_year_or_cover(harness: Harness) -> None:
    harness.release = various()
    harness.stage(2)
    picture = Picture()
    picture.data = JPEG
    audio = FLAC(harness.root / "CD1/01.flac")
    audio.add_picture(picture)
    audio.save()
    (harness.root / "cover.jpg").write_bytes(JPEG)
    harness.answers = ["a"]
    harness.tag()

    tags = harness.tags("CD1/02 - Two.flac")
    assert (tags["ARTIST"], tags["ALBUMARTIST"]) == ("Second Artist", "Various")
    assert tags["DATE"] == "Unknown"
    assert tags["DESCRIPTION"] == "Not On Label (none)"
    assert (tags["LABEL"], tags["CATALOGNUMBER"]) == ("Not On Label", "none")
    assert FLAC(harness.root / "CD1/01 - One.flac").pictures == []
    assert not (harness.root / "cover.jpg").exists()
    assert harness.downloads == []
    assert any("no cover image" in line for line in harness.output)


def test_an_accepted_review_is_used_without_asking(harness: Harness) -> None:
    harness.stage(2)
    harness.answers = ["a"]
    harness.tag()
    harness.prompts.clear()
    harness.output.clear()
    harness.tag()  # a second run, over the renamed files
    assert harness.prompts == []
    assert any("Warp Records" in line for line in harness.output)


def test_review_option_asks_again_and_renames(harness: Harness) -> None:
    harness.stage(2)
    harness.answers = ["a"]
    harness.tag()
    row = db.get_release_by_discogs_id(harness.connection, RELEASE)
    edited = row.review_toml.replace('"The Waxen Pith"', '"Renamed"')
    db.save_review(harness.connection, row, edited)
    harness.answers = ["a"]
    harness.prompts.clear()
    harness.tag(review=True)
    assert len(harness.prompts) == 1
    assert "CD1/02 - Renamed.flac" in harness.files()
    assert len(harness.files()) == 3


def test_a_review_that_no_longer_matches_is_run_again(harness: Harness) -> None:
    # Accepted with a track count taken from the disc, but staging now disagrees.
    db.save_review(
        harness.connection,
        db.ReleaseRow(discogs_id=RELEASE, state=db.State.STAGING),
        single().to_toml(),
    )
    harness.stage(3)
    with pytest.raises(ReviewError):
        harness.tag(yes=True)
    assert any("Disc 1 has 3 audio tracks" in line for line in harness.output)


def test_yes_with_a_mismatch_writes_nothing(harness: Harness) -> None:
    harness.stage(3)
    with pytest.raises(ReviewError):
        harness.tag(yes=True)
    assert harness.files() == ["CD1/01.flac", "CD1/02.flac", "CD1/03.flac"]
    assert harness.tags("CD1/01.flac") == {"COMMENT": "old"}
    assert db.get_release_by_discogs_id(harness.connection, RELEASE) is None


def test_wavs_numbered_after_a_data_track(harness: Harness) -> None:
    harness.stage(2, first=2)
    harness.tag(yes=True)
    harness.tag(yes=True)
    assert harness.files()[:2] == [
        "CD1/01 - Acrid Avid Jam Shred.flac",
        "CD1/02 - The Waxen Pith.flac",
    ]


def test_a_disc_not_yet_ripped(harness: Harness) -> None:
    harness.release = double()
    harness.stage(2)
    with pytest.raises(StagingError, match=r"CD2 \(`spindle rip 12345 --disc 2`\)"):
        harness.tag(yes=True)
    assert harness.tags("CD1/01.flac") == {"COMMENT": "old"}


def test_an_unfinished_rip(harness: Harness) -> None:
    harness.stage(2)
    (harness.root / "CD1" / "rip.json").unlink()
    with pytest.raises(StagingError, match="CD1 is not ripped"):
        harness.tag()


def test_not_yet_encoded(harness: Harness) -> None:
    harness.stage(2)
    (harness.root / "CD1" / "02.flac").unlink()
    with pytest.raises(StagingError, match="spindle encode 12345"):
        harness.tag()


def test_a_cover_that_is_not_an_image_changes_nothing(harness: Harness) -> None:
    harness.stage(2)
    harness.download = lambda url: b"<html>"
    with pytest.raises(StagingError, match="not a JPEG or PNG"):
        harness.tag(yes=True)
    assert harness.tags("CD1/01.flac") == {"COMMENT": "old"}


def test_command(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    config = harness.config
    config.path.write_text(
        f'archive_dir = "{config.archive_dir}"\n'
        f'staging_dir = "{config.staging_dir}"\n'
        f'database = "{config.database}"\n'
    )
    monkeypatch.setenv("SPINDLE_CONFIG", str(config.path))
    monkeypatch.setenv("DISCOGS_TOKEN", "secret-token")
    monkeypatch.setattr(tools, "edit_file", lambda path: pytest.fail("the editor was opened"))
    harness.stage(1)
    data = {
        "id": RELEASE,
        "title": "Title",
        "artists": [{"name": "Artist"}],
        "labels": [{"name": "Label", "catno": "L 1"}],
        "year": 2000,
        "tracklist": [{"position": "1", "type_": "track", "title": "Song"}],
        "images": [{"type": "primary", "uri": COVER_URL}],
    }
    with respx.mock:
        respx.get(f"{BASE_URL}/releases/{RELEASE}").respond(json=data)
        respx.get(COVER_URL).respond(content=JPEG)

        result = CliRunner().invoke(app, ["tag", str(RELEASE)], input="q\n")
        assert result.exit_code == 1
        assert "Review abandoned" in result.output

        result = CliRunner().invoke(app, ["tag", str(RELEASE)], input="\na\n")
        assert result.exit_code == 0, result.output
    target = config.archive_dir / "Label" / "[L 1] Artist - Title (2000)"
    assert f"It will be imported to {target}" in result.output
    assert harness.files() == ["CD1/01 - Song.flac", "cover.jpg"]


def test_a_jpegs_dimensions_are_read_from_its_header() -> None:
    assert image_size(jpeg()) == (WIDTH, HEIGHT)
    assert image_size(jpeg(exif=False)) == (WIDTH, HEIGHT)
    assert image_size(jpeg(padding=True)) == (WIDTH, HEIGHT)
    assert image_size(jpeg(1, 1)) == (1, 1)


def test_a_progressive_jpegs_dimensions_are_read_from_its_header() -> None:
    assert image_size(jpeg(frame=0xC2)) == (WIDTH, HEIGHT)


def test_a_pngs_dimensions_are_read_from_its_header() -> None:
    assert image_size(png()) == (WIDTH, HEIGHT)
    assert image_size(png(1, 2)) == (1, 2)


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("a truncated jpeg", jpeg()[:30]),
        ("a jpeg cut off inside its frame", jpeg()[: jpeg().index(b"\xff\xc0") + 6]),
        ("a jpeg whose frame never arrives", jpeg(frame=None)),
        ("a jpeg header with no frame or scan", UNMEASURABLE),
        ("a jpeg declaring no size", jpeg(0, 0)),
        ("a jpeg declaring no height", jpeg(WIDTH, 0)),
        ("a truncated png", png()[:20]),
        ("a png declaring no size", png(0, 0)),
        ("a byte string that is not an image", b"<html>"),
        ("nothing at all", b""),
    ],
)
def test_dimensions_that_cannot_be_determined(name: str, data: bytes) -> None:
    assert image_size(data) is None, name


def test_the_picture_carries_the_dimensions_and_nothing_more() -> None:
    picture = tagging._picture(jpeg())
    assert (picture.width, picture.height) == (WIDTH, HEIGHT)
    # Matching the archive is the point, and its older files leave these at 0.
    assert (picture.depth, picture.colors) == (0, 0)


def test_the_dimensions_round_trip_through_mutagen(tmp_path: Path, make_flac: MakeFlac) -> None:
    path = make_flac(tmp_path / "01.flac")
    write_tags(single(), {(1, 1): path}, cover=png(640, 480))
    [picture] = FLAC(path).pictures
    assert (picture.mime, picture.width, picture.height) == ("image/png", 640, 480)
    assert (picture.depth, picture.colors) == (0, 0)


def test_a_cover_that_cannot_be_measured_is_still_written(
    tmp_path: Path, make_flac: MakeFlac
) -> None:
    path = make_flac(tmp_path / "01.flac")
    write_tags(single(), {(1, 1): path}, cover=UNMEASURABLE)
    [picture] = FLAC(path).pictures
    assert (picture.data, picture.width, picture.height) == (UNMEASURABLE, 0, 0)
