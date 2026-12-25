import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from spindle import db


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = db.connect(tmp_path / "spindle.db")
    yield connection
    connection.close()


def pragma(connection: sqlite3.Connection, name: str) -> object:
    return connection.execute(f"PRAGMA {name}").fetchone()[0]


def columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}


def test_migrates_an_empty_file(tmp_path: Path) -> None:
    path = tmp_path / "spindle.db"
    path.touch()
    connection = db.connect(path)
    assert pragma(connection, "user_version") == len(db.MIGRATIONS)
    assert pragma(connection, "foreign_keys") == 1
    assert pragma(connection, "journal_mode") == "wal"
    for table, row in [
        ("releases", db.ReleaseRow),
        ("discs", db.DiscRow),
        ("tracks", db.TrackRow),
        ("collection", db.CollectionRow),
        ("collection_instances", db.CollectionInstanceRow),
    ]:
        assert columns(connection, table) == set(row.__dataclass_fields__)
    connection.close()


def test_applies_only_new_migrations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "spindle.db"
    db.connect(path).close()
    added = len(db.MIGRATIONS) + 1
    monkeypatch.setattr(
        db, "MIGRATIONS", [*db.MIGRATIONS, lambda c: c.execute("CREATE TABLE extra (x)")]
    )
    for _ in range(2):
        connection = db.connect(path)
        assert pragma(connection, "user_version") == added
        assert columns(connection, "extra") == {"x"}
        connection.close()


def test_failed_migration_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(connection: sqlite3.Connection) -> None:
        connection.execute("CREATE TABLE extra (x)")
        connection.execute("not sql")

    path = tmp_path / "spindle.db"
    good = list(db.MIGRATIONS)
    db.connect(path).close()
    monkeypatch.setattr(db, "MIGRATIONS", [*good, broken])
    with pytest.raises(db.DatabaseError):
        db.connect(path)
    monkeypatch.setattr(db, "MIGRATIONS", good)
    connection = db.connect(path)
    assert pragma(connection, "user_version") == len(good)
    assert columns(connection, "extra") == set()
    connection.close()


def test_migration_keeps_rows_stored_before_review_acceptance_was_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "spindle.db"
    every = list(db.MIGRATIONS)
    monkeypatch.setattr(db, "MIGRATIONS", every[:1])
    connection = db.connect(path)
    connection.execute(
        "INSERT INTO releases (discogs_id, label, catno, album_artist, title, origin, state, "
        "created_at, updated_at) VALUES (1, '', '', '', 'Old', 'cd', 'staging', '', '')"
    )
    connection.close()
    monkeypatch.setattr(db, "MIGRATIONS", every)
    connection = db.connect(path)
    row = db.get_release_by_discogs_id(connection, 1)
    assert (row.title, row.review_accepted_at) == ("Old", None)
    connection.close()


