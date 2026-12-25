"""The command line interface."""

import sqlite3
from collections.abc import Mapping
from contextlib import closing, nullcontext
from functools import cache
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from mutagen import MutagenError

from spindle import __version__, db, tools
from spindle.accuraterip import AccurateRipVerifier
from spindle.add import AddContext, AddStopped, add_release
from spindle.backfill import BATCH_SIZE, BackfillError, BackfillStopped, Report
from spindle.backfill import backfill as backfill_archive
from spindle.check import CheckError, Outcome, check_release
from spindle.collection import sync_collection
from spindle.config import ConfigError, load_config
from spindle.discogs import DiscogsClient, DiscogsError
from spindle.encode import encode_release
from spindle.grading import GradingError, grade_release, read_copies, write_grades
from spindle.importer import ImportFailed, import_release
from spindle.rebuild import rebuild as rebuild_database
from spindle.release import fetch_release
from spindle.retag import RetagError, retag_release
from spindle.review import ReviewError
from spindle.rip import RipError, rip_disc
from spindle.search import format_table, search_releases
from spindle.staging import StagingError
from spindle.status import format_status
from spindle.tag import tag_release
from spindle.toc import TocError
from spindle.tools import ToolError
from spindle.unconfirmed import rip_block
from spindle.verify import NullVerifier


def _typer(help: str) -> typer.Typer:
    # Locals are kept out of tracebacks because they can include the Discogs token.
    return typer.Typer(
        help=help, no_args_is_help=True, rich_markup_mode=None, pretty_exceptions_show_locals=False
    )


app = _typer("Rip CDs to FLAC, tag them from Discogs and file them into the archive.")
collection_app = _typer("Work with the Discogs collection (sync).")
db_app = _typer("Maintain the database (rebuild).")
app.add_typer(collection_app, name="collection")
app.add_typer(db_app, name="db")

ReleaseId = Annotated[int, typer.Argument(help="Discogs release ID.", min=1)]
Barcode = Annotated[str | None, typer.Option(help="Search by barcode.")]
Catno = Annotated[str | None, typer.Option(help="Search by catalogue number.")]


def _fail(message: str) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(code=1)


def _show_version(value: bool) -> None:
    if value:
        typer.echo(f"spindle {__version__}")
        raise typer.Exit


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_show_version, is_eager=True, help="Show the version and exit."
        ),
    ] = False,
) -> None:
    pass


def _search_term(barcode: str | None, catno: str | None) -> str | None:
    """Check the one search term given, returning the barcode tidied up."""
    if barcode is not None:
        # Barcodes are often printed, and so typed, with spaces or hyphens.
        barcode = barcode.replace(" ", "").replace("-", "")
        if not (barcode.isascii() and barcode.isdigit()):
            raise typer.BadParameter("A barcode is made of digits.", param_hint="--barcode")
    elif catno is not None and not catno.strip():
        raise typer.BadParameter("The catalogue number is empty.", param_hint="--catno")
    return barcode


def _ask(prompt: str) -> str:
    return typer.prompt(prompt, default="", show_default=False)


def _confirm(question: str) -> bool:
    return typer.confirm(question, default=False)


def _read_only(path: Path) -> sqlite3.Connection:
    """The database, or an empty one in memory so that reading never creates the file."""
    if path.exists():
        return db.connect(path)
    # A missing directory is more likely a wrong path or an unmounted disk than a first run.
    if not path.parent.is_dir():
        raise db.DatabaseError(f"No directory for the database at {path.parent}")
    return db.connect(Path(":memory:"))


@app.command()
def search(
    barcode: Barcode = None,
    catno: Catno = None,
    artist: Annotated[str | None, typer.Option(help="Narrow by artist.")] = None,
    title: Annotated[str | None, typer.Option(help="Narrow by release title.")] = None,
) -> None:
    """List candidate CD releases, collection matches (marked *) first."""
    if (barcode is None) == (catno is None):
        raise typer.BadParameter("Give exactly one of --barcode and --catno.")
    barcode = _search_term(barcode, catno)
    try:
        config = load_config()
        with DiscogsClient(config.require_discogs_token()) as client:
            # Searching only reads the collection, so it does not create a missing database.
            opened = (
                closing(db.connect(config.database)) if config.database.exists() else nullcontext()
            )
            with opened as connection:
                results = search_releases(
                    client,
                    connection,
                    barcode=barcode,
                    catno=catno,
                    artist=artist,
                    title=title,
                )
    except (ConfigError, DiscogsError, db.DatabaseError, sqlite3.Error, OSError) as error:
        _fail(str(error))
    if not results:
        typer.echo("No CD releases found.")
        return
    typer.echo(format_table(results))


