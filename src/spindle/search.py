"""Searching Discogs for the CD release in hand."""

import sqlite3
from dataclasses import dataclass

from spindle import db
from spindle.discogs import DiscogsClient, Json
from spindle.naming import clean_catno
from spindle.normalise import natural_order, positive, strip_disambiguation, text

CD_FORMAT = "CD"


@dataclass(frozen=True, kw_only=True)
class SearchResult:
    discogs_id: int
    master_id: int | None
    label: str
    catno: str
    artist: str
    title: str
    year: int | None
    country: str
    formats: tuple[str, ...]  # format descriptions, such as `Album` or `Reissue`
    in_collection: bool


def search_releases(
    client: DiscogsClient,
    connection: sqlite3.Connection | None,
    *,
    barcode: str | None = None,
    catno: str | None = None,
    artist: str | None = None,
    title: str | None = None,
) -> list[SearchResult]:
    """CD releases matching a barcode or catalogue number, those in the collection first.

    Without a database connection, nothing is marked as in the collection.
    """
    if (barcode is None) == (catno is None):
        raise ValueError("Exactly one of barcode and catno is required")
    params = {"format": CD_FORMAT}
    for name, value in (
        ("barcode", barcode),
        ("catno", catno),
        ("artist", artist),
        ("release_title", title),
    ):
        if value is not None:
            params[name] = value

    owned: set[int] = set()
    if connection is not None:
        owned = {row.discogs_id for row in db.list_collection(connection)}
    results = [_result(item, owned) for item in client.search(**params)]
    # The sort is stable, so Discogs' order is kept within each group.
    return sorted(results, key=lambda result: not result.in_collection)


def _result(item: Json, owned: set[int]) -> SearchResult:
    # A search result has one `Artist - Title` string, where `*` marks a name variation.
    artist, separator, title = text(item.get("title")).partition(" - ")
    if not separator:
        artist, title = "", artist
    artist = natural_order(strip_disambiguation(artist.strip().removesuffix("*")))
    labels = item.get("label") or [""]
    formats = item.get("formats") or []
    descriptions = [text(d) for entry in formats for d in entry.get("descriptions") or []]
    return SearchResult(
        discogs_id=item["id"],
        master_id=positive(item.get("master_id")),
        label=strip_disambiguation(text(labels[0])),
        catno=clean_catno(text(item.get("catno"))),
        artist=artist,
        title=title.strip(),
        year=positive(item.get("year")),
        country=text(item.get("country")),
        formats=tuple(dict.fromkeys(descriptions)),
        in_collection=item["id"] in owned,
    )


def format_table(results: list[SearchResult]) -> str:
    """A numbered table. `*` marks a release in the cached collection."""
    header = ("#", "", "ID", "Label", "Cat. no.", "Artist", "Title", "Year", "Country", "Format")
    rows = [header]
    for number, result in enumerate(results, 1):
        cells = (
            str(number),
            "*" if result.in_collection else "",
            str(result.discogs_id),
            result.label,
            result.catno or "none",
            result.artist,
            result.title,
            str(result.year or ""),
            result.country,
            ", ".join(result.formats),
        )
        # Discogs text is user submitted; keep control characters away from the terminal.
        rows.append(tuple("".join(c if c.isprintable() else " " for c in cell) for cell in cells))
    widths = [max(len(row[i]) for row in rows) for i in range(len(header))]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    )
