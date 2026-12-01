"""Pure functions turning Discogs JSON into metadata. See "Name defaults" in the design.

Nothing here does I/O or changes case.
"""

import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from spindle.model import Disc, Release, Track
from spindle.naming import clean_catno

VARIOUS = "Various"
_VARIOUS_NAMES = ("Various", "Various Artists")

_DISAMBIGUATION = re.compile(r" \(\d+\)$")
_TRAILING_THE = re.compile(r"^(.+), (The)$")

# `CD1-4`, `CD-4`, `CD4`: only the first of these names a disc.
_CD_PREFIXED = re.compile(r"CD\s*(?:(\d+)\s*[-.]|[-.]?)\s*\d+(?:\.\d+|[a-z])?", re.IGNORECASE)
# `1-01`, `2-3`, with an optional sub-track suffix.
_DASHED = re.compile(r"(\d+)-\d+(?:\.\d+|[a-z])?", re.IGNORECASE)
_DOTTED = re.compile(r"(\d+)\.\d+[a-z]?", re.IGNORECASE)
_PLAIN = re.compile(r"\d+[a-z]?", re.IGNORECASE)

Json = Mapping[str, Any]


@dataclass(frozen=True)
class _Row:
    position: str
    artist: str
    title: str


def text(value: Any) -> str:
    return str(value or "").strip()


def positive(value: Any) -> int | None:
    """A year or ID. Discogs uses 0, and sometimes an empty string, for none."""
    number = int(value) if str(value or "").isdigit() else 0
    return number or None


def strip_disambiguation(name: str) -> str:
    """`Legowelt (2)` becomes `Legowelt`."""
    return _DISAMBIGUATION.sub("", name.strip()).strip()


def natural_order(name: str) -> str:
    """`Cosmic Jokers, The` becomes `The Cosmic Jokers`."""
    return _TRAILING_THE.sub(r"\2 \1", name)


def artist_credit(artists: Iterable[Json]) -> str:
    """The credited names, joined with each entry's `join` text."""
    credit = ""
    separator = ""
    for artist in artists:
        name = text(artist.get("anv")) or text(artist.get("name"))
        name = natural_order(strip_disambiguation(name))
        if not name:
            continue
        credit += separator + name
        join = text(artist.get("join")) or ","
        separator = ", " if join == "," else f" {join} "
    return credit


def album_artist(artists: Sequence[Json]) -> str:
    # The name is checked too, since a variation such as `V/A` still means Various.
    if len(artists) == 1 and strip_disambiguation(text(artists[0].get("name"))) in _VARIOUS_NAMES:
        return VARIOUS
    credit = artist_credit(artists)
    return VARIOUS if credit in _VARIOUS_NAMES else credit


def first_label(labels: Sequence[Json]) -> tuple[str, str]:
    """The name and catalogue number of the first label, each empty if there is none."""
    if not labels:
        return "", ""
    label = strip_disambiguation(text(labels[0].get("name")))
    return label, clean_catno(text(labels[0].get("catno")))


def genres(release: Json) -> list[str]:
    """Genres then styles, without duplicates."""
    names = [*(release.get("genres") or []), *(release.get("styles") or [])]
    return list(dict.fromkeys(name for name in map(text, names) if name))


def cover_url(images: Sequence[Json]) -> str | None:
    primary = [image for image in images if image.get("type") == "primary"]
    for image in [*primary, *images]:
        if uri := text(image.get("uri")):
            return uri
    return None


def original_year(
    master_year: int | None, pressing_year: int | None
) -> tuple[int | None, int | None]:
    """The original year for `DATE`, and the master year that was too late to be one.

    The music cannot have been released after the disc that carries it, so a master year later
    than the pressing year is not an original year. Discogs masters pick such values up when a
    later reissue is edited into them. The pressing year is used instead, exactly as it is when
    there is no master year at all, and the master year is returned so that the review can say
    what was decided. Equal years need no explanation.
    """
    if master_year is None:
        return pressing_year, None
    if pressing_year is not None and master_year > pressing_year:
        return pressing_year, master_year
    return master_year, None


def release_from_json(data: Json, master_year: int | None = None) -> Release:
    """Build a `Release`. `master_year` is the master release's year, if there is one."""
    artist = album_artist(data.get("artists") or [])
    label, catno = first_label(data.get("labels") or [])
    year = positive(data.get("year"))
    original, later_master_year = original_year(master_year, year)
    return Release(
        discogs_id=data["id"],
        master_id=positive(data.get("master_id")),
        label=label,
        catno=catno,
        album_artist=artist,
        title=text(data.get("title")),
        year=year,
        original_year=original,
        later_master_year=later_master_year,
        genres=genres(data),
        discs=discs(data.get("tracklist") or [], artist),
        cover_url=cover_url(data.get("images") or []),
    )


def discs(tracklist: Iterable[Json], default_artist: str) -> list[Disc]:
    """Group the tracklist into CDs, numbering discs and the tracks on each from 1."""
    rows = list(_rows(tracklist, default_artist))
    # In a mixed release, positions such as `DVD-1` or `A1` belong to the other formats. They are
    # only dropped when there is something else to keep.
    if any(_is_cd_position(row.position) for row in rows):
        rows = [row for row in rows if not row.position or _is_cd_position(row.position)]

    # `1.05` is disc 1, but alongside plain numbers `5.1` is part of track 5.
    dotted_is_disc = not any(_PLAIN.fullmatch(row.position) for row in rows)

    grouped: dict[int, list[_Row]] = {}
    current: int | None = None
    pending: list[_Row] = []  # rows without a position, before any row with one
    for row in rows:
        if not row.position:
            if current is None:
                pending.append(row)
                continue
        else:
            current = _disc_number(row.position, dotted_is_disc)
        grouped.setdefault(current, []).extend([*pending, row])
        pending = []
    if pending:
        grouped[1] = pending

    return [
        Disc(
            number=number,
            tracks=[
                Track(number=index, artist=row.artist, title=row.title)
                for index, row in enumerate(grouped[key], 1)
            ],
        )
        for number, key in enumerate(sorted(grouped), 1)
    ]


def _rows(
    tracklist: Iterable[Json], default_artist: str, parent_position: str = ""
) -> Iterator[_Row]:
    for entry in tracklist:
        kind = entry.get("type_") or "track"
        position = text(entry.get("position")) or parent_position
        artist = artist_credit(entry.get("artists") or []) or default_artist
        if kind == "heading":
            continue
        if kind == "index" and entry.get("sub_tracks"):
            yield from _rows(entry["sub_tracks"], artist, position)
        elif position or kind == "track":
            yield _Row(position, artist, text(entry.get("title")))


def _is_cd_position(position: str) -> bool:
    patterns = (_CD_PREFIXED, _DASHED, _DOTTED, _PLAIN)
    return any(pattern.fullmatch(position) for pattern in patterns)


def _disc_number(position: str, dotted_is_disc: bool) -> int:
    if match := _CD_PREFIXED.fullmatch(position):
        return int(match[1] or 1)
    if match := _DASHED.fullmatch(position):
        return int(match[1])
    if dotted_is_disc and (match := _DOTTED.fullmatch(position)):
        return int(match[1])
    return 1
