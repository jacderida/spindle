"""The review loop, with a scripted editor and prompt."""

import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from spindle import db
from spindle.model import Disc, Release, Track
from spindle.review import ReviewAborted, ReviewError, review_release

RELEASE = 12345


def release(*track_counts: int) -> Release:
    return Release(
        discogs_id=RELEASE,
        master_id=99,
        label="Warp Records",
        catno="WARP CD 30",
        album_artist="Aphex Twin",
        title="...I Care Because You Do",
        year=1997,
        original_year=1995,
        genres=["Electronic", "IDM"],
        discs=[
            Disc(
                number=disc,
                tracks=[
                    Track(number=n, artist="Aphex Twin", title=f"Song {disc}.{n}")
                    for n in range(1, count + 1)
                ],
            )
            for disc, count in enumerate(track_counts or (2,), 1)
        ],
    )


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = db.connect(tmp_path / "spindle.db")
    yield connection
    connection.close()


class Session:
    """Answers prompts and edits files as scripted, recording what happened."""

    def __init__(self, connection: sqlite3.Connection, fetched: Release) -> None:
        self.connection = connection
        self.fetched = fetched
        self.fetches = 0
        self.answers: list[str] = []
        self.edits: list[Callable[[str], str]] = []
        self.opened: list[str] = []  # the text each time the editor was opened
        self.prompts: list[str] = []
        self.output: list[str] = []

    def fetch(self, discogs_id: int) -> Release:
        self.fetches += 1
        return self.fetched

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.answers.pop(0)

    def editor(self, path: Path) -> None:
        text = path.read_text(encoding="utf-8")
        self.opened.append(text)
        path.write_text(self.edits.pop(0)(text), encoding="utf-8")

    def run(self, shape: dict[int, int], *, yes: bool = False) -> Release:
        return review_release(
            RELEASE,
            shape,
            connection=self.connection,
            fetch=self.fetch,
            archive_dir=Path("/archive"),
            editor=self.editor,
            ask=self.ask,
            echo=self.output.append,
            yes=yes,
        )

    @property
    def printed(self) -> str:
        return "\n".join(self.output)

    def row(self) -> db.ReleaseRow | None:
        return db.get_release_by_discogs_id(self.connection, RELEASE)


@pytest.fixture
def session(connection: sqlite3.Connection) -> Session:
    return Session(connection, release())


def retitle(old: str, new: str) -> Callable[[str], str]:
    return lambda text: text.replace(f'"{old}"', f'"{new}"')


def drop_track(title: str) -> Callable[[str], str]:
    def edit(text: str) -> str:
        blocks = text.split("\n\n")
        return "\n\n".join(block for block in blocks if f'"{title}"' not in block)

    return edit


def test_accept(session: Session) -> None:
    session.answers = ["a"]
    assert session.run({1: 2}) == release()
    row = session.row()
    assert row.state is db.State.STAGING
    assert row.origin is db.Origin.CD
    assert (row.master_id, row.label, row.title, row.year) == (
        99,
        "Warp Records",
        "...I Care Because You Do",
        1997,
    )
    assert Release.from_toml(row.review_toml) == release()
    assert row.review_accepted_at is not None
    for expected in (
        "Warp Records",
        "WARP CD 30",
        "Pressing year:  1997",
        "Original year:  1995",
        "Electronic, IDM",
        "/archive/Warp Records/[WARP CD 30] Aphex Twin - ...I Care Because You Do (1997)",
        "  01  Song 1.1",
    ):
        assert expected in session.printed


def test_summary_names_only_differing_track_artists(session: Session) -> None:
    session.fetched.discs[0].tracks[1].artist = "Someone Else"
    session.answers = ["a"]
    session.run({1: 2})
    assert "  01  Song 1.1\n  02  Someone Else - Song 1.2" in session.printed


