"""Taking one CD from identification to the archive: `spindle add`.

Every question is asked before ripping starts, so that the rest runs unattended.
"""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from mutagen import MutagenError

from spindle import db, tools
from spindle.check import CheckError, CheckResult, Outcome, check_release, holds_flac
from spindle.config import Config, ConfigError
from spindle.discogs import DiscogsError
from spindle.encode import encode_release
from spindle.grading import FIELD_NAMES, PendingGrades, SaveGrades, ask_grades, choose_copy
from spindle.importer import (
    ImportFailed,
    accepted_review,
    finish_collection,
    import_release,
    import_started,
)
from spindle.model import Release
from spindle.naming import release_dir
from spindle.review import (
    Ask,
    Echo,
    Editor,
    ExpectedShape,
    ReviewError,
    document_problems,
    review_release,
    shape_problems,
)
from spindle.rip import RipError, describe_lookup, rip_disc
from spindle.staging import StagedDisc, StagingError, release_directory, staged_discs
from spindle.tag import tag_release
from spindle.toc import Toc, TocError, read_toc
from spindle.unconfirmed import release_block, rip_block
from spindle.verify import DiscLookup, TrackVerdict, Verifier

# The answers to the collection question and the grades, kept in staging until the import, which
# for a set is several runs later.
ANSWERS_NAME = "add.json"

_FAILURES = (
    CheckError,
    ConfigError,
    DiscogsError,
    ImportFailed,
    MutagenError,
    ReviewError,
    RipError,
    StagingError,
    TocError,
    tools.ToolError,
    db.DatabaseError,
    sqlite3.Error,
    OSError,
)


class AddStopped(Exception):
    """`add` did not finish. The message says why, and what to do next."""


@dataclass(frozen=True, kw_only=True)
class AddContext:
    """What `add` needs from outside."""

    config: Config
    connection: sqlite3.Connection
    fetch: Callable[[int], Release]
    download: Callable[[str], bytes]
    add_to_collection: Callable[[int], int | None]
    collection_copies: Callable[[int], list[db.CollectionInstanceRow]]  # read live
    save_grades: SaveGrades
    verifier: Verifier
    editor: Editor
    ask: Ask
    confirm: Callable[[str], bool]  # a yes or no question, defaulting to no
    echo: Echo


class _OneLookup:
    """Looks each disc up once, so that the rip uses the answer the user was given."""

    def __init__(self, verifier: Verifier) -> None:
        self._verifier = verifier
        self._found: dict[Toc, DiscLookup] = {}

    def lookup(self, toc: Toc) -> DiscLookup:
        if toc not in self._found:
            self._found[toc] = self._verifier.lookup(toc)
        return self._found[toc]

    def verify(self, toc: Toc, wavs: list[Path], lookup: DiscLookup) -> list[TrackVerdict]:
        return self._verifier.verify(toc, wavs, lookup)


def add_release(context: AddContext, discogs_id: int, *, disc: int = 1, resume: bool) -> None:
    """Check, review, rip and, once every disc is staged, encode, tag and import."""
    again = f"spindle add --id {discogs_id} " + ("--resume" if resume else f"--disc {disc}")
    try:
        if not resume:
            _rip(context, discogs_id, disc)
            again = f"spindle add --id {discogs_id} --resume"
        _finish(context, discogs_id, resume=resume)
    except _FAILURES as error:
        raise AddStopped(f"{error}\nTo continue, run: {again}") from error


def _completed_discs(config: Config, discogs_id: int) -> list[StagedDisc]:
    try:
        discs = staged_discs(config, discogs_id)
    except StagingError:
        return []
    return [disc for disc in discs if disc.complete]


