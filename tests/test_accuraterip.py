"""AccurateRip disc IDs, response parsing, checksums and lookup. No test calls the live service."""

import random
import struct
import wave
from pathlib import Path

import discid
import httpx
import pytest
import respx

from spindle import __version__
from spindle.accuraterip import (
    BASE_URL,
    AccurateRipVerifier,
    DiscIds,
    ResponseError,
    checksums,
    disc_ids,
    full_tracks,
    parse_response,
)
from spindle.toc import Toc, TocTrack
from spindle.verify import DiscLookup, LookupResult, Pressing

FIXTURES = Path(__file__).parent / "fixtures" / "accuraterip"
MASK = 0xFFFFFFFF


def make_toc(
    lengths: list[int], pregap: int = 0, data: int = 0, *, drive: bool = True
) -> tuple[Toc, int]:
    """A Toc as `read_toc` builds it from audio track lengths in frames.

    With `data`, the disc is an enhanced CD with a data track of that length after the audio, in
    a second session that starts 11400 frames after the audio ends. libdiscid's view then leaves
    the data track out, and the drive's view includes it. Returns the Toc and libdiscid's lead-out.
    """
    offsets = [150 + pregap]
    for length in lengths[:-1]:
        offsets.append(offsets[-1] + length)
    audio_end = offsets[-1] + lengths[-1]
    drive_offsets = list(offsets)
    drive_leadout = audio_end
    if data:
        drive_offsets.append(audio_end + 11400)
        drive_leadout = drive_offsets[-1] + data
    tracks = tuple(
        TocTrack(number=n, offset=offset, sectors=length)
        for n, (offset, length) in enumerate(zip(offsets, lengths, strict=True), start=1)
    )
    toc = Toc(
        first_track=1,
        last_track=len(tracks),
        leadout=audio_end,
        freedb_id="",
        tracks=tracks,
        drive_offsets=tuple(drive_offsets) if drive else None,
        drive_leadout=drive_leadout if drive else None,
        drive_error=None if drive else "No such device",
    )
    return toc, audio_end


def accuraterip_id(ids: DiscIds) -> str:
    """In the form ARver prints: count, id1, id2, freedb."""
    return f"{ids.audio_tracks:03d}-{ids.id1:08x}-{ids.id2:08x}-{ids.freedb:08x}"


# Disc IDs


# From ARver's tests/discinfo_test.py, `test_from_track_lengths` (github.com/arcctgx/ARver):
# audio track lengths in frames, the pregap before track 1, the length of an enhanced CD's data
# track, the MusicBrainz disc ID and the AccurateRip ID.
ARVER_DISCS = [
    (
        [75258, 54815, 205880],
        0,
        0,
        "dUmct3Sk4dAt1a98qUKYKC0ZjYU-",
        "003-00084264-001cc184-19117f03",
    ),
    ([279037], 0, 0, "8yz4363CdyKqNa45C30lZWon5jE-", "001-000441fd-000883fb-020e8801"),
    (
        [107450, 71470, 105737, 71600],
        33,
        0,
        "Grk0WAJTlMgchS.Qilu8OSGvxGg-",
        "004-000e26d9-00380804-3e128e04",
    ),
    ([143963], 32, 0, "0VQH.wupXuvBanCl73_bqdIK7zQ-", "001-0002329b-00046516-02077f01"),
    (
        [12617, 27720, 22738, 30185, 24705, 33750, 32475, 30920, 32195, 22880],
        0,
        52066,
        "9AQWqQ0eCCwktwPPrIUIYkUw2Uo-",
        "010-00164419-00b9f6e2-9e11600b",
    ),
    ([90778], 0, 164721, "ZvhSySPNhWlmkC1x3pEYDnMyoho-", "001-00041293-00082527-100de602"),
    (
        [14765, 14932, 12508, 525, 20937, 6025, 19753, 35570]
        + [17777, 15258, 23515, 18512, 26168, 13440],
        12375,
        0,
        "DXMhnAITXIb0ieYp7OECBgjr1gs-",
        "014-001ba337-01281b14-cf0c7b0e",
    ),
]


@pytest.mark.parametrize(("lengths", "pregap", "data", "musicbrainz", "expected"), ARVER_DISCS)
def test_disc_ids_match_arver(lengths, pregap, data, musicbrainz, expected) -> None:
    toc, leadout = make_toc(lengths, pregap, data)

    # libdiscid, given its own view of the disc, agrees with ARver: so the view is the real one.
    offsets = [track.offset for track in toc.tracks]
    assert discid.put(1, len(offsets), leadout, offsets).id == musicbrainz
    assert accuraterip_id(disc_ids(*full_tracks(toc))) == expected


