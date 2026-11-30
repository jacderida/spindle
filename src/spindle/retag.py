"""Reviewing, retagging and renaming one release already in the archive: `spindle retag`.

Nothing is written, to the files or the database, until the review is accepted and the renames are
confirmed: the ID put on the release's row and the accepted review are kept in a transaction that
is rolled back if the user stops. Tags are written before files move, so an interruption after
confirmation leaves correct tags under old names, and running `retag` again finishes the job.
"""

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path, PurePath

from mutagen import MutagenError
from mutagen.flac import FLAC

from spindle import db
from spindle.archive import COVER_NAME, ScannedRelease, scan_release
from spindle.config import Config
from spindle.model import Release
from spindle.naming import NO_LABEL, clean_catno, release_dir, track_path
from spindle.rebuild import row_from_scan
from spindle.review import Ask, Echo, Editor, review_release
from spindle.tagging import TrackKey, image_type, write_tags

DIRECTORY_MODE = 0o755

_LEADING_NUMBER = re.compile(r"\s*(\d+)")
_TEMPORARY = ".spindle-retag-{}.flac"


class RetagError(Exception):
    """The release cannot be retagged as asked. Nothing has been changed."""


@dataclass(frozen=True)
class Rename:
    source: Path
    destination: Path


def retag_release(
    config: Config,
    connection: sqlite3.Connection,
    path: Path,
    *,
    discogs_id: int | None,
    fetch: Callable[[int], Release],
    download: Callable[[str], bytes],
    editor: Editor,
    ask: Ask,
    confirm: Callable[[str], bool],
    echo: Echo,
    cover: bool = False,
) -> Path:
    """Review the release, then rewrite its tags and names. Returns its directory afterwards."""
    archive_dir = config.archive_dir
    scanned = _scanned(archive_dir, path)
    if not scanned.discs:
        raise RetagError(f"{scanned.path} holds no FLAC files to retag.")
    if scanned.tag_error is not None:
        raise RetagError(f"Cannot read tags: {scanned.tag_error}")

    discogs_id, method = _discogs_id(connection, scanned, discogs_id, ask)
    # Everything up to the confirmation is undone if the user stops, or anything fails. The review
    # saves itself inside this transaction too.
    with db.transaction(connection):
        # The review saves itself to the row holding this ID, so that must be this release's row.
        row = _claim(connection, scanned, discogs_id, method)
        release, files, target, renames, picture = _prepare(
            archive_dir,
            scanned,
            connection=connection,
            discogs_id=discogs_id,
            fetch=fetch,
            download=download,
            editor=editor,
            ask=ask,
            echo=echo,
            cover=cover,
        )
        if not confirm("Write the tags" + (" and rename" if renames else "") + "?"):
            raise RetagError("Stopped. Nothing was written, including the review.")
    # Committed: the files are about to carry this ID and review, so the row must too.

    write_tags(release, files, picture, keep_pictures=not cover)
    if picture is not None:
        (scanned.path / COVER_NAME).write_bytes(picture)
    _rename(scanned.path, target, renames)
    _record(connection, row, release, target.relative_to(archive_dir).as_posix())
    echo(f"Retagged {target}")
    return target


def _prepare(
    archive_dir: Path,
    scanned: ScannedRelease,
    *,
    connection: sqlite3.Connection,
    discogs_id: int,
    fetch: Callable[[int], Release],
    download: Callable[[str], bytes],
    editor: Editor,
    ask: Ask,
    echo: Echo,
    cover: bool,
) -> tuple[Release, dict[TrackKey, Path], Path, list[Rename], bytes | None]:
    """Review the release and plan its renames, showing them. Changes no file."""
    shape = {number: len(files) for number, files in scanned.discs.items()}
    release = review_release(
        discogs_id,
        shape,
        connection=connection,
        fetch=fetch,
        archive_dir=archive_dir,
        editor=editor,
        ask=ask,
        echo=echo,
    )
    files = map_files(scanned, release)
    target = archive_dir / release_dir(release)
    renames = _plan(scanned, release, files, target)
    _refuse_to_overwrite(scanned.path, target, renames)

    picture = _cover(release, download) if cover else None
    if renames:
        echo("These will be renamed:")
        for rename in renames:
            echo(f"  {_shown(archive_dir, rename.source)}")
            echo(f"    -> {_shown(archive_dir, rename.destination)}")
    else:
        echo("Every name is already right.")
    return release, files, target, renames, picture