def test_migration_keeps_rows_stored_before_rip_times_were_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner's database is at version 2 and full of rows; it must come up without losing any.

    The rows go in with SQL, because at version 2 the repository functions would write columns the
    table does not have yet.
    """
    path = tmp_path / "spindle.db"
    every = list(db.MIGRATIONS)
    monkeypatch.setattr(db, "MIGRATIONS", every[:2])
    connection = db.connect(path)
    assert pragma(connection, "user_version") == 2
    connection.execute(
        "INSERT INTO releases (discogs_id, path, label, catno, album_artist, title, origin, "
        "state, created_at, updated_at) "
        "VALUES (7, 'L/old', '', '', '', 'Old', 'cd', 'present', '', '')"
    )
    connection.execute(
        "INSERT INTO discs (release_id, number, cddb_id, ripped_at) VALUES (1, 1, 'abc', 'then')"
    )
    connection.execute(
        "INSERT INTO tracks (disc_id, number, crc32_pass1, result) VALUES (1, 1, 99, 'verified')"
    )
    connection.close()

    monkeypatch.setattr(db, "MIGRATIONS", every)
    connection = db.connect(path)
    assert pragma(connection, "user_version") == len(every)
    release = db.get_release_by_discogs_id(connection, 7)
    assert (release.title, release.path) == ("Old", "L/old")
    (stored,) = db.list_discs(connection, release.id)
    assert (stored.cddb_id, stored.ripped_at) == ("abc", "then")
    assert (stored.started_at, stored.seconds, stored.ar_known) == (None, None, None)
    (track,) = db.list_tracks(connection, stored.id)
    assert (track.crc32_pass1, track.result) == (99, db.TrackResult.VERIFIED)
    assert (track.seconds_pass1, track.seconds_pass2) == (None, None)
    connection.close()


def test_migration_keeps_rows_stored_before_accuraterip_knowledge_was_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disc ripped at version 3 has no `ar_known`, and must come up with it null, not false."""
    path = tmp_path / "spindle.db"
    every = list(db.MIGRATIONS)
    monkeypatch.setattr(db, "MIGRATIONS", every[:3])
    connection = db.connect(path)
    assert pragma(connection, "user_version") == 3
    connection.execute(
        "INSERT INTO releases (discogs_id, label, catno, album_artist, title, origin, "
        "state, created_at, updated_at) VALUES (7, '', '', '', 'Old', 'cd', 'present', '', '')"
    )
    connection.execute(
        "INSERT INTO discs (release_id, number, ar_id1, ripped_at) VALUES (1, 1, 'aa', 'then')"
    )
    connection.close()

    monkeypatch.setattr(db, "MIGRATIONS", every)
    connection = db.connect(path)
    assert pragma(connection, "user_version") == len(every)
    release = db.get_release_by_discogs_id(connection, 7)
    (stored,) = db.list_discs(connection, release.id)
    assert (stored.ar_id1, stored.ripped_at) == ("aa", "then")
    assert stored.ar_known is None
    connection.close()


@pytest.mark.parametrize("known", [True, False, None])
def test_accuraterip_knowledge_survives_a_round_trip(
    connection: sqlite3.Connection, known: bool | None
) -> None:
    release = db.upsert_release(connection, db.ReleaseRow(discogs_id=1))
    stored = db.upsert_disc(connection, db.DiscRow(release_id=release.id, number=1, ar_known=known))
    assert stored.ar_known is known
    (read_back,) = db.list_discs(connection, release.id)
    assert read_back.ar_known is known


def test_rip_times_are_stored_as_floats(connection: sqlite3.Connection) -> None:
    release = db.upsert_release(connection, db.ReleaseRow(discogs_id=1))
    disc = db.upsert_disc(
        connection,
        db.DiscRow(
            release_id=release.id, number=1, started_at="2026-11-30T12:00:00.000Z", seconds=862.4
        ),
    )
    stored = db.upsert_track(
        connection,
        db.TrackRow(disc_id=disc.id, number=1, seconds_pass1=61.5, seconds_pass2=62.25),
    )
    assert (disc.started_at, disc.seconds) == ("2026-11-30T12:00:00.000Z", 862.4)
    assert (stored.seconds_pass1, stored.seconds_pass2) == (61.5, 62.25)


def test_newer_schema_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "spindle.db"
    connection = db.connect(path)
    connection.execute("PRAGMA user_version = 99")
    connection.close()
    with pytest.raises(db.DatabaseError, match="newer"):
        db.connect(path)


def test_missing_parent_directory_is_not_created(tmp_path: Path) -> None:
    with pytest.raises(db.DatabaseError):
        db.connect(tmp_path / "missing" / "spindle.db")
    assert not (tmp_path / "missing").exists()


