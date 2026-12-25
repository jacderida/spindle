"""Caching the owner's Discogs collection."""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from spindle import db
from spindle.discogs import DiscogsClient, DiscogsError, Json
from spindle.grading import field_ids, instance_row
from spindle.normalise import album_artist, first_label, positive, text

# Joins the entries of the `formats` and `barcodes` columns.
SEPARATOR = "; "
CD_FORMATS = ("CD", "CDr")


@dataclass(frozen=True)
class SyncReport:
    stored: int
    cds: int
    copies: int


def sync_collection(
    client: DiscogsClient,
    connection: sqlite3.Connection,
    progress: Callable[[int, int], None] = lambda done, total: None,
) -> SyncReport:
    """Replace the cached collection, and every copy with its grades, with what Discogs holds now.

    Everything is fetched before anything is written, so a failure leaves the old cache.

    The collection listing has no barcodes, so each CD needs its release fetched as well. A CD
    already in the cache keeps its stored barcodes, which makes later syncs quick. `progress` is
    called with the number of releases fetched and the number to fetch.
    """
    every = client.collection()
    ids = field_ids(client.collection_fields())
    copies = [instance_row(item, ids) for item in every]
    # A release owned more than once is stored once in `collection`, and once per copy in
    # `collection_instances`.
    items = {item["basic_information"]["id"]: item for item in every}
    cached = {row.discogs_id: row for row in db.list_collection(connection)}
    cds = {key for key, item in items.items() if _is_cd(item["basic_information"])}

    barcodes = {key: cached[key].barcodes for key in cds if key in cached}
    missing = [key for key in items if key in cds and key not in barcodes]
    for done, release_id in enumerate(missing, 1):
        barcodes[release_id] = _barcodes(client, release_id)
        progress(done, len(missing))

    with db.transaction(connection):
        db.replace_collection(
            connection,
            [_row(item["basic_information"], barcodes.get(key, "")) for key, item in items.items()],
        )
        db.replace_collection_instances(connection, copies)
    return SyncReport(stored=len(items), cds=len(cds), copies=len(copies))


def _is_cd(information: Json) -> bool:
    return any(entry.get("name") in CD_FORMATS for entry in information.get("formats") or [])


def _barcodes(client: DiscogsClient, release_id: int) -> str:
    try:
        release = client.release(release_id)
    except DiscogsError as error:
        # A release since removed from the database has no barcodes to give.
        if error.status != 404:
            raise
        return ""
    values = (
        text(identifier.get("value"))
        for identifier in release.get("identifiers") or []
        if identifier.get("type") == "Barcode"
    )
    return SEPARATOR.join(dict.fromkeys(value for value in values if value))


def _row(information: Json, barcodes: str) -> db.CollectionRow:
    label, catno = first_label(information.get("labels") or [])
    formats = (
        ", ".join(map(text, [entry.get("name"), *(entry.get("descriptions") or [])]))
        for entry in information.get("formats") or []
    )
    return db.CollectionRow(
        discogs_id=information["id"],
        master_id=positive(information.get("master_id")),
        label=label,
        catno=catno,
        artist=album_artist(information.get("artists") or []),
        title=text(information.get("title")),
        year=positive(information.get("year")),
        formats=SEPARATOR.join(formats),
        barcodes=barcodes,
    )