def _scanned(archive_dir: Path, path: Path) -> ScannedRelease:
    # A relative path may be from here or from the archive root.
    if not path.is_absolute() and not path.exists():
        path = archive_dir / path
    resolved = path.resolve()
    if not resolved.is_dir() or resolved.parent.parent != archive_dir.resolve():
        raise RetagError(f"Not a release directory in {archive_dir}: {path}")
    return scan_release(archive_dir / resolved.parent.name / resolved.name)


def _discogs_id(
    connection: sqlite3.Connection, scanned: ScannedRelease, given: int | None, ask: Ask
) -> tuple[int, db.MatchMethod]:
    """The release ID, and how it would be matched if the row does not say already."""
    row = db.get_release_by_path(connection, scanned.relative_path)
    known = row.discogs_id if row is not None else None
    method = row.match_method if row is not None else None
    if known is None and (known := _positive(scanned.tags.discogs_release_id)) is not None:
        method = db.MatchMethod.TAGS
    if known is not None:
        if given is not None and given != known:
            raise RetagError(
                f"{scanned.relative_path} is release {known}, not {given}. "
                "To match it again, run `spindle backfill --redo`."
            )
        return known, method or db.MatchMethod.TAGS
    if given is None:
        given = _positive(ask("Discogs release ID (blank to stop)").strip().removeprefix("r"))
        if given is None:
            raise RetagError("No release ID given. Nothing was changed.")
    return given, db.MatchMethod.MANUAL


def _positive(value: str | None) -> int | None:
    if value is None:
        return None
    value = value.strip()
    return int(value) if value.isascii() and value.isdigit() and int(value) > 0 else None


def _claim(
    connection: sqlite3.Connection,
    scanned: ScannedRelease,
    discogs_id: int,
    method: db.MatchMethod,
) -> db.ReleaseRow:
    """Put the ID on the release's own row, found by path, creating the row if need be."""
    with db.transaction(connection):
        existing = db.get_release_by_path(connection, scanned.relative_path)
        holder = db.get_release_by_discogs_id(connection, discogs_id)
        if holder is not None and (existing is None or holder.id != existing.id):
            where = holder.path or "a release not yet in the archive"
            raise RetagError(f"Release {discogs_id} already belongs to {where}.")
        row = existing or row_from_scan(scanned, None)
        if row.discogs_id == discogs_id:
            return row
        return db.upsert_release(
            connection,
            replace(
                row,
                discogs_id=discogs_id,
                master_id=None,
                match_method=method,
                review_toml=None,
                review_accepted_at=None,
            ),
        )


# Mapping files to tracks


def map_files(scanned: ScannedRelease, release: Release) -> dict[TrackKey, Path]:
    """Which file holds which track of the release.

    By the `DISCNUMBER` and `TRACKNUMBER` tags when every file has them, otherwise disc by disc:
    by `TRACKNUMBER`, by a leading number in the file name, or by sorted order.
    """
    wanted = {(disc.number, track.number) for disc in release.discs for track in disc.tracks}
    found = sum(len(files) for files in scanned.discs.values())
    if found != len(wanted):
        raise RetagError(
            f"The release lists {len(wanted)} tracks, but the directory holds {found} FLAC files."
        )

    numbers = {path: _tag_numbers(path) for files in scanned.discs.values() for path in files}
    if all(disc is not None and track is not None for disc, track in numbers.values()):
        mapping = {path: (disc, track) for path, (disc, track) in numbers.items()}
        how = "the DISCNUMBER and TRACKNUMBER tags"
    else:
        mapping = {}
        for disc, files in scanned.discs.items():
            mapping |= _map_disc(disc, files, {path: numbers[path][1] for path in files})
        how = "track numbers"

    files: dict[TrackKey, Path] = {}
    for path, key in sorted(mapping.items()):
        if key in files:
            raise RetagError(
                f"By {how}, both {files[key].name} and {path.name} are disc {key[0]}, "
                f"track {key[1]}."
            )
        files[key] = path
    missing = sorted(wanted - set(files))
    if missing:
        names = ", ".join(f"disc {disc} track {track}" for disc, track in missing)
        raise RetagError(f"By {how}, no file holds {names}.")
    return files


def _map_disc(disc: int, files: list[Path], tagged: dict[Path, int | None]) -> dict[Path, TrackKey]:
    if all(number is not None for number in tagged.values()):
        return {path: (disc, number) for path, number in tagged.items() if number is not None}
    by_name = {path: _name_number(path) for path in files}
    if all(number is not None for number in by_name.values()):
        return {path: (disc, number) for path, number in by_name.items() if number is not None}
    return {path: (disc, number) for number, path in enumerate(sorted(files), 1)}