def test_quit_saves_nothing(session: Session) -> None:
    session.answers = ["nonsense", "q"]
    with pytest.raises(ReviewAborted):
        session.run({1: 2})
    assert len(session.prompts) == 2
    assert session.row() is None


def test_edit_then_accept(session: Session) -> None:
    session.answers = ["e", "a"]
    session.edits = [retitle("Song 1.1", "Acrid Avid Jam Shred")]
    result = session.run({1: 2})
    assert result.discs[0].tracks[0].title == "Acrid Avid Jam Shred"
    assert session.opened[0].startswith("# Correct anything")
    assert Release.from_toml(session.row().review_toml) == result


def test_invalid_toml_is_reopened_with_the_text_intact(session: Session) -> None:
    session.answers = ["e", "e", "a"]
    session.edits = [
        lambda text: text + "oops = \n",
        lambda text: text.replace("oops = \n", "").replace('"Song 1.2"', '"Fixed"'),
    ]
    assert session.run({1: 2}).discs[0].tracks[1].title == "Fixed"
    assert session.opened[1] == session.opened[0] + "oops = \n"
    assert "Invalid TOML" in session.printed


def test_quit_after_invalid_toml(session: Session) -> None:
    session.answers = ["e", "q"]
    session.edits = [lambda text: "nonsense"]
    with pytest.raises(ReviewAborted):
        session.run({1: 2})
    assert session.row() is None


def test_the_release_id_cannot_be_changed(session: Session) -> None:
    session.answers = ["e", "q"]
    session.edits = [lambda text: text.replace(f"discogs_id = {RELEASE}", "discogs_id = 1")]
    with pytest.raises(ReviewAborted):
        session.run({1: 2})
    assert "`discogs_id` must stay" in session.printed


def test_mismatch_goes_straight_to_the_editor(session: Session) -> None:
    session.fetched = release(3)
    session.edits = [drop_track("Song 1.2")]  # a middle row: the numbers are closed up
    session.answers = ["a"]
    result = session.run({1: 2})
    assert [(t.number, t.title) for t in result.discs[0].tracks] == [
        (1, "Song 1.1"),
        (2, "Song 1.3"),
    ]
    assert "Disc 1 has 2 audio tracks, but the release lists 3." in session.printed
    assert "# TO FIX: Disc 1 has 2 audio tracks" in session.opened[0]
    assert session.prompts == ["[a]ccept  [e]dit  [q]uit"]  # only after the edit


def test_a_mismatch_left_unfixed_offers_a_way_out(session: Session) -> None:
    session.fetched = release(3)
    session.edits = [lambda text: text, lambda text: text]
    session.answers = ["e", "q"]
    with pytest.raises(ReviewAborted):
        session.run({1: 2})
    assert session.prompts == ["[e]dit  [q]uit"] * 2
    assert session.row() is None


def test_tracks_out_of_order_are_not_renumbered(session: Session) -> None:
    session.answers = ["e", "q"]
    session.edits = [lambda text: text.replace("number = 2", "number = 1")]
    with pytest.raises(ReviewAborted):
        session.run({1: 2})
    assert "tracks must be numbered 1, 2, 3" in session.printed


def test_yes_accepts_without_asking(session: Session) -> None:
    session.run({1: 2}, yes=True)
    assert session.prompts == []
    assert session.row().review_accepted_at is not None


def test_yes_with_a_mismatch_fails_and_saves_nothing(session: Session) -> None:
    with pytest.raises(ReviewError, match="--yes"):
        session.run({1: 5}, yes=True)
    assert session.prompts == []
    assert session.opened == []
    assert session.row() is None


def test_a_saved_review_is_reused(session: Session) -> None:
    session.answers = ["e", "a", "a"]
    session.edits = [retitle("Song 1.1", "Corrected")]
    first = session.run({1: 2})
    session.output.clear()
    assert session.run({1: 2}) == first
    assert session.fetches == 1
    assert "Starting from the saved review" in session.printed


