"""The only place that runs external programs.

No other module may call `subprocess`, so that tests can replace these with fakes.
"""

import fcntl
import os
import shlex
import struct
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

Completed = subprocess.CompletedProcess[str]


class ToolError(Exception):
    """An external program is missing or exited with a failure."""


def run(
    args: Sequence[str | Path], *, capture: bool = True, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a program without a shell and raise ToolError if it fails.

    Pass `capture=False` for programs that need the terminal, such as an editor.
    """
    command = [str(arg) for arg in args]
    try:
        return subprocess.run(
            command, cwd=cwd, check=True, capture_output=capture, text=True, errors="replace"
        )
    except FileNotFoundError as error:
        raise ToolError(f"Not found: {error.filename}") from error
    except subprocess.CalledProcessError as error:
        message = f"{command[0]} exited with status {error.returncode}"
        if error.stderr:
            message += f": {error.stderr.strip()}"
        raise ToolError(message) from error


def cdparanoia_query(device: str) -> subprocess.CompletedProcess[str]:
    """Print the disc's audio tracks. cdparanoia writes the table to stderr."""
    return run(["cdparanoia", "-d", device, "-Q"])


def cdparanoia_rip_track(
    device: str, track: int, output: Path, read_offset: int
) -> subprocess.CompletedProcess[str]:
    """Rip one audio track to a WAV file.

    `-O` corrects the drive's read offset in samples. `-z` never skips a read error: it retries
    instead. cdparanoia writes its progress and complaints to stderr.
    """
    return run(["cdparanoia", "-d", device, "-O", str(read_offset), "-z", "-w", str(track), output])


# From <linux/cdrom.h>.
_CDROMREADTOCHDR = 0x5305
_CDROMREADTOCENTRY = 0x5306
_CDROM_LBA = 0x01
_CDROM_LEADOUT = 0xAA
# struct cdrom_tocentry: track, adr and ctrl (bit fields in one byte), format, padding, the
# address (an int when the format is LBA), datamode, padding.
_TOCENTRY = struct.Struct("=BBBxiB3x")


@dataclass(frozen=True)
class DriveToc:
    """The table of contents exactly as the drive reports it, with nothing left out.

    Addresses are logical block addresses, so track 1 of a standard disc starts at 0, not 150.
    """

    first_track: int
    starts: tuple[int, ...]  # one per track, from `first_track` up, data tracks included
    leadout: int


def read_drive_toc(device: str) -> DriveToc:
    """Ask the drive for its table of contents with the Linux CD-ROM ioctls.

    libdiscid reads the same thing but then drops data tracks that follow the audio, which
    AccurateRip needs. Raises OSError if the drive cannot be asked.
    """
    fd = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
    try:
        header = fcntl.ioctl(fd, _CDROMREADTOCHDR, bytes(2))
        first, last = header[0], header[1]

        def start(track: int) -> int:
            request = _TOCENTRY.pack(track, 0, _CDROM_LBA, 0, 0)
            entry = _TOCENTRY.unpack(fcntl.ioctl(fd, _CDROMREADTOCENTRY, request))
            return entry[3]

        starts = tuple(start(track) for track in range(first, last + 1))
        return DriveToc(first_track=first, starts=starts, leadout=start(_CDROM_LEADOUT))
    finally:
        os.close(fd)


def flac_encode(wav: Path, output: Path) -> subprocess.CompletedProcess[str]:
    """Encode one WAV file at the highest level, verifying the result against the input.

    flac refuses to overwrite `output`, and gives it the WAV's modification time, truncated to
    the second.
    """
    return run(["flac", "-8", "--verify", "--silent", "-o", output, wav])


def eject(device: str) -> None:
    """Eject the disc."""
    run(["eject", device])


def edit_file(path: Path, env: Mapping[str, str] | None = None) -> None:
    """Open a file in $VISUAL, else $EDITOR, else nvim, and wait for the editor to exit."""
    env = os.environ if env is None else env
    editor = env.get("VISUAL") or env.get("EDITOR") or "nvim"
    try:
        command = shlex.split(editor)
    except ValueError as error:
        raise ToolError(f"Cannot understand the editor command {editor!r}: {error}") from error
    if not command:
        raise ToolError("The editor command is blank. Check $VISUAL and $EDITOR.")
    run([*command, path], capture=False)
