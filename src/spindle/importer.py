"""Moving a tagged release from staging into the archive: `spindle import`.

The CD will be sold afterwards, so staging, WAVs included, is deleted only once the files are in
the archive and the database records them.

`import.json` in the release's staging directory marks an import that has started. It lets an
interrupted one be run again: FLACs already at their destination are then known to be its own.

A placeholder, an empty release directory for a CD owned but never ripped, is renamed to the
computed name and then filled, so that no orphan is left beside the release under a name the
naming rules would no longer produce. Tidying never costs the import: if the rename cannot be
done, the release is filed at the computed path and the placeholder is left where it is.
"""

import contextlib
import errno
import filecmp
import json
import os
import shutil
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from mutagen.flac import FLAC

from spindle import db
from spindle.archive import COVER_NAME
from spindle.check import holds_flac
from spindle.config import Config
from spindle.discogs import DiscogsError
from spindle.grading import GradingError, PendingGrades, SaveGrades, UnclearCopy
from spindle.model import Release
from spindle.naming import NO_LABEL, clean_catno, release_dir, track_filename, track_path
from spindle.review import document_problems, saved_review
from spindle.staging import StagedDisc, release_directory, staged_discs
from spindle.tagging import track_tags

IMPORT_MARKER = "import.json"
FILE_MODE = 0o644
DIRECTORY_MODE = 0o755


class ImportFailed(Exception):
    """The release cannot be imported."""


@dataclass(frozen=True)
class _File:
    source: Path  # in staging
    destination: Path  # in the archive


def accepted_review(connection: sqlite3.Connection, discogs_id: int) -> Release | None:
    """The review the user accepted, if there is one."""
    row = db.get_release_by_discogs_id(connection, discogs_id)
    if row is None or row.review_accepted_at is None:
        return None
    return saved_review(connection, discogs_id)


def import_started(config: Config, discogs_id: int) -> bool:
    """Whether an import of what is now in staging was begun and not finished."""
    return _marked_target(config, discogs_id) is not None


def is_tagged(release: Release, discs: list[StagedDisc]) -> bool:
    """Whether staging holds every disc of the release, tagged and named as `tag` leaves it."""
    try:
        _plan(release, discs, Path(), resumed=False)
    except ImportFailed:
        return False
    return True


def import_release(
    config: Config,
    connection: sqlite3.Connection,
    discogs_id: int,
    *,
    add_to_collection: Callable[[int], int | None],
    save_grades: SaveGrades,
    confirm: Callable[[str], bool],
    echo: Callable[[str], None],
    force: bool = False,
    yes: bool = False,
    collection_answer: bool | None = None,
    grades: PendingGrades | None = None,
) -> Path:
    """Move the release into the archive, record it and delete its staging directory.

    If it is not in the cached collection, `collection_answer` says whether to add it. Without
    one, `confirm` is asked, unless `yes`, which does not add.

    `grades`, as `add` asked for them, are then written to the Discogs collection. They are read
    by the caller beforehand, because they are kept in staging, which this deletes. From the
    moment the release is recorded until they are written, or the failure has been reported, they
    are kept in the database instead, with an add to the collection already agreed, so that an
    interruption cannot lose either: see `finish_collection`.
    """
    release = accepted_review(connection, discogs_id)
    if release is None or document_problems(release):
        raise ImportFailed(f"No accepted review. Run `spindle tag {discogs_id}` first.")
    discs = staged_discs(config, discogs_id)
    # Without this an unmounted disk would be silently written around.
    if not config.archive_dir.is_dir():
        raise ImportFailed(f"No archive directory at {config.archive_dir}")

    relative = release_dir(release)
    target = config.archive_dir / relative
    resumed = _marked_target(config, discogs_id) == relative.as_posix()
    files = _plan(release, discs, config.archive_dir, resumed=resumed)
    _refuse_to_overwrite(config, connection, discogs_id, target, files, resumed, force)

    if (placeholder := _placeholder(config, connection, discogs_id, target)) is not None:
        _rename_placeholder(placeholder, target, archive_dir=config.archive_dir, echo=echo)

    staging = release_directory(config, discogs_id)
    marker = staging / IMPORT_MARKER
    marker.write_text(json.dumps({"target": relative.as_posix()}) + "\n", encoding="utf-8")
    cover = _File(staging / COVER_NAME, target / COVER_NAME)
    _move_all(target, [*files, cover] if cover.source.is_file() else files)

    answer = False if yes and collection_answer is None else collection_answer
    owed = db.PendingCollectionRow(
        discogs_id=discogs_id,
        # An answer asked for later, by `confirm`, is not known yet, so it cannot be kept.
        add_to_collection=answer is True and db.get_collection_item(connection, discogs_id) is None,
        instance_id=grades.instance_id if grades is not None else None,
        changes=json.dumps(grades.changes) if grades is not None and grades.changes else None,
    )
    with db.transaction(connection):
        _record(connection, release, relative.as_posix())
        if owed.add_to_collection or owed.changes is not None:
            db.upsert_pending_collection(connection, owed)
    _delete_staging(staging, echo)
    echo(f"Imported to {target}")
    if owed.add_to_collection:
        _start_add(connection, owed)
    added = _offer_collection(
        connection,
        discogs_id,
        add_to_collection=add_to_collection,
        confirm=confirm,
        echo=echo,
        answer=answer,
    )
    if owed.changes is None:
        _forget(connection, discogs_id)
        return target
    instance_id = owed.instance_id if owed.instance_id is not None else added
    # Done with the add, so that if interrupted now, it is not made again and the copy just added
    # is still the one graded.
    _keep(connection, replace(owed, add_to_collection=False, instance_id=instance_id))
    _save_grades(discogs_id, instance_id, json.loads(owed.changes), save=save_grades, echo=echo)
    _forget(connection, discogs_id)
    return target


