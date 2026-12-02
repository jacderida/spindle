"""Matching the releases already in the archive to Discogs: `spindle backfill`.

Each release is searched for by catalogue number, scored against the candidates, and either
matched automatically or put to the user. Decisions are collected in batches and shown in a table
before anything is written. Only three tags are added to the files; nothing else about them, their
names or their directories changes.

Where more than one candidate matches, two tiebreaks are tried in turn: the year, which for a
digital candidate is its master's year rather than the date its files were published, and then
membership of the owner's cached collection. Each speaks only when it singles out one candidate,
and when the two point at different candidates the owner is asked. Where the candidates differ in
format the year decides only if every one of them has a year to compare, since the edition chosen
there is what decides the origin.

One catalogue number can cover dozens of releases and only the best `FETCH_LIMIT` of them are
fetched, so a candidate that was never fetched may be as good as the ones that were. Rather than
give up there, the collection is consulted: membership needs no request, fetched or not, and where
exactly one candidate still in play is owned, that one is fetched and matched if it then passes
`core`. Anything else is left for the owner.

A release whose database row has a Discogs ID is skipped, so the command can be interrupted and
run again. The files are written before the row, so an interruption between the two leaves the ID
in the tags, where the next run finds it.
"""

import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol

from mutagen import MutagenError
from mutagen.flac import FLAC

from spindle import db
from spindle.archive import ScannedRelease, parse_description, scan, scan_release
from spindle.collection import CD_FORMATS
from spindle.discogs import DiscogsError, Json
from spindle.model import Release
from spindle.naming import NO_CATNO, NO_LABEL, clean_catno, normalise_catno, normalise_label
from spindle.normalise import (
    album_artist,
    natural_order,
    positive,
    release_from_json,
    strip_disambiguation,
    text,
)
from spindle.rebuild import identify_from_tags, row_from_scan
from spindle.tagging import add_identity_tags

# Full release data is fetched for this many of the best candidates, to respect the rate limit.
FETCH_LIMIT = 5
# Candidates are ranked from the first page of search results only: a vague catalogue number can
# match thousands of releases, and each page is a request.
SEARCH_PAGES = 1
# At most this many candidates are listed when the user is asked.
SHOW_LIMIT = 10
BATCH_SIZE = 20

FILE_FORMAT = "File"

Ask = Callable[[str], str]
Echo = Callable[[str], None]

_LEADING_NUMBER = re.compile(r"^\s*\d+\s*[-._ ]*\s*")


class Lookup(Protocol):
    """The parts of `DiscogsClient` the backfill uses."""

    def search(self, *, max_pages: int | None = None, **params: str) -> list[Json]: ...

    def release(self, release_id: int) -> Json: ...

    def master(self, master_id: int) -> Json: ...


class BackfillError(Exception):
    """The backfill cannot start."""


class BackfillStopped(Exception):
    """The user stopped the backfill. Confirmed batches stay written."""


@dataclass(frozen=True)
class Local:
    """A release in the archive, as far as matching it is concerned."""

    scanned: ScannedRelease
    row: db.ReleaseRow  # the stored row, or a new one; descriptive columns filled in
    disc_counts: dict[int, int]  # FLACs per disc; empty for a placeholder
    titles: list[str]  # every track title, in disc then file order

    @property
    def placeholder(self) -> bool:
        return self.scanned.state is db.State.PLACEHOLDER

    @property
    def path(self) -> str:
        return self.scanned.relative_path


@dataclass
class Candidate:
    discogs_id: int
    master_id: int | None
    labels: list[str]
    catnos: list[str]
    artists: list[str]  # the album artist as credited and by main name
    title: str
    year: int | None
    country: str
    formats: list[str]  # format names, such as `CD` or `File`
    release: Release | None = None  # set once the full release has been fetched

    @property
    def fetched(self) -> bool:
        return self.release is not None

    @property
    def artist(self) -> str:
        return self.artists[0] if self.artists else ""

    @property
    def disc_counts(self) -> dict[int, int] | None:
        if self.release is None:
            return None
        return {disc.number: len(disc.tracks) for disc in self.release.discs}

    @property
    def track_count(self) -> int | None:
        counts = self.disc_counts
        return None if counts is None else sum(counts.values())


