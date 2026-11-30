from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from spindle.config import ConfigError, load_config


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep tests away from the real config file."""
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def write(path: Path, text: str) -> dict[str, str]:
    path.write_text(text)
    return {"SPINDLE_CONFIG": str(path)}


def test_defaults_when_there_is_no_file(home: Path) -> None:
    config = load_config({})
    assert config.path == home / ".config/spindle/config.toml"
    assert config.archive_dir == Path("/mnt/music/sorted/archive")
    assert config.staging_dir == Path("/mnt/music/incoming/wav")
    assert config.database == Path("/mnt/music/sorted/spindle.db")
    assert config.device == "/dev/sr0"
    assert config.read_offset == 6
    assert config.discogs_token is None


def test_reads_the_default_location(home: Path) -> None:
    path = home / ".config/spindle/config.toml"
    path.parent.mkdir(parents=True)
    path.write_text('device = "/dev/sr1"\n')
    assert load_config({}).device == "/dev/sr1"


def test_file_values_override_defaults(tmp_path: Path) -> None:
    env = write(
        tmp_path / "c.toml",
        """
        archive_dir = "~/archive"
        staging_dir = "/tmp/staging"
        database = "/tmp/spindle.db"
        device = "/dev/sr1"
        read_offset = -12

        [discogs]
        token = "from-file"
        """,
    )
    config = load_config(env)
    assert config.archive_dir == tmp_path / "archive"
    assert config.staging_dir == Path("/tmp/staging")
    assert config.database == Path("/tmp/spindle.db")
    assert config.device == "/dev/sr1"
    assert config.read_offset == -12
    assert config.require_discogs_token() == "from-file"


def test_environment_token_takes_precedence(tmp_path: Path) -> None:
    env = write(tmp_path / "c.toml", '[discogs]\ntoken = "from-file"\n')
    assert load_config(env | {"DISCOGS_TOKEN": "from-env"}).discogs_token == "from-env"
    assert load_config(env | {"DISCOGS_TOKEN": ""}).discogs_token == "from-file"


def test_missing_token_names_env_var_and_file(tmp_path: Path) -> None:
    env = write(tmp_path / "c.toml", "")
    with pytest.raises(ConfigError) as error:
        load_config(env).require_discogs_token()
    assert "DISCOGS_TOKEN" in str(error.value)
    assert str(tmp_path / "c.toml") in str(error.value)


def test_token_is_not_in_repr() -> None:
    assert "secret" not in repr(load_config({"DISCOGS_TOKEN": "secret"}))


def test_config_is_frozen() -> None:
    with pytest.raises(FrozenInstanceError):
        load_config({}).device = "/dev/sr1"  # type: ignore[misc]


def test_missing_override_file_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="missing file"):
        load_config({"SPINDLE_CONFIG": str(tmp_path / "nope.toml")})


@pytest.mark.parametrize(
    "text",
    [
        "not toml",
        "device = 1",
        'archive_dir = ""',
        'read_offset = "6"',
        "read_offset = true",
        'discogs = "token"',
        "[discogs]\ntoken = 1",
    ],
)
def test_invalid_files_are_rejected(tmp_path: Path, text: str) -> None:
    with pytest.raises(ConfigError):
        load_config(write(tmp_path / "c.toml", text))
