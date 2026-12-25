"""Grading the condition of collection items: `spindle grade`.

The grades live in the owner's Discogs collection, in the standard `Media Condition`, `Sleeve
Condition` and `Notes` fields of each copy, and that is the source of truth. The
`collection_instances` table is a local copy of them.
"""

import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace

from spindle import db
from spindle.discogs import DiscogsClient, DiscogsError, Json

Ask = Callable[[str], str]  # shows a prompt and returns what was typed
Echo = Callable[[str], None]

KEEP = ""
CLEAR = "-"

# The collection fields spindle reads and writes, by the name Discogs gives them.
FIELD_NAMES = {
    "media_condition": "Media Condition",
    "sleeve_condition": "Sleeve Condition",
    "notes": "Notes",
}


class GradingError(Exception):
    """A release cannot be graded. The message says why."""


class UnclearCopy(GradingError):
    """No copy was named, and the collection does not hold exactly one."""


@dataclass(frozen=True)
class PendingGrades:
    """Grades asked for by `add`, to be written to Discogs at import.

    `instance_id` is the copy to grade, or None for the copy the import adds. `changes` is what
    `ask_grades` returned.
    """

    instance_id: int | None
    changes: dict[str, str]


# A callable that writes changes to one copy of a release: by instance ID, or the only copy.
SaveGrades = Callable[[int, int | None, Mapping[str, str]], None]


@dataclass(frozen=True)
class Grade:
    code: str  # what is typed and shown
    value: str  # what Discogs stores
    media: bool  # whether it can grade the media, as well as the sleeve


# The standard Discogs scale, best first. It is not read from Discogs.
GRADES = (
    Grade("M", "Mint (M)", True),
    Grade("NM", "Near Mint (NM or M-)", True),
    Grade("VG+", "Very Good Plus (VG+)", True),
    Grade("VG", "Very Good (VG)", True),
    Grade("G+", "Good Plus (G+)", True),
    Grade("G", "Good (G)", True),
    Grade("F", "Fair (F)", True),
    Grade("P", "Poor (P)", True),
    Grade("Generic", "Generic", False),
    Grade("Not Graded", "Not Graded", False),
    Grade("No Cover", "No Cover", False),
)
_ALIASES = {"m-": "NM"}
_BY_CODE = {grade.code.casefold(): grade for grade in GRADES}
_BY_VALUE = {grade.value: grade for grade in GRADES}


def short_code(value: str | None) -> str:
    """How a stored grade is shown: its short code, a value not on the scale as it is, or `-`."""
    if value is None:
        return "-"
    grade = _BY_VALUE.get(value)
    return grade.code if grade else value


def find_grade(typed: str) -> Grade | None:
    """The grade a typed code names, ignoring case, or None."""
    key = typed.strip().casefold()
    return _BY_CODE.get(key) or _BY_CODE.get(_ALIASES.get(key, "").casefold())


def field_ids(fields: list[Json]) -> dict[str, int]:
    """The ID of each field spindle uses, from `DiscogsClient.collection_fields`."""
    by_name = {field.get("name"): field.get("id") for field in fields}
    missing = [name for name in FIELD_NAMES.values() if not isinstance(by_name.get(name), int)]
    if missing:
        names = ", ".join(f"`{name}`" for name in missing)
        raise DiscogsError(f"Your Discogs collection has no field named {names}.")
    return {key: by_name[name] for key, name in FIELD_NAMES.items()}


def instance_row(item: Json, ids: Mapping[str, int]) -> db.CollectionInstanceRow:
    """A collection item, as Discogs lists it, as a row of `collection_instances`."""
    values = {note.get("field_id"): note.get("value") for note in item.get("notes") or []}
    return db.CollectionInstanceRow(
        instance_id=item["instance_id"],
        discogs_id=item.get("id") or item["basic_information"]["id"],
        folder_id=item["folder_id"],
        **{key: _text(values.get(field_id)) for key, field_id in ids.items()},
    )


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def ask_grades(
    ask: Ask,
    echo: Echo,
    *,
    media_condition: str | None,
    sleeve_condition: str | None,
    notes: str | None,
) -> dict[str, str]:
    """Ask for the media and sleeve grades and the notes, starting from the current values.

    Returns only what the user changed, by field, with `""` meaning clear it.
    """
    answers = {
        "media_condition": _ask_grade(ask, echo, "Media condition", media_condition, media=True),
        "sleeve_condition": _ask_grade(
            ask, echo, "Sleeve condition", sleeve_condition, media=False
        ),
        "notes": _ask_notes(ask, notes),
    }
    current = {
        "media_condition": media_condition,
        "sleeve_condition": sleeve_condition,
        "notes": notes,
    }
    return {
        key: value
        for key, value in answers.items()
        if value is not None and value != (current[key] or "")
    }