@dataclass(frozen=True)
class Comparison:
    label: bool
    catno: bool
    artist: bool
    title: bool
    year: bool
    tracks: bool | None  # None for a placeholder or an unfetched candidate
    titles: tuple[int, int] | None  # titles matching in order, of the local track count

    def close(self, placeholder: bool) -> bool:
        """What can be told without the tracklist: enough to be worth fetching."""
        identified = self.label and self.catno
        return identified and (not placeholder or (self.artist and self.title))

    def core(self, placeholder: bool) -> bool:
        """Enough to match automatically."""
        if placeholder:
            return self.label and self.catno and self.artist and self.title
        return self.label and self.catno and bool(self.tracks)

    def fields(self) -> str:
        """The fields that match, such as `label + catno + 9/9 track titles`."""
        names = [
            name
            for name, matched in (
                ("label", self.label),
                ("catno", self.catno),
                ("artist", self.artist),
                ("title", self.title),
                ("year", self.year),
            )
            if matched
        ]
        if self.titles is not None:
            names.append(f"{self.titles[0]}/{self.titles[1]} track titles")
        return " + ".join(names) or "nothing matches"

    def marks(self) -> str:
        """Every field, `+` where it matches and `-` where it does not."""
        parts = [
            f"{'+' if matched else '-'}{name}"
            for name, matched in (
                ("label", self.label),
                ("catno", self.catno),
                ("artist", self.artist),
                ("title", self.title),
                ("year", self.year),
            )
        ]
        if self.tracks is not None:
            parts.append(f"{'+' if self.tracks else '-'}tracks")
        if self.titles is not None:
            parts.append(f"titles {self.titles[0]}/{self.titles[1]}")
        return " ".join(parts)


@dataclass
class Decision:
    local: Local
    discogs_id: int
    master_id: int | None
    label: str  # from Discogs, for files without a DESCRIPTION
    catno: str
    origin: db.Origin
    method: db.MatchMethod
    explanation: str
    summary: str  # `Artist - Title`, for the table


@dataclass
class Report:
    auto: int = 0
    manual: int = 0
    skipped: int = 0  # by the user, or because of a conflict
    left: int = 0  # needed a question that could not be asked
    remaining: int = 0  # still without a Discogs ID
    already: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass
class _Undecided:
    """Why a release could not be matched automatically."""

    reason: str


@dataclass(frozen=True)
class _Chosen:
    """A candidate matched automatically, and the tiebreak that chose it."""

    candidate: Candidate
    reason: str


# Fetches one more candidate's full release, and gives it back with its comparison redone.
_Fetch = Callable[[int], tuple[Candidate, Comparison]]


def backfill(
    connection: sqlite3.Connection,
    archive_dir: Path,
    client: Lookup,
    *,
    ask: Ask,
    echo: Echo,
    redo: Path | None = None,
    dry_run: bool = False,
    limit: int | None = None,
    only: str | None = None,
    auto_only: bool = False,
    batch_size: int = BATCH_SIZE,
) -> Report:
    """Match archive releases to Discogs and, once each batch is confirmed, record the matches.

    With `dry_run` or `auto_only` nothing is asked: a release that needs a choice is left for a
    later run. With `auto_only` the batches are written without confirmation.
    """
    if redo is not None:
        releases = [_redo_target(archive_dir, redo)]
    else:
        releases = list(scan(archive_dir))
        if only is not None:
            wanted = normalise_label(only)
            releases = [r for r in releases if normalise_label(r.path.parent.name) == wanted]

    report = Report()
    pending: list[Decision] = []
    processed = 0
    ask_user = None if dry_run or auto_only else ask
    # Master years, kept for the whole run: the editions of one record share a master.
    masters: dict[int, int | None] = {}
    try:
        for scanned in releases:
            existing = db.get_release_by_path(connection, scanned.relative_path)
            if redo is None and _already_matched(connection, scanned, existing, dry_run, report):
                continue
            if limit is not None and processed >= limit:
                break
            processed += 1

            local = _local(scanned, existing)
            echo(f"[{processed}] {local.path}")
            outcome = _decide(local, client, connection, ask_user, echo, masters)
            if isinstance(outcome, _Undecided):
                echo(f"  left for later: {outcome.reason}")
                report.left += 1
                continue
            if outcome is None:
                echo("  skipped")
                report.skipped += 1
                continue
            problem = _conflict(connection, outcome, pending)
            if problem is not None:
                report.warnings.append(f"{local.path}: {problem}")
                echo(f"  not matched: {problem}")
                report.skipped += 1
                continue
            echo(f"  {outcome.method}: {outcome.discogs_id} {outcome.summary}")
            pending.append(outcome)
            if len(pending) >= batch_size:
                _finish_batch(connection, pending, report, ask, echo, dry_run, auto_only)
                pending = []
        if pending:
            _finish_batch(connection, pending, report, ask, echo, dry_run, auto_only)
    finally:
        report.remaining = _remaining(connection, releases)
    return report


