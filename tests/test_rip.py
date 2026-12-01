"""`spindle rip` with a fake drive: nothing here touches a real one or runs cdparanoia."""

import json
import sqlite3
import struct
import subprocess
import sys
import time
import wave
import zlib
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import discid
import httpx
import pytest
import respx
from typer.testing import CliRunner

from spindle import accuraterip as accuraterip_module
from spindle import db, tools
from spindle.accuraterip import AccurateRipVerifier, DiscIds, checksums, disc_ids, full_tracks
from spindle.cli import app
from spindle.config import Config
from spindle.rip import RipError, RipReport, rip_disc
from spindle.toc import Toc, TocError, read_toc
from spindle.verify import DiscLookup, LookupResult, NullVerifier, TrackVerdict, Verifier

SECTORS = 2  # per track, to keep the WAVs tiny
RELEASE = 123


def samples(track: int, variant: int = 0) -> bytes:
    return bytes([track, variant]) * (SECTORS * 588 * 2)


@dataclass
class FakeDrive:
    """Stands in for libdiscid, and for cdparanoia by replacing `tools.run`."""

    tracks: int = 3
    first_offset: int = 150
    data_tracks: set[int] = field(default_factory=set)
    # A data session after the audio, of this many sectors, as on an enhanced CD. libdiscid and
    # cdparanoia leave it out; only the drive's own table of contents has it.
    enhanced_data: int | None = None
    # For a track, the variant of audio each successive rip of it gives; then variant 0.
    variants: dict[int, list[int]] = field(default_factory=dict)
    fail_track: int | None = None
    short_track: int | None = None
    calls: list[list[str]] = field(default_factory=list)
    # A clock that moves only when the drive is asked to do something, so the recorded times are
    # exactly these. Ripping a track takes `delays`, or a second when it is not listed.
    delays: dict[int, float] = field(default_factory=dict)
    query_delay: float = 0.5
    clock: float = 1000.0

    def read(self, device: str) -> SimpleNamespace:
        tracks = [
            SimpleNamespace(number=n, offset=self.first_offset + (n - 1) * SECTORS, sectors=SECTORS)
            for n in range(1, self.tracks + 1)
        ]
        return SimpleNamespace(
            tracks=tracks,
            first_track_num=1,
            last_track_num=self.tracks,
            sectors=self.first_offset + self.tracks * SECTORS,
            freedb_id="0a000b03",
        )

    def read_drive_toc(self, device: str) -> tools.DriveToc:
        starts = [self.first_offset - 150 + (n - 1) * SECTORS for n in range(1, self.tracks + 1)]
        leadout = self.first_offset - 150 + self.tracks * SECTORS
        if self.enhanced_data is not None:
            starts.append(leadout + 11400)
            leadout = starts[-1] + self.enhanced_data
        return tools.DriveToc(first_track=1, starts=tuple(starts), leadout=leadout)

    def run(self, args, **kwargs) -> subprocess.CompletedProcess[str]:
        command = [str(arg) for arg in args]
        self.calls.append(command)
        assert command[0] == "cdparanoia"
        if "-Q" in command:
            self.clock += self.query_delay
            return subprocess.CompletedProcess(command, 0, "", self.query_output())
        track, output = int(command[-2]), Path(command[-1])
        self.clock += self.delays.get(track, 1.0)
        if track == self.fail_track:
            raise tools.ToolError("cdparanoia exited with status 1: scsi error")
        queue = self.variants.get(track, [])
        data = samples(track, queue.pop(0) if queue else 0)
        if track == self.short_track:
            data = data[:-4]
        with wave.open(str(output), "wb") as file:
            file.setnchannels(2)
            file.setsampwidth(2)
            file.setframerate(44100)
            file.writeframes(data)
        return subprocess.CompletedProcess(command, 0, "", f"ripped track {track}\n")

    def query_output(self) -> str:
        audio = [n for n in range(1, self.tracks + 1) if n not in self.data_tracks]
        lines = ["", "Table of contents (audio tracks only):"]
        lines += ["track        length               begin        copy pre ch", "=" * 59]
        lines += [
            f"{n:3}.  {SECTORS:7} [00:00.02]  {(n - 1) * SECTORS:7} [00:00.00]    no   no  2"
            for n in audio
        ]
        lines.append(f"TOTAL {len(audio) * SECTORS:7} [00:00.06]    (audio only)")
        return "\n".join(lines) + "\n"

    def ripped(self) -> list[int]:
        """The track of every rip made, in order."""
        return [int(call[-2]) for call in self.calls if "-Q" not in call]


