"""The SQLite database: its schema, migrations and repository functions.

No other module writes SQL. The connection is in autocommit mode, so each function takes effect at
once unless the caller groups several inside `transaction`.
"""

import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from spindle.naming import clean_catno, normalise_catno, normalise_label


class DatabaseError(Exception):
    """The database cannot be used."""


# The allowed values are enforced here rather than with CHECK constraints, because SQLite cannot
# change a constraint without rebuilding the table.
class Origin(StrEnum):
    CD = "cd"
    DIGITAL = "digital"
    UNKNOWN = "unknown"


class State(StrEnum):
    PRESENT = "present"
    PLACEHOLDER = "placeholder"
    STAGING = "staging"  # ripped or being worked on, not yet in the archive


class MatchMethod(StrEnum):
    RIP = "rip"
    AUTO = "auto"
    MANUAL = "manual"
    TAGS = "tags"


class TrackResult(StrEnum):
    VERIFIED = "verified"
    SELF_VERIFIED = "self-verified"
    UNVERIFIED = "unverified"


@dataclass(frozen=True, kw_only=True)
class ReleaseRow:
    id: int | None = None
    discogs_id: int | None = None
    master_id: int | None = None
    path: str | None = None  # relative to the archive root; None until it is in the archive
    label: str = ""
    catno: str = ""
    album_artist: str = ""
    title: str = ""
    year: int | None = None
    origin: Origin = Origin.UNKNOWN
    state: State = State.PRESENT
    match_method: MatchMethod | None = None
    match_explanation: str | None = None
    review_toml: str | None = None
    review_accepted_at: str | None = None  # when the user accepted `review_toml`
    created_at: str | None = None  # set by the database
    updated_at: str | None = None  # set by the database

    def __post_init__(self) -> None:
        _coerce(self, "origin", Origin)
        _coerce(self, "state", State)
        _coerce(self, "match_method", MatchMethod)


@dataclass(frozen=True, kw_only=True)
class DiscRow:
    id: int | None = None
    release_id: int
    number: int
    toc_json: str | None = None
    ar_id1: str | None = None
    ar_id2: str | None = None
    cddb_id: str | None = None
    rip_log: str | None = None
    ripped_at: str | None = None
    # Whether AccurateRip holds any entry for the disc, where its own answer settled that: false
    # means it was asked and has none, so `self-verified` is the best its tracks can reach. None
    # means no answer was had — the lookup failed, was skipped, or predates this column — and
    # must never be read as false.
    ar_known: bool | None = None
    # None on a disc ripped before times were recorded; every time column is nullable for that
    started_at: str | None = None  # when the rip began
    seconds: float | None = None  # the whole rip, which is more than the sum of its tracks

    def __post_init__(self) -> None:
        # SQLite gives 0 or 1 back for a boolean column.
        if self.ar_known is not None:
            object.__setattr__(self, "ar_known", bool(self.ar_known))


@dataclass(frozen=True, kw_only=True)
class TrackRow:
    id: int | None = None
    disc_id: int
    number: int
    crc32_pass1: int | None = None
    crc32_pass2: int | None = None
    seconds_pass1: float | None = None  # the cdparanoia call alone, not the checksum after it
    seconds_pass2: float | None = None
    ar_v1: int | None = None
    ar_v2: int | None = None
    ar_confidence: int | None = None
    result: TrackResult | None = None

    def __post_init__(self) -> None:
        _coerce(self, "result", TrackResult)


@dataclass(frozen=True, kw_only=True)
class CollectionRow:
    discogs_id: int
    master_id: int | None = None
    label: str = ""
    catno: str = ""
    artist: str = ""
    title: str = ""
    year: int | None = None
    formats: str = ""
    barcodes: str = ""
    synced_at: str | None = None  # set by the database if not given


