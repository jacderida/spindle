"""Encoding staged WAVs to FLAC: `spindle encode`. The WAVs are kept."""

import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed

from spindle import tools
from spindle.config import Config
from spindle.staging import StagedDisc, StagedTrack, StagingError, staged_discs

_PARTIAL_SUFFIX = ".partial"


def encode_release(config: Config, discogs_id: int, *, echo: Callable[[str], None]) -> None:
    """Encode every track of every completed rip that has no up to date FLAC."""
    discs = staged_discs(config, discogs_id)
    for disc in discs:
        if not disc.complete:
            echo(f"Warning: CD{disc.number} has no completed rip; skipped.")
    complete = [disc for disc in discs if disc.complete]
    if not complete:
        raise StagingError(f"No disc of release {discogs_id} has a completed rip.")

    for disc in complete:
        _encode_disc(disc, echo)


def _encode_disc(disc: StagedDisc, echo: Callable[[str], None]) -> None:
    if not disc.tracks:
        raise StagingError(f"{disc.directory} holds no WAV files.")
    wanted = [track for track in disc.tracks if not track.up_to_date]
    pool = ThreadPoolExecutor(max_workers=os.cpu_count() or 1)
    try:
        for done in as_completed([pool.submit(_encode_track, track) for track in wanted]):
            done.result()
    finally:
        # After a failure, nothing more is started; what is running is left to finish.
        pool.shutdown(cancel_futures=True)
    echo(f"CD{disc.number}: {len(wanted)} encoded, {len(disc.tracks) - len(wanted)} up to date")


def _encode_track(track: StagedTrack) -> None:
    # Encoded under another name, so that an interrupted run cannot leave a half written file
    # that looks finished.
    partial = track.encoded.with_name(track.encoded.name + _PARTIAL_SUFFIX)
    partial.unlink(missing_ok=True)
    # Taken before encoding, so that a WAV replaced meanwhile is still seen as newer.
    modified = track.wav.stat().st_mtime_ns
    try:
        tools.flac_encode(track.wav, partial)
        # flac copies the WAV's modification time only to the whole second, which would leave
        # the FLAC looking older than the WAV.
        os.utime(partial, ns=(modified, modified))
        for stale in track.flacs:
            stale.unlink()
        partial.replace(track.encoded)
    finally:
        partial.unlink(missing_ok=True)
