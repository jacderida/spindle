import ast
import sys
from pathlib import Path

import pytest

import spindle
from spindle import tools
from spindle.tools import ToolError, run


def test_run_captures_output() -> None:
    assert run([sys.executable, "-c", "print('hello')"]).stdout == "hello\n"


def test_run_reports_failure() -> None:
    code = "import sys; sys.exit('broken')"
    with pytest.raises(ToolError, match="status 1: broken"):
        run([sys.executable, "-c", code])


def test_run_reports_missing_program(tmp_path: Path) -> None:
    with pytest.raises(ToolError, match="Not found"):
        run([tmp_path / "no-such-program"])


def test_only_tools_imports_subprocess() -> None:
    offenders = []
    for path in Path(spindle.__file__).parent.rglob("*.py"):
        if path.name == "tools.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            if "subprocess" in names:
                offenders.append(path.name)
    assert not offenders


def test_read_drive_toc(monkeypatch: pytest.MonkeyPatch) -> None:
    # A fake of the Linux CD-ROM ioctls: two audio tracks and a data track, as an enhanced CD.
    starts = {1: 0, 2: 15537, 3: 207106, 0xAA: 210385}
    requests = []

    def ioctl(fd: int, request: int, argument: bytes) -> bytes:
        assert fd == 42
        if request == 0x5305:  # CDROMREADTOCHDR
            return bytes([1, 3])
        assert request == 0x5306  # CDROMREADTOCENTRY
        track, _, form, _, _ = tools._TOCENTRY.unpack(argument)
        requests.append((track, form))
        ctrl = 0x40 if track == 3 else 0
        return tools._TOCENTRY.pack(track, ctrl | 1, form, starts[track], 0)

    opened = []
    monkeypatch.setattr(tools.os, "open", lambda path, flags: opened.append(path) or 42)
    monkeypatch.setattr(tools.os, "close", lambda fd: opened.append(("closed", fd)))
    monkeypatch.setattr(tools.fcntl, "ioctl", ioctl)

    toc = tools.read_drive_toc("/dev/fake")

    assert toc == tools.DriveToc(first_track=1, starts=(0, 15537, 207106), leadout=210385)
    assert requests == [(1, 1), (2, 1), (3, 1), (0xAA, 1)]  # all in LBA format
    assert opened == ["/dev/fake", ("closed", 42)]
    assert tools._TOCENTRY.size == 12  # sizeof(struct cdrom_tocentry)


@pytest.mark.parametrize(
    ("env", "command"),
    [
        ({"VISUAL": "code --wait", "EDITOR": "vi"}, ["code", "--wait"]),
        ({"VISUAL": "", "EDITOR": "vi"}, ["vi"]),
        ({}, ["nvim"]),
    ],
)
def test_editor_choice(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], command: list[str]
) -> None:
    calls = []
    monkeypatch.setattr(tools, "run", lambda args, **kwargs: calls.append((args, kwargs)))
    tools.edit_file(Path("release.toml"), env)
    # The editor needs the terminal.
    assert calls == [([*command, Path("release.toml")], {"capture": False})]
