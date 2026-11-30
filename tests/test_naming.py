from pathlib import PurePath

import pytest

from spindle.model import Disc, Release, Track
from spindle.naming import (
    ParsedDir,
    normalise_catno,
    normalise_label,
    parse_release_dir,
    release_dir,
    sanitise,
    track_filename,
    track_path,
)


def release(**changes: object) -> Release:
    values = {
        "discogs_id": 1,
        "label": "Label",
        "catno": "CAT 1",
        "album_artist": "Artist",
        "title": "Title",
        "year": 2000,
    }
    return Release(**(values | changes))


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Zombi 2 / Un Gatto", "Zombi 2   Un Gatto"),
        ("Volume 2: Electronics Works", "Volume 2  Electronics Works"),
    ],
)
def test_replaced_characters_do_not_collapse_spaces(title: str, expected: str) -> None:
    assert sanitise(title) == expected
    assert release_dir(release(title=title)).name == f"[CAT 1] Artist - {expected} (2000)"


def test_every_replaced_character_and_trailing_spaces() -> None:
    assert sanitise('a/b:c?d*e"f<g>h|i\\j') == "a b c d e f g h i j"
    assert sanitise("Trailing. . ") == "Trailing. ."
    assert sanitise("..Leading") == "..Leading"


def test_question_mark_before_the_year() -> None:
    directory = release_dir(release(title="Do You Know Who You Are?", year=1989))
    assert directory.name == "[CAT 1] Artist - Do You Know Who You Are  (1989)"


@pytest.mark.parametrize("catno", ["", "none", "None", "  "])
def test_missing_catno(catno: str) -> None:
    assert release_dir(release(catno=catno)).name.startswith("[none] ")


def test_missing_year_and_label() -> None:
    directory = release_dir(release(label="", year=None))
    assert directory == PurePath("Not On Label", "[CAT 1] Artist - Title (Unknown)")


@pytest.mark.parametrize("label", [".", "..", " "])
def test_label_cannot_escape_or_vanish(label: str) -> None:
    assert release_dir(release(label=label)).parts[0] == "Not On Label"


@pytest.mark.parametrize("label", ["diametric.", "Revisited Rec."])
def test_a_label_keeps_its_trailing_dot(label: str) -> None:
    assert release_dir(release(label=label)).parts[0] == label


def test_unicode_is_unchanged() -> None:
    directory = release_dir(release(label="трип", title="China = 中國"))
    assert directory == PurePath("трип", "[CAT 1] Artist - China = 中國 (2000)")


def test_no_case_changes() -> None:
    assert "dJ sTINGRAY" in release_dir(release(album_artist="dJ sTINGRAY")).name


@pytest.mark.parametrize(
    ("number", "title", "expected"),
    [
        (5, "Luca Il Contrabbandiere - Seq. 4", "05 - Luca Il Contrabbandiere - Seq. 4.flac"),
        (2, "N.S.U.", "02 - N.S.U..flac"),
        (12, "A/B?", "12 - A B .flac"),
    ],
)
def test_track_filename(number: int, title: str, expected: str) -> None:
    assert track_filename(Track(number=number, artist="A", title=title)) == expected


def test_track_path_adds_a_disc_level_only_for_sets() -> None:
    track = Track(number=1, artist="A", title="Seaquake")
    first, second = Disc(number=1), Disc(number=2)
    single = release(discs=[first])
    double = release(discs=[first, second])
    assert track_path(single, first, track) == release_dir(single) / "01 - Seaquake.flac"
    assert track_path(double, second, track) == release_dir(double) / "CD2" / "01 - Seaquake.flac"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (
            "[AOS (5000)] Omar S - Just Ask The Lonely (2009)",
            ParsedDir("AOS (5000)", "Omar S", "Just Ask The Lonely", 2009),
        ),
        (
            "[48 dsr $tw-cd1] A - B (Unknown)",
            ParsedDir("48 dsr $tw-cd1", "A", "B", None),
        ),
        ("[a [b] - c] A - B - C (1999)", ParsedDir("a [b] - c", "A", "B - C", 1999)),
        (
            "[none] Ceephax Acid Crew - Untitled (FSK005) (2012)",
            ParsedDir("", "Ceephax Acid Crew", "Untitled (FSK005)", 2012),
        ),
        (
            "[LIES 070] Inhalants - Deep Florida  (2016)",
            ParsedDir("LIES 070", "Inhalants", "Deep Florida ", 2016),
        ),
    ],
)
def test_parse_release_dir(name: str, expected: ParsedDir) -> None:
    assert parse_release_dir(name) == expected


@pytest.mark.parametrize(
    "name",
    [
        "Artist - Title (2000)",
        "[CAT] Artist - Title",
        "[CAT] Title (2000)",
        "[CAT Artist - Title (2000)",
        "[CAT]Artist - Title (2000)",
        "[CAT] Artist - Title (99)",
    ],
)
def test_parse_rejects_other_names(name: str) -> None:
    with pytest.raises(ValueError, match="Not a release directory name"):
        parse_release_dir(name)


@pytest.mark.parametrize(
    "original",
    [
        release(),
        release(catno="", year=None),
        release(catno="AOS (5000)"),
        release(catno="[x] 1", title="A - B (Live)"),
        release(title="Who Are You?"),
    ],
)
def test_parse_is_the_inverse_of_release_dir(original: Release) -> None:
    name = release_dir(original).name
    parsed = parse_release_dir(name)
    assert parsed.catno == original.catno
    assert parsed.artist == original.album_artist
    assert parsed.title == original.title.replace("?", " ")
    assert parsed.year == original.year
    rebuilt = release(
        catno=parsed.catno, album_artist=parsed.artist, title=parsed.title, year=parsed.year
    )
    assert release_dir(rebuilt).name == name


def test_normalisation_ignores_case_and_whitespace() -> None:
    assert normalise_catno("WARPCD  79") == normalise_catno("warp cd 79")
    assert normalise_label("L.I.E.S.  (Long Island)") == normalise_label("l.i.e.s. (long island)")
    assert normalise_catno("WARPCD 79") != normalise_catno("WARPCD-79")
