"""Ripping one disc into staging and checking the result: `spindle rip`.

The CD will be sold afterwards, so anything doubtful stops the rip. `rip.json` is written last and
marks a completed rip; until then, whatever an earlier completed rip left behind stays as it was.
"""

import contextlib
import json
import re
import shutil
import sqlite3
import time
import wave
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from spindle import db, tools
from spindle.config import Config
from spindle.duration import format_duration
from spindle.toc import FRAMES_PER_SECOND, Toc, TocTrack, read_toc
from spindle.verify import DiscLookup, LookupResult, TrackVerdict, Verifier

RIP_JSON = "rip.json"
LOG_NAME = "rip.log"  # written only when a rip fails

# Passes 1 and 2, then up to three further attempts at a track whose passes differ.
MAX_PASSES = 5

_SAMPLES_PER_SECTOR = 588
# The WAVs, and their FLACs both as `encode` writes them and as `tag` renames them.
_TRACK_FILE = re.compile(r"\d\d(\.wav|( - .*)?\.flac)\Z", re.DOTALL)


class RipError(Exception):
    """The disc could not be ripped to a trustworthy result."""


@dataclass
class TrackRip:
    track: TocTrack
    crcs: list[int] = field(default_factory=list)  # CRC32 of the samples, one per pass
    # How long cdparanoia took over each pass, in step with `crcs`. The checksum that follows a
    # pass is not counted, so these are the drive alone.
    seconds: list[float] = field(default_factory=list)
    result: db.TrackResult | None = None
    verdict: TrackVerdict | None = None
    keep: Path | None = None  # the pass file to keep

    @property
    def crc32(self) -> int:
        """The checksum of the file that was kept."""
        # A self-verified track keeps the pass that matched; otherwise pass 1 is kept.
        return self.crcs[-1 if self.result is db.TrackResult.SELF_VERIFIED else 0]

    @property
    def name(self) -> str:
        return f"{self.track.number:02}.wav"


@dataclass(frozen=True)
class RipReport:
    directory: Path
    disc: int
    tracks: list[TrackRip]
    # What asking AccurateRip came to. Only `FOUND` gave anything for a track to disagree with,
    # and only `NOT_FOUND` means the disc can never do better than `self-verified`.
    accuraterip: LookupResult

    def summary(self) -> str:
        counts = [
            f"{count} {result}"
            for result in db.TrackResult
            if (count := sum(track.result is result for track in self.tracks))
        ]
        return (
            f"Disc {self.disc} ripped: {len(self.tracks)} tracks, {', '.join(counts)}, "
            f"in {self.directory}"
        )


def staging_directory(config: Config, discogs_id: int, disc: int) -> Path:
    return config.staging_dir / str(discogs_id) / f"CD{disc}"


def rip_disc(
    config: Config,
    connection: sqlite3.Connection,
    discogs_id: int,
    disc: int,
    *,
    verifier: Verifier,
    keep_unverified: Callable[[int], bool],
    echo: Callable[[str], None],
    force: bool = False,
) -> RipReport:
    """Rip the disc in the drive as disc `disc` of the release.

    `keep_unverified` is asked, with the track number, when no two passes of a track agree. If it
    returns False the disc is abandoned.
    """
    directory = staging_directory(config, discogs_id, disc)
    if (directory / RIP_JSON).exists() and not force:
        raise RipError(f"{directory} already holds a completed rip. Use --force to replace it.")

    started_at = db.now(connection)
    started = time.monotonic()
    log: list[str] = []
    toc, query = read_toc(config.device)
    log.append(f"$ cdparanoia -d {config.device} -Q\n{query}")
    if toc.hidden_audio_frames:
        pregap = toc.tracks[0].offset / FRAMES_PER_SECOND
        echo(
            f"Warning: track 1 has a pregap of {pregap:.1f} seconds. There may be hidden "
            "pre-track audio, which will not be ripped."
        )
    lookup = verifier.lookup(toc)
    if lookup.warning:
        echo(f"Warning: {lookup.warning}")
    echo(describe_lookup(lookup))

    directory.mkdir(parents=True, exist_ok=True)
    _remove_passes(directory)
    (directory / LOG_NAME).unlink(missing_ok=True)
    tracks = [TrackRip(track) for track in toc.audio_tracks]
    try:
        _rip_and_compare(config, directory, toc, tracks, verifier, lookup, log, echo)
        for track in tracks:
            if track.result is None:
                _give_up(track, directory, keep_unverified)
        # The disc total covers the AccurateRip lookup, the checksums and any prompt as well as
        # the drive, so it is more than the sum of the per-track times.
        seconds = time.monotonic() - started
        _finish(
            config,
            connection,
            discogs_id,
            disc,
            directory,
            toc,
            lookup,
            tracks,
            log,
            started_at,
            seconds,
        )
    except BaseException:
        # There will be no rip.json, so this is the only record of what cdparanoia said.
        with contextlib.suppress(OSError):  # do not hide the failure being reported
            (directory / LOG_NAME).write_text("\n".join(log), encoding="utf-8")
        raise
    echo(f"Disc {disc} took {format_duration(seconds)} in total")
    return RipReport(directory, disc, tracks, lookup.result)


