import pytest

from spindle.model import Disc, Release, ReleaseDocumentError, Track


def full_release() -> Release:
    return Release(
        discogs_id=12345,
        master_id=678,
        label="трип",
        catno="WARPCD  79",
        album_artist="Various",
        title='China = 中國 "quoted" \\ back',
        year=1997,
        original_year=1966,
        genres=["Electronic", "IDM"],
        cover_url="https://example.invalid/cover.jpg",
        discs=[
            Disc(
                number=1,
                tracks=[
                    Track(number=1, artist="Aphex Twin", title="Acrid Avid Jam Shred"),
                    Track(number=2, artist="  padded  ", title="line\nbreak\ttab\x00\x7f"),
                ],
            ),
            Disc(number=2, tracks=[Track(number=1, artist="", title="# not a comment")]),
        ],
    )


@pytest.mark.parametrize(
    "release",
    [
        full_release(),
        Release(discogs_id=1, album_artist="A", title="T"),
        Release(discogs_id=1, album_artist="A", title="T", discs=[Disc(number=1)]),
        Release(
            discogs_id=1,
            album_artist="A",
            title="T" * 200,
            genres=["a long genre name"] * 20,
            discs=[Disc(number=1, tracks=[Track(number=1, artist="A", title="B")])],
        ),
    ],
    ids=["full", "minimal", "empty-disc", "long"],
)
def test_toml_round_trip(release: Release) -> None:
    assert Release.from_toml(release.to_toml()) == release


def test_toml_is_laid_out_for_editing() -> None:
    release = Release(
        discogs_id=12345,
        label="Warp Records",
        catno="WARP CD 30",
        album_artist="Aphex Twin",
        title="...I Care Because You Do",
        year=1995,
        original_year=1995,
        genres=["Electronic", "IDM"],
        discs=[Disc(number=1, tracks=[Track(number=1, artist="Aphex Twin", title="Acrid")])],
    )
    assert release.to_toml() == (
        "discogs_id = 12345\n"
        'label = "Warp Records"\n'
        'catno = "WARP CD 30"\n'
        'album_artist = "Aphex Twin"\n'
        'title = "...I Care Because You Do"\n'
        "year = 1995\n"
        "original_year = 1995\n"
        'genres = ["Electronic", "IDM"]\n'
        "\n"
        "[[disc]]\n"
        "number = 1\n"
        "\n"
        "[[disc.track]]\n"
        "number = 1\n"
        'artist = "Aphex Twin"\n'
        'title = "Acrid"\n'
    )


MINIMAL = 'discogs_id = 1\nlabel = ""\ncatno = ""\nalbum_artist = "A"\ntitle = "T"\n'


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("title = ", "Invalid TOML"),
        (MINIMAL.replace('title = "T"\n', ""), "`title` is missing"),
        (MINIMAL.replace("discogs_id = 1", "discogs_id = true"), "`discogs_id` must be"),
        (MINIMAL + "year = '1995'\n", "`year` must be an integer"),
        (MINIMAL + "genres = 'IDM'\n", "`genres` must be a list"),
        (MINIMAL + "yaer = 1995\n", "unknown key: yaer"),
        (MINIMAL + "disc = 1\n", "`disc` must be an array of tables"),
        (MINIMAL + "[[disc]]\nnumber = 1\n[[disc.track]]\nnumber = 1\n", "track 1: `artist`"),
    ],
)
def test_invalid_documents_are_rejected(text: str, message: str) -> None:
    with pytest.raises(ReleaseDocumentError, match=message):
        Release.from_toml(text)
