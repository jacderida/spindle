"""The metadata model shared by the whole project, and its TOML review document."""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import tomli_w


class ReleaseDocumentError(ValueError):
    """A release document is not valid TOML or does not describe a release."""


@dataclass(kw_only=True)
class Track:
    number: int  # per disc
    artist: str
    title: str


@dataclass(kw_only=True)
class Disc:
    number: int
    tracks: list[Track] = field(default_factory=list)


@dataclass(kw_only=True)
class Release:
    discogs_id: int
    master_id: int | None = None
    label: str = ""  # empty when there is no label
    catno: str = ""  # empty when there is no catalogue number
    album_artist: str
    title: str
    year: int | None = None  # of this pressing
    original_year: int | None = None
    # The master's year when it was later than the pressing year, and so was not used as the
    # original year. It explains one line of the review summary and is deliberately not part of
    # the review document: once the owner has seen the note and can correct `original_year` by
    # hand, it has done its job, and a hand-corrected year must never be second-guessed.
    later_master_year: int | None = None
    genres: list[str] = field(default_factory=list)
    discs: list[Disc] = field(default_factory=list)
    cover_url: str | None = None

    def to_toml(self) -> str:
        """Write the release as TOML. Fields that are None are left out."""
        # Laid out by hand: tomli_w may collapse arrays of tables into inline tables, which are
        # unpleasant to edit. It is still used to quote every value.
        lines: list[str] = []
        for key in (
            "discogs_id",
            "master_id",
            "label",
            "catno",
            "album_artist",
            "title",
            "year",
            "original_year",
        ):
            value = getattr(self, key)
            if value is not None:
                lines.append(_line(key, value))
        lines.append(f"genres = [{', '.join(_value(genre) for genre in self.genres)}]")
        if self.cover_url is not None:
            lines.append(_line("cover_url", self.cover_url))
        for disc in self.discs:
            lines += ["", "[[disc]]", _line("number", disc.number)]
            for track in disc.tracks:
                lines += [
                    "",
                    "[[disc.track]]",
                    _line("number", track.number),
                    _line("artist", track.artist),
                    _line("title", track.title),
                ]
        return "\n".join(lines) + "\n"

    @classmethod
    def from_toml(cls, text: str) -> "Release":
        """Read a document written by `to_toml`, possibly edited by hand.

        Unknown keys are rejected, so that a mistyped key does not silently lose an edit.
        """
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as error:
            raise ReleaseDocumentError(f"Invalid TOML: {error}") from error

        top = _Table(data, "release")
        release = cls(
            discogs_id=top.integer("discogs_id"),
            master_id=top.optional_integer("master_id"),
            label=top.string("label"),
            catno=top.string("catno"),
            album_artist=top.string("album_artist"),
            title=top.string("title"),
            year=top.optional_integer("year"),
            original_year=top.optional_integer("original_year"),
            genres=top.strings("genres"),
            cover_url=top.optional_string("cover_url"),
            discs=[_disc(table, index) for index, table in enumerate(top.tables("disc"), 1)],
        )
        top.finish()
        return release


def _disc(data: Mapping[str, Any], index: int) -> Disc:
    table = _Table(data, f"disc {index}")
    tracks = []
    for position, row in enumerate(table.tables("track"), 1):
        track = _Table(row, f"disc {index}, track {position}")
        tracks.append(
            Track(
                number=track.integer("number"),
                artist=track.string("artist"),
                title=track.string("title"),
            )
        )
        track.finish()
    disc = Disc(number=table.integer("number"), tracks=tracks)
    table.finish()
    return disc


def _value(value: int | str) -> str:
    return tomli_w.dumps({"v": value}).removeprefix("v = ").removesuffix("\n")


def _line(key: str, value: int | str) -> str:
    return f"{key} = {_value(value)}"


class _Table:
    """Typed access to one parsed table, remembering which keys were used."""

    def __init__(self, data: Mapping[str, Any], where: str) -> None:
        self._data = dict(data)
        self._where = where

    def _fail(self, message: str) -> ReleaseDocumentError:
        return ReleaseDocumentError(f"{self._where}: {message}")

    def optional_integer(self, key: str) -> int | None:
        value = self._data.pop(key, None)
        # bool is a subclass of int, but `year = true` is a mistake.
        if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
            raise self._fail(f"`{key}` must be an integer")
        return value

    def integer(self, key: str) -> int:
        value = self.optional_integer(key)
        if value is None:
            raise self._fail(f"`{key}` is missing")
        return value

    def optional_string(self, key: str) -> str | None:
        value = self._data.pop(key, None)
        if value is not None and not isinstance(value, str):
            raise self._fail(f"`{key}` must be a string")
        return value

    def string(self, key: str) -> str:
        value = self.optional_string(key)
        if value is None:
            raise self._fail(f"`{key}` is missing")
        return value

    def strings(self, key: str) -> list[str]:
        value = self._data.pop(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise self._fail(f"`{key}` must be a list of strings")
        return value

    def tables(self, key: str) -> list[dict[str, Any]]:
        value = self._data.pop(key, [])
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise self._fail(f"`{key}` must be an array of tables")
        return value

    def finish(self) -> None:
        if self._data:
            raise self._fail(f"unknown key: {', '.join(sorted(self._data))}")