def finish_collection(
    connection: sqlite3.Connection,
    discogs_id: int,
    *,
    add_to_collection: Callable[[int], int | None],
    collection_copies: Callable[[int], list[db.CollectionInstanceRow]],
    save_grades: SaveGrades,
    echo: Callable[[str], None],
) -> bool:
    """Finish what an interrupted import owed the collection. Returns whether it owed anything.

    An add never sent is made, as the import would have made it. One that was in flight may have
    reached Discogs, and making it again would leave a second copy, so the collection is read first.
    With no copy, the add is made. Copies there are the add's own only when grades for the new copy
    were asked while the collection held none; otherwise they may have been there before, the
    cache having missed them, so which it is is reported rather than guessed.
    """
    owed = db.get_pending_collection(connection, discogs_id)
    if owed is None:
        return False
    instance_id = owed.instance_id
    if owed.add_to_collection:
        copies = []
        if owed.add_started:
            try:
                copies = collection_copies(discogs_id)
            except DiscogsError as error:
                echo(
                    f"Warning: could not read your Discogs collection: {error}\n"
                    "It is still to be added to it and graded. "
                    f"Run: spindle add --id {discogs_id} --resume"
                )
                return True
        landed = owed.changes is not None and owed.instance_id is None
        if not copies:
            _start_add(connection, owed)
            added = _add(discogs_id, add_to_collection, echo)
            instance_id = instance_id if instance_id is not None else added
        elif not landed:
            echo(
                "Warning: the import was interrupted while adding the release to your Discogs "
                f"collection, which now holds {len(copies)} "
                f"{'copy' if len(copies) == 1 else 'copies'} of it. They may all have been there "
                "before, so it is not added again. Check your collection, and add it there if "
                "the new copy is missing."
            )
        owed = replace(owed, add_to_collection=False, add_started=False, instance_id=instance_id)
        _keep(connection, owed)
    if owed.changes is not None:
        _save_grades(discogs_id, instance_id, json.loads(owed.changes), save=save_grades, echo=echo)
    _forget(connection, discogs_id)
    return True


def _start_add(connection: sqlite3.Connection, owed: db.PendingCollectionRow) -> None:
    """Record that the add is about to be sent, before it is.

    Not suppressed: an add made without this record could be made a second time on resume.
    """
    db.upsert_pending_collection(connection, replace(owed, add_started=True))


def _keep(connection: sqlite3.Connection, owed: db.PendingCollectionRow) -> None:
    # A failure here only loses the progress since the row was first kept.
    with contextlib.suppress(db.DatabaseError, sqlite3.Error):
        db.upsert_pending_collection(connection, owed)


def _forget(connection: sqlite3.Connection, discogs_id: int) -> None:
    # Done, or the failure reported. A row left behind only means that `add --resume` reads the
    # collection again and writes the same grades again.
    with contextlib.suppress(db.DatabaseError, sqlite3.Error):
        db.delete_pending_collection(connection, discogs_id)


def _placeholder(
    config: Config, connection: sqlite3.Connection, discogs_id: int, target: Path
) -> Path | None:
    """The release's own empty directory, when it is somewhere other than the computed target.

    It is a placeholder for a CD owned but never ripped. A directory holding a FLAC is a release
    in its own right and is left alone, as is one already in the right place. Once a run has
    renamed it the row still names the old path, but that path has gone, so a second run finds
    nothing to rename.
    """
    row = db.get_release_by_discogs_id(connection, discogs_id)
    if row is None or row.path is None:
        return None
    directory = config.archive_dir / row.path
    if directory == target or not directory.is_dir() or holds_flac(directory):
        return None
    return directory