def _rip(context: AddContext, discogs_id: int, disc: int) -> None:
    config, echo = context.config, context.echo
    staged = {found.number for found in _completed_discs(config, discogs_id)}
    if disc in staged:
        raise AddStopped(
            f"CD{disc} is already ripped. To carry on with what is staged, run: "
            f"spindle add --id {discogs_id} --resume\n"
            "To rip another disc of a set, give its number with --disc."
        )
    release = context.fetch(discogs_id)
    # A disc already staged means any warning was accepted when that one was ripped.
    check = _check(context, release, ask=not staged)

    toc, _ = read_toc(config.device)
    verifier = _OneLookup(context.verifier)
    lookup = verifier.lookup(toc)
    if lookup.warning:
        echo(f"Warning: {lookup.warning}")
    echo(describe_lookup(lookup))

    reviewed = _review(context, discogs_id, {disc: len(toc.audio_tracks)}, reuse=disc > 1)
    target = config.archive_dir / release_dir(reviewed)
    if check.outcome is Outcome.PLACEHOLDER and check.paths[0] != target:
        echo(f"The placeholder is named differently: it will be renamed to {target} and filled.")
    _ask_about_collection(context, discogs_id)
    _ask_for_grades(context, discogs_id)

    def keep_unverified(track: int) -> bool:
        return context.confirm(
            f"No two passes of track {track} agree. Keep it as unverified? (No abandons the disc.)"
        )

    report = rip_disc(
        config,
        context.connection,
        discogs_id,
        disc,
        verifier=verifier,
        keep_unverified=keep_unverified,
        echo=echo,
    )
    echo(report.summary())
    if block := rip_block(report, discogs_id, reviewed):
        echo(block)


def _check(context: AddContext, release: Release, *, ask: bool) -> CheckResult:
    result = check_release(context.connection, context.config.archive_dir, release)
    for warning in result.warnings:
        context.echo(f"Warning: {warning}")
    paths = ", ".join(map(str, result.paths))
    match result.outcome:
        case Outcome.PRESENT:
            raise AddStopped(f"present: already in the archive at {paths}")
        case Outcome.PLACEHOLDER:
            context.echo(f"placeholder found, filling it: {paths}")
        case Outcome.OTHER_PRESSING | Outcome.POSSIBLE_MATCH:
            context.echo(f"Warning: {result.outcome}: {paths}")
            if ask and not context.confirm("Continue anyway?"):
                raise AddStopped("Stopped. Nothing was ripped.")
    return result


def _review(context: AddContext, discogs_id: int, shape: ExpectedShape, *, reuse: bool) -> Release:
    """The accepted review if it may be reused and fits, otherwise a new one."""
    if reuse:
        release = accepted_review(context.connection, discogs_id)
        if release and not document_problems(release) and not shape_problems(release, shape):
            context.echo("Using the accepted review of this release.")
            return release
    return review_release(
        discogs_id,
        shape,
        connection=context.connection,
        fetch=context.fetch,
        archive_dir=context.config.archive_dir,
        editor=context.editor,
        ask=context.ask,
        echo=context.echo,
    )


def _read_answers(config: Config, discogs_id: int) -> dict[str, object]:
    path = release_directory(config, discogs_id) / ANSWERS_NAME
    try:
        answers = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return answers if isinstance(answers, dict) else {}


def _write_answers(config: Config, discogs_id: int, **answers: object) -> None:
    """Store answers alongside those already stored, so that no question's answer is lost."""
    _save_answers(config, discogs_id, _read_answers(config, discogs_id) | answers)


def _forget_answer(config: Config, discogs_id: int, key: str) -> None:
    answers = _read_answers(config, discogs_id)
    if answers.pop(key, None) is not None:
        _save_answers(config, discogs_id, answers)


def _save_answers(config: Config, discogs_id: int, answers: dict[str, object]) -> None:
    directory = release_directory(config, discogs_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / ANSWERS_NAME).write_text(json.dumps(answers) + "\n", encoding="utf-8")


def _stored_answer(config: Config, discogs_id: int) -> bool | None:
    answer = _read_answers(config, discogs_id).get("add_to_collection")
    return answer if isinstance(answer, bool) else None


def _stored_grades(config: Config, discogs_id: int) -> PendingGrades | None:
    """The grades asked for, or None if there are none or they cannot be read."""
    grades = _read_answers(config, discogs_id).get("grades")
    if not isinstance(grades, dict) or "instance_id" not in grades:
        return None
    instance_id, changes = grades["instance_id"], grades.get("changes")
    if instance_id is not None and type(instance_id) is not int:
        return None
    if not isinstance(changes, dict) or not all(
        key in FIELD_NAMES and isinstance(value, str) for key, value in changes.items()
    ):
        return None
    return PendingGrades(instance_id, changes)


def _ask_about_collection(context: AddContext, discogs_id: int) -> None:
    config = context.config
    if db.get_collection_item(context.connection, discogs_id) is not None:
        return
    # An answer left by a run that ripped nothing is not relied on.
    if _stored_answer(config, discogs_id) is not None and _completed_discs(config, discogs_id):
        return
    answer = context.confirm(
        "It is not in your Discogs collection. Add it once it has been imported?"
    )
    _write_answers(config, discogs_id, add_to_collection=answer)