@app.command()
def check(release_id: ReleaseId) -> None:
    """Check whether a release is already in the archive.

    Exits 1 if it is, 0 if it is not, and 2 if that cannot be told.
    """
    try:
        config = load_config()
        token = config.require_discogs_token()
        with closing(_read_only(config.database)) as connection, DiscogsClient(token) as client:
            release = fetch_release(client, release_id)
            result = check_release(connection, config.archive_dir, release)
    except (
        CheckError,
        ConfigError,
        DiscogsError,
        db.DatabaseError,
        sqlite3.Error,
        OSError,
    ) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(code=2) from error
    for warning in result.warnings:
        typer.echo(f"warning: {warning}", err=True)
    if result.outcome is Outcome.OTHER_PRESSING:
        typer.echo("warning: another pressing of this release is in the archive", err=True)
    typer.echo(result.outcome)
    for path in result.paths:
        typer.echo(path)
    if result.outcome is Outcome.PRESENT:
        raise typer.Exit(code=1)


@app.command()
def rip(
    release_id: ReleaseId,
    disc: Annotated[int, typer.Option(help="Disc number.", min=1)] = 1,
    force: Annotated[bool, typer.Option("--force", help="Replace a completed rip.")] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes", help="Never ask: abort if a track cannot be ripped the same way twice."
        ),
    ] = False,
    no_eject: Annotated[
        bool,
        typer.Option("--no-eject", help="Do not eject the disc. `rip` never ejects by itself."),
    ] = False,
    no_accuraterip: Annotated[
        bool,
        typer.Option(
            "--no-accuraterip", help="Do not ask AccurateRip: rip every track twice and compare."
        ),
    ] = False,
) -> None:
    """Rip and verify one disc into staging."""

    def keep_unverified(track: int) -> bool:
        if yes:
            return False
        return typer.confirm(
            f"No two passes of track {track} agree. Keep it as unverified? (No abandons the disc.)",
            default=False,
        )

    try:
        config = load_config()
        # The database is opened first, so that a bad path fails before the slow part.
        with closing(db.connect(config.database)) as connection:
            report = rip_disc(
                config,
                connection,
                release_id,
                disc,
                verifier=NullVerifier() if no_accuraterip else AccurateRipVerifier(),
                keep_unverified=keep_unverified,
                echo=typer.echo,
                force=force,
            )
    except (
        ConfigError,
        RipError,
        TocError,
        ToolError,
        db.DatabaseError,
        sqlite3.Error,
        OSError,
    ) as error:
        _fail(str(error))
    typer.echo(report.summary())
    # Last of all, so that an unconfirmed track cannot scroll past unnoticed.
    if block := rip_block(report, release_id):
        typer.echo(block)


@app.command()
def encode(release_id: ReleaseId) -> None:
    """Encode staged WAVs to FLAC."""
    try:
        encode_release(load_config(), release_id, echo=typer.echo)
    except (ConfigError, StagingError, ToolError, OSError) as error:
        _fail(str(error))


@app.command()
def tag(
    release_id: ReleaseId,
    review: Annotated[
        bool, typer.Option("--review", help="Review again, even if a review was accepted.")
    ] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes", help="Never ask: accept the review, or fail if it would need an edit."
        ),
    ] = False,
) -> None:
    """Write tags and cover, reviewing first if no review was accepted."""
    try:
        config = load_config()
        token = config.require_discogs_token()
        with closing(db.connect(config.database)) as connection, DiscogsClient(token) as client:
            target = tag_release(
                config,
                connection,
                release_id,
                fetch=lambda number: fetch_release(client, number),
                download=client.download_image,
                editor=tools.edit_file,
                ask=_ask,
                echo=typer.echo,
                review=review,
                yes=yes,
            )
    except (
        ConfigError,
        DiscogsError,
        ReviewError,
        StagingError,
        ToolError,
        MutagenError,
        db.DatabaseError,
        sqlite3.Error,
        OSError,
    ) as error:
        _fail(str(error))
    typer.echo(f"Tagged. It will be imported to {target}")