def _redo_target(archive_dir: Path, redo: Path) -> ScannedRelease:
    # A relative path may be from here or from the archive root.
    path = redo if redo.is_absolute() or redo.exists() else archive_dir / redo
    resolved_archive = archive_dir.resolve()
    resolved = path.resolve()
    if not path.is_dir() or resolved.parent.parent != resolved_archive:
        raise BackfillError(f"Not a release directory in {archive_dir}: {redo}")
    # The path is rebuilt from the archive root, so that a symlink or `..` does not leak in.
    return scan_release(archive_dir / resolved.parent.name / resolved.name)


def _already_matched(
    connection: sqlite3.Connection,
    scanned: ScannedRelease,
    existing: db.ReleaseRow | None,
    dry_run: bool,
    report: Report,
) -> bool:
    if existing is not None and existing.discogs_id is not None:
        report.already += 1
        return True
    if scanned.tags.discogs_release_id is None:
        return False
    # The tags were written but the row was not, or the release was tagged some other way.
    row = row_from_scan(scanned, existing)
    row = identify_from_tags(connection, scanned, row, report.warnings)
    if row.discogs_id is None:
        return False
    if not dry_run:
        db.upsert_release(connection, row)
    report.already += 1
    return True


def _remaining(connection: sqlite3.Connection, releases: Iterable[ScannedRelease]) -> int:
    count = 0
    for scanned in releases:
        row = db.get_release_by_path(connection, scanned.relative_path)
        if (row is None or row.discogs_id is None) and scanned.tags.discogs_release_id is None:
            count += 1
    return count


# Reading the local release


def _local(scanned: ScannedRelease, existing: db.ReleaseRow | None) -> Local:
    row = row_from_scan(scanned, existing)
    titles = [_title(path) for files in scanned.discs.values() for path in files]
    return Local(
        scanned=scanned,
        row=row,
        disc_counts={number: len(files) for number, files in scanned.discs.items()},
        titles=titles,
    )


def _title(path: Path) -> str:
    try:
        tags = FLAC(path).tags
    except (MutagenError, OSError, ValueError):
        tags = None
    if tags is not None:
        values = tags.get("TITLE")
        if values and values[0].strip():
            return values[0]
    # An untagged file such as `01_Fun_With_Fractals.flac`.
    return _LEADING_NUMBER.sub("", path.stem).replace("_", " ")


# Searching and scoring


def _search(local: Local, client: Lookup) -> list[Candidate]:
    row = local.row
    if clean_catno(row.catno):
        # Spacing as written in the archive, such as `WARPCD  79`, is not what Discogs indexes.
        params = {"catno": " ".join(row.catno.split())}
    elif row.album_artist or row.title:
        params = {"artist": row.album_artist, "release_title": row.title}
    else:
        return []
    found: dict[int, Candidate] = {}
    for item in client.search(max_pages=SEARCH_PAGES, **params):
        if isinstance(item.get("id"), int) and item["id"] not in found:
            found[item["id"]] = _from_search(item)
    return list(found.values())


def _from_search(item: Json) -> Candidate:
    artist, separator, title = text(item.get("title")).partition(" - ")
    if not separator:
        artist, title = "", artist
    artist = natural_order(strip_disambiguation(artist.strip().removesuffix("*")))
    return Candidate(
        discogs_id=item["id"],
        master_id=positive(item.get("master_id")),
        labels=[strip_disambiguation(text(name)) for name in item.get("label") or []],
        catnos=[text(item.get("catno"))],
        artists=[artist],
        title=title.strip(),
        year=positive(item.get("year")),
        country=text(item.get("country")),
        formats=[text(entry.get("name")) for entry in item.get("formats") or []],
    )