def _rename_placeholder(
    placeholder: Path, target: Path, *, archive_dir: Path, echo: Callable[[str], None]
) -> None:
    """Move the placeholder to the computed name, so that it is filled instead of orphaned.

    Tidying may not cost the import: anything that goes wrong leaves the placeholder where it is
    and says so, and the release is then filed at the computed path as before. A label directory
    this creates is the one the import goes on to use either way.
    """
    if target.exists():
        echo(f"Warning: {target} already exists, so the placeholder {placeholder} is left behind.")
        return
    echo(f"Renaming the placeholder {placeholder} to {target}")
    label = target.parent
    try:
        if not label.is_dir():
            label.mkdir()
            label.chmod(DIRECTORY_MODE)  # an existing label directory is left as it is
        placeholder.rename(target)
    except OSError as error:
        echo(
            f"Warning: could not rename the placeholder {placeholder}: {error}. "
            f"Importing to {target} and leaving it behind."
        )
        return
    # The release has left its old label directory. `rmdir` refuses one that still holds anything,
    # and the archive root itself is never a label directory.
    if placeholder.parent != archive_dir:
        with contextlib.suppress(OSError):
            placeholder.parent.rmdir()


def _marked_target(config: Config, discogs_id: int) -> str | None:
    directory = release_directory(config, discogs_id)
    marker = directory / IMPORT_MARKER
    try:
        started = marker.stat().st_mtime_ns
        target = json.loads(marker.read_text(encoding="utf-8"))["target"]
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return None
    # A disc ripped again since then makes the marker describe something else.
    if any(wav.stat().st_mtime_ns > started for wav in directory.glob("CD*/*.wav")):
        return None
    return target


def _plan(
    release: Release, discs: list[StagedDisc], archive_dir: Path, *, resumed: bool
) -> list[_File]:
    """Where each staged FLAC goes. Fails unless every disc of the release is there and tagged."""
    discogs_id = release.discogs_id
    staged = {disc.number: disc for disc in discs}
    extra = sorted(set(staged) - {disc.number for disc in release.discs})
    if extra:
        # Deleting staging afterwards would lose these rips.
        names = ", ".join(f"CD{number}" for number in extra)
        raise ImportFailed(
            f"Staging holds {names}, which the release does not list. "
            f"Run `spindle tag {discogs_id} --review`."
        )
    for disc in release.discs:
        if disc.number not in staged or not staged[disc.number].complete:
            raise ImportFailed(
                f"CD{disc.number} is not ripped: run `spindle rip {discogs_id} --disc "
                f"{disc.number}`."
            )
    files = []
    for disc in release.discs:
        found = staged[disc.number]
        untagged = ImportFailed(
            f"CD{disc.number} is not tagged as reviewed: run `spindle tag {discogs_id}`."
        )
        if len(found.tracks) != len(disc.tracks):
            raise untagged
        for track, staged_track in zip(disc.tracks, found.tracks, strict=True):
            source = found.directory / track_filename(track)
            destination = archive_dir / track_path(release, disc, track)
            if any(flac != source for flac in staged_track.flacs):
                raise untagged
            present = source if source.is_file() else destination if resumed else None
            if present is None or not _has_tags(present, track_tags(release, disc, track)):
                raise untagged
            files.append(_File(source, destination))
    return files


def _has_tags(path: Path, wanted: dict[str, str]) -> bool:
    if not path.is_file():
        return False
    tags = FLAC(path).tags
    return tags is not None and sorted((key.upper(), value) for key, value in tags) == sorted(
        wanted.items()
    )


def _refuse_to_overwrite(
    config: Config,
    connection: sqlite3.Connection,
    discogs_id: int,
    target: Path,
    files: list[_File],
    resumed: bool,
    force: bool,
) -> None:
    ours = {file.destination for file in files if resumed and _already_moved(file)}
    occupied = target.is_dir() and any(
        path.suffix.lower() == ".flac" and path.is_file() and path not in ours
        for path in target.rglob("*")
    )
    if occupied and not force:
        raise ImportFailed(f"{target} already holds FLAC files. Use --force to import into it.")
    row = db.get_release_by_discogs_id(connection, discogs_id)
    if row is not None and row.path is not None:
        recorded = config.archive_dir / row.path
        if recorded != target and recorded.is_dir() and holds_flac(recorded) and not force:
            raise ImportFailed(
                f"The release is already in the archive at {recorded}. "
                f"Use --force to import another copy to {target}."
            )


def _already_moved(file: _File) -> bool:
    """Whether a resumed import has put this file in place, wholly or by copying."""
    if not file.source.is_file():
        return True
    return file.destination.is_file() and filecmp.cmp(file.source, file.destination, shallow=False)


