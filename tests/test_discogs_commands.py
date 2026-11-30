"""`search` and `collection sync` from the command line, against a mocked API."""

import json
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
import respx
from typer.testing import CliRunner

from spindle import db
from spindle.cli import app
from spindle.discogs import BASE_URL

FIXTURES = Path(__file__).parent / "fixtures" / "discogs"
COLLECTION_PATH = "/users/someone/collection/folders/0/releases"

runner = CliRunner()


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "spindle.db"
    config = tmp_path / "config.toml"
    config.write_text(f'database = "{path}"\n')
    monkeypatch.setenv("SPINDLE_CONFIG", str(config))
    monkeypatch.setenv("DISCOGS_TOKEN", "secret-token")
    return path


@pytest.fixture
def api() -> Iterator[respx.MockRouter]:
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/database/search").respond(json=fixture("search"))
        router.get("/oauth/identity").respond(json={"username": "someone"})
        router.get(COLLECTION_PATH).respond(json=fixture("collection"))
        router.get("/releases/200", name="release").respond(
            json={
                "identifiers": [
                    {"type": "Barcode", "value": "5021603000303"},
                    {"type": "Matrix / Runout", "value": "ABC"},
                ]
            }
        )
        yield router


def stored(database: Path) -> list[db.CollectionRow]:
    with closing(db.connect(database)) as connection:
        return db.list_collection(connection)


def test_sync(database: Path, api: respx.MockRouter) -> None:
    with closing(db.connect(database)) as connection:
        db.upsert_collection_item(connection, db.CollectionRow(discogs_id=999))

    result = runner.invoke(app, ["collection", "sync"])

    assert result.exit_code == 0, result.output
    assert "stored: 2\nCDs: 1\n" in result.output
    cd, vinyl = stored(database)
    assert (cd.discogs_id, cd.master_id, cd.label, cd.catno, cd.artist, cd.title, cd.year) == (
        200,
        None,
        "Warp Records",
        "WARP CD 30",
        "Aphex Twin",
        "On CD",
        1995,
    )
    assert (cd.formats, cd.barcodes) == ("CD, Album", "5021603000303")
    assert (vinyl.discogs_id, vinyl.barcodes) == (300, "")


def test_a_second_sync_reuses_cached_barcodes(database: Path, api: respx.MockRouter) -> None:
    assert runner.invoke(app, ["collection", "sync"]).exit_code == 0
    assert runner.invoke(app, ["collection", "sync"]).exit_code == 0
    assert api["release"].call_count == 1
    assert stored(database)[0].barcodes == "5021603000303"


def test_a_failed_sync_keeps_the_old_cache(database: Path, api: respx.MockRouter) -> None:
    with closing(db.connect(database)) as connection:
        db.upsert_collection_item(connection, db.CollectionRow(discogs_id=999))
    api["release"].respond(401)

    result = runner.invoke(app, ["collection", "sync"])

    assert result.exit_code == 1
    assert [row.discogs_id for row in stored(database)] == [999]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--barcode", "5 021603-000303"], {"barcode": "5021603000303"}),
        (
            ["--catno", "WARP CD 30", "--artist", "Aphex Twin", "--title", "Care"],
            {"catno": "WARP CD 30", "artist": "Aphex Twin", "release_title": "Care"},
        ),
    ],
)
def test_search_lists_collection_matches_first(
    database: Path, api: respx.MockRouter, args: list[str], expected: dict[str, str]
) -> None:
    assert runner.invoke(app, ["collection", "sync"]).exit_code == 0

    result = runner.invoke(app, ["search", *args])

    assert result.exit_code == 0, result.output
    params = dict(api.calls.last.request.url.params)
    assert params == {"type": "release", "format": "CD", "per_page": "100", "page": "1"} | expected
    header, first, second = result.output.splitlines()
    assert header.split()[:3] == ["#", "ID", "Label"]
    assert first.split()[:3] == ["1", "*", "200"]
    assert "The Cosmic Jokers" in first
    assert second.split()[:2] == ["2", "100"]
    for value in ("Warp Records", "WARP CD 30", "Aphex Twin", "1995", "UK", "Album"):
        assert value in second


def test_search_does_not_create_a_database(database: Path, api: respx.MockRouter) -> None:
    result = runner.invoke(app, ["search", "--catno", "X"])
    assert result.exit_code == 0, result.output
    assert "*" not in result.output
    assert not database.exists()


def test_search_with_no_results(database: Path, api: respx.MockRouter) -> None:
    api.get("/database/search").respond(json={"pagination": {"pages": 0}, "results": []})
    result = runner.invoke(app, ["search", "--catno", "X"])
    assert result.output == "No CD releases found.\n"


@pytest.mark.parametrize(
    "args", [[], ["--barcode", "1", "--catno", "X"], ["--barcode", "abc"], ["--catno", " "]]
)
def test_search_rejects_bad_arguments(database: Path, args: list[str]) -> None:
    with respx.mock:  # any request would fail the test
        result = runner.invoke(app, ["search", *args])
    assert result.exit_code == 2


@pytest.mark.parametrize("args", [["search", "--catno", "X"], ["collection", "sync"]])
def test_missing_token(database: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]) -> None:
    monkeypatch.delenv("DISCOGS_TOKEN")
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert "No Discogs token" in result.output