def test_release_upsert_and_lookups(connection: sqlite3.Connection) -> None:
    stored = db.upsert_release(
        connection,
        db.ReleaseRow(
            discogs_id=10, master_id=5, path="L/r", label="Warp Records", catno="WARPCD  79"
        ),
    )
    assert stored.id is not None
    assert stored.created_at == stored.updated_at
    assert stored.origin is db.Origin.UNKNOWN
    assert db.get_release(connection, stored.id) == stored
    assert db.get_release_by_path(connection, "L/r") == stored
    assert db.get_release_by_discogs_id(connection, 10) == stored
    assert db.find_releases_by_master_id(connection, 5) == [stored]
    assert db.find_releases_by_label_catno(connection, "warp records", "warp cd 79") == [stored]
    assert db.find_releases_by_label_catno(connection, "Other", "WARPCD 79") == []

    assert db.upsert_release(connection, stored) == stored  # unchanged, so not touched
    changed = db.upsert_release(connection, replace(stored, origin=db.Origin.CD))
    assert changed.id == stored.id
    assert changed.origin is db.Origin.CD
    assert changed.created_at == stored.created_at
    assert db.list_releases(connection) == [changed]


def test_release_without_a_path_is_found_by_discogs_id(connection: sqlite3.Connection) -> None:
    first = db.upsert_release(connection, db.ReleaseRow(discogs_id=10))
    second = db.upsert_release(connection, db.ReleaseRow(discogs_id=10, title="T"))
    other = db.upsert_release(connection, db.ReleaseRow(discogs_id=11))
    assert second.id == first.id != other.id
    moved = db.upsert_release(connection, replace(second, path="L/r"))
    assert moved.id == first.id


def test_no_catno_matches_nothing(connection: sqlite3.Connection) -> None:
    db.upsert_release(connection, db.ReleaseRow(path="a", label="L", catno=""))
    assert db.find_releases_by_label_catno(connection, "L", "") == []
    assert db.find_releases_by_label_catno(connection, "L", "none") == []


def test_constraints(connection: sqlite3.Connection) -> None:
    db.upsert_release(connection, db.ReleaseRow(discogs_id=10, path="a"))
    with pytest.raises(sqlite3.IntegrityError):
        db.upsert_release(connection, db.ReleaseRow(discogs_id=10, path="b"))
    with pytest.raises(sqlite3.IntegrityError):
        db.upsert_disc(connection, db.DiscRow(release_id=999, number=1))
    with pytest.raises(ValueError):
        db.ReleaseRow(origin="vinyl")
    with pytest.raises(db.DatabaseError):
        db.upsert_release(connection, db.ReleaseRow(id=999))


def test_discs_and_tracks(connection: sqlite3.Connection) -> None:
    release = db.upsert_release(connection, db.ReleaseRow(discogs_id=1))
    disc = db.upsert_disc(connection, db.DiscRow(release_id=release.id, number=1))
    again = db.upsert_disc(connection, db.DiscRow(release_id=release.id, number=1, rip_log="log"))
    assert again.id == disc.id
    assert db.list_discs(connection, release.id) == [again]

    row = db.TrackRow(disc_id=disc.id, number=1, crc32_pass1=0xFFFFFFFF)
    track = db.upsert_track(connection, row)
    verified = db.upsert_track(connection, replace(row, result=db.TrackResult.SELF_VERIFIED))
    assert verified.id == track.id
    assert verified.crc32_pass1 == 0xFFFFFFFF
    assert db.list_tracks(connection, disc.id) == [verified]