def _move_all(target: Path, files: list[_File]) -> None:
    label = target.parent
    if not label.is_dir():
        label.mkdir()
        label.chmod(DIRECTORY_MODE)  # an existing label directory is left as it is
    for directory in dict.fromkeys([target, *(file.destination.parent for file in files)]):
        directory.mkdir(exist_ok=True)
        directory.chmod(DIRECTORY_MODE)
    for file in files:
        if file.source.is_file():
            _move(file.source, file.destination)
        file.destination.chmod(FILE_MODE)


def _move(source: Path, destination: Path) -> None:
    try:
        source.replace(destination)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        # Another filesystem. The copy takes its name only once it is complete and on disk.
        partial = destination.with_name(destination.name + ".partial")
        try:
            shutil.copy2(source, partial)
            with partial.open("rb") as file:
                os.fsync(file.fileno())
            partial.replace(destination)
        finally:
            partial.unlink(missing_ok=True)
        source.unlink()


def _record(connection: sqlite3.Connection, release: Release, path: str) -> None:
    with db.transaction(connection):
        row = db.get_release_by_discogs_id(connection, release.discogs_id) or db.ReleaseRow(
            discogs_id=release.discogs_id
        )
        # Another row for this directory, such as an unmatched placeholder, gives way. One with
        # rip results is kept, but no longer points here.
        holder = db.get_release_by_path(connection, path)
        if holder is not None and holder.id != row.id:
            if db.list_discs(connection, holder.id):
                db.upsert_release(connection, replace(holder, path=None, state=db.State.STAGING))
            else:
                db.delete_release(connection, holder.id)
        db.upsert_release(
            connection,
            replace(
                row,
                path=path,
                origin=db.Origin.CD,
                state=db.State.PRESENT,
                match_method=db.MatchMethod.RIP,
                match_explanation=None,
                master_id=release.master_id,
                label=release.label or NO_LABEL,
                catno=clean_catno(release.catno),
                album_artist=release.album_artist,
                title=release.title,
                year=release.year,
            ),
        )


def _delete_staging(staging: Path, echo: Callable[[str], None]) -> None:
    # Renamed first, so that an interrupted deletion cannot leave what looks like work to do.
    doomed = staging.with_name(f"{staging.name}.imported")
    try:
        if doomed.exists():
            shutil.rmtree(doomed)
        staging.rename(doomed)
        shutil.rmtree(doomed)
    except OSError as error:
        # The import itself has succeeded.
        echo(f"Warning: could not delete all of staging: {error}")
        with contextlib.suppress(OSError):
            (staging / IMPORT_MARKER).unlink()


def _offer_collection(
    connection: sqlite3.Connection,
    discogs_id: int,
    *,
    add_to_collection: Callable[[int], int | None],
    confirm: Callable[[str], bool],
    echo: Callable[[str], None],
    answer: bool | None,
) -> int | None:
    """Add the release to the collection if wanted. Returns the new copy's instance ID, if known."""
    if db.get_collection_item(connection, discogs_id) is not None:
        return None
    if answer is None:
        answer = confirm("It is not in your Discogs collection. Add it?")
    if not answer:
        return None
    return _add(discogs_id, add_to_collection, echo)


def _add(
    discogs_id: int,
    add_to_collection: Callable[[int], int | None],
    echo: Callable[[str], None],
) -> int | None:
    """Add the release to the collection. Returns the new copy's instance ID, if known."""
    try:
        instance_id = add_to_collection(discogs_id)
    except DiscogsError as error:
        echo(f"Warning: could not add it to your Discogs collection: {error}")
        return None
    echo("Added to your Discogs collection.")
    return instance_id


def _save_grades(
    discogs_id: int,
    instance_id: int | None,
    changes: Mapping[str, str],
    *,
    save: SaveGrades,
    echo: Callable[[str], None],
) -> None:
    """Write the grades. The import has already succeeded, so a failure only earns a warning.

    Without an instance ID, the only copy in the collection is graded.
    """
    try:
        save(discogs_id, instance_id, changes)
    except UnclearCopy:
        echo(
            "Warning: the grades were not saved, because it is not clear which copy in your "
            f"Discogs collection to grade. Run: spindle grade {discogs_id}"
        )
    except (DiscogsError, GradingError) as error:
        echo(
            f"Warning: could not save the grades to Discogs: {str(error).rstrip('.')}. "
            f"Run: spindle grade {discogs_id}"
        )
    except (db.DatabaseError, sqlite3.Error) as error:
        # Only the cache is written after Discogs, so the grades themselves are saved.
        echo(
            f"Warning: the grades were saved to your Discogs collection, but the local cache "
            f"could not be updated: {error}. Run: spindle collection sync"
        )
    else:
        echo("Grades saved to your Discogs collection.")