def checksum(path: Path, sectors: int) -> int:
    """CRC32 of the sample data of a ripped track, which must be exactly `sectors` long."""
    expected = sectors * _SAMPLES_PER_SECTOR
    crc = 0
    size = 0
    try:
        with wave.open(str(path), "rb") as file:
            shape = (file.getnchannels(), file.getsampwidth(), file.getframerate())
            if shape != (2, 2, 44100):
                raise RipError(f"{path} is not CD audio")
            while data := file.readframes(65536):
                crc = zlib.crc32(data, crc)
                size += len(data)
    except (wave.Error, EOFError, FileNotFoundError) as error:
        raise RipError(f"Cannot read the ripped file {path}: {error}") from error
    # Two passes that are truncated alike would agree, so the length is checked as well.
    if size != expected * 4:
        raise RipError(f"{path} holds {size // 4} samples, expected {expected}")
    return crc


def describe_lookup(lookup: DiscLookup) -> str:
    """What to say before ripping. Every result but `FOUND` means a second pass."""
    match lookup.result:
        case LookupResult.NOT_FOUND:
            return "AccurateRip: unknown disc, two passes needed"
        case LookupResult.FAILED:
            return "AccurateRip: the disc could not be looked up, two passes needed"
        case LookupResult.NOT_ASKED:
            return "AccurateRip: not consulted, two passes needed"
    # Several entries can come from one pressing: v1 and v2 checksums are submitted separately.
    return (
        f"AccurateRip: known disc, {lookup.pressings} pressings, "
        f"confidence up to {lookup.confidence}"
    )


def _rip_and_compare(
    config: Config,
    directory: Path,
    toc: Toc,
    tracks: list[TrackRip],
    verifier: Verifier,
    lookup: DiscLookup,
    log: list[str],
    echo: Callable[[str], None],
) -> None:
    """Fill in each track's result. A track left without one never gave the same CRC32 twice."""

    def rip_pass(track: TrackRip, number: int) -> Path:
        echo(f"Track {track.track.number}: pass {number}")
        output = directory / f"pass{number}" / track.name
        output.parent.mkdir(exist_ok=True)
        started = time.monotonic()
        _log_call(
            log,
            lambda: tools.cdparanoia_rip_track(
                config.device, track.track.number, output, config.read_offset
            ),
        )
        elapsed = time.monotonic() - started
        crc = checksum(output, track.track.sectors)
        if crc in track.crcs:
            track.result = db.TrackResult.SELF_VERIFIED
            track.keep = output
        track.crcs.append(crc)
        track.seconds.append(elapsed)
        echo(f"Track {track.track.number}: pass {number} took {format_duration(elapsed)}")
        return output

    first = [rip_pass(track, 1) for track in tracks]
    verdicts = {verdict.track: verdict for verdict in verifier.verify(toc, first, lookup)}
    for track, path in zip(tracks, first, strict=True):
        track.verdict = verdicts.get(track.track.number)
        if track.verdict is not None and track.verdict.verified:
            track.result = db.TrackResult.VERIFIED
            track.keep = path

    for track in tracks:
        if track.result is None:
            rip_pass(track, 2)
    for track in tracks:
        for number in range(3, MAX_PASSES + 1):
            if track.result is not None:
                break
            echo(f"Track {track.track.number}: the passes differ, ripping it again")
            rip_pass(track, number)


def _log_call(log: list[str], call: Callable[[], tools.Completed]) -> None:
    try:
        done = call()
    except tools.ToolError as error:
        log.append(str(error))  # includes the command's stderr
        raise
    log.append(f"$ {' '.join(done.args)}\n{done.stderr}")


def _give_up(track: TrackRip, directory: Path, keep_unverified: Callable[[int], bool]) -> None:
    number = track.track.number
    if not keep_unverified(number):
        raise RipError(
            f"Track {number} gave a different result on all {len(track.crcs)} passes. "
            "Disc abandoned; clean it and try again."
        )
    track.result = db.TrackResult.UNVERIFIED
    track.keep = directory / "pass1" / track.name


