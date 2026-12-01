import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from mutagen.flac import FLAC

SILENCE = Path(__file__).parent / "fixtures" / "silence.flac"

MakeFlac = Callable[..., Path]


@pytest.fixture(autouse=True)
def isolated_config(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """No test may reach the user's config, token, archive, database or drive.

    A test that wants a configuration of its own sets SPINDLE_CONFIG again. NO_COLOR is cleared
    as well, so that the owner's own setting cannot change what the styled output looks like.
    """
    root = tmp_path_factory.mktemp("isolated")
    config = root / "config.toml"
    config.write_text(
        f'archive_dir = "{root / "archive"}"\n'
        f'staging_dir = "{root / "staging"}"\n'
        f'database = "{root / "spindle.db"}"\n'
        f'device = "{root / "no-drive"}"\n'
    )
    monkeypatch.setenv("SPINDLE_CONFIG", str(config))
    monkeypatch.delenv("DISCOGS_TOKEN", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)


@pytest.fixture
def make_flac() -> MakeFlac:
    """Make a tiny FLAC with the given tags; with none it has no tags at all."""

    def make(path: Path, **tags: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SILENCE, path)
        audio = FLAC(path)
        audio.delete()
        if tags:
            if audio.tags is None:
                audio.add_tags()
            audio.update(tags)
            audio.save()
        return path

    return make
