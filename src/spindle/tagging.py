"""Writing a release's metadata into FLAC files. See "Tags" in the design."""

from collections.abc import Mapping
from pathlib import Path

from mutagen.flac import FLAC, Picture

from spindle.model import Disc, Release, Track
from spindle.naming import NO_CATNO, NO_LABEL, UNKNOWN_YEAR, clean_catno

TrackKey = tuple[int, int]  # disc number, track number

_FRONT_COVER = 3


def write_tags(
    release: Release,
    files: Mapping[TrackKey, Path],
    cover: bytes | None = None,
    *,
    keep_pictures: bool = False,
) -> None:
    """Replace the tags and pictures of each file with those of the track it holds.

    `files` may cover only some of the release's tracks. With `keep_pictures` the pictures
    already embedded are left alone and `cover` is ignored.
    """
    tracks = {
        (disc.number, track.number): (disc, track)
        for disc in release.discs
        for track in disc.tracks
    }
    for key, path in files.items():
        audio = FLAC(path)
        if audio.tags is None:
            audio.add_tags()
        audio.tags.clear()
        audio.tags.update(track_tags(release, *tracks[key]))
        if not keep_pictures:
            audio.clear_pictures()
            if cover is not None:
                audio.add_picture(_picture(cover))
        audio.save()


def add_identity_tags(path: Path, discogs_id: int, label: str, catno: str) -> None:
    """Set `DISCOGS_RELEASE_ID`, `LABEL` and `CATALOGNUMBER`, leaving everything else alone."""
    audio = FLAC(path)
    if audio.tags is None:
        audio.add_tags()
    audio.tags["DISCOGS_RELEASE_ID"] = str(discogs_id)
    audio.tags["LABEL"] = label
    audio.tags["CATALOGNUMBER"] = catno
    audio.save()


def track_tags(release: Release, disc: Disc, track: Track) -> dict[str, str]:
    label = release.label or NO_LABEL
    catno = clean_catno(release.catno) or NO_CATNO
    return {
        "ARTIST": track.artist,
        "ALBUMARTIST": release.album_artist,
        "TITLE": track.title,
        "ALBUM": release.title,
        "DATE": str(release.original_year or release.year or UNKNOWN_YEAR),
        "GENRE": ", ".join(release.genres),
        "DESCRIPTION": f"{label} ({catno})",
        "TRACKNUMBER": f"{track.number:02}/{len(disc.tracks):02}",
        "DISCNUMBER": f"{disc.number:02}/{len(release.discs):02}",
        "DISCOGS_RELEASE_ID": str(release.discogs_id),
        "LABEL": label,
        "CATALOGNUMBER": catno,
    }


def image_type(data: bytes) -> str | None:
    """The MIME type of a JPEG or PNG image, or None for anything else."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    return None


def image_size(data: bytes) -> tuple[int, int] | None:
    """The pixel width and height of a JPEG or PNG image, read from its header bytes.

    None when they cannot be determined: an unrecognised format, a truncated file, a
    JPEG whose frame never arrives, or a dimension of zero. A cover that cannot be
    measured is still worth embedding, so callers carry on without a size.
    """
    match image_type(data):
        case "image/jpeg":
            size = _jpeg_size(data)
        case "image/png":
            size = _png_size(data)
        case _:
            return None
    if size is None or size[0] <= 0 or size[1] <= 0:
        return None
    return size


# Markers that stand alone, with no length and no payload: TEM, the restart markers,
# and SOI and EOI themselves.
_STANDALONE = {0x01, *range(0xD0, 0xDA)}

# The start-of-frame markers, which carry the dimensions. The gaps are DHT, JPG and DAC.
_START_OF_FRAME = set(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}

_START_OF_SCAN = 0xDA


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    """Walk the segments after `FF D8` looking for a start of frame.

    Discogs' covers carry an Exif segment before the frame, so the first segment cannot
    be assumed to be it.
    """
    position = 2  # Past the SOI that `image_type` matched.
    while position + 1 < len(data):
        if data[position] != 0xFF:
            return None
        marker = data[position + 1]
        if marker == 0xFF:  # Padding between segments.
            position += 1
            continue
        position += 2
        if marker in _STANDALONE:
            continue
        if marker == _START_OF_SCAN:
            return None  # Entropy coded data from here on, and no frame was seen.
        if position + 2 > len(data):
            return None
        length = int.from_bytes(data[position : position + 2], "big")
        if length < 2:
            return None
        if marker in _START_OF_FRAME:
            frame = data[position + 2 : position + length]
            if len(frame) < 5:
                return None
            return int.from_bytes(frame[3:5], "big"), int.from_bytes(frame[1:3], "big")
        position += length
    return None


def _png_size(data: bytes) -> tuple[int, int] | None:
    """The width and height of the IHDR chunk, which a PNG must open with."""
    if len(data) < 24:
        return None
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def _picture(data: bytes) -> Picture:
    picture = Picture()
    picture.type = _FRONT_COVER
    picture.desc = ""
    picture.mime = image_type(data) or "image/jpeg"
    picture.data = data
    # `depth` and `colors` are left at 0, as they are in the files the archive already holds.
    if size := image_size(data):
        picture.width, picture.height = size
    return picture
