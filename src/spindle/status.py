"""Summarising progress: `spindle status`. Reads the database, archive and staging only."""

import sqlite3
from collections import Counter
from pathlib import Path
from statistics import median

from mutagen import MutagenError

from spindle import db
from spindle.check import holds_flac
from spindle.collection import CD_FORMATS, SEPARATOR
from spindle.config import Config
from spindle.duration import format_duration
from spindle.grading import short_code
from spindle.importer import accepted_review, import_started, is_tagged
from spindle.review import ReviewError
from spindle.staging import StagedDisc, StagingError, staged_discs
from spindle.unconfirmed import style

# Weakest first: a disc takes the weakest result among its tracks.
_STRENGTH = (db.TrackResult.UNVERIFIED, db.TrackResult.SELF_VERIFIED, db.TrackResult.VERIFIED)


# The groups ungraded collection items are counted and listed in, in order.
_GROUPS = ("CD", "Vinyl", "other")


def format_status(
    config: Config,
    connection: sqlite3.Connection,
    *,
    missing: bool = False,
    ungraded: bool = False,
) -> str:
    releases = db.list_releases(connection)
    return "\n".join(
        [
            *_origins(releases),
            *_verification(connection, releases),
            *_rip_times(connection, releases),
            *_in_progress(config, connection),
            *_placeholders(config, releases),
            *_missing(connection, releases, missing),
            *_ungraded(connection, ungraded),
            *_unidentified(releases),
        ]
    )


def _origins(releases: list[db.ReleaseRow]) -> list[str]:
    counts = Counter(row.origin for row in releases if row.state is db.State.PRESENT)
    return ["Releases by origin:", *(f"  {origin}: {counts[origin]}" for origin in db.Origin)]


def _verification(connection: sqlite3.Connection, releases: list[db.ReleaseRow]) -> list[str]:
    counts: Counter[db.TrackResult] = Counter()
    for row in releases:
        for disc in db.list_discs(connection, row.id):
            results = [track.result for track in db.list_tracks(connection, disc.id)]
            if results:
                weakest = min(
                    (result or db.TrackResult.UNVERIFIED for result in results),
                    key=_STRENGTH.index,
                )
                counts[weakest] += 1
    return ["Discs by verification:", *(_count(r, counts[r]) for r in db.TrackResult)]


def _count(result: db.TrackResult, count: int) -> str:
    """One disc count, coloured by its result. A zero count is left unstyled."""
    line = f"  {result}: {count}"
    return style(line, result) if count else line


def _rip_times(connection: sqlite3.Connection, releases: list[db.ReleaseRow]) -> list[str]:
    """The median time a disc took, one-pass discs apart from two-pass ones.

    A disc needed a second pass when any of its tracks has a `crc32_pass2`. Discs ripped before
    times were recorded have no `seconds` and are left out altogether.
    """
    one: list[float] = []
    two: list[float] = []
    for row in releases:
        for disc in db.list_discs(connection, row.id):
            if disc.seconds is None:
                continue
            tracks = db.list_tracks(connection, disc.id)
            group = two if any(track.crc32_pass2 is not None for track in tracks) else one
            group.append(disc.seconds)
    parts = [
        f"{name} {format_duration(median(times))} over {len(times)} "
        f"disc{'' if len(times) == 1 else 's'}"
        for name, times in (("one pass", one), ("two passes", two))
        if times
    ]
    return [f"Rip times (median): {', '.join(parts) if parts else 'none recorded yet'}"]


def _in_progress(config: Config, connection: sqlite3.Connection) -> list[str]:
    lines = []
    if config.staging_dir.is_dir():
        names = (path.name for path in config.staging_dir.iterdir() if path.is_dir())
        for discogs_id in sorted(int(name) for name in names if name.isascii() and name.isdigit()):
            try:
                discs = staged_discs(config, discogs_id)
            except StagingError:  # no disc directory yet
                continue
            ripped = ", ".join(f"CD{disc.number}" for disc in discs if disc.complete) or "none"
            row = db.get_release_by_discogs_id(connection, discogs_id)
            name = f" {row.album_artist} - {row.title}" if row and row.title else ""
            stage = _next_stage(config, connection, discogs_id, discs)
            lines.append(f"  {discogs_id}{name}: ripped {ripped}; next: {stage}")
    return ["Work in progress:", *(lines or ["  none"])]