def test_disc_ids_match_whipper_enhanced_cd() -> None:
    # whipper's whipper/test/test_image_table.py, LadyhawkeTestCase: Ladyhawke - Ladyhawke, 12
    # audio tracks and a data track. whipper's comment says the URL was checked against EAC's.
    starts = [0, 15537, 31691, 50866, 66466, 81202, 99409, 115920, 133093, 149847, 161560, 177682]
    data_start, real_leadout = 207106, 210385
    tracks = tuple(
        TocTrack(number=n, offset=start + 150, sectors=0) for n, start in enumerate(starts, start=1)
    )
    toc = Toc(
        first_track=1,
        last_track=12,
        leadout=data_start + 150 - 11400,  # where libdiscid puts it
        freedb_id="",
        tracks=tracks,
        drive_offsets=tuple(t.offset for t in tracks) + (data_start + 150,),
        drive_leadout=real_leadout + 150,
    )

    ids = disc_ids(*full_tracks(toc))

    assert ids.path == "a/5/d/dBAR-012-0013bd5a-00b8d489-c60af50d.bin"


def test_libdiscid_lead_out_alone_gives_wrong_ids() -> None:
    # Why the drive's own table of contents is needed: libdiscid's view of the same disc.
    toc, _ = make_toc(
        [12617, 27720, 22738, 30185, 24705, 33750, 32475, 30920, 32195, 22880], 0, 52066
    )
    libdiscid_only = Toc(
        first_track=1,
        last_track=toc.last_track,
        leadout=toc.leadout,
        freedb_id="",
        tracks=toc.tracks,
        drive_offsets=tuple(t.offset for t in toc.tracks),
        drive_leadout=toc.leadout,
    )
    assert accuraterip_id(disc_ids(*full_tracks(libdiscid_only))) != (
        "010-00164419-00b9f6e2-9e11600b"
    )


def test_data_track_first_is_left_out_of_the_ids() -> None:
    # Self-derived: a mixed-mode disc, data first. Only audio counts towards the IDs, with the track
    # numbers as on the disc (whipper), but the freedb ID counts every track.
    tracks = (
        TocTrack(number=1, offset=150, sectors=1000, audio=False),
        TocTrack(number=2, offset=1150, sectors=2000),
        TocTrack(number=3, offset=3150, sectors=3000),
    )
    toc = Toc(
        first_track=1,
        last_track=3,
        leadout=6150,
        freedb_id="",
        tracks=tracks,
        drive_offsets=(150, 1150, 3150),
        drive_leadout=6150,
    )
    ids = disc_ids(*full_tracks(toc))
    assert ids.audio_tracks == 2
    assert ids.id1 == 1000 + 3000 + 6000
    assert ids.id2 == 1000 * 2 + 3000 * 3 + 6000 * 3
    assert ids.freedb & 0xFF == 3


@pytest.mark.parametrize(
    "change",
    [
        {"drive_offsets": None, "drive_leadout": None},
        {"drive_offsets": (150, 1151)},  # a start differs
        {"drive_leadout": 6151},  # no data track, yet the lead-outs differ
        {"drive_offsets": (150, 1150, 9999)},  # an extra track not where libdiscid puts the gap
    ],
)
def test_disagreeing_tables_of_contents_give_a_failed_lookup(change) -> None:
    toc, _ = make_toc([1000, 5000])
    toc = Toc(**{**toc.__dict__, **change})

    with respx.mock:  # any request would fail the test
        lookup = AccurateRipVerifier().lookup(toc)

    assert lookup.result is LookupResult.FAILED
    assert lookup.warning.startswith("cannot identify the disc to AccurateRip")


# Responses


def test_parse_one_entry() -> None:
    data = (FIXTURES / "dBAR-003-00084264-001cc184-19117f03-one.bin").read_bytes()
    ids = DiscIds(audio_tracks=3, id1=0x00084264, id2=0x001CC184, freedb=0x19117F03)

    assert parse_response(data, ids) == [
        Pressing(checksums=(0x284FC705, 0x9CC1F32E, 0xDEADBEEF), confidences=(14, 13, 12)),
    ]


def test_parse_two_entries() -> None:
    data = (FIXTURES / "dBAR-003-00084264-001cc184-19117f03-two.bin").read_bytes()
    ids = DiscIds(audio_tracks=3, id1=0x00084264, id2=0x001CC184, freedb=0x19117F03)

    pressings = parse_response(data, ids)

    assert [p.checksums for p in pressings] == [
        (0x284FC705, 0x9CC1F32E, 0xDEADBEEF),
        (0xDC77F9AB, 0xDD97D2C3, 0x0BADF00D),
    ]
    assert [p.confidences for p in pressings] == [(14, 13, 12), (3, 0, 2)]


