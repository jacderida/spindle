"""Saying, last of all and in colour, which tracks AccurateRip could not confirm.

What matters is whether AccurateRip knew the disc:

- it did not, so it held no entries for it, nothing could ever have agreed, and `self-verified` is
  the best result its tracks can reach. That is normal, and worth one quiet line of fact;
- it did, and some track still did not match, which is the real signal: the likeliest reason is
  that this copy is damaged there. Those tracks are named in a coloured block.

An `unverified` track is listed either way: giving up on a track is always worth shouting about.
When there is nothing of either kind to say, nothing is printed.

`style` is the only place that knows about colour, so the NO_COLOR check cannot be forgotten.
"""

import os
import sqlite3
from dataclasses import dataclass

import typer

from spindle import db
from spindle.model import Release, Track
from spindle.rip import RipReport

HEADING = "Not confirmed by AccurateRip:"

_COLOURS = {
    db.TrackResult.SELF_VERIFIED: typer.colors.YELLOW,
    db.TrackResult.UNVERIFIED: typer.colors.RED,
}

# One sentence per result in the block, in this order, for the results it holds.
_ADVICE = {
    db.TrackResult.SELF_VERIFIED: (
        "A self-verified track read the same way twice, but no AccurateRip entry agrees."
    ),
    db.TrackResult.UNVERIFIED: "An unverified track never read the same way twice at all.",
}


@dataclass(frozen=True, kw_only=True)
class Unconfirmed:
    """One track that came out of a rip as something other than `verified`."""

    disc: int
    track: int
    result: db.TrackResult
    title: str = ""  # `<artist> - <title>`, or the title alone; empty when it is not known


@dataclass(frozen=True, kw_only=True)
class _DiscResults:
    """What one disc's rip came to, and whether AccurateRip knew the disc at all."""

    number: int
    known: bool
    tracks: int  # how many tracks the disc has, verified ones included
    unconfirmed: list[Unconfirmed]  # the tracks that are not `verified`

    @property
    def listed(self) -> list[Unconfirmed]:
        """The tracks worth naming: on a disc AccurateRip does not know, only abandoned ones."""
        if self.known:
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

    A disc AccurateRip does not know gives one plain line of fact; a disc it knows gives the
    block, when some track of it did not match.
    """
    titles = _titles(release, report.disc)
    disc = _DiscResults(
        number=report.disc,
        known=report.accuraterip_known,
        tracks=len(report.tracks),
        unconfirmed=[
            Unconfirmed(
                disc=report.disc,
                track=track.track.number,
                result=track.result or db.TrackResult.UNVERIFIED,
                title=titles.get(track.track.number, ""),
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
                # A disc ripped before this was recorded is taken as known, so that a real
                # mismatch is never quietly dropped.
                known=disc.ar_known is not False,
                tracks=len(tracks),
                unconfirmed=[
                    Unconfirmed(
                        disc=disc.number,
                        track=track.number,
                        result=track.result or db.TrackResult.UNVERIFIED,
                        title=titles.get(track.number, ""),
                    )
                    for track in tracks
                    if track.result is not db.TrackResult.VERIFIED
                ],
            )
        )
    return _report(discs, discogs_id, here=False)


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
    """The lines for these discs: a fact for each one AccurateRip does not know, then the block.

    The block comes last, so that the loudest thing is the last thing on screen. `here` says
    whether a single disc can be called "this disc", as it can right after its own rip.
    """
    facts = [_fact(disc, here=here) for disc in discs if not disc.known]
    entries = [entry for disc in discs for entry in disc.listed]
    return "\n".join(facts + _block(entries, discogs_id))


def _fact(disc: _DiscResults, *, here: bool) -> str:
    """The one plain, uncoloured line about a disc AccurateRip does not know."""
    where = "this disc" if here else f"CD{disc.number}"
    return (
        f"AccurateRip does not know {where}; "
        f"{_how_many(disc.self_verified, disc.tracks)} self-verified by two passes."
    )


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
    lines += [advice for result, advice in _ADVICE.items() if result in results]
    return lines + _suggestions(entries, discogs_id)


def _suggestions(entries: list[Unconfirmed], discogs_id: int) -> list[str]:
    """How to re-rip. One command per affected disc, since one of them would name the wrong disc."""
    discs = list(dict.fromkeys(entry.disc for entry in entries))
    rerip = [f"spindle rip {discogs_id} --disc {disc} --force" for disc in discs]
    if len(discs) == 1:
        return [f"Consider cleaning the disc and re-ripping with `{rerip[0]}`."]
    return ["Consider cleaning each disc and re-ripping with:", *(f"  {line}" for line in rerip)]