@pytest.fixture
def drive(monkeypatch: pytest.MonkeyPatch) -> FakeDrive:
    drive = FakeDrive()
    monkeypatch.setattr(discid, "read", drive.read)
    monkeypatch.setattr(tools, "run", drive.run)
    monkeypatch.setattr(tools, "read_drive_toc", drive.read_drive_toc)
    return drive


@pytest.fixture
def clock(drive: FakeDrive, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `time.monotonic` read the fake drive's clock, so the rip's timings are exact."""
    monkeypatch.setattr(time, "monotonic", lambda: drive.clock)


@pytest.fixture
def accuraterip() -> Iterator[respx.MockRouter]:
    """AccurateRip, knowing no disc unless a test adds a route. Any other request fails."""
    with respx.mock(base_url=accuraterip_module.BASE_URL, assert_all_called=False) as router:
        router.get(url__regex=r".*").respond(404)
        yield router


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(
        path=tmp_path / "config.toml",
        staging_dir=tmp_path / "staging",
        database=tmp_path / "spindle.db",
        device="/dev/fake",
    )


@pytest.fixture
def connection(config: Config) -> Iterator[sqlite3.Connection]:
    with closing(db.connect(config.database)) as connection:
        yield connection


@pytest.fixture
def messages() -> list[str]:
    return []


@pytest.fixture
def rip(config, connection, messages):
    def run(
        disc: int = 1,
        *,
        verifier: Verifier | None = None,
        keep: bool = False,
        force: bool = False,
    ) -> RipReport:
        return rip_disc(
            config,
            connection,
            RELEASE,
            disc,
            verifier=verifier or NullVerifier(),
            keep_unverified=lambda track: keep,
            echo=messages.append,
            force=force,
        )

    return run


def disc_dir(config: Config, disc: int = 1) -> Path:
    return config.staging_dir / str(RELEASE) / f"CD{disc}"


def stored_tracks(connection: sqlite3.Connection) -> list[db.TrackRow]:
    release = db.get_release_by_discogs_id(connection, RELEASE)
    (disc,) = db.list_discs(connection, release.id)
    return db.list_tracks(connection, disc.id)


def stored_disc(connection: sqlite3.Connection, disc: int = 1) -> db.DiscRow:
    release = db.get_release_by_discogs_id(connection, RELEASE)
    (row,) = [row for row in db.list_discs(connection, release.id) if row.number == disc]
    return row


def read_json(config: Config, disc: int = 1) -> dict:
    return json.loads((disc_dir(config, disc) / "rip.json").read_text())


def test_clean_rip(drive, config, connection, rip, messages) -> None:
    report = rip()

    directory = disc_dir(config)
    assert sorted(p.name for p in directory.iterdir()) == [
        "01.wav",
        "02.wav",
        "03.wav",
        "rip.json",
    ]
    assert messages[0] == "AccurateRip: not consulted, two passes needed"
    assert drive.ripped() == [1, 2, 3, 1, 2, 3]
    assert drive.calls[1][:-1] == [
        "cdparanoia",
        "-d",
        "/dev/fake",
        "-O",
        "6",
        "-z",
        "-w",
        "1",
    ]
    assert "3 tracks, 3 self-verified" in report.summary()

    document = read_json(config)
    assert document["read_offset"] == 6
    assert document["toc"]["freedb_id"] == "0a000b03"
    assert [t["result"] for t in document["tracks"]] == ["self-verified"] * 3
    assert document["tracks"][0]["crc32"] == zlib.crc32(samples(1))
    assert "ripped track 3" in document["log"]
    assert "Table of contents" in document["log"]

    release = db.get_release_by_discogs_id(connection, RELEASE)
    assert (release.state, release.origin, release.path) == (db.State.STAGING, db.Origin.CD, None)
    (disc,) = db.list_discs(connection, release.id)
    assert disc.number == 1
    assert disc.cddb_id == "0a000b03"
    assert disc.ripped_at
    assert json.loads(disc.toc_json) == document["toc"]
    assert disc.rip_log == document["log"]
    tracks = stored_tracks(connection)
    assert [t.result for t in tracks] == [db.TrackResult.SELF_VERIFIED] * 3
    assert tracks[2].crc32_pass1 == tracks[2].crc32_pass2 == zlib.crc32(samples(3))


@pytest.mark.parametrize("bad_pass", [0, 1])
def test_differing_pass_is_ripped_again(drive, config, connection, rip, bad_pass) -> None:
    drive.variants[3] = [0, 0]
    drive.variants[3][bad_pass] = 1

    rip()

    assert drive.ripped() == [1, 2, 3, 1, 2, 3, 3]
    track = read_json(config)["tracks"][2]
    assert track["result"] == "self-verified"
    assert track["crc32"] == zlib.crc32(samples(3))
    assert len(track["crc32_passes"]) == 3
    assert len(track["seconds_passes"]) == 3  # every pass is timed, not just the first two
    with wave.open(str(disc_dir(config) / "03.wav")) as file:
        assert file.readframes(file.getnframes()) == samples(3)


def test_never_agreeing_track_abandons_the_disc(drive, config, connection, rip) -> None:
    drive.variants[2] = [1, 2, 3, 4, 5]

    with pytest.raises(RipError, match="Track 2"):
        rip()

    assert drive.ripped().count(2) == 5
    assert not (disc_dir(config) / "rip.json").exists()
    assert "ripped track 2" in (disc_dir(config) / "rip.log").read_text()
    assert db.get_release_by_discogs_id(connection, RELEASE) is None


def test_never_agreeing_track_can_be_kept(drive, config, connection, rip) -> None:
    drive.variants[2] = [1, 2, 3, 4, 5]

    report = rip(keep=True)

    assert "2 self-verified, 1 unverified" in report.summary()
    assert stored_tracks(connection)[1].result is db.TrackResult.UNVERIFIED
    track = read_json(config)["tracks"][1]
    assert track["crc32"] == zlib.crc32(samples(2, 1))  # pass 1 is kept
    with wave.open(str(disc_dir(config) / "02.wav")) as file:
        assert file.readframes(file.getnframes()) == samples(2, 1)


class AllVerified:
    def lookup(self, toc: Toc) -> DiscLookup:
        return DiscLookup(result=LookupResult.FOUND, pressings=3, confidence=14)

    def verify(self, toc: Toc, wavs: list[Path], lookup: DiscLookup) -> list[TrackVerdict]:
        assert [wav.name for wav in wavs] == ["01.wav", "02.wav", "03.wav"]
        return [
            TrackVerdict(track=t.number, verified=True, ar_v1=1, ar_v2=2, confidence=14)
            for t in toc.audio_tracks
        ]


def test_verified_tracks_take_one_pass(drive, connection, rip, messages) -> None:
    rip(verifier=AllVerified())

    assert drive.ripped() == [1, 2, 3]
    assert messages[0] == "AccurateRip: known disc, 3 pressings, confidence up to 14"
    track = stored_tracks(connection)[0]
    assert (track.result, track.crc32_pass2) == (db.TrackResult.VERIFIED, None)
    assert (track.ar_v1, track.ar_v2, track.ar_confidence) == (1, 2, 14)


def test_one_pass_rip_records_the_times(drive, clock, config, connection, rip, messages) -> None:
    drive.delays = {1: 61.0, 2: 90.0, 3: 120.0}

    rip(verifier=AllVerified())

    assert drive.ripped() == [1, 2, 3]
    document = read_json(config)
    assert [t["seconds_passes"] for t in document["tracks"]] == [[61.0], [90.0], [120.0]]
    assert document["started_at"].endswith("Z")
    assert document["seconds"] == 0.5 + 61.0 + 90.0 + 120.0

    row = stored_disc(connection)
    assert (row.started_at, row.seconds) == (document["started_at"], document["seconds"])
    assert row.ripped_at >= row.started_at
    tracks = stored_tracks(connection)
    assert [(t.seconds_pass1, t.seconds_pass2) for t in tracks] == [
        (61.0, None),
        (90.0, None),
        (120.0, None),
    ]
    assert "Track 1: pass 1 took 1m01s" in messages
    assert messages[-1] == "Disc 1 took 4m32s in total"


def test_two_pass_rip_records_both_passes(drive, clock, config, connection, rip) -> None:
    drive.delays = {1: 10.0, 2: 20.0, 3: 30.0}

    rip()  # an unknown disc, so every track is ripped twice

    assert drive.ripped() == [1, 2, 3, 1, 2, 3]
    document = read_json(config)
    assert [t["seconds_passes"] for t in document["tracks"]] == [
        [10.0, 10.0],
        [20.0, 20.0],
        [30.0, 30.0],
    ]
    tracks = stored_tracks(connection)
    assert [(t.seconds_pass1, t.seconds_pass2) for t in tracks] == [
        (10.0, 10.0),
        (20.0, 20.0),
        (30.0, 30.0),
    ]


def test_disc_total_is_more_than_its_tracks(drive, clock, config, connection, rip) -> None:
    drive.delays = dict.fromkeys((1, 2, 3), 10.0)
    drive.query_delay = 7.0  # time spent on the disc but outside any cdparanoia rip

    rip(verifier=AllVerified())

    document = read_json(config)
    tracks_total = sum(sum(track["seconds_passes"]) for track in document["tracks"])
    assert tracks_total == 30.0
    assert document["seconds"] == 37.0
    assert stored_disc(connection).seconds == 37.0


@pytest.mark.parametrize("data_track", [1, 3])
def test_data_track_is_not_ripped(drive, config, connection, rip, data_track) -> None:
    drive.data_tracks = {data_track}

    rip()

    audio = sorted({1, 2, 3} - {data_track})
    assert drive.ripped() == audio * 2
    assert [t.number for t in stored_tracks(connection)] == audio
    toc = read_json(config)["toc"]
    assert [t["audio"] for t in toc["tracks"]] == [n != data_track for n in (1, 2, 3)]


def test_unreadable_query_output_stops(drive, rip, monkeypatch) -> None:
    complete = drive.query_output()
    # One track line is lost, so the lengths no longer add up to the total.
    broken = "\n".join(line for line in complete.splitlines() if not line.startswith("  2."))
    monkeypatch.setattr(drive, "query_output", lambda: broken)

    with pytest.raises(TocError):
        rip()
    assert drive.ripped() == []


def test_no_disc(drive, rip, monkeypatch) -> None:
    def fail(device: str):
        raise discid.DiscError("cannot read table of contents")

    monkeypatch.setattr(discid, "read", fail)
    with pytest.raises(TocError, match="cannot read table of contents"):
        rip()


@pytest.mark.parametrize(("offset", "warned"), [(150, False), (400, True)])
def test_hidden_audio_warning(drive, rip, messages, offset, warned) -> None:
    drive.first_offset = offset
    rip()
    assert any("hidden pre-track audio" in message for message in messages) is warned


def test_second_disc(drive, config, connection, rip) -> None:
    rip(disc=2)

    assert (disc_dir(config, 2) / "01.wav").exists()
    assert not disc_dir(config, 1).exists()
    assert read_json(config, 2)["disc"] == 2
    release = db.get_release_by_discogs_id(connection, RELEASE)
    assert [d.number for d in db.list_discs(connection, release.id)] == [2]


def test_failure_leaves_no_rip_json(drive, config, connection, rip) -> None:
    drive.fail_track = 2

    with pytest.raises(tools.ToolError):
        rip()

    assert drive.ripped() == [1, 2]
    assert not (disc_dir(config) / "rip.json").exists()
    assert not (disc_dir(config) / "01.wav").exists()
    assert "scsi error" in (disc_dir(config) / "rip.log").read_text()
    assert db.list_releases(connection) == []


def test_short_file_stops_the_rip(drive, config, rip) -> None:
    drive.short_track = 2

    with pytest.raises(RipError, match="expected"):
        rip()
    assert not (disc_dir(config) / "rip.json").exists()


def test_completed_rip_needs_force(drive, config, connection, rip) -> None:
    rip()
    for name in ("01.flac", "02 - Renamed by tag.flac"):
        (disc_dir(config) / name).touch()
    calls = len(drive.calls)

    with pytest.raises(RipError, match="--force"):
        rip()
    assert len(drive.calls) == calls

    drive.tracks = 2
    rip(force=True)
    assert sorted(p.name for p in disc_dir(config).iterdir()) == ["01.wav", "02.wav", "rip.json"]
    assert [t.number for t in stored_tracks(connection)] == [1, 2]


def test_failed_forced_rip_keeps_the_old_one(drive, config, connection, rip) -> None:
    rip()
    before = (disc_dir(config) / "rip.json").read_text()
    drive.fail_track = 2

    with pytest.raises(tools.ToolError):
        rip(force=True)

    assert (disc_dir(config) / "rip.json").read_text() == before
    assert (disc_dir(config) / "02.wav").exists()
    assert len(stored_tracks(connection)) == 3


def test_existing_release_row_is_not_changed(drive, connection, rip) -> None:
    row = db.upsert_release(
        connection,
        db.ReleaseRow(discogs_id=RELEASE, path="L/r", state=db.State.PLACEHOLDER, title="T"),
    )
    rip()
    assert db.get_release_by_discogs_id(connection, RELEASE) == row


def use_config(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    config.path.write_text(
        f'staging_dir = "{config.staging_dir}"\n'
        f'database = "{config.database}"\n'
        'device = "/dev/fake"\n'
    )
    monkeypatch.setenv("SPINDLE_CONFIG", str(config.path))


@pytest.mark.parametrize(
    ("args", "answer", "exit_code", "asked"),
    [
        (["--yes"], None, 1, False),
        ([], "n\n", 1, True),
        ([], "", 1, True),  # no terminal to answer
        ([], "y\n", 0, True),
    ],
)
def test_cli_unverifiable_track(
    drive, accuraterip, config, monkeypatch, args, answer, exit_code, asked
) -> None:
    use_config(config, monkeypatch)
    drive.variants[1] = [1, 2, 3, 4, 5]

    result = CliRunner().invoke(app, ["rip", str(RELEASE), *args], input=answer)

    assert result.exit_code == exit_code, result.output
    assert ("Keep it as unverified?" in result.output) is asked
    assert (disc_dir(config) / "rip.json").exists() is (exit_code == 0)


def test_cli_rip_never_ejects(drive, accuraterip, config, monkeypatch) -> None:
    use_config(config, monkeypatch)

    result = CliRunner().invoke(app, ["rip", str(RELEASE), "--disc", "2", "--no-eject"])

    assert result.exit_code == 0, result.output
    # AccurateRip does not know the disc, so the summary is followed by the line of fact alone.
    assert summary_line(result.output).startswith("Disc 2 ripped: 3 tracks")
    assert {call[0] for call in drive.calls} == {"cdparanoia"}


def summary_line(output: str) -> str:
    (line,) = [
        line for line in output.splitlines() if line.startswith("Disc ") and "ripped" in line
    ]
    return line


def after_the_summary(output: str) -> list[str]:
    lines = output.splitlines()
    return lines[lines.index(summary_line(output)) + 1 :]


def test_cli_rip_warns_last_about_an_unconfirmed_track(
    drive, accuraterip, long_tracks, config, monkeypatch, tmp_path
) -> None:
    use_config(config, monkeypatch)
    known_disc(accuraterip, tmp_path, wrong=2)  # track 2 falls back to two passes

    result = CliRunner().invoke(app, ["rip", str(RELEASE)])

    assert result.exit_code == 0, result.output
    assert "2 verified, 1 self-verified" in summary_line(result.output)
    # `rip` knows no metadata, so the track is named by its number alone.
    assert after_the_summary(result.output) == [
        "Not confirmed by AccurateRip:",
        "  CD1 track 2  self-verified",
        "A self-verified track read the same way twice, but no AccurateRip entry agrees.",
        f"Consider cleaning the disc and re-ripping with `spindle rip {RELEASE} --disc 1 --force`.",
    ]


def test_cli_rip_states_the_fact_about_a_disc_accuraterip_does_not_know(
    drive, accuraterip, config, monkeypatch
) -> None:
    use_config(config, monkeypatch)  # the fixture answers 404, so the disc is unknown

    result = CliRunner().invoke(app, ["rip", str(RELEASE)])

    assert result.exit_code == 0, result.output
    assert "3 self-verified" in summary_line(result.output)
    # Nothing can ever have agreed with an unknown disc, so there is no warning and no advice.
    assert after_the_summary(result.output) == [
        "AccurateRip does not know this disc; all 3 tracks were self-verified by two passes."
    ]
    assert "\x1b" not in result.output


def test_cli_rip_still_lists_an_unverified_track_on_an_unknown_disc(
    drive, accuraterip, config, monkeypatch
) -> None:
    use_config(config, monkeypatch)
    drive.variants[2] = [1, 2, 3, 4, 5]  # no two passes of track 2 ever agree

    result = CliRunner().invoke(app, ["rip", str(RELEASE)], input="y\n")

    assert result.exit_code == 0, result.output
    assert after_the_summary(result.output) == [
        "AccurateRip does not know this disc; 2 of its 3 tracks were self-verified by two passes.",
        "Not confirmed by AccurateRip:",
        "  CD1 track 2  unverified",
        "An unverified track never read the same way twice at all.",
        f"Consider cleaning the disc and re-ripping with `spindle rip {RELEASE} --disc 1 --force`.",
    ]


def test_cli_rip_does_not_claim_an_unknown_disc_when_the_lookup_failed(
    drive, accuraterip, config, monkeypatch, connection
) -> None:
    """A failed lookup is not an answer: the disc may yet be verifiable, and the CD is sold."""
    use_config(config, monkeypatch)
    accuraterip.routes.clear()
    accuraterip.get(url__regex=r".*").mock(side_effect=httpx.ConnectError("no route to host"))

    result = CliRunner().invoke(app, ["rip", str(RELEASE)])

    assert result.exit_code == 0, result.output
    assert "AccurateRip does not know" not in result.output
    # The tracks stay listed, since they are genuinely unconfirmed, and nothing claims that an
    # entry was looked at and disagreed.
    assert after_the_summary(result.output) == [
        "AccurateRip could not be asked about this disc, so nothing here is confirmed either "
        "way; it is worth ripping it again while the CD is to hand.",
        "Not confirmed by AccurateRip:",
        "  CD1 track 1  self-verified",
        "  CD1 track 2  self-verified",
        "  CD1 track 3  self-verified",
        "A self-verified track read the same way twice, but AccurateRip has not confirmed it.",
        f"Consider cleaning the disc and re-ripping with `spindle rip {RELEASE} --disc 1 --force`.",
    ]


def test_a_failed_lookup_records_no_knowledge_at_all(
    drive, accuraterip, config, connection, rip, tmp_path
) -> None:
    """`ar_known` must stay null, or the false claim is replayed from the database for ever."""
    accuraterip.routes.clear()
    accuraterip.get(url__regex=r".*").mock(side_effect=httpx.ConnectError("no route to host"))

    report = rip(verifier=AccurateRipVerifier())

    assert report.accuraterip is LookupResult.FAILED
    assert stored_disc(connection).ar_known is None
    assert read_json(config)["accuraterip_result"] == "failed"


def test_cli_rip_without_accuraterip_says_it_was_not_consulted(drive, config, monkeypatch) -> None:
    use_config(config, monkeypatch)

    with respx.mock:  # any request would fail the test
        result = CliRunner().invoke(app, ["rip", str(RELEASE), "--no-accuraterip"])

    assert result.exit_code == 0, result.output
    assert "AccurateRip does not know" not in result.output
    assert after_the_summary(result.output)[0] == (
        "AccurateRip was not consulted for this disc, so nothing here is confirmed either way."
    )


def test_not_consulting_accuraterip_records_no_knowledge_at_all(
    drive, config, connection, rip
) -> None:
    with respx.mock:  # any request would fail the test
        report = rip()  # NullVerifier

    assert report.accuraterip is LookupResult.NOT_ASKED
    assert stored_disc(connection).ar_known is None
    assert read_json(config)["accuraterip_result"] == "not-asked"


def test_cli_rip_says_nothing_when_every_track_is_verified(
    drive, accuraterip, long_tracks, config, monkeypatch, tmp_path
) -> None:
    use_config(config, monkeypatch)
    known_disc(accuraterip, tmp_path)

    result = CliRunner().invoke(app, ["rip", str(RELEASE)])

    assert result.exit_code == 0, result.output
    assert "3 verified" in summary_line(result.output)
    assert after_the_summary(result.output) == []


@pytest.mark.parametrize(
    ("colour", "no_color", "styled"),
    [(True, None, True), (False, None, False), (True, "1", False)],
)
def test_cli_rip_colours_the_block_only_when_it_should(
    drive, accuraterip, long_tracks, config, monkeypatch, tmp_path, colour, no_color, styled
) -> None:
    use_config(config, monkeypatch)
    known_disc(accuraterip, tmp_path, wrong=2)  # only a known disc can give a block at all
    if no_color is not None:
        monkeypatch.setenv("NO_COLOR", no_color)

    result = CliRunner().invoke(app, ["rip", str(RELEASE)], color=colour)

    assert result.exit_code == 0, result.output
    assert "Not confirmed by AccurateRip:" in result.output
    assert ("\x1b[33m" in result.output) is styled
    assert ("\x1b" in result.output) is styled


def test_eject(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(tools, "run", lambda args: calls.append(args))
    tools.eject("/dev/fake")
    assert calls == [["eject", "/dev/fake"]]


# AccurateRip, end to end with the fake drive. The checksums themselves are tested in
# test_accuraterip.py; here they only need to be what the verifier computes.


@pytest.fixture
def long_tracks(monkeypatch: pytest.MonkeyPatch) -> None:
    # The first and last 2940 samples of a disc are not checksummed, so two sectors are too short.
    monkeypatch.setattr(sys.modules[__name__], "SECTORS", 12)


def ar_entry(ids: DiscIds, sums: list[int], confidence: int) -> bytes:
    data = struct.pack("<BLLL", ids.audio_tracks, ids.id1, ids.id2, ids.freedb)
    return data + b"".join(struct.pack("<BLL", confidence, value, 0) for value in sums)


def ar_sums(tmp_path: Path, tracks: list[int]) -> tuple[list[int], list[int]]:
    """The v1 and v2 checksums that the fake drive's audio gives, for each of `tracks`."""
    v1, v2 = [], []
    for index, track in enumerate(tracks):
        path = tmp_path / f"expected{track}.wav"
        with wave.open(str(path), "wb") as file:
            file.setnchannels(2)
            file.setsampwidth(2)
            file.setframerate(44100)
            file.writeframes(samples(track))
        sums = checksums(path, first=index == 0, last=index == len(tracks) - 1)
        v1.append(sums[0])
        v2.append(sums[1])
    return v1, v2


def known_disc(router: respx.MockRouter, tmp_path: Path, wrong: int | None = None) -> DiscIds:
    """Put the fake disc in AccurateRip, as v1 and v2 entries, with `wrong` mismatching."""
    toc, _ = read_toc("/dev/fake")
    ids = disc_ids(*full_tracks(toc))
    numbers = [track.number for track in toc.audio_tracks]
    v1, v2 = ar_sums(tmp_path, numbers)
    if wrong is not None:
        index = numbers.index(wrong)
        v1[index] ^= 1
        v2[index] ^= 1
    router.routes.clear()  # routes match in order, so this one goes before the catch-all
    router.get(ids.path).respond(200, content=ar_entry(ids, v1, 9) + ar_entry(ids, v2, 4))
    router.get(url__regex=r".*").respond(404)
    return ids


def test_accuraterip_match_takes_one_pass(
    drive, accuraterip, long_tracks, config, connection, rip, messages, tmp_path
) -> None:
    ids = known_disc(accuraterip, tmp_path)

    report = rip(verifier=AccurateRipVerifier())

    assert drive.ripped() == [1, 2, 3]
    assert messages[0] == "AccurateRip: known disc, 2 pressings, confidence up to 9"
    assert "3 tracks, 3 verified" in report.summary()
    v1, v2 = ar_sums(tmp_path, [1, 2, 3])
    tracks = stored_tracks(connection)
    assert [t.result for t in tracks] == [db.TrackResult.VERIFIED] * 3
    assert [(t.ar_v1, t.ar_v2, t.ar_confidence) for t in tracks] == [
        (a, b, 9) for a, b in zip(v1, v2, strict=True)
    ]
    assert [t.crc32_pass2 for t in tracks] == [None] * 3
    release = db.get_release_by_discogs_id(connection, RELEASE)
    (disc,) = db.list_discs(connection, release.id)
    assert (disc.ar_id1, disc.ar_id2) == (f"{ids.id1:08x}", f"{ids.id2:08x}")
    assert disc.toc_json and disc.cddb_id and disc.rip_log
    assert read_json(config)["accuraterip_ids"] == [disc.ar_id1, disc.ar_id2]
    assert (disc.ar_known, read_json(config)["accuraterip_result"]) == (True, "found")


def test_a_disc_accuraterip_has_no_entry_for_is_recorded_as_such(
    drive, accuraterip, long_tracks, config, connection, rip, tmp_path
) -> None:
    # The fixture answers 404, which is AccurateRip saying it has no entry. The disc IDs are
    # computed for that disc too, so they cannot stand in for this.
    report = rip(verifier=AccurateRipVerifier())

    assert report.accuraterip is LookupResult.NOT_FOUND
    disc = stored_disc(connection)
    assert disc.ar_known is False
    assert (disc.ar_id1, disc.ar_id2) != (None, None)
    assert read_json(config)["accuraterip_result"] == "not-found"


def test_accuraterip_mismatch_rips_that_track_again(
    drive, accuraterip, long_tracks, connection, rip, tmp_path
) -> None:
    known_disc(accuraterip, tmp_path, wrong=2)

    report = rip(verifier=AccurateRipVerifier())

    assert drive.ripped() == [1, 2, 3, 2]
    assert "2 verified, 1 self-verified" in report.summary()
    second = stored_tracks(connection)[1]
    assert second.result is db.TrackResult.SELF_VERIFIED
    assert second.ar_v1 is not None and second.ar_confidence is None


def test_accuraterip_enhanced_cd(drive, accuraterip, long_tracks, connection, rip, tmp_path):
    drive.enhanced_data = 5000
    ids = known_disc(accuraterip, tmp_path)

    rip(verifier=AccurateRipVerifier())

    assert drive.ripped() == [1, 2, 3]
    # The data track counts towards the freedb ID but not the AccurateRip track count.
    assert ids.path.startswith(f"{ids.id1 & 0xF:x}/")
    assert f"dBAR-003-{ids.id1:08x}-{ids.id2:08x}-" in ids.path
    assert ids.freedb & 0xFF == 4


def test_cli_rip_survives_accuraterip_failure(drive, accuraterip, config, monkeypatch) -> None:
    use_config(config, monkeypatch)
    accuraterip.routes.clear()
    accuraterip.get(url__regex=r".*").mock(side_effect=httpx.ConnectError("no route to host"))

    result = CliRunner().invoke(app, ["rip", str(RELEASE)])

    assert result.exit_code == 0, result.output
    assert "Warning: AccurateRip could not be reached: no route to host" in result.output
    assert "AccurateRip: the disc could not be looked up, two passes needed" in result.output
    assert drive.ripped() == [1, 2, 3, 1, 2, 3]


def test_cli_rip_without_accuraterip(drive, config, monkeypatch) -> None:
    use_config(config, monkeypatch)

    with respx.mock:  # any request would fail the test
        result = CliRunner().invoke(app, ["rip", str(RELEASE), "--no-accuraterip"])

    assert result.exit_code == 0, result.output
    assert drive.ripped() == [1, 2, 3, 1, 2, 3]


def test_unreadable_drive_toc_gives_an_unknown_disc(
    drive, accuraterip, config, connection, rip, messages, monkeypatch
) -> None:
    def fail(device: str):
        raise PermissionError(13, "Permission denied", device)

    monkeypatch.setattr(tools, "read_drive_toc", fail)

    rip(verifier=AccurateRipVerifier())

    assert messages[0].startswith("Warning: cannot identify the disc to AccurateRip")
    assert "Permission denied" in messages[0]
    assert messages[1] == "AccurateRip: the disc could not be looked up, two passes needed"
    assert drive.ripped() == [1, 2, 3, 1, 2, 3]
    assert not accuraterip.calls
    assert "Permission denied" in read_json(config)["toc"]["drive_error"]