def test_only_the_discs_to_hand_are_checked(session: Session) -> None:
    session.fetched = release(2, 7)
    session.answers = ["a"]
    assert len(session.run({1: 2}).discs) == 2
    assert session.opened == []


def test_a_disc_the_release_lacks_is_a_mismatch(session: Session) -> None:
    with pytest.raises(ReviewError):
        session.run({2: 2}, yes=True)
    assert "the release has no disc 2" in session.printed


def test_a_release_in_the_archive_keeps_its_description(session: Session) -> None:
    db.upsert_release(
        session.connection,
        db.ReleaseRow(discogs_id=RELEASE, path="L/R", title="On disk", state=db.State.PRESENT),
    )
    session.answers = ["a"]
    session.run({1: 2})
    row = session.row()
    assert (row.path, row.title, row.state) == ("L/R", "On disk", db.State.PRESENT)
    assert row.review_toml == release().to_toml()


def reissue() -> Release:
    """A 2004 pressing whose Discogs master gives an impossible 2018."""
    return replace(release(), year=2004, original_year=2004, later_master_year=2018)


def test_a_master_year_later_than_the_pressing_year_is_explained_once(session: Session) -> None:
    session.fetched = reissue()
    session.answers = ["a"]
    assert session.run({1: 2}).original_year == 2004
    assert session.printed.count("Note: the Discogs master gives 2018") == 1
    # Wrapped, so that no line of it breaks mid-word in a terminal.
    assert (
        "Note: the Discogs master gives 2018, later than this 2004 pressing, so the pressing\n"
        "year is used for DATE. Change original_year in the review if you know better."
    ) in session.printed


def test_an_earlier_or_equal_master_year_is_not_explained(session: Session) -> None:
    session.answers = ["a"]  # 1995 on a 1997 pressing: the normal repress case
    session.run({1: 2})
    assert "Note: the Discogs master" not in session.printed


def test_a_hand_corrected_original_year_wins(session: Session) -> None:
    session.fetched = reissue()
    session.answers = ["e", "a"]
    session.edits = [lambda text: text.replace("original_year = 2004", "original_year = 2018")]
    result = session.run({1: 2})
    assert result.original_year == 2018
    # The note is in the file being edited too, where the correction is made. Every line of it
    # is commented: a bare line would stop the document parsing, which this edit would then hit.
    assert "# Note: the Discogs master gives 2018" in session.opened[0]
    assert "# year is used for DATE." in session.opened[0]
    # Said once: the summary printed after the edit no longer has anything to explain.
    assert session.printed.count("Note: the Discogs master gives 2018") == 1
    assert Release.from_toml(session.row().review_toml).original_year == 2018


def test_a_saved_review_keeps_a_hand_corrected_original_year(session: Session) -> None:
    session.fetched = reissue()
    session.answers = ["e", "a", "a"]
    session.edits = [lambda text: text.replace("original_year = 2004", "original_year = 2018")]
    session.run({1: 2})
    session.output.clear()
    assert session.run({1: 2}).original_year == 2018
    assert session.fetches == 1
    assert "Note: the Discogs master" not in session.printed


def test_a_mismatch_shows_the_year_note_in_the_editor(session: Session) -> None:
    session.fetched = replace(reissue(), discs=release(3).discs)
    session.edits = [drop_track("Song 1.2")]
    session.answers = ["a"]
    session.run({1: 2})
    assert "# TO FIX: Disc 1 has 2 audio tracks" in session.opened[0]
    assert "# Note: the Discogs master gives 2018" in session.opened[0]
    # No line of the note escapes its comment, before the document starts.
    header, _, document = session.opened[0].partition("\ndiscogs_id")
    assert all(line.startswith("#") or not line for line in header.splitlines())
    assert document


def test_the_given_id_is_kept(session: Session) -> None:
    session.fetched = replace(release(), discogs_id=1)
    session.answers = ["a"]
    assert session.run({1: 2}).discogs_id == RELEASE
