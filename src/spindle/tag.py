"""Tagging and naming a release's staged FLACs: `spindle tag`."""

import sqlite3
from collections.abc import Callable
from pathlib import Path

from spindle import db
from spindle.archive import COVER_NAME
from spindle.config import Config
from spindle.model import Release
from spindle.naming import release_dir, track_filename
from spindle.review import (
    Ask,
    Echo,
    Editor,
    ExpectedShape,
    document_problems,
    format_summary,
    review_release,
    saved_review,
    shape_problems,
)
from spindle.staging import StagedDisc, StagingError, release_directory, staged_discs
from spindle.tagging import image_type, write_tags


def tag_release(
    config: Config,
    connection: sqlite3.Connection,
    discogs_id: int,
    *,
    fetch: Callable[[int], Release],
    download: Callable[[str], bytes],
    editor: Editor,
    ask: Ask,
    echo: Echo,
    review: bool = False,
    yes: bool = False,
) -> Path:
    """Tag and rename the staged FLACs, returning the directory the release will go to.

    An accepted review that matches the staged files is used without asking, unless `review`.
    """
    discs = staged_discs(config, discogs_id)
    _require_encoded(discogs_id, discs)
    shape = {disc.number: len(disc.tracks) for disc in discs}

    release = None if review else _accepted(connection, discogs_id, shape)
    if release is None:
        release = review_release(
            discogs_id,
            shape,
            connection=connection,
            fetch=fetch,
            archive_dir=config.archive_dir,
            editor=editor,
            ask=ask,
            echo=echo,
            yes=yes,
        )
    else:
        echo(format_summary(release, config.archive_dir))

    # Checked after the review, where a disc that Discogs lists wrongly can be removed.
    missing = [disc.number for disc in release.discs if disc.number not in shape]
    if missing:
        raise StagingError(
            "Not ripped yet: "
            + ", ".join(
                f"CD{number} (`spindle rip {discogs_id} --disc {number}`)" for number in missing
            )
        )

    # Fetched before any file is touched, so that a failed download changes nothing.
    cover = _cover(release, download, echo)
    files = {
        (disc.number, number): track.flacs[0]
        for disc in discs
        for number, track in enumerate(disc.tracks, 1)
    }
    write_tags(release, files, cover)

    cover_path = release_directory(config, discogs_id) / COVER_NAME
    if cover is None:
        cover_path.unlink(missing_ok=True)  # one from an earlier run
    else:
        cover_path.write_bytes(cover)

    for disc in release.discs:
        for track in disc.tracks:
            path = files[disc.number, track.number]
            path.rename(path.with_name(track_filename(track)))
    return config.archive_dir / release_dir(release)


def _require_encoded(discogs_id: int, discs: list[StagedDisc]) -> None:
    for disc in discs:
        if not disc.complete:
            command = f"spindle rip {discogs_id} --disc {disc.number}"
            raise StagingError(f"CD{disc.number} is not ripped: run `{command}`.")
        if not disc.tracks:
            raise StagingError(f"{disc.directory} holds no WAV files.")
        for track in disc.tracks:
            if not track.up_to_date:
                raise StagingError(
                    f"CD{disc.number} is not fully encoded: run `spindle encode {discogs_id}`."
                )
            if len(track.flacs) > 1:
                names = ", ".join(flac.name for flac in track.flacs)
                raise StagingError(
                    f"{disc.directory} holds more than one FLAC of {track.wav.name}: {names}. "
                    "Delete them and encode again."
                )


def _accepted(
    connection: sqlite3.Connection, discogs_id: int, shape: ExpectedShape
) -> Release | None:
    row = db.get_release_by_discogs_id(connection, discogs_id)
    if row is None or row.review_accepted_at is None:
        return None
    release = saved_review(connection, discogs_id)
    if release is None or document_problems(release) or shape_problems(release, shape):
        return None
    return release


def _cover(release: Release, download: Callable[[str], bytes], echo: Echo) -> bytes | None:
    if release.cover_url is None:
        echo("Warning: Discogs has no cover image; continuing without one.")
        return None
    data = download(release.cover_url)
    if image_type(data) is None:
        raise StagingError(f"The cover at {release.cover_url} is not a JPEG or PNG image.")
    return data
