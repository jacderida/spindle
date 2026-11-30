"""Checking a rip against an outside source.

AccurateRip is not implemented yet, so the only verifier knows no disc and every rip takes two
passes.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from spindle.toc import Toc


@dataclass(frozen=True, kw_only=True)
class DiscLookup:
    """What is known about a disc before it is ripped."""

    known: bool
    pressings: int = 0
    confidence: int = 0  # the highest seen


@dataclass(frozen=True, kw_only=True)
class TrackVerdict:
    track: int
    verified: bool
    ar_v1: int | None = None
    ar_v2: int | None = None
    confidence: int | None = None


class Verifier(Protocol):
    def lookup(self, toc: Toc) -> DiscLookup: ...  # before ripping; known or unknown

    def verify(self, toc: Toc, wavs: list[Path], lookup: DiscLookup) -> list[TrackVerdict]:
        """Judge each WAV. `wavs` holds one file per audio track, in `toc.audio_tracks` order."""
        ...


class NullVerifier:
    """Says every disc is unknown."""

    def lookup(self, toc: Toc) -> DiscLookup:
        return DiscLookup(known=False)

    def verify(self, toc: Toc, wavs: list[Path], lookup: DiscLookup) -> list[TrackVerdict]:
        return [TrackVerdict(track=track.number, verified=False) for track in toc.audio_tracks]
