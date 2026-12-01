"""Saying, last of all and in colour, which tracks AccurateRip could not confirm.

What matters is what came of asking AccurateRip about the disc, which is not the same as whether
its tracks matched:

- it was asked and has no entry for the disc (`NOT_FOUND`): nothing could ever have agreed, so
  `self-verified` is the best result its tracks can reach. That is normal, and worth one quiet
  line of fact and nothing more;
- it has entries and some track still did not match (`FOUND`): the real signal, since the
  likeliest reason is that this copy is damaged there. Those tracks are named in a coloured block;
- it could not be asked, or was not (`FAILED`, `NOT_ASKED`, or nothing recorded): the tracks are
  genuinely unconfirmed and could still be verified by asking again, so they are listed, and
  nothing claims AccurateRip does not have the disc.

An `unverified` track is listed in every case: giving up on a track is always worth shouting
about. When there is nothing of any kind to say, nothing is printed.

`style` is the only place that knows about colour, so the NO_COLOR check cannot be forgotten.
"""

import os
import sqlite3
from dataclasses import dataclass

import typer

from spindle import db
from spindle.model import Release, Track
from spindle.rip import RipReport
from spindle.verify import LookupResult

HEADING = "Not confirmed by AccurateRip:"

_COLOURS = {
    db.TrackResult.SELF_VERIFIED: typer.colors.YELLOW,
    db.TrackResult.UNVERIFIED: typer.colors.RED,
}

# The sentences under the block, in this order, each printed only where it is true.
_DISAGREES = "A self-verified track read the same way twice, but no AccurateRip entry agrees."
_UNCONFIRMED = (
    "A self-verified track read the same way twice, but AccurateRip has not confirmed it."
)
_NEVER_AGREED = "An unverified track never read the same way twice at all."


@dataclass(frozen=True, kw_only=True)
class Unconfirmed:
    """One track that came out of a rip as something other than `verified`."""

    disc: int
    track: int
    result: db.TrackResult
    title: str = ""  # `<artist> - <title>`, or the title alone; empty when it is not known
    # Whether AccurateRip held entries for this track's disc. Only then is there anything for a
    # self-verified track to have disagreed with.
    entries_exist: bool = False


@dataclass(frozen=True, kw_only=True)
class _DiscResults:
    """What one disc's rip came to, and what asking AccurateRip about it came to.

    `lookup` is None when no answer was recorded. `release_block` reads it back from a column
    that holds only "has an entry", "has no entry" and null, so there a failed lookup, a skipped
    one and a disc ripped before the column existed all arrive as None. They are treated alike:
    the tracks are listed and nothing is claimed about AccurateRip's contents.
    """

    number: int
    lookup: LookupResult | None
    tracks: int  # how many tracks the disc has, verified ones included
    unconfirmed: list[Unconfirmed]  # the tracks that are not `verified`

    @property
    def listed(self) -> list[Unconfirmed]:
        """The tracks worth naming: where AccurateRip has no entry, only abandoned ones."""
        if self.lookup is not LookupResult.NOT_FOUND:
            return self.unconfirmed
        return [entry for entry in self.unconfirmed if entry.result is db.TrackResult.UNVERIFIED]

    @property
    def self_verified(self) -> int:
        return sum(entry.result is db.TrackResult.SELF_VERIFIED for entry in self.unconfirmed)


def style(text: str, result: db.TrackResult) -> str:
    """`text` in the colour of `result`: yellow for self-verified, red for unverified.

    `verified` is never coloured. Nothing is when NO_COLOR is set to anything non-empty, and
    `click.echo` drops the codes itself when it is not writing to a terminal.
    """
    colour = _COLOURS.get(result)
    if colour is None or os.environ.get("NO_COLOR"):
        return text
    return typer.style(text, fg=colour)


def rip_block(report: RipReport, discogs_id: int, release: Release | None = None) -> str:
    """What to say about the disc just ripped, or an empty string when there is nothing.

    A disc AccurateRip has no entry for gives one plain line of fact; one it has entries for
    gives the block, when some track of it did not match; a lookup that failed or was skipped
    says so and lists the tracks.
    """
    titles = _titles(release, report.disc)
    disc = _DiscResults(
        number=report.disc,
        lookup=report.accuraterip,
        tracks=len(report.tracks),
        unconfirmed=[
            Unconfirmed(
                disc=report.disc,
                track=track.track.number,
                result=track.result or db.TrackResult.UNVERIFIED,
                title=titles.get(track.track.number, ""),
                entries_exist=report.accuraterip is LookupResult.FOUND,
            )
            for track in report.tracks
            if track.result is not db.TrackResult.VERIFIED
        ],
    )
    return _report([disc], discogs_id, here=True)


def release_block(connection: sqlite3.Connection, discogs_id: int, release: Release | None) -> str:
    """The same, for every disc of the release, read back from the database.

    A set is ripped one disc at a time, so by the time the last disc is imported the warnings
    from the earlier ones are far up the scrollback. This gathers them all again. The rule is
    applied disc by disc, so a release whose discs differ is reported correctly.
    """
    row = db.get_release_by_discogs_id(connection, discogs_id)
    if row is None:
        return ""
    discs = []
    for disc in db.list_discs(connection, row.id):
        titles = _titles(release, disc.number)
        tracks = db.list_tracks(connection, disc.id)
        discs.append(
            _DiscResults(
                number=disc.number,
                lookup=_recorded_lookup(disc.ar_known),
                tracks=len(tracks),
                unconfirmed=[
                    Unconfirmed(
                        disc=disc.number,
                        track=track.number,
                        result=track.result or db.TrackResult.UNVERIFIED,
                        title=titles.get(track.number, ""),
                        entries_exist=bool(disc.ar_known),
                    )
                    for track in tracks
                    if track.result is not db.TrackResult.VERIFIED
                ],
            )
        )
    return _report(discs, discogs_id, here=False)


