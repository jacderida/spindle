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


def _picture(data: bytes) -> Picture:
    picture = Picture()
    picture.type = _FRONT_COVER
    picture.desc = ""
    picture.mime = image_type(data) or "image/jpeg"
    picture.data = data
    return picture
