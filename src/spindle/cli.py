"""The command line interface. Most commands are stubs until later work implements them."""

import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from mutagen import MutagenError

from spindle import __version__, db, tools
from spindle.accuraterip import AccurateRipVerifier
from spindle.collection import sync_collection
from spindle.config import ConfigError, load_config
from spindle.discogs import DiscogsClient, DiscogsError
from spindle.encode import encode_release
from spindle.rebuild import rebuild as rebuild_database
from spindle.release import fetch_release
from spindle.review import ReviewError
from spindle.rip import RipError, rip_disc
from spindle.search import format_table, search_releases
from spindle.staging import StagingError
from spindle.tag import tag_release
from spindle.toc import TocError
from spindle.tools import ToolError
from spindle.verify import NullVerifier


def _typer(help: str) -> typer.Typer:
    # Locals are kept out of tracebacks because they can include the Discogs token.
    return typer.Typer(
        help=help, no_args_is_help=True, rich_markup_mode=None, pretty_exceptions_show_locals=False
    )


app = _typer("Rip audio CDs to FLAC, tag them from Discogs and file them into the archive.")
collection_app = _typer("Work with the Discogs collection (sync).")
db_app = _typer("Maintain the database (rebuild).")
app.add_typer(collection_app, name="collection")
app.add_typer(db_app, name="db")

ReleaseId = Annotated[int, typer.Argument(help="Discogs release ID.", min=1)]
Barcode = Annotated[str | None, typer.Option(help="Search by barcode.")]
Catno = Annotated[str | None, typer.Option(help="Search by catalogue number.")]


def _not_implemented() -> NoReturn:
    typer.echo("not implemented yet", err=True)
    raise typer.Exit(code=2)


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
    if barcode is not None:
        # Barcodes are often printed, and so typed, with spaces or hyphens.
        barcode = barcode.replace(" ", "").replace("-", "")
        if not (barcode.isascii() and barcode.isdigit()):
            raise typer.BadParameter("A barcode is made of digits.", param_hint="--barcode")
    elif not catno.strip():
        raise typer.BadParameter("The catalogue number is empty.", param_hint="--catno")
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
    """Check whether a release is already in the archive."""
    _not_implemented()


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

    def ask(prompt: str) -> str:
        return typer.prompt(prompt, default="", show_default=False)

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
                ask=ask,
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
def import_(release_id: ReleaseId) -> None:
    """Move a release into the archive and record it."""
    _not_implemented()


@app.command()
def add(
    release_id: Annotated[
        int | None, typer.Option("--id", help="Discogs release ID.", min=1)
    ] = None,
    barcode: Barcode = None,
    catno: Catno = None,
    resume: Annotated[bool, typer.Option("--resume", help="Resume an interrupted add.")] = False,
) -> None:
    """Take one CD from identification through to the archive."""
    _not_implemented()


@app.command()
def backfill(
    redo: Annotated[Path | None, typer.Option(help="Match this release directory again.")] = None,
) -> None:
    """Match existing releases to Discogs release IDs."""
    _not_implemented()


@app.command()
def retag(path: Annotated[Path, typer.Argument(help="Release directory.")]) -> None:
    """Review, retag and rename one existing release."""
    _not_implemented()


@app.command()
def status() -> None:
    """Summarise progress without changing anything."""
    _not_implemented()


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