def _finish(
    config: Config,
    connection: sqlite3.Connection,
    discogs_id: int,
    disc: int,
    directory: Path,
    toc: Toc,
    lookup: DiscLookup,
    tracks: list[TrackRip],
    log: list[str],
    started_at: str,
    seconds: float,
) -> None:
    full_log = "\n".join(log)
    document = {
        "discogs_id": discogs_id,
        "disc": disc,
        "read_offset": config.read_offset,
        "started_at": started_at,
        "seconds": seconds,
        "toc": toc.to_dict(),
        "accuraterip_ids": list(lookup.disc_ids) if lookup.disc_ids else None,
        # The IDs are computed whenever the table of contents allows it, so they do not say
        # whether the disc was found, or even whether AccurateRip was reached.
        "accuraterip_result": lookup.result,
        "tracks": [
            {
                "number": track.track.number,
                "crc32": track.crc32,
                "crc32_passes": track.crcs,
                "seconds_passes": track.seconds,
                "result": track.result,
                "ar_v1": track.verdict.ar_v1 if track.verdict else None,
                "ar_v2": track.verdict.ar_v2 if track.verdict else None,
                "ar_confidence": track.verdict.confidence if track.verdict else None,
            }
            for track in tracks
        ],
        "log": full_log,
    }

    # The old marker goes first: from here on, the directory is no longer the earlier rip. FLACs
    # encoded from an earlier rip must go too, or they could be taken for this one's.
    (directory / RIP_JSON).unlink(missing_ok=True)
    for path in directory.iterdir():
        if _TRACK_FILE.match(path.name):
            path.unlink()
    for track in tracks:
        track.keep.replace(directory / track.name)
    _remove_passes(directory)

    # rip.json is written inside the transaction, so that a failure to write it records nothing.
    with db.transaction(connection):
        _record(connection, discogs_id, disc, toc, lookup, tracks, full_log, started_at, seconds)
        partial = directory / f"{RIP_JSON}.partial"
        partial.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        partial.replace(directory / RIP_JSON)


def _record(
    connection: sqlite3.Connection,
    discogs_id: int,
    disc: int,
    toc: Toc,
    lookup: DiscLookup,
    tracks: list[TrackRip],
    log: str,
    started_at: str,
    seconds: float,
) -> None:
    # The whole row is written here in one go, from this rip, so nothing of an earlier one is kept.
    ar_id1, ar_id2 = lookup.disc_ids or (None, None)
    release = db.get_release_by_discogs_id(connection, discogs_id) or db.upsert_release(
        connection,
        db.ReleaseRow(discogs_id=discogs_id, origin=db.Origin.CD, state=db.State.STAGING),
    )
    row = db.upsert_disc(
        connection,
        db.DiscRow(
            release_id=release.id,
            number=disc,
            toc_json=json.dumps(toc.to_dict()),
            ar_id1=ar_id1,
            ar_id2=ar_id2,
            ar_known=recorded_knowledge(lookup),
            cddb_id=toc.freedb_id,
            rip_log=log,
            started_at=started_at,
            seconds=seconds,
        ),
    )
    db.delete_tracks(connection, row.id)
    for track in tracks:
        verdict = track.verdict
        db.upsert_track(
            connection,
            db.TrackRow(
                disc_id=row.id,
                number=track.track.number,
                crc32_pass1=track.crcs[0],
                crc32_pass2=track.crcs[1] if len(track.crcs) > 1 else None,
                seconds_pass1=track.seconds[0],
                seconds_pass2=track.seconds[1] if len(track.seconds) > 1 else None,
                ar_v1=verdict.ar_v1 if verdict else None,
                ar_v2=verdict.ar_v2 if verdict else None,
                ar_confidence=verdict.confidence if verdict else None,
                result=track.result,
            ),
        )


def recorded_knowledge(lookup: DiscLookup) -> bool | None:
    """Whether AccurateRip holds an entry for the disc, where its own answer settled that.

    A lookup that failed or was never made leaves this null rather than false, so that nothing
    later reads it as "AccurateRip does not have this disc".
    """
    if lookup.result in (LookupResult.FOUND, LookupResult.NOT_FOUND):
        return lookup.known
    return None


def _remove_passes(directory: Path) -> None:
    for number in range(1, MAX_PASSES + 1):
        path = directory / f"pass{number}"
        if path.exists():
            shutil.rmtree(path)