@dataclass(frozen=True, kw_only=True)
class CollectionInstanceRow:
    """One copy of a release in the owner's collection, with its grades as Discogs holds them."""

    instance_id: int
    discogs_id: int
    folder_id: int
    media_condition: str | None = None  # the full Discogs value, such as `Very Good Plus (VG+)`
    sleeve_condition: str | None = None
    notes: str | None = None
    synced_at: str | None = None  # set by the database if not given

    def __post_init__(self) -> None:
        # Discogs gives an empty string for a field that is not set.
        for name in ("media_condition", "sleeve_condition", "notes"):
            if getattr(self, name) == "":
                object.__setattr__(self, name, None)


def _coerce(row: object, name: str, enum: type[StrEnum]) -> None:
    value = getattr(row, name)
    if value is not None:
        object.__setattr__(row, name, enum(value))


def _initial_schema(connection: sqlite3.Connection) -> None:
    for statement in (
        """
        CREATE TABLE releases (
            id INTEGER PRIMARY KEY,
            discogs_id INTEGER UNIQUE,
            master_id INTEGER,
            path TEXT UNIQUE,
            label TEXT NOT NULL,
            catno TEXT NOT NULL,
            album_artist TEXT NOT NULL,
            title TEXT NOT NULL,
            year INTEGER,
            origin TEXT NOT NULL,
            state TEXT NOT NULL,
            match_method TEXT,
            match_explanation TEXT,
            review_toml TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX releases_master_id ON releases (master_id)",
        """
        CREATE TABLE discs (
            id INTEGER PRIMARY KEY,
            release_id INTEGER NOT NULL REFERENCES releases (id),
            number INTEGER NOT NULL,
            toc_json TEXT,
            ar_id1 TEXT,
            ar_id2 TEXT,
            cddb_id TEXT,
            rip_log TEXT,
            ripped_at TEXT,
            UNIQUE (release_id, number)
        )
        """,
        """
        CREATE TABLE tracks (
            id INTEGER PRIMARY KEY,
            disc_id INTEGER NOT NULL REFERENCES discs (id),
            number INTEGER NOT NULL,
            crc32_pass1 INTEGER,
            crc32_pass2 INTEGER,
            ar_v1 INTEGER,
            ar_v2 INTEGER,
            ar_confidence INTEGER,
            result TEXT,
            UNIQUE (disc_id, number)
        )
        """,
        """
        CREATE TABLE collection (
            discogs_id INTEGER PRIMARY KEY,
            master_id INTEGER,
            label TEXT NOT NULL,
            catno TEXT NOT NULL,
            artist TEXT NOT NULL,
            title TEXT NOT NULL,
            year INTEGER,
            formats TEXT NOT NULL,
            barcodes TEXT NOT NULL,
            synced_at TEXT NOT NULL
        )
        """,
    ):
        connection.execute(statement)


@dataclass(frozen=True, kw_only=True)
class PendingCollectionRow:
    """What an import still owes the Discogs collection, kept until it is done or reported."""

    discogs_id: int
    add_to_collection: bool  # the release is still to be added
    add_started: bool = False  # the request to add it may have been sent
    instance_id: int | None = None  # the copy to grade; None for the new copy, or the only one
    changes: str | None = None  # JSON: the grades, by field, with "" meaning clear; None for none


def _add_review_accepted_at(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE releases ADD COLUMN review_accepted_at TEXT")


def _add_rip_times(connection: sqlite3.Connection) -> None:
    for statement in (
        "ALTER TABLE discs ADD COLUMN started_at TEXT",
        "ALTER TABLE discs ADD COLUMN seconds REAL",
        "ALTER TABLE tracks ADD COLUMN seconds_pass1 REAL",
        "ALTER TABLE tracks ADD COLUMN seconds_pass2 REAL",
    ):
        connection.execute(statement)


def _add_accuraterip_known(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE discs ADD COLUMN ar_known INTEGER")


def _add_collection_instances(connection: sqlite3.Connection) -> None:
    for statement in (
        """
        CREATE TABLE collection_instances (
            instance_id INTEGER PRIMARY KEY,
            discogs_id INTEGER NOT NULL,
            folder_id INTEGER NOT NULL,
            media_condition TEXT,
            sleeve_condition TEXT,
            notes TEXT,
            synced_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX collection_instances_discogs_id ON collection_instances (discogs_id)",
    ):
        connection.execute(statement)


def _add_pending_collection(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE pending_collection (
            discogs_id INTEGER PRIMARY KEY,
            add_to_collection INTEGER NOT NULL,
            add_started INTEGER NOT NULL,
            instance_id INTEGER,
            changes TEXT
        )
        """
    )


# Append to this list; never change a migration that has been merged. The position of a migration
# is its schema version, stored in `PRAGMA user_version`.
MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [
    _initial_schema,
    _add_review_accepted_at,
    _add_rip_times,
    _add_accuraterip_known,
    _add_collection_instances,
    _add_pending_collection,
]


def connect(path: Path) -> sqlite3.Connection:
    """Open the database, creating the file if needed, and bring its schema up to date.

    The parent directory must exist, so that an unmounted disk is not silently written around.
    The caller closes the connection.
    """
    try:
        connection = sqlite3.connect(path, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA journal_mode = WAL")
            _migrate(connection)
        except BaseException:
            connection.close()
            raise
    except sqlite3.Error as error:
        raise DatabaseError(f"Cannot open the database {path}: {error}") from error
    return connection


@contextmanager
def transaction(connection: sqlite3.Connection) -> Iterator[None]:
    """Commit everything done inside, or nothing. Nested uses join the outer transaction."""
    if connection.in_transaction:
        yield
        return
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def _migrate(connection: sqlite3.Connection) -> None:
    while True:
        with transaction(connection):
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise DatabaseError(
                    f"The database has schema version {version}, newer than this spindle knows"
                )
            if version == len(MIGRATIONS):
                return
            MIGRATIONS[version](connection)
            connection.execute(f"PRAGMA user_version = {version + 1}")


# Releases


def upsert_release(connection: sqlite3.Connection, row: ReleaseRow) -> ReleaseRow:
    """Insert or update a release and return it as stored.

    The existing row is found by `id` if given, else by `path`, else by `discogs_id`. Every column
    is written, so to change a stored release, `dataclasses.replace` the row that was read.
    `updated_at` moves only when something differs. A `discogs_id` or `path` belonging to another
    release raises `sqlite3.IntegrityError`.
    """
    with transaction(connection):
        if row.id is not None:
            existing = get_release(connection, row.id)
            if existing is None:
                raise DatabaseError(f"No release with id {row.id}")
        elif row.path is not None:
            existing = get_release_by_path(connection, row.path)
        elif row.discogs_id is not None:
            existing = get_release_by_discogs_id(connection, row.discogs_id)
        else:
            existing = None

        values = asdict(row)
        for managed in ("id", "created_at", "updated_at"):
            del values[managed]

        if existing is None:
            values["created_at"] = values["updated_at"] = now(connection)
            release_id = _insert(connection, "releases", values)
        else:
            release_id = existing.id
            if any(getattr(existing, key) != value for key, value in values.items()):
                values["updated_at"] = now(connection)
                _update(connection, "releases", release_id, values)

        stored = get_release(connection, release_id)
    assert stored is not None
    return stored


def get_release(connection: sqlite3.Connection, release_id: int) -> ReleaseRow | None:
    return _one(connection, ReleaseRow, "SELECT * FROM releases WHERE id = ?", release_id)


def get_release_by_path(connection: sqlite3.Connection, path: str) -> ReleaseRow | None:
    return _one(connection, ReleaseRow, "SELECT * FROM releases WHERE path = ?", path)


def get_release_by_discogs_id(connection: sqlite3.Connection, discogs_id: int) -> ReleaseRow | None:
    return _one(connection, ReleaseRow, "SELECT * FROM releases WHERE discogs_id = ?", discogs_id)


def find_releases_by_master_id(connection: sqlite3.Connection, master_id: int) -> list[ReleaseRow]:
    return _all(
        connection, ReleaseRow, "SELECT * FROM releases WHERE master_id = ? ORDER BY id", master_id
    )


def find_releases_by_label_catno(
    connection: sqlite3.Connection, label: str, catno: str
) -> list[ReleaseRow]:
    """Releases with this label and catalogue number, ignoring case and whitespace.

    Nothing matches when there is no catalogue number, since that identifies no release.
    """
    if not clean_catno(catno):
        return []
    wanted = (normalise_label(label), normalise_catno(catno))
    return [
        row
        for row in list_releases(connection)
        if (normalise_label(row.label), normalise_catno(row.catno)) == wanted
    ]


def list_releases(connection: sqlite3.Connection) -> list[ReleaseRow]:
    return _all(connection, ReleaseRow, "SELECT * FROM releases ORDER BY id")


def delete_release(connection: sqlite3.Connection, release_id: int) -> None:
    """Delete a release row. It must have no discs."""
    connection.execute("DELETE FROM releases WHERE id = ?", (release_id,))


def save_review(connection: sqlite3.Connection, row: ReleaseRow, review_toml: str) -> ReleaseRow:
    """Store a review document the user has just accepted on a release row, new or existing."""
    with transaction(connection):
        accepted = replace(row, review_toml=review_toml, review_accepted_at=now(connection))
        return upsert_release(connection, accepted)


# Discs and tracks


def upsert_disc(connection: sqlite3.Connection, row: DiscRow) -> DiscRow:
    """Insert or replace the disc with this release and number, and return it as stored.

    `ripped_at` is set to now if not given.
    """
    if row.ripped_at is None:
        row = replace(row, ripped_at=now(connection))
    _upsert(connection, "discs", row, ("release_id", "number"))
    stored = _one(
        connection,
        DiscRow,
        "SELECT * FROM discs WHERE release_id = ? AND number = ?",
        row.release_id,
        row.number,
    )
    assert stored is not None
    return stored


def list_discs(connection: sqlite3.Connection, release_id: int) -> list[DiscRow]:
    return _all(
        connection, DiscRow, "SELECT * FROM discs WHERE release_id = ? ORDER BY number", release_id
    )


def upsert_track(connection: sqlite3.Connection, row: TrackRow) -> TrackRow:
    """Insert or replace the track with this disc and number, and return it as stored."""
    _upsert(connection, "tracks", row, ("disc_id", "number"))
    stored = _one(
        connection,
        TrackRow,
        "SELECT * FROM tracks WHERE disc_id = ? AND number = ?",
        row.disc_id,
        row.number,
    )
    assert stored is not None
    return stored


def delete_tracks(connection: sqlite3.Connection, disc_id: int) -> None:
    """Forget a disc's tracks, so that a new rip leaves none of the old ones behind."""
    connection.execute("DELETE FROM tracks WHERE disc_id = ?", (disc_id,))


def list_tracks(connection: sqlite3.Connection, disc_id: int) -> list[TrackRow]:
    return _all(
        connection, TrackRow, "SELECT * FROM tracks WHERE disc_id = ? ORDER BY number", disc_id
    )


# Collection


def upsert_collection_item(connection: sqlite3.Connection, row: CollectionRow) -> None:
    if row.synced_at is None:
        row = replace(row, synced_at=now(connection))
    _upsert(connection, "collection", row, ("discogs_id",))


def replace_collection(connection: sqlite3.Connection, rows: Iterable[CollectionRow]) -> None:
    """Replace the whole cached collection in one transaction.

    A release owned more than once is stored once.
    """
    with transaction(connection):
        connection.execute("DELETE FROM collection")
        for row in rows:
            upsert_collection_item(connection, row)


def get_collection_item(connection: sqlite3.Connection, discogs_id: int) -> CollectionRow | None:
    return _one(
        connection, CollectionRow, "SELECT * FROM collection WHERE discogs_id = ?", discogs_id
    )


def list_collection(connection: sqlite3.Connection) -> list[CollectionRow]:
    return _all(connection, CollectionRow, "SELECT * FROM collection ORDER BY discogs_id")


# Collection instances: every copy owned, where `collection` holds each release once.


def upsert_collection_instance(connection: sqlite3.Connection, row: CollectionInstanceRow) -> None:
    if row.synced_at is None:
        row = replace(row, synced_at=now(connection))
    _upsert(connection, "collection_instances", row, ("instance_id",))


def replace_collection_instances(
    connection: sqlite3.Connection, rows: Iterable[CollectionInstanceRow]
) -> None:
    """Replace every cached copy in one transaction."""
    with transaction(connection):
        connection.execute("DELETE FROM collection_instances")
        for row in rows:
            upsert_collection_instance(connection, row)


def list_collection_instances(
    connection: sqlite3.Connection, discogs_id: int | None = None
) -> list[CollectionInstanceRow]:
    """Every cached copy, or only the copies of one release."""
    if discogs_id is None:
        return _all(
            connection,
            CollectionInstanceRow,
            "SELECT * FROM collection_instances ORDER BY discogs_id, instance_id",
        )
    return _all(
        connection,
        CollectionInstanceRow,
        "SELECT * FROM collection_instances WHERE discogs_id = ? ORDER BY instance_id",
        discogs_id,
    )


# Pending collection work: the add and the grades an import owes Discogs, kept until done, so that
# an interruption cannot lose them.


def upsert_pending_collection(connection: sqlite3.Connection, row: PendingCollectionRow) -> None:
    _upsert(connection, "pending_collection", row, ("discogs_id",))


def get_pending_collection(
    connection: sqlite3.Connection, discogs_id: int
) -> PendingCollectionRow | None:
    row = _one(
        connection,
        PendingCollectionRow,
        "SELECT * FROM pending_collection WHERE discogs_id = ?",
        discogs_id,
    )
    if row is None:
        return None
    return replace(
        row, add_to_collection=bool(row.add_to_collection), add_started=bool(row.add_started)
    )


def delete_pending_collection(connection: sqlite3.Connection, discogs_id: int) -> None:
    connection.execute("DELETE FROM pending_collection WHERE discogs_id = ?", (discogs_id,))


# Timestamps


def now(connection: sqlite3.Connection) -> str:
    """The current UTC time in ISO 8601.

    Every timestamp comes from the database, so they are all written the same way, whatever
    the caller.
    """
    return connection.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now')").fetchone()[0]


# Helpers. Table and column names come only from this module, never from data.


def _insert(connection: sqlite3.Connection, table: str, values: dict[str, Any]) -> int:
    columns = ", ".join(values)
    marks = ", ".join("?" * len(values))
    cursor = connection.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({marks})", list(values.values())
    )
    return cursor.lastrowid


def _update(
    connection: sqlite3.Connection, table: str, row_id: int, values: dict[str, Any]
) -> None:
    assignments = ", ".join(f"{column} = ?" for column in values)
    connection.execute(f"UPDATE {table} SET {assignments} WHERE id = ?", [*values.values(), row_id])


def _upsert(connection: sqlite3.Connection, table: str, row: Any, key: tuple[str, ...]) -> None:
    values = {name: value for name, value in asdict(row).items() if name != "id"}
    columns = ", ".join(values)
    marks = ", ".join("?" * len(values))
    updates = ", ".join(f"{name} = excluded.{name}" for name in values if name not in key)
    connection.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({marks}) "
        f"ON CONFLICT ({', '.join(key)}) DO UPDATE SET {updates}",
        list(values.values()),
    )


def _one[Row](
    connection: sqlite3.Connection, kind: type[Row], query: str, *parameters: Any
) -> Row | None:
    rows = _all(connection, kind, query, *parameters)
    return rows[0] if rows else None


def _all[Row](
    connection: sqlite3.Connection, kind: type[Row], query: str, *parameters: Any
) -> list[Row]:
    names = [field.name for field in fields(kind)]
    return [
        kind(**{name: row[name] for name in names})
        for row in connection.execute(query, parameters).fetchall()
    ]
