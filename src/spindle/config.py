"""Loading of the user's configuration file."""

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_ENV_VAR = "SPINDLE_CONFIG"
TOKEN_ENV_VAR = "DISCOGS_TOKEN"
DEFAULT_CONFIG_PATH = Path("~/.config/spindle/config.toml")


class ConfigError(Exception):
    """The configuration is unreadable, invalid or missing something that is needed."""


@dataclass(frozen=True)
class Config:
    path: Path
    archive_dir: Path = Path("/mnt/music/sorted/archive")
    staging_dir: Path = Path("/mnt/music/incoming/wav")
    database: Path = Path("/mnt/music/sorted/spindle.db")
    device: str = "/dev/sr0"
    read_offset: int = 6
    discogs_token: str | None = field(default=None, repr=False)

    def require_discogs_token(self) -> str:
        """Return the Discogs token. Only commands that call Discogs should use this."""
        if self.discogs_token is None:
            raise ConfigError(
                f"No Discogs token. Set the {TOKEN_ENV_VAR} environment variable, "
                f"or add `token` under [discogs] in {self.path}."
            )
        return self.discogs_token


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Load the configuration, using defaults for anything the file does not set.

    A missing file at the default location is fine. A missing file named by SPINDLE_CONFIG is an
    error, so that a mistyped path does not silently fall back to the real archive.
    """
    env = os.environ if env is None else env
    override = env.get(CONFIG_ENV_VAR)
    path = Path(override or DEFAULT_CONFIG_PATH).expanduser()
    data = _read(path, required=bool(override))

    values: dict[str, Any] = {}
    for key in ("archive_dir", "staging_dir", "database"):
        if key in data:
            values[key] = Path(_string(data[key], key, path)).expanduser()
    if "device" in data:
        values["device"] = _string(data["device"], "device", path)
    if "read_offset" in data:
        offset = data["read_offset"]
        # bool is a subclass of int, but `read_offset = true` is a mistake.
        if not isinstance(offset, int) or isinstance(offset, bool):
            raise ConfigError(f"{path}: `read_offset` must be an integer")
        values["read_offset"] = offset

    discogs = data.get("discogs", {})
    if not isinstance(discogs, dict):
        raise ConfigError(f"{path}: `discogs` must be a table")
    token = env.get(TOKEN_ENV_VAR)
    if not token and "token" in discogs:
        token = _string(discogs["token"], "discogs.token", path)

    return Config(path=path, discogs_token=token or None, **values)


def _read(path: Path, *, required: bool) -> dict[str, Any]:
    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except FileNotFoundError:
        if required:
            raise ConfigError(f"{CONFIG_ENV_VAR} names a missing file: {path}") from None
        return {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"Cannot read {path}: {error}") from error


def _string(value: Any, key: str, path: Path) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{path}: `{key}` must be a non-empty string")
    return value
