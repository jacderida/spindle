import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from mutagen.flac import FLAC

SILENCE = Path(__file__).parent / "fixtures" / "silence.flac"

MakeFlac = Callable[..., Path]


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
