"""Verifying rips against the AccurateRip database.

AccurateRip holds checksums of the tracks of discs that other people ripped. A rip whose track
checksum matches one there is bit-accurate. The CDs are sold after ripping, so a false "verified"
is the worst possible failure: whenever anything is in doubt, a track is left unverified and the
two-pass comparison in `spindle.rip` decides.

The disc IDs, response layout and checksums follow two reference implementations: whipper
(`whipper/image/table.py`, `whipper/common/accurip.py`, `src/accuraterip-checksum.c`) and ARver
(`arver/disc/fingerprint.py`, `arver/disc/database.py`).
"""

import struct
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx
import numpy as np

from spindle import __version__
from spindle.toc import FRAMES_PER_SECOND, LEAD_IN_FRAMES, Toc
from spindle.verify import DiscLookup, LookupResult, Pressing, TrackVerdict

BASE_URL = "http://www.accuraterip.com/accuraterip/"
USER_AGENT = f"spindle/{__version__}"
TIMEOUT = 15.0

# libdiscid puts the lead-out this far before a data track that follows the audio: the gap
# between the two sessions of an enhanced CD.
SESSION_GAP_FRAMES = 11400

SAMPLES_PER_FRAME = 588
# The first track's first five frames and the last track's last five are left out of the
# checksums, because drives with different offsets cannot read them alike.
SKIPPED_SAMPLES = 5 * SAMPLES_PER_FRAME

_HEADER = struct.Struct("<BLLL")  # track count, disc ID 1, disc ID 2, freedb ID
_TRACK = struct.Struct("<BLL")  # confidence, checksum, checksum of frame 450 (unused here)
_CHUNK_SAMPLES = 1 << 20
_MASK32 = 0xFFFFFFFF


class DiscIdError(Exception):
    """The table of contents is not enough to identify the disc to AccurateRip."""


class ResponseError(Exception):
    """An AccurateRip response cannot be trusted."""


@dataclass(frozen=True, kw_only=True)
class FullTrack:
    number: int
    offset: int  # frames, without the lead-in
    audio: bool


@dataclass(frozen=True, kw_only=True)
class DiscIds:
    audio_tracks: int
    id1: int
    id2: int
    freedb: int

    @property
    def path(self) -> str:
        id1 = f"{self.id1:08x}"
        return (
            f"{id1[-1]}/{id1[-2]}/{id1[-3]}/"
            f"dBAR-{self.audio_tracks:03d}-{id1}-{self.id2:08x}-{self.freedb:08x}.bin"
        )


def full_tracks(toc: Toc) -> tuple[list[FullTrack], int]:
    """Every track on the disc, data tracks included, and the real lead-out, without the lead-in.

    libdiscid's view and the drive's are checked against each other, so that a misread of either
    gives no disc IDs rather than wrong ones.
    """
    if toc.drive_offsets is None or toc.drive_leadout is None:
        raise DiscIdError(f"the drive's own table of contents was not read: {toc.drive_error}")
    listed = toc.tracks
    if toc.drive_offsets[: len(listed)] != tuple(track.offset for track in listed):
        raise DiscIdError("the drive and libdiscid disagree on where the tracks start")
    extra = toc.drive_offsets[len(listed) :]
    if not extra:
        if toc.drive_leadout != toc.leadout:
            raise DiscIdError("the drive and libdiscid disagree on the lead-out")
    elif toc.leadout != extra[0] - SESSION_GAP_FRAMES:
        # libdiscid drops only data tracks after the audio, and then puts the lead-out there.
        raise DiscIdError("the drive lists tracks that libdiscid leaves out without a data session")
    tracks = [
        FullTrack(number=track.number, offset=track.offset - LEAD_IN_FRAMES, audio=track.audio)
        for track in listed
    ]
    tracks += [
        FullTrack(
            number=toc.first_track + len(listed) + index,
            offset=offset - LEAD_IN_FRAMES,
            audio=False,
        )
        for index, offset in enumerate(extra)
    ]
    if not any(track.audio for track in tracks):
        raise DiscIdError("the disc has no audio tracks")
    return tracks, toc.drive_leadout - LEAD_IN_FRAMES