@app.command("import")
def import_(
    release_id: ReleaseId,
    force: Annotated[
        bool, typer.Option("--force", help="Import even if FLAC files are already there.")
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", help="Never ask. The Discogs collection is left alone."),
    ] = False,
) -> None:
    """Move a release into the archive and record it."""
    try:
        config = load_config()

        def add_to_collection(number: int) -> int | None:
            # Called after the files have moved, so a missing token only earns a warning.
            try:
                token = config.require_discogs_token()
            except ConfigError as error:
                raise DiscogsError(str(error)) from error
            with DiscogsClient(token) as client:
                return client.add_to_collection(number)

        with closing(db.connect(config.database)) as connection:

            def save_grades(
                number: int, instance_id: int | None, changes: Mapping[str, str]
            ) -> None:
                # As above, a missing token only earns a warning.
                try:
                    token = config.require_discogs_token()
                except ConfigError as error:
                    raise DiscogsError(str(error)) from error
                with DiscogsClient(token) as client:
                    write_grades(client, connection, number, instance_id, changes)

            import_release(
                config,
                connection,
                release_id,
                add_to_collection=add_to_collection,
                save_grades=save_grades,
                confirm=_confirm,
                echo=typer.echo,
                force=force,
                yes=yes,
            )
    except (
        ConfigError,
        ImportFailed,
        ReviewError,
        StagingError,
        MutagenError,
        db.DatabaseError,
        sqlite3.Error,
        OSError,
    ) as error:
        _fail(str(error))


def _choose_release(
    client: DiscogsClient,
    connection: sqlite3.Connection,
    barcode: str | None,
    catno: str | None,
) -> int:
    results = search_releases(client, connection, barcode=barcode, catno=catno)
    if not results:
        _fail("No CD releases found.")
    typer.echo(format_table(results))
    # One result still needs confirming: it may not be the pressing in hand.
    while True:
        answer = _ask(f"Release number [1-{len(results)}], or q to quit").strip().lower()
        if answer == "q":
            _fail("Stopped. Nothing was ripped.")
        if answer.isascii() and answer.isdigit() and 1 <= int(answer) <= len(results):
            return results[int(answer) - 1].discogs_id


@app.command()
def add(
    release_id: Annotated[
        int | None, typer.Option("--id", help="Discogs release ID.", min=1)
    ] = None,
    barcode: Barcode = None,
    catno: Catno = None,
    disc: Annotated[int, typer.Option(help="Disc number.", min=1)] = 1,
    resume: Annotated[
        bool, typer.Option("--resume", help="Skip ripping and carry on with what is staged.")
    ] = False,
) -> None:
    """Take one CD from identification through to the archive."""
    if sum(value is not None for value in (release_id, barcode, catno)) != 1:
        raise typer.BadParameter("Give exactly one of --id, --barcode and --catno.")
    barcode = _search_term(barcode, catno)
    try:
        config = load_config()
        token = config.require_discogs_token()
        with closing(db.connect(config.database)) as connection, DiscogsClient(token) as client:
            if release_id is None:
                release_id = _choose_release(client, connection, barcode, catno)
            fetched = cache(lambda number: fetch_release(client, number))
            context = AddContext(
                config=config,
                connection=connection,
                fetch=fetched,
                download=client.download_image,
                add_to_collection=client.add_to_collection,
                collection_copies=lambda number: read_copies(client, number),
                save_grades=lambda number, instance_id, changes: write_grades(
                    client, connection, number, instance_id, changes
                ),
                verifier=AccurateRipVerifier(),
                editor=tools.edit_file,
                ask=_ask,
                confirm=_confirm,
                echo=typer.echo,
            )
            add_release(context, release_id, disc=disc, resume=resume)
    except (
        AddStopped,
        ConfigError,
        DiscogsError,
        db.DatabaseError,
        sqlite3.Error,
        OSError,
    ) as error:
        _fail(str(error))


@app.command()
def backfill(
    redo: Annotated[
        Path | None, typer.Option(help="Match this release directory again, and only it.")
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print the decisions; ask and write nothing.")
    ] = False,
    limit: Annotated[
        int | None, typer.Option(help="Stop after this many unmatched releases.", min=1)
    ] = None,
    only: Annotated[str | None, typer.Option(help="Only releases under this label.")] = None,
    auto_only: Annotated[
        bool,
        typer.Option(
            "--auto-only",
            help="Never ask: write automatic matches and leave the rest for a later run.",
        ),
    ] = False,
    batch: Annotated[
        int, typer.Option(help="Releases to decide before each confirmation.", min=1)
    ] = BATCH_SIZE,
) -> None:
    """Match existing releases to Discogs release IDs."""
    report = Report()
    stopped = False
    try:
        config = load_config()
        token = config.require_discogs_token()
        # Checked before the database is opened, so that a wrong path creates nothing.
        if not config.archive_dir.is_dir():
            _fail(f"No archive directory at {config.archive_dir}")
        with closing(db.connect(config.database)) as connection, DiscogsClient(token) as client:
            report = backfill_archive(
                connection,
                config.archive_dir,
                client,
                ask=_ask,
                echo=typer.echo,
                redo=redo,
                dry_run=dry_run,
                limit=limit,
                only=only,
                auto_only=auto_only,
                batch_size=batch,
            )
    except BackfillStopped as error:
        typer.echo(str(error), err=True)
        stopped = True
    except (
        BackfillError,
        ConfigError,
        DiscogsError,
        MutagenError,
        db.DatabaseError,
        sqlite3.Error,
        OSError,
    ) as error:
        _fail(str(error))
    for warning in report.warnings:
        typer.echo(f"warning: {warning}", err=True)
    verb = "would match" if dry_run else "matched"
    typer.echo(f"{verb} automatically: {report.auto}")
    typer.echo(f"{verb} manually: {report.manual}")
    typer.echo(f"skipped: {report.skipped}")
    typer.echo(f"left for later: {report.left}")
    typer.echo(f"already matched: {report.already}")
    typer.echo(f"remaining: {report.remaining}")
    if stopped:
        raise typer.Exit(code=1)