def _ask_grade(ask: Ask, echo: Echo, label: str, current: str | None, *, media: bool) -> str | None:
    """The new Discogs value, `""` to clear, or None to keep."""
    allowed = [grade for grade in GRADES if grade.media or not media]
    codes = " ".join(grade.code for grade in allowed if grade.media)
    if not media:
        codes = ", ".join([codes, *(grade.code for grade in allowed if not grade.media)])
    prompt = f"{label} [{short_code(current)}] ({codes}; Enter keeps, {CLEAR} clears)"
    while True:
        answer = ask(prompt).strip()
        if answer == KEEP:
            return None
        if answer == CLEAR:
            return ""
        grade = find_grade(answer)
        if grade is None:
            echo(f"Unknown grade: {answer}")
        elif media and not grade.media:
            echo(f"{grade.code} grades a sleeve, not the media.")
        else:
            return grade.value


def _ask_notes(ask: Ask, current: str | None) -> str | None:
    answer = ask(f"Notes [{current or '-'}] (Enter keeps, {CLEAR} clears)").strip()
    if answer == KEEP:
        return None
    return "" if answer == CLEAR else answer


def choose_copy(
    copies: list[db.CollectionInstanceRow], ask: Ask, echo: Echo
) -> db.CollectionInstanceRow:
    """The copy to grade: the only one, or the one the user picks by number."""
    if len(copies) == 1:
        return copies[0]
    echo("You have more than one copy of this release:")
    for number, copy in enumerate(copies, 1):
        notes = f"  notes: {copy.notes}" if copy.notes else ""
        echo(
            f"  {number}  folder {copy.folder_id}  media: {short_code(copy.media_condition)}, "
            f"sleeve: {short_code(copy.sleeve_condition)}{notes}"
        )
    while True:
        answer = ask(f"Copy [1-{len(copies)}]").strip()
        if answer.isascii() and answer.isdigit() and 1 <= int(answer) <= len(copies):
            return copies[int(answer) - 1]


def save_grades(
    client: DiscogsClient,
    connection: sqlite3.Connection,
    copy: db.CollectionInstanceRow,
    changes: Mapping[str, str],
    ids: Mapping[str, int],
    *,
    others: Iterable[db.CollectionInstanceRow] = (),
) -> None:
    """Write the changed fields of one copy to Discogs, then update its row in the cache.

    `others` are the release's other copies, as just read from Discogs. They are cached in the
    same transaction, because the cache holds every copy of a release or none of them: that is how
    `spindle status` tells a cache that is complete from one never synced.

    Each field is one request, so a failure part way leaves the earlier fields written on Discogs
    and the cache as it was. The next `collection sync` brings the cache up to date.
    """
    for key, value in changes.items():
        client.set_collection_field(
            copy.folder_id, copy.discogs_id, copy.instance_id, ids[key], value
        )
    with db.transaction(connection):
        db.upsert_collection_instance(connection, replace(copy, **changes, synced_at=None))
        for other in others:
            db.upsert_collection_instance(connection, replace(other, synced_at=None))


def read_copies(client: DiscogsClient, discogs_id: int) -> list[db.CollectionInstanceRow]:
    """Every copy of a release in the collection, read live, with its grades and notes."""
    return _read_copies(client, discogs_id)[0]


def _read_copies(
    client: DiscogsClient, discogs_id: int
) -> tuple[list[db.CollectionInstanceRow], dict[str, int]]:
    items = client.collection_copies(discogs_id)
    if not items:
        return [], {}
    ids = field_ids(client.collection_fields())
    return [instance_row(item, ids) for item in items], ids


def write_grades(
    client: DiscogsClient,
    connection: sqlite3.Connection,
    discogs_id: int,
    instance_id: int | None,
    changes: Mapping[str, str],
) -> None:
    """Write changes to one copy of a release: the one with `instance_id`, or else the only one.

    The copies are read live first, for the copy's folder and to cache its siblings.
    """
    rows, ids = _read_copies(client, discogs_id)
    if instance_id is None:
        if len(rows) != 1:
            raise UnclearCopy(f"Release {discogs_id} has {len(rows)} copies in your collection.")
        copy = rows[0]
    else:
        copy = next((row for row in rows if row.instance_id == instance_id), None)
        if copy is None:
            raise GradingError(
                f"Copy {instance_id} of release {discogs_id} is not in your Discogs collection."
            )
    others = [row for row in rows if row.instance_id != copy.instance_id]
    save_grades(client, connection, copy, changes, ids, others=others)


def grade_release(
    client: DiscogsClient,
    connection: sqlite3.Connection,
    discogs_id: int,
    *,
    ask: Ask,
    echo: Echo,
) -> bool:
    """Grade one copy of a release in the collection. Returns whether anything changed.

    The copies are read from Discogs rather than the cache, which may be stale.
    """
    items = client.collection_copies(discogs_id)
    if not items:
        raise GradingError(f"Release {discogs_id} is not in your Discogs collection.")
    ids = field_ids(client.collection_fields())
    rows = [instance_row(item, ids) for item in items]
    copy = choose_copy(rows, ask, echo)
    changes = ask_grades(
        ask,
        echo,
        media_condition=copy.media_condition,
        sleeve_condition=copy.sleeve_condition,
        notes=copy.notes,
    )
    if not changes:
        return False
    others = [row for row in rows if row.instance_id != copy.instance_id]
    save_grades(client, connection, copy, changes, ids, others=others)
    return True