def disc_ids(tracks: Sequence[FullTrack], leadout: int) -> DiscIds:
    """AccurateRip's disc IDs from every track and the real lead-out, all without the lead-in.

    Data tracks are left out of the sums and of the track count, but the lead-out is the end of
    the whole disc, after any data session. The track number is the one on the disc (whipper).
    """
    audio = [track for track in tracks if track.audio]
    id1 = sum(track.offset for track in audio) + leadout
    id2 = sum(max(track.offset, 1) * track.number for track in audio)
    id2 += leadout * (len(audio) + 1)
    return DiscIds(
        audio_tracks=len(audio),
        id1=id1 & _MASK32,
        id2=id2 & _MASK32,
        freedb=freedb_id([track.offset for track in tracks], leadout),
    )


def freedb_id(offsets: Sequence[int], leadout: int) -> int:
    """The freedb (CDDB) disc ID of every track, data tracks included. Frames without lead-in."""

    def digit_sum(number: int) -> int:
        return sum(int(digit) for digit in str(number))

    n = sum(digit_sum((offset + LEAD_IN_FRAMES) // FRAMES_PER_SECOND) for offset in offsets)
    seconds = leadout // FRAMES_PER_SECOND - offsets[0] // FRAMES_PER_SECOND
    return ((n % 0xFF) << 24 | seconds << 8 | len(offsets)) & _MASK32


def parse_response(data: bytes, ids: DiscIds) -> list[Pressing]:
    """Split a dBAR file into its entries, rejecting the whole file if any part looks wrong.

    Each entry is a header of track count, both disc IDs and the freedb ID, then for each track a
    confidence, a checksum and a second checksum (of frame 450, used for finding offsets). The v1
    and v2 checksums of the same pressing come as separate entries.
    """
    pressings = []
    position = 0
    while position < len(data):
        if len(data) - position < _HEADER.size:
            raise ResponseError("truncated entry header")
        count, id1, id2, freedb = _HEADER.unpack_from(data, position)
        if (count, id1, id2, freedb) != (ids.audio_tracks, ids.id1, ids.id2, ids.freedb):
            raise ResponseError("an entry is for a different disc")
        position += _HEADER.size
        if len(data) - position < count * _TRACK.size:
            raise ResponseError("truncated entry")
        tracks = [_TRACK.unpack_from(data, position + i * _TRACK.size) for i in range(count)]
        position += count * _TRACK.size
        pressings.append(
            Pressing(
                checksums=tuple(checksum for _, checksum, _ in tracks),
                confidences=tuple(confidence for confidence, _, _ in tracks),
            )
        )
    return pressings


def checksums(path: Path, *, first: bool, last: bool) -> tuple[int, int]:
    """The AccurateRip v1 and v2 checksums of a ripped track.

    Each stereo sample is read as one little-endian 32-bit value and multiplied by its position,
    counted from 1. v1 sums the low 32 bits of the products; v2 sums both halves. On the first
    track only samples from position 2940 count, and on the last track the final 2940 do not, as in
    whipper's `compute_checksums`.
    """
    low = high = 0
    with wave.open(str(path), "rb") as file:
        if (file.getnchannels(), file.getsampwidth(), file.getframerate()) != (2, 2, 44100):
            raise ValueError(f"{path} is not CD audio")
        total = file.getnframes()
        start = SKIPPED_SAMPLES if first else 1
        end = total - SKIPPED_SAMPLES if last else total
        position = 1
        while data := file.readframes(_CHUNK_SAMPLES):
            values = np.frombuffer(data, dtype="<u4").astype(np.uint64)
            positions = np.arange(position, position + len(values), dtype=np.uint64)
            position += len(values)
            keep = (positions >= start) & (positions <= end)
            products = values[keep] * positions[keep]  # below 2**64: both factors below 2**32
            # Each sum is of at most 2**20 values below 2**32, so it cannot overflow either.
            low += int((products & np.uint64(_MASK32)).sum(dtype=np.uint64))
            high += int((products >> np.uint64(32)).sum(dtype=np.uint64))
        if position - 1 != total:
            raise ValueError(f"{path} is shorter than its header says")
    return low & _MASK32, (low + high) & _MASK32


class AccurateRipVerifier:
    def __init__(self, *, base_url: str = BASE_URL, timeout: float = TIMEOUT) -> None:
        self._base_url = base_url
        self._timeout = timeout

    def lookup(self, toc: Toc) -> DiscLookup:
        """Look the disc up. Any failure gives `FAILED`, never an exception.

        Only an answer that AccurateRip gave and that could be trusted says the disc is not
        there: a question that could not be put leaves the matter open, and a rip of that disc
        could still be verified later.
        """
        try:
            ids = disc_ids(*full_tracks(toc))
        except DiscIdError as error:
            return DiscLookup(
                result=LookupResult.FAILED,
                warning=f"cannot identify the disc to AccurateRip: {error}",
            )
        found = (f"{ids.id1:08x}", f"{ids.id2:08x}")
        url = self._base_url + ids.path
        try:
            with httpx.Client(
                headers={"User-Agent": USER_AGENT}, timeout=self._timeout, follow_redirects=True
            ) as client:
                response = client.get(url)
        except httpx.HTTPError as error:
            return DiscLookup(
                result=LookupResult.FAILED,
                disc_ids=found,
                warning=f"AccurateRip could not be reached: {error}",
            )
        if response.status_code == 404:
            return DiscLookup(result=LookupResult.NOT_FOUND, disc_ids=found)
        if response.status_code != 200:
            return DiscLookup(
                result=LookupResult.FAILED,
                disc_ids=found,
                warning=f"AccurateRip answered {response.status_code} for {url}",
            )
        try:
            pressings = parse_response(response.content, ids)
        except ResponseError as error:
            return DiscLookup(
                result=LookupResult.FAILED,
                disc_ids=found,
                warning=f"ignoring a bad AccurateRip response: {error}",
            )
        if not pressings:
            # A well-formed answer holding nothing is AccurateRip saying it has no entry.
            return DiscLookup(result=LookupResult.NOT_FOUND, disc_ids=found)
        return DiscLookup(
            result=LookupResult.FOUND,
            pressings=len(pressings),
            confidence=max(max(p.confidences, default=0) for p in pressings),
            entries=tuple(pressings),
            disc_ids=found,
        )

    def verify(self, toc: Toc, wavs: list[Path], lookup: DiscLookup) -> list[TrackVerdict]:
        """Compute each track's checksums and look for them among the disc's entries.

        "First" and "last" are the first and last audio tracks, which is how whipper counts them
        on a disc with data tracks.
        """
        tracks = toc.audio_tracks
        if len(wavs) != len(tracks):
            raise ValueError(f"{len(wavs)} files for {len(tracks)} audio tracks")
        verdicts = []
        for index, (track, wav) in enumerate(zip(tracks, wavs, strict=True)):
            try:
                v1, v2 = checksums(wav, first=index == 0, last=index == len(tracks) - 1)
            except (OSError, EOFError, ValueError, wave.Error):
                verdicts.append(TrackVerdict(track=track.number, verified=False))
                continue
            confidence = _match(index, (v1, v2), lookup.entries, len(tracks))
            verdicts.append(
                TrackVerdict(
                    track=track.number,
                    verified=confidence is not None,
                    ar_v1=v1,
                    ar_v2=v2,
                    confidence=confidence,
                )
            )
        return verdicts


def _match(
    index: int, computed: tuple[int, int], entries: Sequence[Pressing], track_count: int
) -> int | None:
    """The highest confidence of an entry whose checksum for this track matches, if any does.

    A checksum of zero, which silence gives, never counts as a match, nor does an entry that
    nobody has confirmed.
    """
    best = None
    for entry in entries:
        if len(entry.checksums) != track_count:
            continue
        checksum, confidence = entry.checksums[index], entry.confidences[index]
        if checksum != 0 and confidence > 0 and checksum in computed:
            best = max(best or 0, confidence)
    return best