def _from_release(data: Json, master_year: int | None = None) -> Candidate:
    release = release_from_json(data, master_year)
    labels = data.get("labels") or []
    artists = data.get("artists") or []
    # The archive may use the main name where Discogs credits a variation, or the other way.
    by_name = [{**artist, "anv": ""} for artist in artists]
    names = dict.fromkeys([release.album_artist, album_artist(by_name)])
    return Candidate(
        discogs_id=release.discogs_id,
        master_id=release.master_id,
        labels=[strip_disambiguation(text(label.get("name"))) for label in labels],
        catnos=[text(label.get("catno")) for label in labels],
        artists=[name for name in names if name],
        title=release.title,
        year=release.year,
        country=text(data.get("country")),
        formats=[text(entry.get("name")) for entry in data.get("formats") or []],
        release=release,
    )


def _same(a: str, b: str) -> bool:
    return "".join(a.split()).casefold() == "".join(b.split()).casefold()


def compared_year(candidate: Candidate) -> int | None:
    """The candidate year the directory's year is compared against.

    The directory carries the year of its pressing, so for a CD or a vinyl that pressing's year
    is the year to compare. A digital reissue is different: its pressing year is only the date
    the files were published, while the directory was named from the original year, the same year
    `DATE` carries. A `File` candidate is therefore compared against its master's year where one
    is known, which `release_from_json` has already refused to take from a master later than the
    pressing, and against its pressing year otherwise.
    """
    release = candidate.release
    if release is not None and format_family(candidate.formats) == FILE_FORMAT:
        return release.original_year or release.year
    return candidate.year


def compare(local: Local, candidate: Candidate) -> Comparison:
    row = local.row
    local_artist = natural_order(row.album_artist)
    titles = None
    tracks = None
    if not local.placeholder and candidate.release is not None:
        tracks = local.disc_counts == candidate.disc_counts
        remote = [track.title for disc in candidate.release.discs for track in disc.tracks]
        matched = sum(_same(a, b) for a, b in zip(local.titles, remote, strict=False))
        titles = (matched, len(local.titles))
    return Comparison(
        label=any(normalise_label(row.label) == normalise_label(name) for name in candidate.labels),
        catno=any(
            normalise_catno(clean_catno(row.catno)) == normalise_catno(clean_catno(catno))
            for catno in candidate.catnos
        ),
        artist=any(_same(local_artist, name) for name in candidate.artists),
        title=_same(row.title, candidate.title),
        year=row.year is not None and row.year == compared_year(candidate),
        tracks=tracks,
        titles=titles,
    )


def _score(comparison: Comparison) -> int:
    return sum(
        (
            comparison.label,
            comparison.catno,
            comparison.artist,
            comparison.title,
            comparison.year,
        )
    )


def format_family(formats: Iterable[str]) -> str:
    """`CD` if any format is a CD, `File` if all are files, else the formats joined."""
    names = {name for name in formats if name}
    if names & set(CD_FORMATS):
        return "CD"
    if names == {FILE_FORMAT}:
        return FILE_FORMAT
    return "+".join(sorted(names)) or "unknown"


def proposed_origin(formats: Iterable[str]) -> db.Origin:
    family = format_family(formats)
    if family == "CD":
        return db.Origin.CD
    if family == FILE_FORMAT:
        return db.Origin.DIGITAL
    return db.Origin.UNKNOWN


# Deciding


