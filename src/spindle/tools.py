"""The only place that runs external programs.

No other module may call `subprocess`, so that tests can replace these with fakes. The per-tool
functions are placeholders to be filled in as the commands that need them are written.
"""

import subprocess
from collections.abc import Sequence
from pathlib import Path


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


def cdparanoia() -> None:
    """Rip audio tracks from a disc."""
    raise NotImplementedError


def flac() -> None:
    """Encode WAV files to FLAC."""
    raise NotImplementedError


def eject() -> None:
    """Eject the disc."""
    raise NotImplementedError


def editor() -> None:
    """Open a file in the user's $EDITOR."""
    raise NotImplementedError
