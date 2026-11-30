"""Whether a release is already in the archive: `spindle check`.

The database says where to look; the filesystem decides what is there.
"""

import sqlite3
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from spindle import db
from spindle.model import Release
from spindle.naming import NO_LABEL


class CheckError(Exception):
    """The archive cannot be checked."""


class Outcome(StrEnum):
    PRESENT = "present"
    PLACEHOLDER = "placeholder"
    OTHER_PRESSING = "other-pressing"
    POSSIBLE_MATCH = "possible-match"
    ABSENT = "absent"


@dataclass(frozen=True)
class CheckResult:
    outcome: Outcome
    paths: tuple[Path, ...] = ()  # existing release directories; empty only when absent
    warnings: tuple[str, ...] = ()


def holds_flac(directory: Path) -> bool:
    return any(path.suffix.lower() == ".flac" and path.is_file() for path in directory.rglob("*"))


def check_release(
    connection: sqlite3.Connection, archive_dir: Path, release: Release
) -> CheckResult:
    # Without this an unmounted disk would make every release look absent.
    if not archive_dir.is_dir():
        raise CheckError(f"No archive directory at {archive_dir}")
    warnings: list[str] = []

    def existing(rows: list[db.ReleaseRow]) -> tuple[Path, ...]:
        """The directories of the rows that are in the archive."""
        found = []
        for row in rows:
            if row.path is None:  # still in staging
                continue
            directory = archive_dir / row.path
            if directory.is_dir():
                found.append(directory)
            else:
                warnings.append(f"The database lists {directory}, which does not exist.")
        return tuple(found)

    def result(outcome: Outcome, paths: tuple[Path, ...] = ()) -> CheckResult:
        return CheckResult(outcome, paths, tuple(warnings))

    row = db.get_release_by_discogs_id(connection, release.discogs_id)
    if row is not None and (paths := existing([row])):
        return result(Outcome.PRESENT if holds_flac(paths[0]) else Outcome.PLACEHOLDER, paths)

    if release.master_id is not None:
        others = [
            other
            for other in db.find_releases_by_master_id(connection, release.master_id)
            if other.discogs_id != release.discogs_id
        ]
        if paths := existing(others):
            return result(Outcome.OTHER_PRESSING, paths)

    unmatched = [
        other
        for other in db.find_releases_by_label_catno(
            connection, release.label or NO_LABEL, release.catno
        )
        if other.discogs_id is None
    ]
    if paths := existing(unmatched):
        return result(Outcome.POSSIBLE_MATCH, paths)
    return result(Outcome.ABSENT)