def _decide(
    local: Local,
    client: Lookup,
    connection: sqlite3.Connection,
    ask: Ask | None,
    echo: Echo,
    masters: dict[int, int | None],
) -> Decision | _Undecided | None:
    """A decision, `_Undecided` when it needs a question that cannot be asked, or None to skip."""
    try:
        candidates = _search(local, client)
        ranked = sorted(candidates, key=lambda c: -_score(compare(local, c)))
        data: dict[int, Json] = {}
        for index, candidate in enumerate(ranked[:FETCH_LIMIT]):
            data[candidate.discogs_id] = client.release(candidate.discogs_id)
            ranked[index] = _from_release(data[candidate.discogs_id])
        comparisons = {c.discogs_id: compare(local, c) for c in ranked}
        if _add_master_years(local, ranked, comparisons, data, client, masters):
            comparisons = {c.discogs_id: compare(local, c) for c in ranked}

        def fetch(discogs_id: int) -> tuple[Candidate, Comparison]:
            """Fetch one more candidate's release, leaving `ranked` and `comparisons` with it.

            Only the collection tiebreak asks for this, for the one owned candidate that the
            fetch limit left unfetched. No master year is looked up for it: the collection is
            what decided, not the year, and this is meant to cost one request.
            """
            index = next(i for i, c in enumerate(ranked) if c.discogs_id == discogs_id)
            data[discogs_id] = client.release(discogs_id)
            ranked[index] = _from_release(data[discogs_id])
            comparisons[discogs_id] = compare(local, ranked[index])
            return ranked[index], comparisons[discogs_id]

        automatic = _automatic(local, ranked, comparisons, connection, fetch)
    except DiscogsError as error:
        return _Undecided(f"Discogs: {error}")
    if isinstance(automatic, _Chosen):
        comparison = comparisons[automatic.candidate.discogs_id]
        return _decision(
            connection,
            local,
            automatic.candidate,
            comparison,
            db.MatchMethod.AUTO,
            automatic.reason,
        )
    if ask is None:
        return _Undecided(automatic.reason)
    return _ask_user(local, ranked, comparisons, client, connection, ask, echo, automatic.reason)


def _add_master_years(
    local: Local,
    ranked: list[Candidate],
    comparisons: dict[int, Comparison],
    data: dict[int, Json],
    client: Lookup,
    masters: dict[int, int | None],
) -> bool:
    """Rebuild the `File` candidates that pass `core` with their master's year.

    Only then can a digital reissue's year be compared against the directory's; see
    `compared_year`. Says whether any candidate changed, and so whether the comparisons have to
    be made again.

    A master costs a request, so one is fetched only where it could change a decision: while a
    single candidate passes `core` there is nothing to separate, and the years are cached for the
    run, so the several editions of one record cost one fetch between them.
    """
    matching = [
        c for c in ranked if c.fetched and comparisons[c.discogs_id].core(local.placeholder)
    ]
    if len(matching) < 2:
        return False
    wanted = {c.discogs_id for c in matching}
    changed = False
    for index, candidate in enumerate(ranked):
        master_id = candidate.master_id
        if candidate.discogs_id not in wanted or master_id is None:
            continue
        if format_family(candidate.formats) != FILE_FORMAT:
            continue
        year = _master_year(client, master_id, masters)
        if year is None:
            continue
        ranked[index] = _from_release(data[candidate.discogs_id], year)
        changed = True
    return changed


def _master_year(client: Lookup, master_id: int, masters: dict[int, int | None]) -> int | None:
    """The master's year, remembered for the run, as `release.fetch_release` fetches it."""
    if master_id not in masters:
        year = None
        try:
            year = positive(client.master(master_id).get("year"))
        except DiscogsError as error:
            # A missing master leaves the pressing year; other failures must not pass silently.
            if error.status != 404:
                raise
        masters[master_id] = year
    return masters[master_id]


