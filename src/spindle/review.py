"""Letting the owner check and correct a release's metadata before it is used.

The review needs only the number of audio tracks on each disc, not staged files, so that it can
run before a disc is ripped.
"""

import sqlite3
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path

from spindle import db
from spindle.model import Release, ReleaseDocumentError
from spindle.naming import release_dir

ExpectedShape = Mapping[int, int]  # disc number to audio track count

Editor = Callable[[Path], None]  # edits the file in place and returns when done
Ask = Callable[[str], str]  # shows a prompt and returns what was typed
Echo = Callable[[str], None]

_PROMPT = "[a]ccept  [e]dit  [q]uit"
_RETRY_PROMPT = "[e]dit  [q]uit"

_HEADER = """\
# Correct anything that is wrong, then save and quit.
#
# label          empty for none
# catno          the catalogue number as written; empty for none
# album_artist   `Various` for a compilation
# year           this pressing; used in the directory name
# original_year  used in the DATE tag
#                (leave either year out if it is unknown)
# genres         comma-joined into the GENRE tag
# cover_url      the front cover image; leave out for none
# [[disc]]       one per CD, numbered from 1
# [[disc.track]] one per audio track, in order. Delete rows that are not tracks on the CD: the
#                numbers are closed up afterwards. `artist` is the track's own artist.
# discogs_id and master_id identify the release and should not need changing.
"""


class ReviewError(Exception):
    """The metadata could not be accepted."""


class ReviewAborted(ReviewError):
    """The user gave up."""


def review_release(
    discogs_id: int,
    expected_shape: ExpectedShape,
    *,
    connection: sqlite3.Connection,
    fetch: Callable[[int], Release],
    archive_dir: Path,
    editor: Editor,
    ask: Ask,
    echo: Echo,
    yes: bool = False,
) -> Release:
    """Show the release, let the user correct it, and save what they accept.

    Starts from the saved review document if there is one, and otherwise from `fetch`. Only the
    discs in `expected_shape` have their track counts checked. With `yes` nothing is asked, and
    anything that would need an edit is an error. Nothing is saved unless the release is accepted.
    """
    release = saved_review(connection, discogs_id)
    if release is None:
        release = replace(fetch(discogs_id), discogs_id=discogs_id)
    else:
        echo("Starting from the saved review of this release.")

    edited = False
    while True:
        problems = [*document_problems(release), *shape_problems(release, expected_shape)]
        if problems:
            _report(problems, echo)
            if yes:
                raise ReviewError("The release needs editing, so it cannot be accepted with --yes.")
            # The first time goes straight to the editor. After that there has to be a way out.
            if edited and not _choose(ask, _RETRY_PROMPT, "eq") == "e":
                raise ReviewAborted("Review abandoned.")
        else:
            echo(format_summary(release, archive_dir))
            choice = "a" if yes else _choose(ask, _PROMPT, "aeq")
            if choice == "a":
                break
            if choice == "q":
                raise ReviewAborted("Review abandoned.")
        release = _edit(release, problems, editor=editor, ask=ask, echo=echo)
        edited = True

    _save(connection, release)
    return release


def saved_review(connection: sqlite3.Connection, discogs_id: int) -> Release | None:
    """The review document stored for the release, if any."""
    row = db.get_release_by_discogs_id(connection, discogs_id)
    if row is None or row.review_toml is None:
        return None
    try:
        return Release.from_toml(row.review_toml)
    except ReleaseDocumentError as error:
        raise ReviewError(f"The saved review of release {discogs_id} is unreadable: {error}") from (
            error
        )


def shape_problems(release: Release, expected_shape: ExpectedShape) -> list[str]:
    """How the release disagrees with the track counts of the discs that are to hand."""
    counts = {disc.number: len(disc.tracks) for disc in release.discs}
    problems = []
    for number, expected in sorted(expected_shape.items()):
        if number not in counts:
            problems.append(f"There is a CD{number}, but the release has no disc {number}.")
        elif counts[number] != expected:
            problems.append(
                f"Disc {number} has {expected} audio tracks, "
                f"but the release lists {counts[number]}."
            )
    return problems


