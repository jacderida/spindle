"""`spindle encode` with a fake flac: nothing here runs the real one."""

import os
import subprocess
import threading
from collections.abc import Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from spindle import tools
from spindle.cli import app
from spindle.config import Config
from spindle.encode import encode_release
from spindle.staging import StagingError

RELEASE = 123


class FakeFlac:
    """Replaces `tools.run`. The output holds the input's bytes and, as with the real flac, gets
    its modification time to the whole second.
    """

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.fail: set[str] = set()  # WAV names
        self._lock = threading.Lock()

    def __call__(self, args: Sequence[str | Path], **kwargs) -> subprocess.CompletedProcess[str]:
        command = [str(arg) for arg in args]
        with self._lock:
            self.calls.append(command)
        assert command[:5] == ["flac", "-8", "--verify", "--silent", "-o"]
        output, wav = Path(command[5]), Path(command[6])
        assert not output.exists(), "flac would refuse to overwrite"
        output.write_bytes(wav.read_bytes())
        if wav.name in self.fail:
            raise tools.ToolError("flac exited with status 1: verify failed")
        modified = wav.stat().st_mtime_ns // 10**9 * 10**9
        os.utime(output, ns=(modified, modified))
        return subprocess.CompletedProcess(command, 0, "", "")


@pytest.fixture
def flac(monkeypatch: pytest.MonkeyPatch) -> FakeFlac:
    fake = FakeFlac()
    monkeypatch.setattr(tools, "run", fake)
    return fake


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(path=tmp_path / "config.toml", staging_dir=tmp_path / "staging")


def stage(config: Config, disc: int, *numbers: int, complete: bool = True) -> Path:
    directory = config.staging_dir / str(RELEASE) / f"CD{disc}"
    directory.mkdir(parents=True)
    for number in numbers:
        wav = directory / f"{number:02}.wav"
        wav.write_text(f"audio {disc}.{number}")
        os.utime(wav, ns=(1_700_000_000_500_000_000,) * 2)  # part way through a second
    if complete:
        (directory / "rip.json").write_text("{}")
    return directory


def names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


def encode(config: Config) -> list[str]:
    lines: list[str] = []
    encode_release(config, RELEASE, echo=lines.append)
    return lines


def test_encodes_every_disc_keeping_the_wavs(config: Config, flac: FakeFlac) -> None:
    one, two = stage(config, 1, 1, 2), stage(config, 2, 1)
    assert encode(config) == [
        "CD1: 2 encoded, 0 up to date",
        "CD2: 1 encoded, 0 up to date",
    ]
    assert names(one) == ["01.flac", "01.wav", "02.flac", "02.wav", "rip.json"]
    assert names(two) == ["01.flac", "01.wav", "rip.json"]
    assert sorted(flac.calls)[0] == [
        "flac",
        "-8",
        "--verify",
        "--silent",
        "-o",
        str(one / "01.flac.partial"),
        str(one / "01.wav"),
    ]


def test_skips_up_to_date_files_and_redoes_stale_ones(config: Config, flac: FakeFlac) -> None:
    directory = stage(config, 1, 1, 2)
    encode(config)
    flac.calls.clear()
    assert encode(config) == ["CD1: 0 encoded, 2 up to date"]
    assert flac.calls == []

    newer = (directory / "02.flac").stat().st_mtime_ns + 10**9
    os.utime(directory / "02.wav", ns=(newer, newer))
    assert encode(config) == ["CD1: 1 encoded, 1 up to date"]
    assert [call[-1] for call in flac.calls] == [str(directory / "02.wav")]


def test_a_renamed_flac_counts_as_encoded(config: Config, flac: FakeFlac) -> None:
    # Track 1 is data, so the WAVs start at 02 while `tag` numbers the tracks from 01.
    directory = stage(config, 1, 2, 3)
    encode(config)
    (directory / "02.flac").rename(directory / "01 - First.flac")
    (directory / "03.flac").rename(directory / "02 - Second.flac")
    flac.calls.clear()
    assert encode(config) == ["CD1: 0 encoded, 2 up to date"]

    newer = (directory / "01 - First.flac").stat().st_mtime_ns + 10**9
    os.utime(directory / "02.wav", ns=(newer, newer))
    encode(config)
    assert names(directory) == ["02 - Second.flac", "02.flac", "02.wav", "03.wav", "rip.json"]


def test_failure_removes_the_partial_file(config: Config, flac: FakeFlac) -> None:
    directory = stage(config, 1, 1)
    flac.fail = {"01.wav"}
    with pytest.raises(tools.ToolError, match="verify failed"):
        encode(config)
    assert names(directory) == ["01.wav", "rip.json"]


def test_a_leftover_partial_file_is_replaced(config: Config, flac: FakeFlac) -> None:
    directory = stage(config, 1, 1)
    (directory / "01.flac.partial").write_text("half")
    encode(config)
    assert names(directory) == ["01.flac", "01.wav", "rip.json"]


def test_an_incomplete_rip_is_not_encoded(config: Config, flac: FakeFlac) -> None:
    stage(config, 1, 1)
    two = stage(config, 2, 1, complete=False)
    assert encode(config)[0] == "Warning: CD2 has no completed rip; skipped."
    assert names(two) == ["01.wav"]


def test_nothing_staged(config: Config, flac: FakeFlac) -> None:
    with pytest.raises(StagingError, match="Nothing is staged"):
        encode(config)
    stage(config, 1, complete=False)
    with pytest.raises(StagingError, match="No disc"):
        encode(config)


def test_command(
    config: Config, flac: FakeFlac, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.path.write_text(f'staging_dir = "{config.staging_dir}"\n')
    monkeypatch.setenv("SPINDLE_CONFIG", str(config.path))
    stage(config, 1, 1)
    result = CliRunner().invoke(app, ["encode", str(RELEASE)])
    assert result.exit_code == 0, result.output
    assert result.output == "CD1: 1 encoded, 0 up to date\n"

    flac.fail = {"01.wav"}
    os.utime(config.staging_dir / str(RELEASE) / "CD1" / "01.wav")
    result = CliRunner().invoke(app, ["encode", str(RELEASE)])
    assert result.exit_code == 1
    assert "verify failed" in result.output
