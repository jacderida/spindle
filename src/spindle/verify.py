"""Checking a rip against an outside source.

`spindle.accuraterip` holds the real verifier. `NullVerifier` asks nothing, so every rip with it
takes two passes.
"""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from spindle.toc import Toc


class LookupResult(StrEnum):
    """What came of asking AccurateRip about a disc.

    Only `FOUND` gives anything to check a rip against, so the other three all mean two passes.
    They must still be told apart: `NOT_FOUND` is the end of the matter, and `self-verified` is
    the best the disc can ever do, while after `FAILED` or `NOT_ASKED` the disc could yet be
    verified by asking again. The CD is sold afterwards, so that chance does not come back.
    """

    FOUND = "found"  # AccurateRip holds at least one entry for the disc
    NOT_FOUND = "not-found"  # AccurateRip was asked and holds nothing for it
    FAILED = "failed"  # the question could not be put, or the answer could not be trusted
    NOT_ASKED = "not-asked"  # AccurateRip was deliberately not consulted


@dataclass(frozen=True, kw_only=True)
class Pressing:
    """One set of outside checksums for a disc, with one entry per audio track, in order."""

    checksums: tuple[int, ...]
    confidences: tuple[int, ...]  # how many rips agreed on each checksum


@dataclass(frozen=True, kw_only=True)
class DiscLookup:
    """What is known about a disc before it is ripped."""

    result: LookupResult
    pressings: int = 0
    confidence: int = 0  # the highest seen
    entries: tuple[Pressing, ...] = ()
    disc_ids: tuple[str, str] | None = None  # AccurateRip's two disc IDs, if they were computed
    warning: str | None = None  # why the disc could not be looked up, if it could not

    @property
    def known(self) -> bool:
        """Whether AccurateRip holds entries to check this rip against."""
        return self.result is LookupResult.FOUND


@dataclass(frozen=True, kw_only=True)
class TrackVerdict:
    track: int
    verified: bool
    ar_v1: int | None = None
    ar_v2: int | None = None
    confidence: int | None = None


class Verifier(Protocol):
    def lookup(self, toc: Toc) -> DiscLookup: ...  # before ripping; see `LookupResult`

    def verify(self, toc: Toc, wavs: list[Path], lookup: DiscLookup) -> list[TrackVerdict]:
        """Judge each WAV. `wavs` holds one file per audio track, in `toc.audio_tracks` order."""
        ...


class NullVerifier:
    """Consults nobody, and says so: a disc it is given is not thereby unknown to AccurateRip."""

    def lookup(self, toc: Toc) -> DiscLookup:
        return DiscLookup(result=LookupResult.NOT_ASKED)

    def verify(self, toc: Toc, wavs: list[Path], lookup: DiscLookup) -> list[TrackVerdict]:
        return [TrackVerdict(track=track.number, verified=False) for track in toc.audio_tracks]