def _automatic(
    local: Local,
    ranked: list[Candidate],
    comparisons: dict[int, Comparison],
    connection: sqlite3.Connection,
    fetch: _Fetch,
) -> _Chosen | _Undecided:
    if not ranked:
        return _Undecided("no candidates")
    placeholder = local.placeholder
    matching = [c for c in ranked if c.fetched and comparisons[c.discogs_id].core(placeholder)]
    # A candidate that was not fetched could match as well as the fetched ones.
    unfetched = [
        c for c in ranked if not c.fetched and comparisons[c.discogs_id].close(placeholder)
    ]
    if not matching:
        return _Undecided("no candidate matches label, catalogue number and tracks")
    if unfetched:
        return _owned_in_play(local, matching + unfetched, comparisons, connection, fetch)
    if len(matching) == 1:
        return _Chosen(matching[0], f"sole {format_family(matching[0].formats)} candidate")

    # The tiebreaks, in order: the year, then the collection. Each speaks only when it singles
    # out one candidate, and a format split is theirs to resolve: picking the right edition is
    # what decides the origin.
    families = {format_family(c.formats) for c in matching}
    counted = _counted(len(matching), families)
    by_year = [c for c in matching if comparisons[c.discogs_id].year]
    owned = [c for c in matching if db.get_collection_item(connection, c.discogs_id) is not None]
    year_choice = by_year[0] if len(by_year) == 1 else None
    owned_choice = owned[0] if len(owned) == 1 else None
    if year_choice is not None and len(families) > 1 and not _years_known(matching):
        # Across a format split `-year` has to mean the wrong year, not one Discogs does not
        # give: the edition picked here is what decides the origin, and a digital release is
        # often published with no year at all. Within one family the year is still enough, since
        # a wrong pick there is the wrong pressing of the right record.
        year_choice = None
    if year_choice is not None and owned_choice is not None and year_choice is not owned_choice:
        # Agreement is evidence; disagreement is not.
        return _Undecided(f"the year and your collection disagree between {counted}")
    if year_choice is not None:
        return _Chosen(year_choice, f"year decides between {counted}")
    if owned_choice is not None:
        return _Chosen(owned_choice, f"in your collection decides between {counted}")
    if len(families) > 1:
        return _Undecided(f"candidates differ in format: {', '.join(sorted(families))}")
    return _Undecided(f"{counted} match")


def _owned_in_play(
    local: Local,
    in_play: list[Candidate],
    comparisons: dict[int, Comparison],
    connection: sqlite3.Connection,
    fetch: _Fetch,
) -> _Chosen | _Undecided:
    """The collection tiebreak, where a candidate that could match was never fetched.

    These are the candidates the fetch limit refuses to choose between: the fetched ones that
    pass `core` and the unfetched ones that pass `close`. Membership of the cached collection is
    a local lookup, known for an unfetched candidate as well as a fetched one, so it is asked
    before the owner is. One owned candidate decides, and it is fetched if the limit left it out:
    that single request is the only extra one, since fetching every candidate is the expense the
    limit exists to avoid.

    Membership breaks a tie and nothing more. Two owned candidates settle nothing, and an owned
    candidate that fails `core` once fetched is not a match, so both go to the owner.
    """
    undecided = _Undecided(f"{len(in_play)} candidates may match")
    owned = [c for c in in_play if db.get_collection_item(connection, c.discogs_id) is not None]
    if len(owned) != 1:
        return undecided
    candidate = owned[0]
    comparison = comparisons[candidate.discogs_id]
    if not candidate.fetched:
        candidate, comparison = fetch(candidate.discogs_id)
    if not comparison.core(local.placeholder):
        return undecided
    return _Chosen(candidate, f"in your collection decides between {len(in_play)} candidates")


def _years_known(candidates: Iterable[Candidate]) -> bool:
    """Whether every candidate has a year to be compared, so that `-year` means a year differing."""
    return all(compared_year(candidate) is not None for candidate in candidates)


def _counted(count: int, families: set[str]) -> str:
    """`2 CD candidates`, or `2 candidates` where the formats differ and no one family fits."""
    family = f"{next(iter(families))} " if len(families) == 1 else ""
    return f"{count} {family}candidates"


def _decision(
    connection: sqlite3.Connection,
    local: Local,
    candidate: Candidate,
    comparison: Comparison,
    method: db.MatchMethod,
    reason: str,
) -> Decision:
    owned = db.get_collection_item(connection, candidate.discogs_id) is not None
    release = candidate.release
    label = release.label if release else (candidate.labels[0] if candidate.labels else "")
    catno = release.catno if release else (candidate.catnos[0] if candidate.catnos else "")
    origin = db.Origin.CD if local.placeholder else proposed_origin(candidate.formats)
    return Decision(
        local=local,
        discogs_id=candidate.discogs_id,
        master_id=candidate.master_id,
        label=label or NO_LABEL,
        catno=clean_catno(catno) or NO_CATNO,
        origin=origin,
        method=method,
        explanation="; ".join(
            [comparison.fields(), reason, "in collection" if owned else "not in collection"]
        ),
        summary=f"{candidate.artist} - {candidate.title}",
    )