def test_fixtures_have_the_documented_layout() -> None:
    # Each entry: count, id1, id2, freedb; then per track confidence, checksum, frame 450 checksum.
    header = struct.pack("<BLLL", 3, 0x00084264, 0x001CC184, 0x19117F03)
    first = struct.pack("<BLL", 14, 0x284FC705, 0x11111111)
    data = (FIXTURES / "dBAR-003-00084264-001cc184-19117f03-one.bin").read_bytes()
    assert data.startswith(header + first)
    assert len(data) == 13 + 3 * 9


@pytest.mark.parametrize(
    ("ids", "message"),
    [
        (DiscIds(audio_tracks=3, id1=0x00084264, id2=0x001CC185, freedb=0x19117F03), "different"),
        (DiscIds(audio_tracks=2, id1=0x00084264, id2=0x001CC184, freedb=0x19117F03), "different"),
    ],
)
def test_parse_rejects_another_disc(ids, message) -> None:
    data = (FIXTURES / "dBAR-003-00084264-001cc184-19117f03-one.bin").read_bytes()
    with pytest.raises(ResponseError, match=message):
        parse_response(data, ids)


@pytest.mark.parametrize("cut", [1, 9, 30])
def test_parse_rejects_truncated(cut) -> None:
    data = (FIXTURES / "dBAR-003-00084264-001cc184-19117f03-two.bin").read_bytes()
    ids = DiscIds(audio_tracks=3, id1=0x00084264, id2=0x001CC184, freedb=0x19117F03)
    with pytest.raises(ResponseError, match="truncated"):
        parse_response(data[:-cut], ids)


# Lookup


THREE_TRACKS = [75258, 54815, 205880]  # ARver's first disc: 003-00084264-001cc184-19117f03
THREE_TRACKS_PATH = "4/6/2/dBAR-003-00084264-001cc184-19117f03.bin"


@pytest.fixture
def service():
    with respx.mock(base_url=BASE_URL) as router:
        yield router


def test_lookup_known_disc(service) -> None:
    data = (FIXTURES / "dBAR-003-00084264-001cc184-19117f03-two.bin").read_bytes()
    route = service.get(THREE_TRACKS_PATH).respond(200, content=data)

    lookup = AccurateRipVerifier().lookup(make_toc(THREE_TRACKS)[0])

    assert (lookup.result, lookup.pressings, lookup.confidence) == (LookupResult.FOUND, 2, 14)
    assert lookup.disc_ids == ("00084264", "001cc184")
    assert lookup.warning is None
    assert route.calls.last.request.headers["User-Agent"] == f"spindle/{__version__}"
    assert str(route.calls.last.request.url) == BASE_URL + THREE_TRACKS_PATH


def test_lookup_404_is_an_answer_that_there_is_no_entry(service) -> None:
    service.get(THREE_TRACKS_PATH).respond(404)

    lookup = AccurateRipVerifier().lookup(make_toc(THREE_TRACKS)[0])

    assert (lookup.result, lookup.warning) == (LookupResult.NOT_FOUND, None)
    assert lookup.disc_ids == ("00084264", "001cc184")


@pytest.mark.parametrize(
    ("respond", "warning"),
    [
        ({"side_effect": httpx.ConnectError("no route to host")}, "could not be reached"),
        ({"side_effect": httpx.ReadTimeout("timed out")}, "could not be reached"),
        ({"return_value": httpx.Response(503)}, "answered 503"),
        ({"return_value": httpx.Response(200, content=b"<html>")}, "bad AccurateRip response"),
    ],
)
def test_lookup_failure_is_not_an_answer_about_the_disc(service, respond, warning) -> None:
    """A lookup that fails must not read as AccurateRip having no entry for the disc."""
    service.get(THREE_TRACKS_PATH).mock(**respond)

    lookup = AccurateRipVerifier().lookup(make_toc(THREE_TRACKS)[0])

    assert lookup.result is LookupResult.FAILED
    assert not lookup.known
    assert warning in lookup.warning


# Checksums


def reference_checksums(values: list[int], *, first: bool, last: bool) -> tuple[int, int]:
    """A slow, literal transcription of whipper's `compute_checksums` in src/accuraterip-checksum.c.

    The vectors below are self-derived: no published vector with its audio could be found that is
    small enough to commit, so this independent implementation is the reference.
    """
    check_from = 2940 if first else 0
    check_to = len(values) - 2940 if last else len(values)
    low = high = 0
    for position, value in enumerate(values, start=1):
        if check_from <= position <= check_to:
            product = value * position
            high = (high + (product >> 32)) & MASK
            low = (low + (product & MASK)) & MASK
    return low, (low + high) & MASK