def _recorded_lookup(ar_known: bool | None) -> LookupResult | None:
    """What the stored column says. Null is no answer, not an answer of "no entry"."""
    if ar_known is None:
        return None
    return LookupResult.FOUND if ar_known else LookupResult.NOT_FOUND


def _titles(release: Release | None, number: int) -> dict[int, str]:
    """How to name each track of one disc, where the release is known."""
    for disc in release.discs if release else []:
        if disc.number == number:
            return {track.number: _describe(track, release.album_artist) for track in disc.tracks}
    return {}


def _describe(track: Track, album_artist: str) -> str:
    """`<artist> - <title>`, or the title alone when the artist is the album artist repeated.

    On a single-artist release the name is the same on every line and only costs width; on a
    compilation it is the useful part. The reviewed names are compared, not the Discogs data.
    """
    if track.artist and track.artist != album_artist:
        return f"{track.artist} - {track.title}"
    return track.title


def _report(discs: list[_DiscResults], discogs_id: int, *, here: bool) -> str:
    """The lines for these discs: a plain fact about each lookup worth one, then the block.

    The block comes last, so that the loudest thing is the last thing on screen. `here` says
    whether a single disc can be called "this disc", as it can right after its own rip.
    """
    facts = [line for disc in discs if (line := _fact(disc, here=here))]
    entries = [entry for disc in discs for entry in disc.listed]
    return "\n".join(facts + _block(entries, discogs_id))


def _fact(disc: _DiscResults, *, here: bool) -> str:
    """The one plain, uncoloured line about what asking AccurateRip came to, if any is owed.

    A disc whose answer was not recorded gets none: there is nothing truthful to say about it
    beyond the tracks themselves, which the block lists.
    """
    where = "this disc" if here else f"CD{disc.number}"
    match disc.lookup:
        case LookupResult.NOT_FOUND:
            return (
                f"AccurateRip does not know {where}; "
                f"{_how_many(disc.self_verified, disc.tracks)} self-verified by two passes."
            )
        case LookupResult.FAILED:
            # Not the same as having no entry: the disc could yet be verified, and once the CD
            # is sold that chance does not come back.
            return (
                f"AccurateRip could not be asked about {where}, so nothing here is confirmed "
                "either way; it is worth ripping it again while the CD is to hand."
            )
        case LookupResult.NOT_ASKED:
            return (
                f"AccurateRip was not consulted for {where}, so nothing here is confirmed "
                "either way."
            )
    return ""


def _how_many(count: int, total: int) -> str:
    if total == 1:
        return "its one track was" if count else "its one track was not"
    if count == total:
        return f"all {total} tracks were"
    if not count:
        return f"none of its {total} tracks were"
    return f"{count} of its {total} tracks were"


def _block(entries: list[Unconfirmed], discogs_id: int) -> list[str]:
    if not entries:
        return []
    results = {entry.result for entry in entries}
    # The heading takes the worst result in the block: one abandoned track makes it red.
    worst = (
        db.TrackResult.UNVERIFIED
        if db.TrackResult.UNVERIFIED in results
        else db.TrackResult.SELF_VERIFIED
    )
    positions = [f"CD{entry.disc} track {entry.track}" for entry in entries]
    position_width = max(len(position) for position in positions)
    # Nothing is truncated, so a long title widens the column rather than losing its end.
    title_width = max(len(entry.title) for entry in entries)
    lines = [style(HEADING, worst)]
    for entry, position in zip(entries, positions, strict=True):
        columns = [position.ljust(position_width)]
        if title_width:  # left out altogether when no title is known
            columns.append(entry.title.ljust(title_width))
        columns.append(str(entry.result))
        lines.append(style("  " + "  ".join(columns), entry.result))
    return lines + _advice(entries) + _suggestions(entries, discogs_id)


def _advice(entries: list[Unconfirmed]) -> list[str]:
    """One sentence per thing the block holds. Nothing claims entries where there are none."""
    self_verified = [entry for entry in entries if entry.result is db.TrackResult.SELF_VERIFIED]
    lines = []
    if any(entry.entries_exist for entry in self_verified):
        lines.append(_DISAGREES)
    if any(not entry.entries_exist for entry in self_verified):
        lines.append(_UNCONFIRMED)
    if any(entry.result is db.TrackResult.UNVERIFIED for entry in entries):
        lines.append(_NEVER_AGREED)
    return lines


def _suggestions(entries: list[Unconfirmed], discogs_id: int) -> list[str]:
    """How to re-rip. One command per affected disc, since one of them would name the wrong disc."""
    discs = list(dict.fromkeys(entry.disc for entry in entries))
    rerip = [f"spindle rip {discogs_id} --disc {disc} --force" for disc in discs]
    if len(discs) == 1:
        return [f"Consider cleaning the disc and re-ripping with `{rerip[0]}`."]
    return ["Consider cleaning each disc and re-ripping with:", *(f"  {line}" for line in rerip)]