def _ask_for_grades(context: AddContext, discogs_id: int) -> None:
    """Ask for the grades of the CD in hand, to be written to Discogs at import.

    Grading never stops `add`: anything that gets in the way is said, and `spindle grade` can do
    it later.
    """
    config, echo = context.config, context.echo
    # As with the collection question, an answer left by a run that ripped nothing is not relied on.
    if _stored_grades(config, discogs_id) is not None and _completed_discs(config, discogs_id):
        return
    # Nor is it kept: if this run grades nothing, the import must not apply it.
    _forget_answer(config, discogs_id, "grades")
    try:
        copies = context.collection_copies(discogs_id)
    except DiscogsError:
        echo(
            "Warning: could not read your Discogs collection, so it is not graded now. "
            f"Grade it later with: spindle grade {discogs_id}"
        )
        return
    if copies:
        copy = choose_copy(copies, context.ask, echo)
        instance_id = copy.instance_id
        current = (copy.media_condition, copy.sleeve_condition, copy.notes)
    elif _stored_answer(config, discogs_id):
        echo("Grading the new copy, which the import adds to your Discogs collection.")
        instance_id, current = None, (None, None, None)
    else:
        echo("Not in your Discogs collection, so it cannot be graded.")
        return
    media, sleeve, notes = current
    changes = ask_grades(
        context.ask, echo, media_condition=media, sleeve_condition=sleeve, notes=notes
    )
    _write_answers(config, discogs_id, grades={"instance_id": instance_id, "changes": changes})


def _finish(context: AddContext, discogs_id: int, *, resume: bool) -> None:
    """Run whatever is left to do with what is staged."""
    config, connection, echo = context.config, context.connection, context.echo
    complete = _completed_discs(config, discogs_id)
    if not complete:
        row = db.get_release_by_discogs_id(connection, discogs_id)
        target = config.archive_dir / row.path if row and row.path else None
        if target and target.is_dir() and holds_flac(target):
            # An import interrupted after staging was deleted may not have finished with the
            # collection, nor reached the steps after it.
            if not finish_collection(
                connection,
                discogs_id,
                add_to_collection=context.add_to_collection,
                collection_copies=context.collection_copies,
                save_grades=context.save_grades,
                echo=echo,
            ):
                echo(f"Nothing to do: already imported to {target}")
                return
            _after_import(context, discogs_id, accepted_review(connection, discogs_id))
            return
        raise AddStopped(
            f"No disc of release {discogs_id} is ripped. Run: spindle add --id {discogs_id}"
        )

    # Once files have started to move, only the import is left.
    started = import_started(config, discogs_id)
    release = accepted_review(connection, discogs_id)
    if resume and not started:
        shape = {disc.number: len(disc.tracks) for disc in complete}
        release = _review(context, discogs_id, shape, reuse=True)
        _ask_about_collection(context, discogs_id)
        _ask_for_grades(context, discogs_id)
    if release is None:
        raise ReviewError("No accepted review.")

    ripped = {disc.number for disc in complete}
    remaining = [disc.number for disc in release.discs if disc.number not in ripped]
    if remaining and not started:
        _eject(context)
        echo(f"Still to rip: {', '.join(f'CD{number}' for number in remaining)}")
        echo(
            f"Insert CD{remaining[0]} and run: spindle add --id {discogs_id} --disc {remaining[0]}"
        )
        return

    if not started:
        encode_release(config, discogs_id, echo=echo)
        tag_release(
            config,
            connection,
            discogs_id,
            fetch=context.fetch,
            download=context.download,
            editor=context.editor,
            ask=context.ask,
            echo=echo,
        )
    import_release(
        config,
        connection,
        discogs_id,
        add_to_collection=context.add_to_collection,
        save_grades=context.save_grades,
        confirm=context.confirm,
        echo=echo,
        collection_answer=_stored_answer(config, discogs_id) or False,
        grades=_stored_grades(config, discogs_id),
    )
    _after_import(context, discogs_id, release)


def _after_import(context: AddContext, discogs_id: int, release: Release | None) -> None:
    _eject(context)
    # Last of all, and for every disc of the release: a set ripped one disc at a time left the
    # earlier discs' warnings far up the scrollback.
    if release is not None and (block := release_block(context.connection, discogs_id, release)):
        context.echo(block)


def _eject(context: AddContext) -> None:
    try:
        tools.eject(context.config.device)
    except tools.ToolError as error:
        context.echo(f"Warning: could not eject the disc: {error}")
