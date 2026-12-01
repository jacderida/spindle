import json
from pathlib import Path

import pytest

from spindle.model import Release
from spindle.normalise import release_from_json

FIXTURES = Path(__file__).parent / "fixtures" / "discogs"


def load(name: str) -> Release:
    return release_from_json(json.loads((FIXTURES / f"{name}.json").read_text()))


def build(**data: object) -> Release:
    return release_from_json({"id": 1, "title": "Title", **data})


def layout(release: Release) -> list[tuple[int, list[tuple[int, str]]]]:
    return [(d.number, [(t.number, t.title) for t in d.tracks]) for d in release.discs]


def from_positions(*positions: str) -> list[tuple[int, list[tuple[int, str]]]]:
    tracklist = [{"position": p, "type_": "track", "title": p} for p in positions]
    return layout(build(tracklist=tracklist))


def test_heading_rows_are_dropped() -> None:
    assert layout(load("headings")) == [(1, [(1, "First"), (2, "Second")])]


def test_index_tracks_are_expanded() -> None:
    assert layout(load("index_tracks")) == [
        (1, [(1, "Intro"), (2, "Part One"), (3, "Part Two"), (4, "Outro")])
    ]


def test_sub_tracks_inherit_the_index_artist_and_position() -> None:
    index = {
        "position": "2-1",
        "type_": "index",
        "artists": [{"name": "Guest"}],
        "sub_tracks": [{"position": "", "type_": "track", "title": "Part"}],
    }
    release = build(tracklist=[{"position": "1-1", "type_": "track", "title": "A"}, index])
    assert layout(release) == [(1, [(1, "A")]), (2, [(1, "Part")])]
    assert release.discs[1].tracks[0].artist == "Guest"


def test_rows_without_position_that_are_not_tracks_are_dropped() -> None:
    release = build(
        tracklist=[
            {"position": "", "type_": "index", "title": "Empty index"},
            {"position": "1", "type_": "track", "title": "A"},
            {"position": "", "type_": "track", "title": "Unnumbered"},
        ]
    )
    assert layout(release) == [(1, [(1, "A"), (2, "Unnumbered")])]


def test_two_discs_restart_numbering() -> None:
    assert layout(load("two_discs")) == [(1, [(1, "A"), (2, "B")]), (2, [(1, "C"), (2, "D")])]


@pytest.mark.parametrize(
    ("positions", "sizes"),
    [
        (["1-01", "1-02", "2-01"], [2, 1]),
        (["1-1", "2-3"], [1, 1]),
        (["CD1-4", "CD2-1", "CD2-2"], [1, 2]),
        (["1.05", "2.01"], [1, 1]),
        (["CD-1", "CD-2"], [2]),
        (["CD1", "CD2"], [2]),
        (["1", "2", "3"], [3]),
        (["1", "5.1", "5.2"], [3]),  # sub-tracks, not disc 5
        (["A1", "A2", "B1"], [3]),  # no disc information
        (["", ""], [2]),
    ],
)
def test_disc_from_position(positions: list[str], sizes: list[int]) -> None:
    discs = from_positions(*positions)
    assert [number for number, _ in discs] == list(range(1, len(sizes) + 1))
    assert [len(tracks) for _, tracks in discs] == sizes
    for _, tracks in discs:
        assert [number for number, _ in tracks] == list(range(1, len(tracks) + 1))


@pytest.mark.parametrize("other", ["DVD-1", "DVD1-2", "A1", "BD-3", "Video"])
def test_other_formats_are_ignored_in_mixed_releases(other: str) -> None:
    assert from_positions("1", "2", other) == [(1, [(1, "1"), (2, "2")])]


def test_various_artists() -> None:
    release = load("various")
    assert release.album_artist == "Various"
    assert [t.artist for t in release.discs[0].tracks] == ["First Act", "Second Act", "Various"]


@pytest.mark.parametrize(
    "artist", [{"name": "Various"}, {"name": "Various", "anv": "V/A"}, {"name": "Various Artists"}]
)
def test_various_spellings(artist: dict[str, str]) -> None:
    assert build(artists=[artist]).album_artist == "Various"


def test_anv_is_preferred_and_is_the_default_track_artist() -> None:
    release = load("anv")
    assert release.album_artist == "AFX"
    assert release.discs[0].tracks[0].artist == "AFX"


def test_suffix_and_the_in_artist_and_label() -> None:
    release = load("suffix_the")
    assert release.album_artist == "The Cosmic Jokers"
    assert release.label == "Kosmische"
    assert release.catno == ""


def test_strings_are_trimmed_without_case_changes() -> None:
    release = load("suffix_the")
    assert release.title == "Jokers"
    assert release.discs[0].tracks[0].title == "One"
    assert build(title=" dj STINGRAY ").title == "dj STINGRAY"


@pytest.mark.parametrize(
    ("artists", "expected"),
    [
        ([("Harold Budd", "/"), ("Brian Eno", "")], "Harold Budd / Brian Eno"),
        ([("A", ","), ("B", "&"), ("C", "")], "A, B & C"),
        ([("A", ""), ("B", "")], "A, B"),
    ],
)
def test_artists_are_joined(artists: list[tuple[str, str]], expected: str) -> None:
    release = build(artists=[{"name": name, "join": join} for name, join in artists])
    assert release.album_artist == expected


@pytest.mark.parametrize("catno", ["none", "None", "", "  "])
def test_missing_catno(catno: str) -> None:
    assert build(labels=[{"name": "L", "catno": catno}]).catno == ""


def test_no_label() -> None:
    release = build(labels=[])
    assert (release.label, release.catno) == ("", "")


def test_years() -> None:
    data = {"id": 1, "title": "T", "year": 1997}
    assert release_from_json(data, 1966).original_year == 1966
    assert release_from_json(data).original_year == 1997
    unknown = release_from_json({**data, "year": 0})
    assert (unknown.year, unknown.original_year) == (None, None)
    assert release_from_json({**data, "master_id": 0}).master_id is None


@pytest.mark.parametrize(
    ("master_year", "original_year", "later_master_year"),
    [
        # The music cannot have been released after the disc that carries it.
        (2018, 2004, 2018),
        (1966, 1966, None),  # the normal repress case
        (2004, 2004, None),  # equal years are fine and need no explanation
        (None, 2004, None),  # no master, or a master with no year
    ],
)
def test_a_master_year_later_than_the_pressing_year_is_not_the_original_year(
    master_year: int | None, original_year: int, later_master_year: int | None
) -> None:
    release = release_from_json({"id": 1, "title": "T", "year": 2004}, master_year)
    assert (release.original_year, release.later_master_year) == (
        original_year,
        later_master_year,
    )


def test_a_master_year_is_used_when_the_pressing_year_is_unknown() -> None:
    release = release_from_json({"id": 1, "title": "T"}, 1966)
    assert (release.year, release.original_year, release.later_master_year) == (None, 1966, None)


def test_neither_year_leaves_both_unknown() -> None:
    release = release_from_json({"id": 1, "title": "T"})
    assert (release.year, release.original_year, release.later_master_year) == (None, None, None)


def test_genres_then_styles_without_duplicates() -> None:
    release = build(genres=["Electronic", "Rock"], styles=["IDM", "Rock", " Techno "])
    assert release.genres == ["Electronic", "Rock", "IDM", "Techno"]


def test_cover_prefers_primary_then_first() -> None:
    first = {"type": "secondary", "uri": "first"}
    primary = {"type": "primary", "uri": "primary"}
    assert build(images=[first, primary]).cover_url == "primary"
    assert build(images=[first]).cover_url == "first"
    assert build().cover_url is None