def write_wav(path: Path, values: list[int]) -> Path:
    with wave.open(str(path), "wb") as file:
        file.setnchannels(2)
        file.setsampwidth(2)
        file.setframerate(44100)
        file.writeframes(struct.pack(f"<{len(values)}I", *values))
    return path


@pytest.mark.parametrize(
    ("first", "last"), [(False, False), (True, False), (False, True), (True, True)]
)
def test_checksums_match_the_reference(tmp_path, first, last) -> None:
    # Longer than one chunk of 2**20 samples, so the position carries across chunks.
    rng = random.Random(20261130)
    values = [rng.getrandbits(32) for _ in range((1 << 20) + 5000)]
    path = write_wav(tmp_path / "track.wav", values)

    assert checksums(path, first=first, last=last) == reference_checksums(
        values, first=first, last=last
    )


def test_checksums_of_full_scale_audio(tmp_path) -> None:
    # Every product needs its high half, so v1 and v2 differ and every sum wraps.
    values = [MASK] * 20000
    path = write_wav(tmp_path / "loud.wav", values)

    v1, v2 = checksums(path, first=True, last=True)

    assert (v1, v2) == reference_checksums(values, first=True, last=True)
    assert v1 != v2


@pytest.mark.parametrize(
    ("position", "first", "last", "counted"),
    [
        (2939, True, False, False),  # the first track starts counting at sample 2940
        (2940, True, False, True),
        (1, False, False, True),
        (10000 - 2940, False, True, True),  # the last track stops 2940 samples before its end
        (10000 - 2939, False, True, False),
    ],
)
def test_checksum_edges(tmp_path, position, first, last, counted) -> None:
    values = [0] * 10000
    values[position - 1] = 1
    path = write_wav(tmp_path / "edge.wav", values)

    v1, v2 = checksums(path, first=first, last=last)

    assert (v1, v2) == ((position, position) if counted else (0, 0))


# Verdicts


def three_wavs(tmp_path: Path) -> list[Path]:
    rng = random.Random(7)
    return [
        write_wav(tmp_path / f"{n:02}.wav", [rng.getrandbits(32) for _ in range(8000)])
        for n in (1, 2, 3)
    ]


def computed(wavs: list[Path]) -> list[tuple[int, int]]:
    return [checksums(w, first=i == 0, last=i == len(wavs) - 1) for i, w in enumerate(wavs)]


def test_verify_matches_v1_or_v2(tmp_path) -> None:
    wavs = three_wavs(tmp_path)
    (a1, a2), (b1, b2), (c1, c2) = computed(wavs)
    entries = (
        Pressing(checksums=(a1, b1 ^ 1, c1 ^ 1), confidences=(5, 5, 5)),
        Pressing(checksums=(a2, b2, c2 ^ 1), confidences=(2, 8, 9)),
    )
    toc, _ = make_toc([14, 14, 14])

    verdicts = AccurateRipVerifier().verify(
        toc, wavs, DiscLookup(result=LookupResult.FOUND, pressings=2, confidence=9, entries=entries)
    )

    assert [(v.track, v.verified, v.confidence) for v in verdicts] == [
        (1, True, 5),  # the best confidence of the matching entries
        (2, True, 8),
        (3, False, None),
    ]
    assert (verdicts[2].ar_v1, verdicts[2].ar_v2) == (c1, c2)


def test_verify_ignores_unconfirmed_and_zero_checksums(tmp_path) -> None:
    wavs = three_wavs(tmp_path)
    (a1, _), _, _ = computed(wavs)
    silence = write_wav(tmp_path / "silence.wav", [0] * 8000)
    entries = (
        Pressing(checksums=(a1, 0, 1), confidences=(0, 9, 9)),  # track 1 matches, nobody agreed
    )
    toc, _ = make_toc([14, 14, 14])

    verdicts = AccurateRipVerifier().verify(
        toc, [wavs[0], silence, wavs[2]], DiscLookup(result=LookupResult.FOUND, entries=entries)
    )

    assert [v.verified for v in verdicts] == [False, False, False]
    assert (verdicts[1].ar_v1, verdicts[1].ar_v2) == (0, 0)


def test_verify_unknown_disc_still_records_checksums(tmp_path) -> None:
    wavs = three_wavs(tmp_path)
    toc, _ = make_toc([14, 14, 14])

    verdicts = AccurateRipVerifier().verify(toc, wavs, DiscLookup(result=LookupResult.NOT_FOUND))

    assert [v.verified for v in verdicts] == [False] * 3
    assert [(v.ar_v1, v.ar_v2) for v in verdicts] == computed(wavs)
