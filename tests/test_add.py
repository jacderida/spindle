"""`spindle add` end to end. The drive, cdparanoia, flac, eject, the editor, Discogs and
AccurateRip are all fakes, and everything lives in a temporary directory.
"""

import json
import os
import shutil
import subprocess
from collections.abc import Iterator, Sequence
from contextlib import closing
from pathlib import Path

import discid
import httpx
import pytest
import respx
from conftest import SILENCE
from test_rip import FakeDrive
from typer.testing import CliRunner, Result

from spindle import accuraterip, cli, db, tools
from spindle.discogs import BASE_URL

RELEASE = 123
JPEG = b"\xff\xd8\xff\xe0 not really a picture"
COVER_URL = "https://i.discogs.com/cover.jpg"
COLLECTION_URL = f"{BASE_URL}/users/owner/collection/folders/1/releases/{RELEASE}"
COPIES_URL = f"{BASE_URL}/users/owner/collection/releases/{RELEASE}"
FIELDS_URL = f"{BASE_URL}/users/owner/collection/fields"
FIELD_URL = r"/instances/(?P<instance>\d+)/fields/(?P<field>\d+)$"
FIXTURES = Path(__file__).parent / "fixtures" / "discogs"
ENTER = ["", "", ""]  # through the three grading prompts, changing nothing
TARGET = "Label/[L 1] Artist - Title (2000)"


def release_json(*positions: str) -> dict:
    return {
        "id": RELEASE,
        "title": "Title",
        "artists": [{"name": "Artist"}],
        "labels": [{"name": "Label", "catno": "L 1"}],
        "year": 2000,
        "tracklist": [
            {"position": position, "type_": "track", "title": f"Song {position}"}
            for position in positions
        ],
        "images": [{"type": "primary", "uri": COVER_URL}],
    }


class World:
    """Everything outside spindle, recording what happens in the order it happens."""

    def __init__(self, root: Path) -> None:
        self.archive = root / "archive"
        self.staging = root / "staging"
        self.database = root / "spindle.db"
        self.drive = FakeDrive()
        self.events: list[str] = []
        self.answers: list[str] = []  # to prompts
        self.confirms: list[bool] = []  # to yes or no questions
        self.edit = lambda text: pytest.fail("the editor was opened")

    def run(self, args: Sequence[str | Path], **kwargs) -> subprocess.CompletedProcess[str]:
        command = [str(arg) for arg in args]
        done = subprocess.CompletedProcess(command, 0, "", "")
        if command[0] == "cdparanoia":
            self.events.append("query" if "-Q" in command else "rip")
            return self.drive.run(args, **kwargs)
        self.events.append(command[0])
        if command[0] == "flac":
            output, wav = Path(command[-2]), Path(command[-1])
            shutil.copyfile(SILENCE, output)
            os.utime(output, ns=(wav.stat().st_mtime_ns,) * 2)
        else:
            assert command[0] == "eject"
        return done

    def ask(self, prompt: str) -> str:
        self.events.append(f"ask: {prompt}")
        return self.answers.pop(0)

    def confirm(self, question: str) -> bool:
        self.events.append(f"confirm: {question}")
        return self.confirms.pop(0)

    def editor(self, path: Path) -> None:
        self.events.append("edit")
        path.write_text(self.edit(path.read_text()))

    def add(self, *args: str, code: int = 0) -> Result:
        result = CliRunner().invoke(cli.app, ["add", *(args or ("--id", str(RELEASE)))])
        assert result.exit_code == code, result.output
        return result

    def asked(self) -> list[str]:
        return [e for e in self.events if e.startswith(("ask", "confirm", "edit"))]

    def archived(self) -> list[str]:
        return sorted(
            p.relative_to(self.archive).as_posix() for p in self.archive.rglob("*") if p.is_file()
        )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    world = World(tmp_path)
    world.archive.mkdir()
    config = tmp_path / "config.toml"
    config.write_text(
        f'archive_dir = "{world.archive}"\nstaging_dir = "{world.staging}"\n'
        f'database = "{world.database}"\ndevice = "/dev/fake"\n'
    )
    monkeypatch.setenv("SPINDLE_CONFIG", str(config))
    monkeypatch.setenv("DISCOGS_TOKEN", "secret-token")
    monkeypatch.setattr(discid, "read", world.drive.read)
    monkeypatch.setattr(tools, "read_drive_toc", world.drive.read_drive_toc)
    monkeypatch.setattr(tools, "run", world.run)
    monkeypatch.setattr(tools, "edit_file", world.editor)
    monkeypatch.setattr(cli, "_ask", world.ask)
    monkeypatch.setattr(cli, "_confirm", world.confirm)
    return world


