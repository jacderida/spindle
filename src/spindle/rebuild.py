"""Regenerating release rows from the archive: `spindle db rebuild`."""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from spindle import db
from spindle.archive import ScannedRelease, scan


@dataclass
class RebuildReport:
    present: int = 0
    placeholder: int = 0
    with_id: int = 0
    without_id: int = 0
    warnings: list[str] = field(default_factory=list)


def rebuild(connection: sqlite3.Connection, archive_dir: Path) -> RebuildReport:
    """Upsert a release row, keyed on path, for every release directory in the archive.

    Rows are never deleted, and discs and tracks are not touched.
    """
    # Scan first, so that the database is not locked while files are read.
    scanned = list(scan(archive_dir))
    report = RebuildReport()
    with db.transaction(connection):
        _apply(connection, scanned, report)
    return report


def _apply(
    connection: sqlite3.Connection, scanned: Iterable[ScannedRelease], report: RebuildReport
) -> None:
    for release in scanned:
        if release.parsed is None:
            report.warnings.append(f"{release.relative_path}: unrecognised directory name")
        if release.tag_error is not None:
            report.warnings.append(f"Cannot read tags: {release.tag_error}")

        existing = db.get_release_by_path(connection, release.relative_path)
        row = row_from_scan(release, existing)
        row = identify_from_tags(connection, release, row, report.warnings)
        db.upsert_release(connection, row)

        if row.state is db.State.PRESENT:
            report.present += 1
        else:
            report.placeholder += 1
        if row.discogs_id is None:
            report.without_id += 1
        else:
            report.with_id += 1


def row_from_scan(release: ScannedRelease, existing: db.ReleaseRow | None) -> db.ReleaseRow:
    """The row to store, apart from the Discogs ID.

    Each descriptive column comes from the tags. Without a tag, a value already stored is kept,
    since the directory name is only a sanitised copy; the name is used only to fill a gap.
    Origin, match details and the review document are never changed on an existing row.
    """
    tags, parsed = release.tags, release.parsed
    row = existing or db.ReleaseRow(path=release.relative_path)
    label_dir, _, name = release.relative_path.partition("/")

    catno = _first_known(tags.catno, tags.description_catno)
    if catno is None:
        catno = existing.catno if existing else (parsed.catno if parsed else "")

    return replace(
        row,
        state=release.state,
        label=_first_known(tags.label, tags.description_label, row.label or None, label_dir),
        catno=catno,
        album_artist=tags.album_artist or row.album_artist or (parsed.artist if parsed else ""),
        title=tags.album or row.title or (parsed.title if parsed else name),
        # The directory holds the pressing year. DATE is the original year, so it is not used.
        year=parsed.year if parsed else row.year,
    )


def _first_known(*values: str | None) -> str | None:
    return next((value for value in values if value is not None), None)


def identify_from_tags(
    connection: sqlite3.Connection,
    release: ScannedRelease,
    row: db.ReleaseRow,
    warnings: list[str],
) -> db.ReleaseRow:
    """Take the Discogs ID from the tag, if there is one that can be used."""
    tag = release.tags.discogs_release_id
    if tag is None:
        return row
    text = tag.strip()
    if not (text.isascii() and text.isdigit() and int(text) > 0):
        warnings.append(f"{release.relative_path}: DISCOGS_RELEASE_ID is not an ID: {tag!r}")
        return row
    discogs_id = int(text)

    holder = db.get_release_by_discogs_id(connection, discogs_id)
    if holder is not None and holder.path != release.relative_path:
        where = holder.path or "a release not yet in the archive"
        warnings.append(
            f"{release.relative_path}: release ID {discogs_id} already belongs to {where}; "
            "not recorded"
        )
        return row

    if row.discogs_id not in (None, discogs_id):
        row = replace(row, master_id=None)  # it described the previous release
    return replace(row, discogs_id=discogs_id, match_method=row.match_method or db.MatchMethod.TAGS)
