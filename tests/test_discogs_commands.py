"""`search`, `collection sync` and `grade` from the command line, against a mocked API."""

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
FIELDS_PATH = "/users/someone/collection/fields"
COPIES_PATH = "/users/someone/collection/releases/42"
FIELD_PATH = (
    "/users/someone/collection/folders/{folder}/releases/42/instances/{instance}/fields/{field}"
)

runner = CliRunner()


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "spindle.db"
    config = tmp_path / "config.toml"
    # Every path is in the temporary directory, since `status` reads the archive and staging.
    config.write_text(
        f'database = "{path}"\narchive_dir = "{tmp_path / "archive"}"\n'
        f'staging_dir = "{tmp_path / "staging"}"\ndevice = "{tmp_path / "no-drive"}"\n'
    )
    monkeypatch.setenv("SPINDLE_CONFIG", str(config))
    monkeypatch.setenv("DISCOGS_TOKEN", "secret-token")
    return path


@pytest.fixture
def api() -> Iterator[respx.MockRouter]:
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/database/search").respond(json=fixture("search"))
        router.get("/oauth/identity").respond(json={"username": "someone"})
        router.get(COLLECTION_PATH).respond(json=fixture("collection"))
        router.get(FIELDS_PATH, name="fields").respond(json=fixture("collection_fields"))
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


def copies(database: Path) -> list[db.CollectionInstanceRow]:
    with closing(db.connect(database)) as connection:
        return db.list_collection_instances(connection)


def test_sync(database: Path, api: respx.MockRouter) -> None:
    with closing(db.connect(database)) as connection:
        db.upsert_collection_item(connection, db.CollectionRow(discogs_id=999))
        db.upsert_collection_instance(
            connection, db.CollectionInstanceRow(instance_id=9990, discogs_id=999, folder_id=1)
        )

    result = runner.invoke(app, ["collection", "sync"])

    assert result.exit_code == 0, result.output
    assert "stored: 2\nCDs: 1\ncopies: 3\n" in result.output
    assert api["fields"].call_count == 1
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
    # Release 200 is owned twice, and the vinyl has no grades at all.
    graded, other, ungraded = copies(database)
    assert graded == db.CollectionInstanceRow(
        instance_id=2000,
        discogs_id=200,
        folder_id=1,
        media_condition="Very Good Plus (VG+)",
        sleeve_condition="Near Mint (NM or M-)",
        notes="Small scratch on track 3",
        synced_at=graded.synced_at,
    )
    assert (other.instance_id, other.discogs_id, other.folder_id) == (2001, 200, 5)
    assert (other.media_condition, other.sleeve_condition, other.notes) == ("Mint (M)", None, None)
    assert (ungraded.instance_id, ungraded.discogs_id) == (3000, 300)
    assert (ungraded.media_condition, ungraded.sleeve_condition, ungraded.notes) == (None,) * 3


def test_sync_fails_clearly_without_the_grade_fields(database: Path, api: respx.MockRouter) -> None:
    with closing(db.connect(database)) as connection:
        db.upsert_collection_item(connection, db.CollectionRow(discogs_id=999))
    fields = fixture("collection_fields")["fields"]
    api["fields"].respond(json={"fields": [f for f in fields if f["name"] != "Media Condition"]})

    result = runner.invoke(app, ["collection", "sync"])

    assert result.exit_code == 1
    assert "Your Discogs collection has no field named `Media Condition`." in result.output
    assert [row.discogs_id for row in stored(database)] == [999]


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
    assert copies(database) == []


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


@pytest.mark.parametrize(
    "args", [["search", "--catno", "X"], ["collection", "sync"], ["grade", "42"]]
)
def test_missing_token(database: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]) -> None:
    monkeypatch.delenv("DISCOGS_TOKEN")
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert "No Discogs token" in result.output


def copy_item(instance_id: int, folder_id: int, **notes: str) -> dict:
    """One copy of release 42 as Discogs lists it. `notes` maps a field ID, as `f1`, to a value."""
    return {
        "id": 42,
        "instance_id": instance_id,
        "folder_id": folder_id,
        "notes": [{"field_id": int(key[1:]), "value": value} for key, value in notes.items()],
        "basic_information": {"id": 42, "title": "Graded", "formats": [{"name": "Vinyl"}]},
    }


def owned(api: respx.MockRouter, *items: dict) -> None:
    api.get(COPIES_PATH).respond(
        json={"pagination": {"page": 1, "pages": 1}, "releases": list(items)}
    )


def field_route(api: respx.MockRouter, folder: int, instance: int, field: int) -> respx.Route:
    path = FIELD_PATH.format(folder=folder, instance=instance, field=field)
    return api.post(path).respond(204)


def posted(route: respx.Route) -> list[dict]:
    return [json.loads(call.request.content) for call in route.calls]


@pytest.mark.parametrize(
    "response", [{"status_code": 404}, {"json": {"releases": [], "pagination": {"pages": 0}}}]
)
def test_grade_a_release_not_owned(database: Path, api: respx.MockRouter, response: dict) -> None:
    api.get(COPIES_PATH).respond(**response)

    result = runner.invoke(app, ["grade", "42"])

    assert result.exit_code == 1
    assert "Release 42 is not in your Discogs collection." in result.output
    assert api["fields"].call_count == 0