@pytest.fixture
def web() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE_URL}/releases/{RELEASE}").respond(json=release_json("1", "2", "3"))
        router.get(f"{BASE_URL}/oauth/identity").respond(json={"username": "owner"})
        router.post(COLLECTION_URL, name="collect").respond(201, json={})
        router.get(COPIES_URL, name="copies").respond(404)  # not in the collection
        router.get(FIELDS_URL).respond(
            json=json.loads((FIXTURES / "collection_fields.json").read_text())
        )
        router.post(url__regex=FIELD_URL, name="field").respond(204)
        router.get(COVER_URL, name="cover").respond(content=JPEG)
        router.get(url__startswith=accuraterip.BASE_URL, name="accuraterip").respond(404)
        yield router


def test_single_disc(world: World, web: respx.MockRouter) -> None:
    world.answers = ["a", *ENTER]
    world.confirms = [True]
    result = world.add()

    assert world.archived() == [
        f"{TARGET}/01 - Song 1.flac",
        f"{TARGET}/02 - Song 2.flac",
        f"{TARGET}/03 - Song 3.flac",
        f"{TARGET}/cover.jpg",
    ]
    assert "AccurateRip: unknown disc, two passes needed" in result.output
    # Every question comes before the first track is ripped. Only the table of contents is read
    # before them.
    first_rip = world.events.index("rip")
    questions = world.asked()
    assert len(questions) == 5
    assert questions == [e for e in world.events[:first_rip] if e != "query"]
    assert "Add it" in questions[1]
    assert "Media condition [-]" in questions[2]
    assert world.events[-1] == "eject"
    assert web["collect"].call_count == 1
    # Enter through every grade leaves the collection alone.
    assert web["field"].call_count == 0
    assert "Grades" not in result.output
    assert web["accuraterip"].call_count == 1
    assert list(world.staging.iterdir()) == []
    with closing(db.connect(world.database)) as connection:
        row = db.get_release_by_discogs_id(connection, RELEASE)
    assert (row.path, row.origin, row.state) == (TARGET, "cd", "present")

    world.events.clear()
    assert "present" in world.add(code=1).output
    assert world.events == []


def test_track_count_mismatch_is_edited_before_ripping(world: World, web: respx.MockRouter) -> None:
    web.get(f"{BASE_URL}/releases/{RELEASE}").respond(json=release_json("1", "2", "3", "4"))
    row = '\n[[disc.track]]\nnumber = 4\nartist = "Artist"\ntitle = "Song 4"\n'
    world.edit = lambda text: text.replace(row, "")
    world.answers = ["a"]
    world.confirms = [False]
    result = world.add()
    assert "Disc 1 has 3 audio tracks" in result.output
    assert world.events.index("edit") < world.events.index("rip")
    assert len(world.archived()) == 4
    assert web["collect"].call_count == 0


def test_two_discs(world: World, web: respx.MockRouter) -> None:
    web.get(f"{BASE_URL}/releases/{RELEASE}").respond(json=release_json("1-1", "1-2", "2-1", "2-2"))
    world.drive.tracks = 2
    world.answers = ["a", *ENTER]
    world.confirms = [True]
    first = world.add()
    assert f"spindle add --id {RELEASE} --disc 2" in first.output
    assert world.events[-1] == "eject"
    assert "flac" not in world.events
    assert world.archived() == []
    # AccurateRip does not know the disc, so each rip is followed by a line of fact and no more.
    assert "Not confirmed by AccurateRip:" not in first.output
    assert (
        "AccurateRip does not know this disc; all 2 tracks were self-verified by two passes."
        in first.output
    )

    world.events.clear()
    second = world.add("--id", str(RELEASE), "--disc", "2")
    assert "Using the accepted review" in second.output
    assert world.asked() == []
    # Last of all, after the import, every disc of the release: neither disc was known to
    # AccurateRip, so each gives its own line and nothing is warned about.
    assert "Not confirmed by AccurateRip:" not in second.output
    assert second.output.index("Imported to") < second.output.rindex("AccurateRip does not know")
    assert second.output.splitlines()[-2:] == [
        "AccurateRip does not know CD1; all 2 tracks were self-verified by two passes.",
        "AccurateRip does not know CD2; all 2 tracks were self-verified by two passes.",
    ]
    assert [name for name in world.archived() if "CD2" in name] == [
        f"{TARGET}/CD2/01 - Song 2-1.flac",
        f"{TARGET}/CD2/02 - Song 2-2.flac",
    ]
    assert web["collect"].call_count == 1  # the answer given with disc 1
    assert web["field"].call_count == 0  # Enter through every grade