def _ask_user(
    local: Local,
    ranked: list[Candidate],
    comparisons: dict[int, Comparison],
    client: Lookup,
    connection: sqlite3.Connection,
    ask: Ask,
    echo: Echo,
    why: str,
) -> Decision | None:
    shown = ranked[:SHOW_LIMIT]
    echo(_describe_local(local, why))
    echo(_describe_candidates(local, shown, comparisons, connection))
    if len(ranked) > len(shown):
        echo(f"  ({len(ranked) - len(shown)} more not shown)")
    while True:
        answer = ask("Number, s to skip, or a release ID such as r12345").strip().lower()
        if answer == "s":
            return None
        # A bare number names a listed candidate if there is one, and is a release ID otherwise.
        digits = answer.removeprefix("r")
        if not (digits.isascii() and digits.isdigit() and int(digits) > 0):
            continue
        listed = not answer.startswith("r") and int(digits) <= len(shown)
        if listed and shown[int(digits) - 1].fetched:
            candidate = shown[int(digits) - 1]
        else:
            wanted = shown[int(digits) - 1].discogs_id if listed else int(digits)
            try:
                candidate = _from_release(client.release(wanted))
            except DiscogsError as error:
                echo(f"Cannot fetch release {wanted}: {error}")
                continue
        reason = f"chosen from {len(ranked)} candidates" if listed else "release ID given by hand"
        comparison = compare(local, candidate)
        return _decision(connection, local, candidate, comparison, db.MatchMethod.MANUAL, reason)


def _describe_local(local: Local, why: str) -> str:
    row = local.row
    tracks = (
        "placeholder, no tracks"
        if local.placeholder
        else ", ".join(f"CD{n}: {count}" for n, count in local.disc_counts.items())
    )
    return "\n".join(
        [
            "",
            f"  {_printable(local.path)}  ({why})",
            f"  Label {_printable(row.label)}, catalogue number {_printable(row.catno or 'none')}",
            f"  {_printable(row.album_artist)} - {_printable(row.title)}, "
            f"{row.year or 'year unknown'}; {tracks}",
            "",
        ]
    )


def _describe_candidates(
    local: Local,
    candidates: list[Candidate],
    comparisons: dict[int, Comparison],
    connection: sqlite3.Connection,
) -> str:
    header = ("#", "", "ID", "Format", "Year", "Country", "Tracks", "Artist - Title", "Compared")
    rows = [header]
    for number, candidate in enumerate(candidates, 1):
        comparison = comparisons.get(candidate.discogs_id) or compare(local, candidate)
        owned = db.get_collection_item(connection, candidate.discogs_id) is not None
        count = candidate.track_count
        rows.append(
            tuple(
                _printable(cell)
                for cell in (
                    str(number),
                    "*" if owned else "",
                    str(candidate.discogs_id),
                    format_family(candidate.formats),
                    _year_cell(candidate),
                    candidate.country,
                    "?" if count is None else str(count),
                    f"{candidate.artist} - {candidate.title}",
                    comparison.marks(),
                )
            )
        )
    table = _table(rows)
    notes = ["  * in your Discogs collection; ? not fetched"]
    if any("(" in row[4] for row in rows[1:]):
        # Otherwise a `+year` beside a year that is not the directory's reads as a mistake.
        notes.append("  Year 1994 (2015): the master's year was compared, not this pressing's.")
    return "\n".join([table, *notes])


def _year_cell(candidate: Candidate) -> str:
    """The year that was compared, with this pressing's year after it where the two differ."""
    compared = compared_year(candidate)
    if compared is None:
        return str(candidate.year or "")
    if candidate.year is not None and candidate.year != compared:
        return f"{compared} ({candidate.year})"
    return str(compared)


# Reviewing and writing a batch


def _conflict(
    connection: sqlite3.Connection, decision: Decision, pending: list[Decision]
) -> str | None:
    for other in pending:
        if other.discogs_id == decision.discogs_id:
            return f"release {decision.discogs_id} is already chosen for {other.local.path}"
    holder = db.get_release_by_discogs_id(connection, decision.discogs_id)
    if holder is not None and holder.path != decision.local.path:
        where = holder.path or "a release not yet in the archive"
        return f"release {decision.discogs_id} already belongs to {where}"
    return None