def test_grade_one_copy(database: Path, api: respx.MockRouter) -> None:
    owned(api, copy_item(7, 3, f1="Good (G)", f2="Very Good (VG)", f3="Cracked case"))
    routes = {field: field_route(api, 3, 7, field) for field in (1, 2, 3)}

    result = runner.invoke(app, ["grade", "42"], input="vg+\n\n\n")

    assert result.exit_code == 0, result.output
    assert "Media condition [G] (" in result.output
    assert "Sleeve condition [VG] (" in result.output
    assert "Notes [Cracked case] (" in result.output
    assert result.output.endswith("Saved.\n")
    # Only the media grade changed, so only it is written.
    assert posted(routes[1]) == [{"value": "Very Good Plus (VG+)"}]
    assert routes[2].call_count == routes[3].call_count == 0
    (cached,) = copies(database)
    assert (cached.instance_id, cached.discogs_id, cached.folder_id) == (7, 42, 3)
    assert (cached.media_condition, cached.sleeve_condition, cached.notes) == (
        "Very Good Plus (VG+)",
        "Very Good (VG)",
        "Cracked case",
    )
    assert cached.synced_at


def test_grade_clears_a_field(database: Path, api: respx.MockRouter) -> None:
    owned(api, copy_item(7, 3, f1="Good (G)", f3="Cracked case"))
    routes = {field: field_route(api, 3, 7, field) for field in (1, 2, 3)}

    result = runner.invoke(app, ["grade", "42"], input="\nno cover\n-\n")

    assert result.exit_code == 0, result.output
    assert routes[1].call_count == 0
    assert posted(routes[2]) == [{"value": "No Cover"}]
    assert posted(routes[3]) == [{"value": ""}]
    (cached,) = copies(database)
    assert (cached.media_condition, cached.sleeve_condition, cached.notes) == (
        "Good (G)",
        "No Cover",
        None,
    )


def test_grade_one_of_two_copies(database: Path, api: respx.MockRouter) -> None:
    owned(api, copy_item(7, 3, f1="Mint (M)"), copy_item(8, 5, f2="Generic"))
    first = field_route(api, 3, 7, 1)
    second = field_route(api, 5, 8, 1)

    result = runner.invoke(app, ["grade", "42"], input="2\nnm\n\n\n")

    assert result.exit_code == 0, result.output
    assert "  1  folder 3  media: M, sleeve: -\n" in result.output
    assert "  2  folder 5  media: -, sleeve: Generic\n" in result.output
    assert "Sleeve condition [Generic]" in result.output
    assert first.call_count == 0
    assert posted(second) == [{"value": "Near Mint (NM or M-)"}]
    # The other copy is cached as Discogs gave it, so the cache holds both or neither.
    other, graded = copies(database)
    assert (other.instance_id, other.media_condition, other.sleeve_condition) == (
        7,
        "Mint (M)",
        None,
    )
    assert (graded.instance_id, graded.media_condition, graded.sleeve_condition) == (
        8,
        "Near Mint (NM or M-)",
        "Generic",
    )


def test_grading_one_copy_before_a_sync_leaves_the_other_ungraded(
    database: Path, api: respx.MockRouter
) -> None:
    """A database migrated but not synced, holding a release owned twice."""
    with closing(db.connect(database)) as connection:
        db.upsert_collection_item(
            connection, db.CollectionRow(discogs_id=42, artist="A", title="T", formats="Vinyl")
        )
    owned(api, copy_item(7, 3), copy_item(8, 5, f1="Poor (P)"))
    field_route(api, 3, 7, 1)
    field_route(api, 3, 7, 2)

    result = runner.invoke(app, ["grade", "42"], input="1\nvg\nvg\n\n")
    assert result.exit_code == 0, result.output

    result = runner.invoke(app, ["status", "--ungraded"])
    assert result.exit_code == 0, result.output
    assert (
        "Collection items without a grade: 1 (Vinyl: 1)\n  42  [none] A - T  media: P, sleeve: -\n"
    ) in result.output


def test_grade_with_nothing_changed(database: Path, api: respx.MockRouter) -> None:
    owned(api, copy_item(7, 3, f1="Mint (M)"))
    route = field_route(api, 3, 7, 1)

    result = runner.invoke(app, ["grade", "42"], input="m\n\n\n")

    assert result.exit_code == 0, result.output
    assert result.output.endswith("Nothing changed.\n")
    assert route.call_count == 0
    assert copies(database) == []


def test_grade_reports_a_failed_write(database: Path, api: respx.MockRouter) -> None:
    owned(api, copy_item(7, 3))
    api.post(FIELD_PATH.format(folder=3, instance=7, field=1)).respond(500)

    result = runner.invoke(app, ["grade", "42"], input="vg\n\n\n")

    assert result.exit_code == 1
    assert "Discogs returned 500" in result.output
    assert copies(database) == []
