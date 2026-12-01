"""Saying, last of all and in colour, which tracks AccurateRip could not confirm.

A `self-verified` track is reproducible, but nobody else's rip of the disc agrees with it, and
when AccurateRip knows the disc the likeliest reason is damage. An `unverified` one is worse. Both
are easy to miss in the middle of a rip, so they are gathered into a block printed after
everything else; when every track is `verified` there is nothing to print.

`style` is the only place that knows about colour, so the NO_COLOR check cannot be forgotten.
"""

import os
import sqlite3
from dataclasses import dataclass

import typer

from spindle import db
from spindle.model import Release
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
    title: str = ""  # `<artist> - <title>`, empty when the metadata is not known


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
    """The block for the disc just ripped, or an empty string if every track was confirmed."""
    titles = _titles(release, report.disc)
    return _block(
        [
            Unconfirmed(
                disc=report.disc,
                track=track.track.number,
                result=track.result or db.TrackResult.UNVERIFIED,
                title=titles.get(track.track.number, ""),
            )
            for track in report.tracks
            if track.result is not db.TrackResult.VERIFIED
        ],
        discogs_id,
    )


def release_block(connection: sqlite3.Connection, discogs_id: int, release: Release | None) -> str:
    """The block for every disc of the release, read back from the database.

    A set is ripped one disc at a time, so by the time the last disc is imported the warnings
    from the earlier ones are far up the scrollback. This gathers them all again.
    """
    row = db.get_release_by_discogs_id(connection, discogs_id)
    if row is None:
        return ""
    entries: list[Unconfirmed] = []
    for disc in db.list_discs(connection, row.id):
        titles = _titles(release, disc.number)
        entries += [
            Unconfirmed(
                disc=disc.number,
                track=track.number,
                result=track.result or db.TrackResult.UNVERIFIED,
                title=titles.get(track.number, ""),
            )
            for track in db.list_tracks(connection, disc.id)
            if track.result is not db.TrackResult.VERIFIED
        ]
    return _block(entries, discogs_id)


def _titles(release: Release | None, number: int) -> dict[int, str]:
    """The `<artist> - <title>` of each track of one disc, where the release is known."""
    for disc in release.discs if release else []:
        if disc.number == number:
            return {track.number: f"{track.artist} - {track.title}" for track in disc.tracks}
    return {}


def _block(entries: list[Unconfirmed], discogs_id: int) -> str:
    if not entries:
        return ""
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
    lines.append(
        "Consider cleaning the disc and re-ripping with "
        f"`spindle rip {discogs_id} --disc {entries[0].disc} --force`."
    )
    return "\n".join(lines)