def document_problems(release: Release) -> list[str]:
    """What would stop the release being used for tags and paths."""
    problems = []
    if not release.album_artist.strip():
        problems.append("`album_artist` is empty.")
    if not release.title.strip():
        problems.append("`title` is empty.")
    if not release.discs:
        problems.append("There are no discs.")
    if [disc.number for disc in release.discs] != list(range(1, len(release.discs) + 1)):
        problems.append("Discs must be numbered 1, 2, 3, ... in order.")
    for disc in release.discs:
        if not disc.tracks:
            problems.append(f"Disc {disc.number} has no tracks.")
        numbers = [track.number for track in disc.tracks]
        if numbers != list(range(1, len(numbers) + 1)):
            problems.append(f"Disc {disc.number}: tracks must be numbered 1, 2, 3, ... in order.")
        for track in disc.tracks:
            where = f"Disc {disc.number}, track {track.number}"
            if not track.title.strip():
                problems.append(f"{where}: the title is empty.")
            if not track.artist.strip():
                problems.append(f"{where}: the artist is empty.")
    return problems


def year_note(release: Release) -> list[str] | None:
    """Why the master's year was not used as the original year, when it was not.

    Wrapped into lines, so that it fits a terminal without breaking mid-word, and so that a
    caller putting it in a file can comment every line of it.
    """
    if release.later_master_year is None:
        return None
    return [
        f"Note: the Discogs master gives {release.later_master_year}, later than this "
        f"{release.year} pressing, so the pressing",
        "year is used for DATE. Change original_year in the review if you know better.",
    ]


def format_summary(release: Release, archive_dir: Path) -> str:
    lines = [
        "",
        f"Label:          {release.label or '(none)'}",
        f"Catalogue no.:  {release.catno or '(none)'}",
        f"Album artist:   {release.album_artist}",
        f"Title:          {release.title}",
        f"Pressing year:  {release.year or 'Unknown'}",
        f"Original year:  {release.original_year or 'Unknown'}",
        f"Genres:         {', '.join(release.genres) or '(none)'}",
        f"Directory:      {archive_dir / release_dir(release)}",
    ]
    if note := year_note(release):
        lines += ["", *note]
    for disc in release.discs:
        lines.append("")
        if len(release.discs) > 1:
            lines.append(f"CD{disc.number}")
        for track in disc.tracks:
            artist = "" if track.artist == release.album_artist else f"{track.artist} - "
            lines.append(f"  {track.number:02}  {artist}{track.title}")
    return "\n".join(lines) + "\n"


def _report(problems: list[str], echo: Echo) -> None:
    for problem in problems:
        echo(f"Mismatch: {problem}")


def _choose(ask: Ask, prompt: str, choices: str) -> str:
    while True:
        answer = ask(prompt).strip().lower()[:1]
        if answer and answer in choices:
            return answer


def _edit(
    release: Release, problems: list[str], *, editor: Editor, ask: Ask, echo: Echo
) -> Release:
    """Edit the release as TOML until it parses or the user gives up."""
    # The editor takes over the screen, so the problems are repeated in the file. The year note
    # goes in too: a release that went straight to the editor never had a summary printed.
    notes = "".join(f"# TO FIX: {problem}\n" for problem in problems)
    if note := year_note(release):
        notes += "".join(f"# {line}\n" for line in note)
    with tempfile.TemporaryDirectory(prefix="spindle-") as directory:
        path = Path(directory) / f"release-{release.discogs_id}.toml"
        path.write_text(f"{_HEADER}{notes}\n{release.to_toml()}", encoding="utf-8")
        while True:
            editor(path)
            try:
                return _parse(path.read_text(encoding="utf-8"), release.discogs_id)
            except (ReleaseDocumentError, UnicodeDecodeError) as error:
                echo(f"Cannot use the edited file: {error}")
                if _choose(ask, _RETRY_PROMPT, "eq") == "q":
                    raise ReviewAborted("Review abandoned.") from None


def _parse(text: str, discogs_id: int) -> Release:
    release = Release.from_toml(text)
    if release.discogs_id != discogs_id:
        raise ReleaseDocumentError(f"`discogs_id` must stay {discogs_id}")
    for disc in release.discs:
        numbers = [track.number for track in disc.tracks]
        # Gaps left by deleted rows are closed up. Numbers out of order might mean the user
        # wanted the tracks moved, so those are left to be reported.
        if all(a < b for a, b in zip(numbers, numbers[1:], strict=False)):
            for number, track in enumerate(disc.tracks, 1):
                track.number = number
    return release


def _save(connection: sqlite3.Connection, release: Release) -> None:
    with db.transaction(connection):
        row = db.get_release_by_discogs_id(connection, release.discogs_id) or db.ReleaseRow(
            discogs_id=release.discogs_id, origin=db.Origin.CD, state=db.State.STAGING
        )
        # A release already in the archive is described by its tags, which are not written yet.
        if row.state is db.State.STAGING:
            row = replace(
                row,
                master_id=release.master_id,
                label=release.label,
                catno=release.catno,
                album_artist=release.album_artist,
                title=release.title,
                year=release.year,
            )
        db.save_review(connection, row, release.to_toml())
