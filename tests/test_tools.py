import ast
import sys
from pathlib import Path

import pytest

import spindle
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
