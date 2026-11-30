"""Reading a release's staging directory: `<staging_dir>/<discogs-id>/CD<n>/`. Never writes.

`rip` leaves `NN.wav` files and `rip.json`, which marks the rip as complete. `encode` adds
`NN.flac`, and `tag` renames that to `NN - <Title>.flac`.
"""

import re
from dataclasses import dataclass
from pathlib import Path

from spindle.config import Config
from spindle.rip import RIP_JSON

_DISC_DIR = re.compile(r"CD([1-9]\d*)\Z")
_WAV = re.compile(r"(\d\d)\.wav\Z")
_FLAC = re.compile(r"(\d\d)( - .*)?\.flac\Z", re.DOTALL)


class StagingError(Exception):
    """What is in staging cannot be used yet."""


@dataclass(frozen=True)
class StagedTrack:
    wav: Path
    flacs: tuple[Path, ...]  # normally none or one

    @property
    def encoded(self) -> Path:
        """Where `encode` writes the FLAC."""
        return self.wav.with_suffix(".flac")

    @property
    def up_to_date(self) -> bool:
        # `encode` gives a FLAC its WAV's modification time, so equal times are up to date.
        return bool(self.flacs) and all(
            flac.stat().st_mtime_ns >= self.wav.stat().st_mtime_ns for flac in self.flacs
        )


@dataclass(frozen=True)
class StagedDisc:
    number: int
    directory: Path
    complete: bool  # whether the rip finished
    tracks: tuple[StagedTrack, ...]  # in track order


def release_directory(config: Config, discogs_id: int) -> Path:
    return config.staging_dir / str(discogs_id)


def staged_discs(config: Config, discogs_id: int) -> list[StagedDisc]:
    """Every disc directory of the release, in disc order. Fails if there are none."""
    directory = release_directory(config, discogs_id)
    found = []
    if directory.is_dir():
        for path in directory.iterdir():
            if path.is_dir() and (match := _DISC_DIR.match(path.name)):
                found.append(_disc(int(match[1]), path))
    if not found:
        raise StagingError(
            f"Nothing is staged in {directory}. Run `spindle rip {discogs_id}` first."
        )
    return sorted(found, key=lambda disc: disc.number)


def _disc(number: int, directory: Path) -> StagedDisc:
    names = sorted(path.name for path in directory.iterdir() if path.is_file())
    wavs = {int(match[1]): directory / name for name in names if (match := _WAV.match(name))}
    order = sorted(wavs)
    flacs: dict[int, list[Path]] = {}
    for name in names:
        if match := _FLAC.match(name):
            track = int(match[1])
            # A renamed file carries the release's track number, which counts from 1. The WAV's
            # is the disc's, which does not when a data track comes first.
            if match[2] is not None and 1 <= track <= len(order):
                track = order[track - 1]
            flacs.setdefault(track, []).append(directory / name)
    return StagedDisc(
        number=number,
        directory=directory,
        complete=(directory / RIP_JSON).is_file(),
        tracks=tuple(StagedTrack(wavs[n], tuple(flacs.get(n, ()))) for n in order),
    )