@app.command()
def retag(
    path: Annotated[Path, typer.Argument(help="Release directory.")],
    release_id: Annotated[
        int | None,
        typer.Option("--id", help="Discogs release ID, if the release has none yet.", min=1),
    ] = None,
    cover: Annotated[
        bool, typer.Option("--cover", help="Embed the Discogs cover again and rewrite cover.jpg.")
    ] = False,
) -> None:
    """Review, retag and rename one existing release."""
    try:
        config = load_config()
        token = config.require_discogs_token()
        with closing(db.connect(config.database)) as connection, DiscogsClient(token) as client:
            retag_release(
                config,
                connection,
                path,
                discogs_id=release_id,
                fetch=lambda number: fetch_release(client, number),
                download=client.download_image,
                editor=tools.edit_file,
                ask=_ask,
                confirm=_confirm,
                echo=typer.echo,
                cover=cover,
            )
    except (
        ConfigError,
        DiscogsError,
        RetagError,
        ReviewError,
        ToolError,
        MutagenError,
        db.DatabaseError,
        sqlite3.Error,
        OSError,
    ) as error:
        _fail(str(error))


@app.command()
def grade(release_id: ReleaseId) -> None:
    """Grade the media and sleeve of a release in your Discogs collection."""
    try:
        config = load_config()
        token = config.require_discogs_token()
        with closing(db.connect(config.database)) as connection, DiscogsClient(token) as client:
            changed = grade_release(client, connection, release_id, ask=_ask, echo=typer.echo)
    except (
        ConfigError,
        DiscogsError,
        GradingError,
        db.DatabaseError,
        sqlite3.Error,
        OSError,
    ) as error:
        _fail(str(error))
    typer.echo("Saved." if changed else "Nothing changed.")


@app.command()
def status(
    missing: Annotated[
        bool, typer.Option("--missing", help="List the collection CDs not yet in the archive.")
    ] = False,
    ungraded: Annotated[
        bool, typer.Option("--ungraded", help="List the collection items without a grade.")
    ] = False,
) -> None:
    """Summarise progress without changing anything."""
    try:
        config = load_config()
        with closing(_read_only(config.database)) as connection:
            summary = format_status(config, connection, missing=missing, ungraded=ungraded)
    except (ConfigError, db.DatabaseError, sqlite3.Error, OSError) as error:
        _fail(str(error))
    typer.echo(summary)


@collection_app.command()
def sync() -> None:
    """Refresh the cached Discogs collection."""

    def progress(done: int, total: int) -> None:
        if done % 25 == 0 or done == total:
            typer.echo(f"fetched barcodes: {done}/{total}", err=True)

    try:
        config = load_config()
        token = config.require_discogs_token()
        # The database is opened first, so that a bad path fails before the slow part.
        with closing(db.connect(config.database)) as connection, DiscogsClient(token) as client:
            report = sync_collection(client, connection, progress)
    except (ConfigError, DiscogsError, db.DatabaseError, sqlite3.Error, OSError) as error:
        _fail(str(error))
    typer.echo(f"stored: {report.stored}")
    typer.echo(f"CDs: {report.cds}")
    typer.echo(f"copies: {report.copies}")


@db_app.command()
def rebuild() -> None:
    """Regenerate release rows from tags."""
    try:
        config = load_config()
        # Checked before the database is opened, so that a wrong path creates nothing.
        if not config.archive_dir.is_dir():
            _fail(f"No archive directory at {config.archive_dir}")
        with closing(db.connect(config.database)) as connection:
            report = rebuild_database(connection, config.archive_dir)
    except (ConfigError, db.DatabaseError, sqlite3.Error, OSError) as error:
        _fail(str(error))
    for warning in report.warnings:
        typer.echo(f"warning: {warning}", err=True)
    typer.echo(f"present: {report.present}")
    typer.echo(f"placeholder: {report.placeholder}")
    typer.echo(f"with ID: {report.with_id}")
    typer.echo(f"without ID: {report.without_id}")
