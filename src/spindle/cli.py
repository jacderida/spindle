"""The command line interface. Most commands are stubs until later work implements them."""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from spindle import __version__, db
from spindle.config import ConfigError, load_config
from spindle.rebuild import rebuild as rebuild_database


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
def search(barcode: Barcode = None, catno: Catno = None) -> None:
    """List candidate CD releases, collection matches first."""
    _not_implemented()


@app.command()
def check(release_id: ReleaseId) -> None:
    """Check whether a release is already in the archive."""
    _not_implemented()


@app.command()
def rip(
    release_id: ReleaseId,
    disc: Annotated[int | None, typer.Option(help="Disc number.", min=1)] = None,
) -> None:
    """Rip and verify one disc into staging."""
    _not_implemented()


@app.command()
def encode(release_id: ReleaseId) -> None:
    """Encode staged WAVs to FLAC."""
    _not_implemented()


@app.command()
def tag(release_id: ReleaseId) -> None:
    """Write tags and cover, reviewing first if no review was accepted."""
    _not_implemented()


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
    _not_implemented()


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
