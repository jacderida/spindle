import re

import discid  # noqa: F401  (fails early if the system libdiscid is missing)
import pytest
from typer.testing import CliRunner

from spindle import __version__
from spindle.cli import app

runner = CliRunner()

TOP_LEVEL = [
    "search",
    "check",
    "rip",
    "encode",
    "tag",
    "import",
    "add",
    "backfill",
    "retag",
    "status",
    "collection",
    "db",
]


def listed_commands(*args: str) -> set[str]:
    result = runner.invoke(app, [*args, "--help"])
    assert result.exit_code == 0
    _, _, section = result.output.partition("Commands:")
    return set(re.findall(r"^  (\S+)", section, flags=re.MULTILINE))


def test_help_lists_every_command() -> None:
    assert listed_commands() == set(TOP_LEVEL)
    assert listed_commands("collection") == {"sync"}
    assert listed_commands("db") == {"rebuild"}


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output == f"spindle {__version__}\n"


@pytest.mark.parametrize(
    "args",
    [
        ["search", "--barcode", "5021603000303"],
        ["search", "--catno", "WARP CD 30"],
        ["check", "1"],
        ["rip", "1", "--disc", "2"],
        ["encode", "1"],
        ["tag", "1"],
        ["import", "1"],
        ["add", "--id", "1", "--resume"],
        ["add", "--barcode", "5021603000303"],
        ["add", "--catno", "WARP CD 30"],
        ["backfill"],
        ["backfill", "--redo", "some/release"],
        ["retag", "some/release"],
        ["status"],
        ["collection", "sync"],
        ["db", "rebuild"],
    ],
)
def test_stub_is_not_implemented(args: list[str]) -> None:
    result = runner.invoke(app, args)
    assert result.exit_code == 2
    assert "not implemented yet" in result.output