def _next_stage(
    config: Config, connection: sqlite3.Connection, discogs_id: int, discs: list[StagedDisc]
) -> str:
    if import_started(config, discogs_id):
        return "import"
    try:
        release = accepted_review(connection, discogs_id)
    except ReviewError:
        release = None
    complete = {disc.number for disc in discs if disc.complete}
    wanted = [disc.number for disc in release.discs] if release else []
    wanted += [disc.number for disc in discs]
    if unripped := sorted(set(wanted) - complete):
        return f"rip CD{unripped[0]}"
    if not all(track.up_to_date for disc in discs for track in disc.tracks):
        return "encode"
    try:
        tagged = release is not None and is_tagged(release, discs)
    except (MutagenError, OSError):
        tagged = False
    return "import" if tagged else "tag"


def _placeholders(config: Config, releases: list[db.ReleaseRow]) -> list[str]:
    if not config.archive_dir.is_dir():
        return [f"Empty placeholders: unknown, no archive directory at {config.archive_dir}"]
    empty: list[Path] = []
    for row in releases:
        if row.state is db.State.PLACEHOLDER and row.path is not None:
            directory = config.archive_dir / row.path
            if directory.is_dir() and not holds_flac(directory):
                empty.append(directory)
    return [f"Empty placeholders: {len(empty)}", *(f"  {path}" for path in sorted(empty))]


def _missing(
    connection: sqlite3.Connection, releases: list[db.ReleaseRow], listed: bool
) -> list[str]:
    archived = {row.discogs_id for row in releases if row.state is db.State.PRESENT}
    missing = [
        item
        for item in db.list_collection(connection)
        if item.discogs_id not in archived and _is_cd(item.formats)
    ]
    lines = [f"Collection CDs not yet in the archive: {len(missing)}"]
    if listed:
        for item in sorted(missing, key=lambda i: (i.artist.casefold(), i.title.casefold())):
            lines.append(
                f"  {item.discogs_id}  [{item.catno or 'none'}] {item.artist} - {item.title}"
            )
    elif missing:
        lines[0] += " (list them with --missing)"
    return lines


def _is_cd(formats: str) -> bool:
    """Whether a `collection.formats` value names a CD among its formats."""
    return any(name in CD_FORMATS for name in _format_names(formats))


def _format_names(formats: str) -> list[str]:
    return [entry.split(", ")[0] for entry in formats.split(SEPARATOR)]


def _ungraded(connection: sqlite3.Connection, listed: bool) -> list[str]:
    """Copies in the collection without both a media and a sleeve grade. Notes do not count."""
    copies = db.list_collection_instances(connection)
    items = {item.discogs_id: item for item in db.list_collection(connection)}
    # A sync caches every copy of every release, and `grade` every copy of the release it grades,
    # so a cached release without a cached copy means the copies are not all known: the database
    # was migrated, and perhaps a release graded, but the collection has not been synced since.
    synced = {copy.discogs_id for copy in copies}
    if any(discogs_id not in synced for discogs_id in items):
        return ["Collection items without a grade: unknown (run spindle collection sync)"]
    ungraded = [
        (copy, items.get(copy.discogs_id) or db.CollectionRow(discogs_id=copy.discogs_id))
        for copy in copies
        if not (copy.media_condition and copy.sleeve_condition)
    ]
    counts = Counter(_group(item) for _, item in ungraded)
    line = f"Collection items without a grade: {len(ungraded)}"
    if parts := [f"{group}: {counts[group]}" for group in _GROUPS if counts[group]]:
        line += f" ({', '.join(parts)})"
    lines = [line]
    if listed:
        for copy, item in sorted(
            ungraded,
            key=lambda pair: (
                _GROUPS.index(_group(pair[1])),
                pair[1].artist.casefold(),
                pair[1].title.casefold(),
            ),
        ):
            lines.append(
                f"  {item.discogs_id}  [{item.catno or 'none'}] {item.artist} - {item.title}  "
                f"media: {short_code(copy.media_condition)}, "
                f"sleeve: {short_code(copy.sleeve_condition)}"
            )
    elif ungraded:
        lines[0] += " (list them with --ungraded)"
    return lines


def _group(item: db.CollectionRow) -> str:
    names = _format_names(item.formats)
    if any(name in CD_FORMATS for name in names):
        return "CD"
    return "Vinyl" if "Vinyl" in names else "other"


def _unidentified(releases: list[db.ReleaseRow]) -> list[str]:
    count = sum(row.discogs_id is None and row.path is not None for row in releases)
    hint = " (match them with `spindle backfill`)" if count else ""
    return [f"Releases without a Discogs ID: {count}{hint}"]
