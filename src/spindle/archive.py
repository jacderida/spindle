"""Reading the existing archive: `<archive>/<Label>/<release directory>/`. Never writes."""

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from mutagen import MutagenError
from mutagen.flac import FLAC

from spindle.db import State
from spindle.naming import ParsedDir, clean_catno, parse_release_dir

_DISC_DIR = re.compile(r"CD([1-9]\d*)\Z")
COVER_NAME = "cover.jpg"


@dataclass(frozen=True, kw_only=True)
class ReleaseTags:
    """What the first track says about its release. None means the tag is absent."""

    discogs_release_id: str | None = None  # as written; not necessarily a number
    label: str | None = None
    catno: str | None = None  # empty means the tag says there is none
    description_label: str | None = None
    description_catno: str | None = None
    album_artist: str | None = None
    album: str | None = None


@dataclass(frozen=True, kw_only=True)
class ScannedRelease:
    path: Path
    relative_path: str  # `<Label>/<release directory>`, relative to the archive root
    parsed: ParsedDir | None  # None when the directory name does not follow the scheme
    discs: dict[int, list[Path]] = field(default_factory=dict)  # FLAC files by disc number
    has_cover: bool = False
    state: State = State.PLACEHOLDER
    tags: ReleaseTags = field(default_factory=ReleaseTags)
    tag_error: str | None = None  # set when the first track could not be read


def scan(archive_dir: Path) -> Iterator[ScannedRelease]:
    """Yield every release directory two levels down, in path order.

    Loose files at the root or among the releases of a label are ignored.
    """
    for label_dir in _directories(archive_dir):
        for release_dir in _directories(label_dir):
            yield _scan_release(release_dir)


def parse_description(description: str) -> tuple[str, str] | None:
    """Split `<Label> (<CATNO>)` into label and catalogue number.

    The catalogue number is the final parenthesised group. Brackets are matched, so that both
    `Not On Label (Self-released) (none)` and `FXHE Records (AOS (5000))` split correctly.
    """
    if not description.endswith(")"):
        return None
    depth = 0
    for index in range(len(description) - 1, -1, -1):
        if description[index] == ")":
            depth += 1
        elif description[index] == "(":
            depth -= 1
            if depth == 0:
                if index == 0 or description[index - 1] != " ":
                    return None
                return description[: index - 1], clean_catno(description[index + 1 : -1])
    return None


def _directories(parent: Path) -> list[Path]:
    return sorted(path for path in parent.iterdir() if path.is_dir())


def _scan_release(path: Path) -> ScannedRelease:
    try:
        parsed = parse_release_dir(path.name)
    except ValueError:
        parsed = None

    flacs = sorted(f for f in path.rglob("*") if f.suffix.lower() == ".flac" and f.is_file())
    discs: dict[int, list[Path]] = {}
    for flac in flacs:
        if flac.parent == path:
            discs.setdefault(1, []).append(flac)
        elif flac.parent.parent == path and (match := _DISC_DIR.match(flac.parent.name)):
            discs.setdefault(int(match[1]), []).append(flac)
    discs = dict(sorted(discs.items()))

    # A FLAC outside the expected places still counts: the directory is not a placeholder.
    first = next(iter(discs.values()))[0] if discs else next(iter(flacs), None)
    tags, tag_error = ReleaseTags(), None
    if first is not None:
        try:
            tags = _read_tags(first)
        except (MutagenError, OSError, ValueError) as error:
            tag_error = f"{first}: {error}"

    return ScannedRelease(
        path=path,
        relative_path=f"{path.parent.name}/{path.name}",
        parsed=parsed,
        discs=discs,
        has_cover=(path / COVER_NAME).is_file(),
        state=State.PRESENT if flacs else State.PLACEHOLDER,
        tags=tags,
        tag_error=tag_error,
    )


def _read_tags(path: Path) -> ReleaseTags:
    comments = FLAC(path).tags
    if comments is None:
        return ReleaseTags()

    def first(name: str) -> str | None:
        values = comments.get(name)
        return values[0] if values and values[0].strip() else None

    catno = first("CATALOGNUMBER")
    description = first("DESCRIPTION")
    label_and_catno = parse_description(description) if description else None
    return ReleaseTags(
        discogs_release_id=first("DISCOGS_RELEASE_ID"),
        label=first("LABEL"),
        catno=None if catno is None else clean_catno(catno),
        description_label=label_and_catno[0] if label_and_catno else None,
        description_catno=label_and_catno[1] if label_and_catno else None,
        album_artist=first("ALBUMARTIST"),
        album=first("ALBUM"),
    )