def test_migration_adds_collection_instances_to_an_existing_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database at version 4 keeps its collection and gains an empty copy table."""
    path = tmp_path / "spindle.db"
    every = list(db.MIGRATIONS)
    monkeypatch.setattr(db, "MIGRATIONS", every[:4])
    connection = db.connect(path)
    assert pragma(connection, "user_version") == 4
    db.upsert_collection_item(connection, db.CollectionRow(discogs_id=7, title="Old"))
    connection.close()

    monkeypatch.setattr(db, "MIGRATIONS", every[:5])
    connection = db.connect(path)
    assert pragma(connection, "user_version") == 5
    assert db.get_collection_item(connection, 7).title == "Old"
    assert db.list_collection_instances(connection) == []
    indexes = {row["name"] for row in connection.execute("PRAGMA index_list(collection_instances)")}
    assert "collection_instances_discogs_id" in indexes
    connection.close()


def test_collection_instances(connection: sqlite3.Connection) -> None:
    db.replace_collection_instances(
        connection,
        [
            db.CollectionInstanceRow(
                instance_id=21, discogs_id=2, folder_id=1, media_condition="Mint (M)"
            ),
            db.CollectionInstanceRow(
                instance_id=20, discogs_id=2, folder_id=5, sleeve_condition="", notes=""
            ),
            db.CollectionInstanceRow(instance_id=10, discogs_id=1, folder_id=1),
        ],
    )
    assert [row.instance_id for row in db.list_collection_instances(connection)] == [10, 20, 21]
    second, first = db.list_collection_instances(connection, 2)[::-1]
    assert (first.instance_id, first.sleeve_condition, first.notes) == (20, None, None)
    assert (second.media_condition, bool(second.synced_at)) == ("Mint (M)", True)
    stored = connection.execute(
        "SELECT sleeve_condition, notes FROM collection_instances WHERE instance_id = 20"
    ).fetchone()
    assert (stored[0], stored[1]) == (None, None)

    db.upsert_collection_instance(connection, replace(first, notes="Cracked case", synced_at=None))
    assert db.list_collection_instances(connection, 2)[0].notes == "Cracked case"

    def failing() -> Iterator[db.CollectionInstanceRow]:
        yield db.CollectionInstanceRow(instance_id=99, discogs_id=9, folder_id=1)
        raise RuntimeError("sync failed")

    with pytest.raises(RuntimeError):
        db.replace_collection_instances(connection, failing())
    assert [row.instance_id for row in db.list_collection_instances(connection)] == [10, 20, 21]


def test_collection_is_replaced_atomically(connection: sqlite3.Connection) -> None:
    db.replace_collection(connection, [db.CollectionRow(discogs_id=1, title="old")])
    assert db.get_collection_item(connection, 1).synced_at

    def failing() -> Iterator[db.CollectionRow]:
        yield db.CollectionRow(discogs_id=2)
        raise RuntimeError("sync failed")

    with pytest.raises(RuntimeError):
        db.replace_collection(connection, failing())
    assert [row.discogs_id for row in db.list_collection(connection)] == [1]

    db.replace_collection(
        connection, [db.CollectionRow(discogs_id=3), db.CollectionRow(discogs_id=3)]
    )
    assert [row.discogs_id for row in db.list_collection(connection)] == [3]


def test_migration_adds_pending_collection_to_an_existing_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database at version 5 keeps its copies and gains an empty pending collection table."""
    path = tmp_path / "spindle.db"
    every = list(db.MIGRATIONS)
    monkeypatch.setattr(db, "MIGRATIONS", every[:5])
    connection = db.connect(path)
    copy = db.CollectionInstanceRow(instance_id=1, discogs_id=7, folder_id=1)
    db.upsert_collection_instance(connection, copy)
    connection.close()

    monkeypatch.setattr(db, "MIGRATIONS", every)
    connection = db.connect(path)
    assert pragma(connection, "user_version") == len(every) == 6
    assert [row.instance_id for row in db.list_collection_instances(connection)] == [1]
    assert db.get_pending_collection(connection, 7) is None
    connection.close()


def test_pending_collection(connection: sqlite3.Connection) -> None:
    row = db.PendingCollectionRow(discogs_id=7, add_to_collection=True, changes='{"notes": ""}')
    db.upsert_pending_collection(connection, row)
    assert db.get_pending_collection(connection, 7) == row
    done = db.PendingCollectionRow(discogs_id=7, add_to_collection=False, instance_id=555)
    db.upsert_pending_collection(connection, done)
    assert db.get_pending_collection(connection, 7) == done
    assert db.get_pending_collection(connection, 7).add_to_collection is False
    db.delete_pending_collection(connection, 7)
    assert db.get_pending_collection(connection, 7) is None