def _tag_numbers(path: Path) -> tuple[int | None, int | None]:
    try:
        tags = FLAC(path).tags
    except (MutagenError, OSError, ValueError) as error:
        raise RetagError(f"Cannot read {path}: {error}") from error
    if tags is None:
        return None, None

    def number(name: str) -> int | None:
        values = tags.get(name)
        return _positive(values[0].partition("/")[0]) if values else None

    return number("DISCNUMBER"), number("TRACKNUMBER")


def _name_number(path: Path) -> int | None:
    match = _LEADING_NUMBER.match(path.name)
    return int(match[1]) if match and int(match[1]) > 0 else None


# Renaming


def _plan(
    scanned: ScannedRelease, release: Release, files: dict[TrackKey, Path], target: Path
) -> list[Rename]:
    """Every rename, of the directory first and then of the files within it."""
    renames = []
    if target != scanned.path:
        renames.append(Rename(scanned.path, target))
    archive_dir = scanned.path.parent.parent
    for disc in release.discs:
        for track in disc.tracks:
            source = files[disc.number, track.number]
            destination = archive_dir / track_path(release, disc, track)
            # Shown as it will be after the directory has moved.
            moved = target / source.relative_to(scanned.path)
            if moved != destination:
                renames.append(Rename(moved, destination))
    return renames


def _refuse_to_overwrite(source: Path, target: Path, renames: list[Rename]) -> None:
    if target != source and _occupied(target, source):
        raise RetagError(f"{target} already exists. Nothing was changed.")
    moving = {rename.source for rename in renames}
    for rename in renames:
        if rename.destination == target:
            continue
        # Before the directory moves, files are still under their old directory.
        now = source / rename.destination.relative_to(target)
        if now.exists() and rename.destination not in moving:
            raise RetagError(f"{rename.destination} already exists. Nothing was changed.")


def _occupied(target: Path, source: Path) -> bool:
    """Whether the target exists as anything other than the source under another case."""
    if not target.exists():
        return False
    try:
        return not target.samefile(source)
    except OSError:
        return True


def _rename(source: Path, target: Path, renames: list[Rename]) -> None:
    files = [rename for rename in renames if rename.destination != target]
    if target != source:
        if not target.parent.is_dir():
            target.parent.mkdir()
            target.parent.chmod(DIRECTORY_MODE)
        source.rename(target)
    # Through temporary names first, so that two tracks can swap names.
    staged = []
    for index, rename in enumerate(files):
        temporary = rename.source.with_name(_TEMPORARY.format(index))
        rename.source.rename(temporary)
        staged.append((temporary, rename.destination))
    for temporary, destination in staged:
        if not destination.parent.is_dir():
            destination.parent.mkdir()
            destination.parent.chmod(DIRECTORY_MODE)
        temporary.rename(destination)
    # Disc directories emptied by a change in the number of discs, then an emptied label.
    for directory in sorted({rename.source.parent for rename in files}, reverse=True):
        if directory != target and directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
    if target != source and source.parent.is_dir() and not any(source.parent.iterdir()):
        source.parent.rmdir()


def _shown(archive_dir: Path, path: Path) -> str:
    text = str(PurePath(path).relative_to(archive_dir))
    return "".join(c if c.isprintable() else " " for c in text)


def _cover(release: Release, download: Callable[[str], bytes]) -> bytes:
    if release.cover_url is None:
        raise RetagError("Discogs has no cover image for this release; run without --cover.")
    data = download(release.cover_url)
    if image_type(data) is None:
        raise RetagError(f"The cover at {release.cover_url} is not a JPEG or PNG image.")
    return data


def _record(
    connection: sqlite3.Connection, row: db.ReleaseRow, release: Release, path: str
) -> None:
    with db.transaction(connection):
        current = db.get_release(connection, row.id) if row.id is not None else None
        current = current or row
        # A stale row for the new path, such as a placeholder's, gives way.
        holder = db.get_release_by_path(connection, path)
        if holder is not None and holder.id != current.id:
            if db.list_discs(connection, holder.id):
                db.upsert_release(connection, replace(holder, path=None, state=db.State.STAGING))
            else:
                db.delete_release(connection, holder.id)
        db.upsert_release(
            connection,
            replace(
                current,
                path=path,
                state=db.State.PRESENT,
                master_id=release.master_id,
                label=release.label or NO_LABEL,
                catno=clean_catno(release.catno),
                album_artist=release.album_artist,
                title=release.title,
                year=release.year,
            ),
        )