def format_batch(decisions: list[Decision]) -> str:
    header = ("#", "Path", "Release", "Origin", "Explanation")
    rows = [header]
    for number, decision in enumerate(decisions, 1):
        rows.append(
            tuple(
                _printable(cell)
                for cell in (
                    str(number),
                    decision.local.path,
                    f"{decision.discogs_id} {decision.summary}",
                    str(decision.origin),
                    f"{decision.method}: {decision.explanation}",
                )
            )
        )
    return _table(rows)


_ORIGINS = {origin.value: origin for origin in db.Origin}
_BATCH_PROMPT = "[c]onfirm, [o]rigin N cd|digital|unknown, [d]rop N, or [q]uit"


def _finish_batch(
    connection: sqlite3.Connection,
    decisions: list[Decision],
    report: Report,
    ask: Ask,
    echo: Echo,
    dry_run: bool,
    auto_only: bool,
) -> None:
    decisions = list(decisions)
    while True:
        echo("")
        echo(format_batch(decisions) if decisions else "Nothing left in this batch.")
        if dry_run:
            echo("Dry run: nothing written.")
            _count(decisions, report)
            return
        if auto_only or not decisions:
            break
        words = ask(_BATCH_PROMPT).strip().split()
        if not words:
            continue
        command = words[0].lower()[:1]
        if command == "c":
            break
        if command == "q":
            raise BackfillStopped("Stopped. This batch was not written.")
        index = _row_number(words, len(decisions))
        if index is None:
            continue
        if command == "d" and len(words) == 2:
            dropped = decisions.pop(index)
            report.skipped += 1
            echo(f"Dropped {dropped.local.path}")
        elif command == "o" and len(words) == 3 and words[2].lower() in _ORIGINS:
            decisions[index].origin = _ORIGINS[words[2].lower()]

    written = []
    for decision in decisions:
        try:
            write(connection, decision)
        except (MutagenError, OSError) as error:
            report.warnings.append(f"{decision.local.path}: not written: {error}")
            echo(f"Could not write {decision.local.path}: {error}")
            report.skipped += 1
        else:
            written.append(decision)
    _count(written, report)
    echo(f"Wrote {len(written)} release(s).")


def _row_number(words: list[str], count: int) -> int | None:
    if len(words) < 2 or not (words[1].isascii() and words[1].isdigit()):
        return None
    number = int(words[1])
    return number - 1 if 1 <= number <= count else None


def _count(decisions: list[Decision], report: Report) -> None:
    for decision in decisions:
        if decision.method is db.MatchMethod.AUTO:
            report.auto += 1
        else:
            report.manual += 1


def write(connection: sqlite3.Connection, decision: Decision) -> None:
    """Add the three tags to every FLAC of the release, then record the match."""
    local = decision.local
    if not local.placeholder:
        paths = sorted(p for p in local.scanned.path.rglob("*") if _is_flac(p))
        # Every file is read before any is written, so that a bad one leaves the rest alone.
        values = [_file_label_catno(path, decision) for path in paths]
        for path, (label, catno) in zip(paths, values, strict=True):
            add_identity_tags(path, decision.discogs_id, label, catno)
    existing = db.get_release_by_path(connection, local.path)
    row = row_from_scan(local.scanned, existing)
    if row.discogs_id != decision.discogs_id:
        row = replace(row, review_toml=None, review_accepted_at=None)  # of another release
    db.upsert_release(
        connection,
        replace(
            row,
            discogs_id=decision.discogs_id,
            master_id=decision.master_id,
            origin=decision.origin,
            match_method=decision.method,
            match_explanation=decision.explanation,
        ),
    )


def _is_flac(path: Path) -> bool:
    return path.suffix.lower() == ".flac" and path.is_file()


def _file_label_catno(path: Path, decision: Decision) -> tuple[str, str]:
    """The file's own `DESCRIPTION` if it has one, so that the file agrees with itself."""
    tags = FLAC(path).tags
    values = tags.get("DESCRIPTION") if tags is not None else None
    parsed = parse_description(values[0]) if values else None
    if parsed is None:
        return decision.label, decision.catno
    label, catno = parsed
    return label, catno or NO_CATNO


# Output


def _printable(value: str) -> str:
    # Discogs text is user submitted; keep control characters away from the terminal.
    return "".join(c if c.isprintable() else " " for c in value)


def _table(rows: list[tuple[str, ...]]) -> str:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    )