def test_resume_after_a_failure_in_tag(world: World, web: respx.MockRouter) -> None:
    web["cover"].side_effect = [httpx.Response(404), httpx.Response(200, content=JPEG)]
    world.answers = ["a", *ENTER]
    world.confirms = [True]
    failed = world.add(code=1)
    assert f"spindle add --id {RELEASE} --resume" in failed.output
    assert (world.staging / str(RELEASE) / "CD1" / "01.wav").is_file()
    assert world.archived() == []

    again = world.add(code=1)
    assert "already ripped" in again.output

    world.events.clear()
    world.add("--id", str(RELEASE), "--resume")
    assert "rip" not in world.events
    assert world.asked() == []
    assert len(world.archived()) == 4
    assert web["collect"].call_count == 1

    assert "already imported" in world.add("--id", str(RELEASE), "--resume").output


def test_resume_without_a_review_runs_it(world: World, web: respx.MockRouter) -> None:
    rip = CliRunner().invoke(cli.app, ["rip", str(RELEASE)])
    assert rip.exit_code == 0, rip.output
    world.events.clear()
    world.answers = ["a"]
    world.confirms = [False]
    world.add("--id", str(RELEASE), "--resume")
    assert len(world.asked()) == 2
    assert world.events.index("flac") > world.events.index(world.asked()[-1])
    assert len(world.archived()) == 4


