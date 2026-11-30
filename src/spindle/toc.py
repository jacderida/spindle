"""The table of contents of the disc in the drive."""

import re
from dataclasses import asdict, dataclass
from typing import Any

import discid

from spindle import tools

# A standard disc starts track 1 after the two second lead-in.
LEAD_IN_FRAMES = 150
FRAMES_PER_SECOND = 75

# A line of `cdparanoia -Q`: number, length in sectors, [mm:ss.ff], begin, [mm:ss.ff], flags.
_QUERY_TRACK = re.compile(r"^\s*(\d+)\.\s+(\d+)\s+\[[\d:.]+\]\s+-?\d+\s+\[", re.MULTILINE)
_QUERY_TOTAL = re.compile(r"^TOTAL\s+(\d+)\s+\[", re.MULTILINE)


class TocError(Exception):
    """The table of contents cannot be read or makes no sense."""


@dataclass(frozen=True, kw_only=True)
class TocTrack:
    number: int
    offset: int  # start, in frames, including the 150 frame lead-in
    sectors: int  # length; for an audio track, what cdparanoia will extract
    audio: bool = True


@dataclass(frozen=True, kw_only=True)
class Toc:
    """A disc's table of contents, as libdiscid reports it.

    libdiscid leaves out data tracks that follow the last audio track (as on "enhanced" CDs) and
    then gives a lead-out 11400 frames before the data track, so `last_track`, `leadout` and
    `freedb_id` describe the audio session only. Data tracks before an audio track are listed, with
    `audio` false.

    The `drive_` fields hold what the drive itself reports, which AccurateRip needs: the start of
    every track from `first_track` up, data tracks after the audio included, and the real lead-out.
    They are None, with the reason in `drive_error`, if the drive could not be asked.
    """

    first_track: int
    last_track: int
    leadout: int  # frames, including the lead-in
    freedb_id: str
    tracks: tuple[TocTrack, ...]
    drive_offsets: tuple[int, ...] | None = None  # frames, including the lead-in
    drive_leadout: int | None = None  # frames, including the lead-in
    drive_error: str | None = None

    @property
    def audio_tracks(self) -> tuple[TocTrack, ...]:
        return tuple(track for track in self.tracks if track.audio)

    @property
    def hidden_audio_frames(self) -> int:
        """The length of a pregap beyond the standard one, or 0."""
        return max(0, self.tracks[0].offset - LEAD_IN_FRAMES)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def read_toc(device: str) -> tuple[Toc, str]:
    """Read the table of contents, returning it with the output of `cdparanoia -Q`.

    libdiscid gives the offsets; cdparanoia says which tracks hold audio. The drive is also asked
    directly for the tracks libdiscid leaves out; failing that is not an error here.
    """
    try:
        disc = discid.read(device)
    except (discid.DiscError, NotImplementedError) as error:
        raise TocError(f"Cannot read a disc in {device}: {error}") from error

    query = tools.cdparanoia_query(device).stderr
    audio = _parse_query(query)
    unknown = set(audio) - {track.number for track in disc.tracks}
    if unknown:
        raise TocError(
            f"cdparanoia lists tracks that libdiscid does not: {sorted(unknown)}\n{query}"
        )

    tracks = tuple(
        TocTrack(
            number=track.number,
            offset=track.offset,
            sectors=audio.get(track.number, track.sectors),
            audio=track.number in audio,
        )
        for track in disc.tracks
    )
    try:
        drive = tools.read_drive_toc(device)
    except OSError as error:
        drive_fields = {"drive_error": str(error)}
    else:
        if drive.first_track != disc.first_track_num:
            drive_fields = {
                "drive_error": f"the drive's first track is {drive.first_track}, "
                f"libdiscid's is {disc.first_track_num}"
            }
        else:
            drive_fields = {
                "drive_offsets": tuple(start + LEAD_IN_FRAMES for start in drive.starts),
                "drive_leadout": drive.leadout + LEAD_IN_FRAMES,
            }
    toc = Toc(
        first_track=disc.first_track_num,
        last_track=disc.last_track_num,
        leadout=disc.sectors,
        freedb_id=disc.freedb_id,
        tracks=tracks,
        **drive_fields,
    )
    return toc, query


def _parse_query(output: str) -> dict[int, int]:
    """The length in sectors of each audio track.

    The lengths are checked against the total, so that a line that cannot be parsed stops the rip
    instead of silently leaving a track out.
    """
    lengths = {int(number): int(sectors) for number, sectors in _QUERY_TRACK.findall(output)}
    total = _QUERY_TOTAL.search(output)
    if not lengths or total is None or sum(lengths.values()) != int(total[1]):
        raise TocError(f"Cannot understand the output of cdparanoia -Q:\n{output}")
    return lengths
