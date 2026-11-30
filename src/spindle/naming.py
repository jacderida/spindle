"""Pure functions turning metadata into archive paths and back. See "Archive layout" in the design.

Nothing here does I/O or changes case.
"""

import re
from dataclasses import dataclass
from pathlib import PurePath

from spindle.model import Disc, Release, Track

NO_LABEL = "Not On Label"
NO_CATNO = "none"
_NOT_DIRECTORIES = ("", ".", "..")
UNKNOWN_YEAR = "Unknown"

_REPLACED = str.maketrans(dict.fromkeys('/:?*"<>|\\', " "))
_YEAR_SUFFIX = re.compile(rf" \((\d{{4}}|{UNKNOWN_YEAR})\)\Z")


@dataclass(frozen=True)
class ParsedDir:
    """The parts of a release directory name, in the same terms as `Release`."""

    catno: str  # empty for `[none]`
    artist: str
    title: str
    year: int | None  # None for `(Unknown)`


def sanitise(component: str) -> str:
    """Make one path component safe. Runs of spaces are deliberately not collapsed."""
    return component.translate(_REPLACED).rstrip(" ")


def clean_catno(catno: str) -> str:
    """Return the catalogue number, or an empty string if it stands for "no catalogue number"."""
    return "" if catno.strip().casefold() in ("", NO_CATNO) else catno


def release_dir(release: Release) -> PurePath:
    """`<Label>/[<CATNO>] <Album artist> - <Title> (<Year>)`, relative to the archive root."""
    label = sanitise(release.label)
    # These would drop a directory level, or file the release outside its place in the archive.
    if label in _NOT_DIRECTORIES:
        label = NO_LABEL
    catno = clean_catno(release.catno) or NO_CATNO
    year = release.year or UNKNOWN_YEAR
    name = sanitise(f"[{catno}] {release.album_artist} - {release.title} ({year})")
    return PurePath(label, name)


def track_filename(track: Track) -> str:
    """`NN - <Title>.flac`."""
    # The component ends in the extension, so dots ending a title stay: `N.S.U..flac`.
    return sanitise(f"{track.number:02d} - {track.title}.flac")


def track_path(release: Release, disc: Disc, track: Track) -> PurePath:
    """The path of a track, with a `CD<n>` level only for multi-disc releases."""
    directory = release_dir(release)
    if len(release.discs) > 1:
        directory /= f"CD{disc.number}"
    return directory / track_filename(track)


def parse_release_dir(name: str) -> ParsedDir:
    """Split a release directory name. Raise ValueError if it does not follow the scheme.

    The catalogue number may contain brackets and spaces. The artist ends at the first ` - `
    after it, and the year is the final parenthesised group.
    """
    error = ValueError(f"Not a release directory name: {name!r}")
    end = _closing_bracket(name)
    year = _YEAR_SUFFIX.search(name)
    if end is None or year is None or not name.startswith("] ", end):
        raise error
    artist, separator, title = name[end + 2 : year.start()].partition(" - ")
    if not separator:
        raise error
    return ParsedDir(
        catno=clean_catno(name[1:end]),
        artist=artist,
        title=title,
        year=None if year[1] == UNKNOWN_YEAR else int(year[1]),
    )


def _closing_bracket(name: str) -> int | None:
    """The index of the `]` matching a leading `[`."""
    if not name.startswith("["):
        return None
    depth = 0
    for index, char in enumerate(name):
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return index
    return None


def normalise_catno(catno: str) -> str:
    """For comparison only: casefolded with all whitespace removed."""
    return "".join(catno.split()).casefold()


def normalise_label(label: str) -> str:
    """For comparison only: casefolded with all whitespace removed."""
    return "".join(label.split()).casefold()