def test_resume_finishes_an_interrupted_import(
    world: World, web: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = db.upsert_release

    def fail_when_recording(connection, row):
        if row.path is not None:
            raise OSError("database went away")
        return record(connection, row)

    monkeypatch.setattr(db, "upsert_release", fail_when_recording)
    world.answers = ["a"]
    world.confirms = [False]
    world.add(code=1)
    monkeypatch.setattr(db, "upsert_release", record)
    world.events.clear()
    world.add("--id", str(RELEASE), "--resume")
    assert world.events == ["eject"]
    assert len(world.archived()) == 4


def test_quitting_the_review_rips_nothing(world: World, web: respx.MockRouter) -> None:
    world.answers = ["q"]
    result = world.add(code=1)
    assert f"spindle add --id {RELEASE} --disc 1" in result.output
    assert "rip" not in world.events


def test_other_pressing_can_be_declined(world: World, web: respx.MockRouter) -> None:
    web.get(f"{BASE_URL}/releases/{RELEASE}").respond(
        json=release_json("1", "2", "3") | {"master_id": 50}
    )
    web.get(f"{BASE_URL}/masters/50").respond(json={"year": 1999})
    (world.archive / "Label" / "other").mkdir(parents=True)
    with closing(db.connect(world.database)) as connection:
        db.upsert_release(connection, db.ReleaseRow(discogs_id=9, master_id=50, path="Label/other"))
    world.confirms = [False]
    result = world.add(code=1)
    assert "other-pressing" in result.output
    assert world.events == ["confirm: Continue anyway?"]


def test_a_differently_named_placeholder_is_renamed_and_filled(
    world: World, web: respx.MockRouter
) -> None:
    placeholder = world.archive / "Label" / "old name"
    placeholder.mkdir(parents=True)
    with closing(db.connect(world.database)) as connection:
        db.upsert_release(
            connection,
            db.ReleaseRow(discogs_id=RELEASE, path="Label/old name", state=db.State.PLACEHOLDER),
        )
    world.answers = ["a"]
    world.confirms = [False]
    result = world.add()
    assert "placeholder found, filling it" in result.output
    # What is said before the rip and what the import then does agree.
    assert "named differently: it will be renamed to" in result.output
    assert f"Renaming the placeholder {placeholder}" in result.output
    assert not placeholder.exists()
    assert world.archived() == [
        f"{TARGET}/01 - Song 1.flac",
        f"{TARGET}/02 - Song 2.flac",
        f"{TARGET}/03 - Song 3.flac",
        f"{TARGET}/cover.jpg",
    ]
    with closing(db.connect(world.database)) as connection:
        row = db.get_release_by_discogs_id(connection, RELEASE)
    assert (row.path, row.state) == (TARGET, "present")


@pytest.mark.parametrize("option", [["--barcode", "5 021603 000303"], ["--catno", "L 1"]])
def test_search_result_must_be_chosen(
    world: World, web: respx.MockRouter, option: list[str]
) -> None:
    web.get(f"{BASE_URL}/database/search").respond(
        json={"results": [{"id": RELEASE, "title": "Artist - Title"}], "pagination": {"pages": 1}}
    )
    world.answers = ["", "2", "1", "a"]
    world.confirms = [False]
    world.add(*option)
    assert len([e for e in world.events if "Release number" in e]) == 3
    assert len(world.archived()) == 4


def test_the_answers_are_kept_in_staging(world: World, web: respx.MockRouter) -> None:
    web.get(f"{BASE_URL}/releases/{RELEASE}").respond(json=release_json("1-1", "1-2", "2-1", "2-2"))
    world.drive.tracks = 2
    world.answers = ["a", "vg+", "", ""]
    world.confirms = [True]
    world.add()
    stored = world.staging / str(RELEASE) / "add.json"
    # Each question's answer is stored without losing the other's. Not yet owned, the copy to
    # grade is the one the import adds.
    assert json.loads(stored.read_text()) == {
        "add_to_collection": True,
        "grades": {"instance_id": None, "changes": {"media_condition": "Very Good Plus (VG+)"}},
    }


def test_enter_through_the_grades_stores_no_changes(world: World, web: respx.MockRouter) -> None:
    web.get(f"{BASE_URL}/releases/{RELEASE}").respond(json=release_json("1-1", "1-2", "2-1", "2-2"))
    world.drive.tracks = 2
    world.answers = ["a", *ENTER]
    world.confirms = [True]
    world.add()
    stored = world.staging / str(RELEASE) / "add.json"
    assert json.loads(stored.read_text()) == {
        "add_to_collection": True,
        "grades": {"instance_id": None, "changes": {}},
    }


def copy_item(instance_id: int, folder_id: int, **notes: str) -> dict:
    """One copy of the release as Discogs lists it. `notes` maps a field ID, as `f1`, to a value."""
    return {
        "id": RELEASE,
        "instance_id": instance_id,
        "folder_id": folder_id,
        "notes": [{"field_id": int(key[1:]), "value": value} for key, value in notes.items()],
    }


def copies(*items: dict) -> httpx.Response:
    return httpx.Response(
        200, json={"pagination": {"page": 1, "pages": 1}, "releases": list(items)}
    )


def cache_as_owned(world: World) -> None:
    with closing(db.connect(world.database)) as connection:
        db.upsert_collection_item(connection, db.CollectionRow(discogs_id=RELEASE))


def written(web: respx.MockRouter) -> list[tuple[str, str, str]]:
    """Each field written: the instance, the field and the value."""
    return [
        (*call.request.url.path.split("/")[-3::2], json.loads(call.request.content)["value"])
        for call in web["field"].calls
    ]


def test_one_copy_of_a_set_is_graded_from_its_values(world: World, web: respx.MockRouter) -> None:
    web.get(f"{BASE_URL}/releases/{RELEASE}").respond(json=release_json("1-1", "1-2", "2-1", "2-2"))
    web["copies"].side_effect = None
    web["copies"].return_value = copies(copy_item(7, 3, f1="Good (G)", f3="Cracked case"))
    cache_as_owned(world)
    world.drive.tracks = 2
    world.answers = ["a", "vg+", "nm", ""]
    world.add()
    assert any("Media condition [G]" in question for question in world.asked())
    assert world.events.index("ask: Notes [Cracked case] (Enter keeps, - clears)") < (
        world.events.index("rip")
    )
    stored = world.staging / str(RELEASE) / "add.json"
    assert json.loads(stored.read_text()) == {
        "grades": {
            "instance_id": 7,
            "changes": {
                "media_condition": "Very Good Plus (VG+)",
                "sleeve_condition": "Near Mint (NM or M-)",
            },
        }
    }
    assert web["field"].call_count == 0  # not until the import

    # Disc 2 does not ask again, and its import writes what disc 1 was given.
    world.events.clear()
    second = world.add("--id", str(RELEASE), "--disc", "2")
    assert world.asked() == []
    assert written(web) == [
        ("7", "1", "Very Good Plus (VG+)"),
        ("7", "2", "Near Mint (NM or M-)"),
    ]
    assert "Grades saved to your Discogs collection." in second.output


def test_one_of_two_copies_is_picked(world: World, web: respx.MockRouter) -> None:
    web["copies"].return_value = copies(copy_item(7, 3), copy_item(8, 5, f2="Generic"))
    cache_as_owned(world)
    world.answers = ["a", "2", "g", "", ""]
    result = world.add()
    assert "You have more than one copy of this release:" in result.output
    assert "ask: Copy [1-2]" in world.asked()
    assert any("Sleeve condition [Generic]" in question for question in world.asked())
    assert written(web) == [("8", "1", "Good (G)")]


def test_the_new_copy_is_graded_once_it_is_added(world: World, web: respx.MockRouter) -> None:
    web["collect"].respond(201, json={"instance_id": 555})
    # Not owned when `add` asks; one copy, the new one, by the time the grades are written.
    web["copies"].side_effect = [httpx.Response(404), copies(copy_item(555, 1))]
    world.answers = ["a", "nm", "", "Small scratch"]
    world.confirms = [True]
    result = world.add()
    assert "Grading the new copy, which the import adds to your Discogs collection." in (
        result.output
    )
    assert web["collect"].call_count == 1
    assert written(web) == [("555", "1", "Near Mint (NM or M-)"), ("555", "3", "Small scratch")]
    assert result.output.index("Added to your Discogs collection.") < result.output.index(
        "Grades saved to your Discogs collection."
    )


def test_not_wanted_in_the_collection_is_not_graded(world: World, web: respx.MockRouter) -> None:
    world.answers = ["a"]
    world.confirms = [False]
    result = world.add()
    assert "Not in your Discogs collection, so it cannot be graded." in result.output
    assert len(world.asked()) == 2
    assert web["field"].call_count == 0
    assert len(world.archived()) == 4


def test_a_collection_read_failure_does_not_stop_the_rip(
    world: World, web: respx.MockRouter
) -> None:
    web["copies"].respond(403)
    world.answers = ["a"]
    world.confirms = [True]
    result = world.add()
    assert (
        "Warning: could not read your Discogs collection, so it is not graded now. "
        f"Grade it later with: spindle grade {RELEASE}"
    ) in result.output
    assert len(world.asked()) == 2
    assert "rip" in world.events
    assert len(world.archived()) == 4
    assert web["field"].call_count == 0


def test_resume_offers_the_grades_when_none_are_stored(world: World, web: respx.MockRouter) -> None:
    rip = CliRunner().invoke(cli.app, ["rip", str(RELEASE)])
    assert rip.exit_code == 0, rip.output
    web["copies"].return_value = copies(copy_item(7, 3))
    cache_as_owned(world)
    world.events.clear()
    world.answers = ["a", "vg", "", ""]
    world.add("--id", str(RELEASE), "--resume")
    assert world.events.index("flac") > world.events.index(world.asked()[-1])
    assert written(web) == [("7", "1", "Very Good (VG)")]


def test_grades_survive_an_interrupted_import(
    world: World, web: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = db.upsert_release

    def fail_when_recording(connection, row):
        if row.path is not None:
            raise OSError("database went away")
        return record(connection, row)

    web["copies"].return_value = copies(copy_item(7, 3))
    cache_as_owned(world)
    monkeypatch.setattr(db, "upsert_release", fail_when_recording)
    world.answers = ["a", "vg", "", ""]
    world.add(code=1)
    assert web["field"].call_count == 0
    monkeypatch.setattr(db, "upsert_release", record)
    world.events.clear()
    result = world.add("--id", str(RELEASE), "--resume")
    assert world.asked() == []
    assert written(web) == [("7", "1", "Very Good (VG)")]
    assert "Grades saved to your Discogs collection." in result.output


@pytest.mark.parametrize("args", [[], ["--id", "1", "--catno", "L 1"]])
def test_exactly_one_identifier(args: list[str]) -> None:
    result = CliRunner().invoke(cli.app, ["add", *args])
    assert result.exit_code == 2
    assert "exactly one" in result.output


@pytest.mark.parametrize(
    ("first_read", "confirms"),
    [(httpx.Response(403), [True]), (httpx.Response(404), [False])],
    ids=["unreadable", "not-wanted"],
)
def test_grades_from_a_run_that_ripped_nothing_are_not_applied(
    world: World, web: respx.MockRouter, first_read: httpx.Response, confirms: list[bool]
) -> None:
    # A run that asked for grades and then ripped nothing left them behind. This run cannot grade:
    # the collection is unreadable, or the release is not owned and not wanted in it.
    stale = {"grades": {"instance_id": 7, "changes": {"media_condition": "Poor (P)"}}}
    staging = world.staging / str(RELEASE)
    staging.mkdir(parents=True)
    (staging / "add.json").write_text(json.dumps(stale))
    # By the import, copy 7 can be read, so stale grades would be written to it.
    web["copies"].side_effect = [first_read, copies(copy_item(7, 3))]
    world.answers = ["a"]
    world.confirms = confirms
    result = world.add()
    assert len(world.archived()) == 4
    assert web["field"].call_count == 0
    assert "Grades" not in result.output


class Interrupted(BaseException):
    """The process stopping, as Ctrl-C or a power cut would stop it."""


def test_resume_writes_grades_an_interrupted_import_kept(
    world: World, web: respx.MockRouter
) -> None:
    web["copies"].return_value = copies(copy_item(7, 3))
    cache_as_owned(world)
    # Stopped in the grade write, after the release is recorded and staging is deleted.
    responses = iter([None, httpx.Response(204)])

    def stop_once(request: httpx.Request, **matched: str) -> httpx.Response:
        if (response := next(responses)) is None:
            raise Interrupted
        return response

    web["field"].side_effect = stop_once
    world.answers = ["a", "vg", "", ""]
    with pytest.raises(Interrupted):
        CliRunner().invoke(cli.app, ["add", "--id", str(RELEASE)])
    assert not (world.staging / str(RELEASE)).exists()

    world.events.clear()
    result = world.add("--id", str(RELEASE), "--resume")
    assert world.asked() == []
    assert written(web) == [("7", "1", "Very Good (VG)")]
    assert "Grades saved to your Discogs collection." in result.output
    assert "Nothing to do" not in result.output
    # And the steps the interrupted run never reached.
    assert world.events[-1] == "eject"
    assert result.output.splitlines()[-1] == (
        "AccurateRip does not know CD1; all 3 tracks were self-verified by two passes."
    )
    assert "Nothing to do: already imported" in world.add("--id", str(RELEASE), "--resume").output


def test_resume_makes_an_add_an_interrupted_import_owed(
    world: World, web: respx.MockRouter
) -> None:
    # Not owned: no copies when `add` asks, none when the resume checks, then the new one.
    web["copies"].side_effect = [
        httpx.Response(404),
        httpx.Response(404),
        copies(copy_item(555, 1)),
    ]
    # Stopped in the add, after the release is recorded and staging is deleted.
    responses = iter([None, httpx.Response(201, json={"instance_id": 555})])

    def stop_once(request: httpx.Request) -> httpx.Response:
        if (response := next(responses)) is None:
            raise Interrupted
        return response

    web["collect"].side_effect = stop_once
    world.answers = ["a", "nm", "", ""]
    world.confirms = [True]
    with pytest.raises(Interrupted):
        CliRunner().invoke(cli.app, ["add", "--id", str(RELEASE)])
    assert not (world.staging / str(RELEASE)).exists()

    world.events.clear()
    result = world.add("--id", str(RELEASE), "--resume")
    assert world.asked() == []
    assert "Added to your Discogs collection." in result.output
    assert written(web) == [("555", "1", "Near Mint (NM or M-)")]
    assert "Grades saved to your Discogs collection." in result.output
    assert world.events[-1] == "eject"
    assert "Nothing to do: already imported" in world.add("--id", str(RELEASE), "--resume").output
