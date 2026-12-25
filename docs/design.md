# spindle design

## Purpose

The owner is ripping several hundred CDs to FLAC before selling them, so a rip cannot be redone
later. `spindle` takes a CD from the drive to a tagged release in the archive, with Discogs as the
metadata source, and records what it did in a database.

## Decisions

- **Format**: FLAC, encoded with `flac -8 --verify`. Nothing has supplanted FLAC; tighter codecs
  save a few percent at the cost of player support.
- **Language**: Python managed with `uv`.
- **Rip engine**: `cdparanoia` in full paranoia mode, wrapped by the CLI.
- **Verification**: the CLI checks rips against the AccurateRip database itself. A disc that is
  unknown to AccurateRip, or that mismatches, is ripped a second time and the two passes compared
  by CRC32 of each track's raw samples.
- **Metadata**: Discogs only. The release is identified by an explicit release ID, or found with
  `search --barcode` or `search --catno`.
- **Review**: before tags or paths are written, the CLI prints a summary and asks accept, edit or
  abort. Edit opens a TOML file in `$EDITOR` (`nvim`).
- **Source of truth**: the tags in the FLAC files hold the metadata. The database holds what tags
  cannot, and its release rows can be rebuilt from tags.
- **Rip times**: how long each pass of a track took, and how long the disc took as a whole, are
  recorded in `rip.json` and the database, so that the remaining work can be estimated and a disc
  that fought the drive can be spotted afterwards. `cdparanoia` is still given no timeout.
- **External tools** are run only from `spindle/tools.py`.

## Archive layout

The archive at `/mnt/music/sorted/archive` already holds 243 release directories and new releases
must sit alongside them indistinguishably.

```
<Label>/[<CATNO>] <Album artist> - <Title> (<Year>)/NN - <Track title>.flac
<Label>/[<CATNO>] <Album artist> - <Title> (<Year>)/CD1/NN - <Track title>.flac   # multi-disc
<Label>/[<CATNO>] <Album artist> - <Title> (<Year>)/cover.jpg
```

Examples from the real archive:

```
Warp Records/[WARP CD 30] Aphex Twin - ...I Care Because You Do (1995)/01 - Acrid Avid Jam Shred.flac
Submerge/[SVE-8] Drexciya - The Quest (1997)/CD2/01 - Seaquake.flac
Trunk Records/[PD217] Various - Dr. No (Original Motion Picture Soundtrack) (2013)/01 - James Bond Theme.flac
```

Rules:

- Two levels only, label then release. There is no artist level.
- `<Label>` is the first Discogs label name. No label gives `Not On Label`.
- `<CATNO>` is the Discogs catalogue number exactly as written, including case and spacing. A
  missing one, or Discogs' literal `none`, gives `[none]`.
- `<Year>` in the directory is the year of this specific pressing. Unknown gives `(Unknown)`.
- Various-artist compilations use the album artist `Various`. The track artist is not in the
  filename; it lives in the `ARTIST` tag.
- Track numbers are two digits, zero padded, and restart at 01 on each disc.
- Multi-disc releases use `CD1`, `CD2`, ... with no padding. `cover.jpg` sits at the release level.
- In paths only, each of `/ : ? * " < > | \` is replaced by a single space, and the surrounding
  spaces are **not** collapsed: `Zombi 2 / Un Gatto` becomes `Zombi 2   Un Gatto`. Trailing spaces
  on a path component are stripped; trailing dots are not. Everything else, including Unicode, is
  kept. Tags keep the original text.
- A label is otherwise kept exactly as Discogs gives it, so `diametric.` stays `diametric.`. A
  label of exactly `.` or `..` is treated as no label.
- No automatic case changes. An older tool title-cased names, giving `Dj Stingray`; do not do that.
- New files are mode `644` and directories `755`.

## Tags

Vorbis comments, written with `mutagen`. The first nine fields match the existing archive exactly.

| Field | Value | Example |
|---|---|---|
| `ARTIST` | Track artist | `Aphex Twin` |
| `ALBUMARTIST` | Album artist, `Various` for compilations | `Aphex Twin` |
| `TITLE` | Track title | `Acrid Avid Jam Shred` |
| `ALBUM` | Release title | `...I Care Because You Do` |
| `DATE` | Original year, from the Discogs master release unless that is later than the pressing year; falls back to the pressing year; `Unknown` if neither | `1995` |
| `GENRE` | Discogs genres then styles, comma-joined, duplicates removed | `Electronic, IDM, Techno` |
| `DESCRIPTION` | `<Label> (<CATNO>)` | `Warp Records (WARP CD 30)` |
| `TRACKNUMBER` | `NN/TT`, total is per disc | `01/12` |
| `DISCNUMBER` | `NN/TT`, always present | `01/01` |
| `DISCOGS_RELEASE_ID` | New | `12345` |
| `LABEL` | New | `Warp Records` |
| `CATALOGNUMBER` | New | `WARP CD 30` |

Each file also gets the front cover embedded as a picture of type 3, and the same image is written
as `cover.jpg`. The cover is the Discogs primary image.

Note that `DATE` and the directory year differ on reissues: Cream's Fresh Cream is `(1997)` on disk
with `DATE=1966`.

A master year later than the pressing year is not an original year: the music cannot have been
released after the disc that carries it. Discogs masters pick such years up when a later reissue is
edited into them, so the pressing year is used instead and the review says once why. Equal years,
and the usual case of an earlier master year, are used as they are. The `original_year` of an
accepted review is never second-guessed: a year corrected by hand always wins.

## Name defaults applied to Discogs data before review

- Strip Discogs disambiguation suffixes: `Legowelt (2)` becomes `Legowelt`. The same for labels.
- Artist names in natural order: `Cosmic Jokers, The` becomes `The Cosmic Jokers`.
- Prefer the name as credited on the release (Discogs `anv`) and fall back to the artist's main name
  when there is no variation.
- Multiple artists are joined with the Discogs `join` text, defaulting to `, `.
- An album artist of `Various` or `Various Artists` becomes `Various`.
- Trim leading and trailing whitespace from every field.
- Drop Discogs tracklist rows whose `type_` is `heading`. A row of type `index` is expanded into its
  `sub_tracks`.
- No case changes.

## Pipeline

1. **Identify**: `--id`, or `--barcode` / `--catno` through search.
2. **Check**: is it already in the archive?
3. **Review**: summary, then accept, edit or abort. It checks the Discogs track count against the
   disc's table of contents.
4. **Rip**: `cdparanoia` into staging, data tracks skipped.
5. **Verify**: AccurateRip, or two passes compared.
6. **Encode**: `flac -8 --verify`.
7. **Tag**: tags, embedded cover, `cover.jpg`, using the accepted review.
8. **Import**: move into the archive, record in the database, delete the WAVs, eject.

In `add`, every question is asked before ripping starts, so the rest runs unattended. That
includes the condition grades, asked once per release while the CD is in hand (see Grading), after
the question about adding it to the collection. They are written to the Discogs collection at
import, because a release not yet in the collection has no copy to grade until the import adds it.
The standalone `tag` command runs the review itself when no accepted one exists.

Staging lives at `<staging_dir>/<discogs-id>/CD<n>/`, always with a `CD<n>` level, even for single
discs. It is on the same filesystem as the archive. A multi-disc set waits there until every disc
is ripped.

`add` keeps its answers in `<staging_dir>/<discogs-id>/add.json` until the import, which for a set
is several runs later. Each answer is merged into the file, so that none loses another:

```json
{"add_to_collection": true, "grades": {"instance_id": 123456, "changes": {"media_condition": "Very Good Plus (VG+)"}}}
```

- `add_to_collection` is the answer to adding a release not in the cached collection.
- `grades.instance_id` is the copy chosen to grade, or `null` for the copy the import adds.
- `grades.changes` is only the fields changed, `""` meaning clear. It is stored even when empty, so
  that the grades are not asked for again.

Neither question is asked again once its answer is stored and a disc of the release is ripped, so
later discs of a set and `--resume` do not repeat them; an answer left by a run that ripped nothing
is not relied on. Grades from such a run are discarded before asking again, so a run that cannot
grade, or grades nothing, leaves none for the import to apply. The import deletes staging, so `add`
reads the file before the import starts. The import keeps the grades, and an add to the collection
already agreed, in the `pending_collection` table, recorded in the same transaction as the release,
until each is done or its failure reported. An import interrupted after staging is deleted therefore
loses nothing: `add --resume` finds the release imported and finishes what it owed. An add never
sent is made, as the import would have made it. The import records that the add is about to be sent
before sending it, and an add that was in flight may have reached Discogs, so for that one the
resume reads the collection first. With no copy it makes the add. Copies are taken for the add's own
only when grades for the new copy were asked while the collection held none; otherwise they may have
been there before, missed by the cache, and the resume says so instead of adding a possible second
copy. Either way it then writes the grades, ejects the disc and lists the release's unconfirmed
tracks, the steps the interrupted run never reached.

## Duplicate check outcomes

| Outcome | Condition | Behaviour |
|---|---|---|
| `present` | Same Discogs release ID, FLAC files exist | Stop unless `--force` |
| `placeholder` | Same release ID, directory exists but holds no FLAC | Report it, rename it to the computed name and fill it |
| `other-pressing` | Different release ID, same Discogs master ID | Warn with the existing path and ask |
| `absent` | None of the above | Proceed |

The archive has 26 empty release directories, placeholders for CDs owned but never ripped. They get
database rows from the backfill so they are recognised by ID.

A placeholder's own name is often not what the naming rules would now produce, because an older
tool title-cased names. The import therefore renames it to the computed name before filling it,
moving it between label directories if the label differs and removing a label directory the move
leaves empty. Nothing is lost, since the directory is empty. The release is filed at the computed
path with the placeholder left behind only when the rename cannot be done: the computed target
already exists, or the rename fails. An import that works is never lost to a tidying step, and
nothing is asked, since `add` runs unattended after the review.

## Verification outcomes

| Result | Meaning |
|---|---|
| `verified` | Track checksum matches an AccurateRip entry |
| `self-verified` | Two independent rip passes gave the same CRC32 |
| `unverified` | Neither; only reachable if the user gives up on a track |

AccurateRip is queried from the table of contents before ripping starts, so the user is told in
advance whether a second pass will be needed.

A lookup has four outcomes, and what is said at the end of a rip turns on which:

| Lookup | Meaning | Reported as |
|---|---|---|
| `found` | AccurateRip holds at least one entry for the disc | Tracks that still did not match are warned about, in colour |
| `not-found` | It was asked and holds no entry | One plain line of fact: `self-verified` is the ceiling and nothing can be gained |
| `failed` | The question could not be put, or the answer not trusted | One plain line saying so, and the tracks stay listed |
| `not-asked` | `--no-accuraterip` | The same, saying AccurateRip was not consulted |

Only `found` gives anything for a track to disagree with, so the other three all mean a second
pass. They are not interchangeable: after `not-found` the disc can never do better than
`self-verified`, while after `failed` or `not-asked` it could still be verified by asking again,
and since the CDs are sold afterwards that chance does not come back. Nothing may therefore report
a failed or skipped lookup as AccurateRip not having the disc. An `unverified` track is reported in
every case.

`discs.ar_known` records only what AccurateRip's own answer settled: true for `found`, false for
`not-found`, and null for the other two, which must never be read as false. A disc ripped before
the column existed is null as well, and is treated like any other unanswered disc.

## Grading

The owner grades every CD, and later vinyl, before selling the collection.

- **Source of truth**: the owner's Discogs collection, in the standard `Media Condition`, `Sleeve
  Condition` and `Notes` fields of each copy (collection instance). spindle reads and writes those
  fields; it keeps no grade of its own.
- **Scale**: the standard Discogs one, hard-coded in `spindle/grading.py` rather than read from
  Discogs. Codes are typed case-insensitively; `M-` is accepted for `NM`.

  | Code | Discogs value | Media | Sleeve |
  |---|---|---|---|
  | `M` | `Mint (M)` | yes | yes |
  | `NM` | `Near Mint (NM or M-)` | yes | yes |
  | `VG+` | `Very Good Plus (VG+)` | yes | yes |
  | `VG` | `Very Good (VG)` | yes | yes |
  | `G+` | `Good Plus (G+)` | yes | yes |
  | `G` | `Good (G)` | yes | yes |
  | `F` | `Fair (F)` | yes | yes |
  | `P` | `Poor (P)` | yes | yes |
  | `Generic` | `Generic` | no | yes |
  | `Not Graded` | `Not Graded` | no | yes |
  | `No Cover` | `No Cover` | no | yes |

  The full Discogs value is what is stored. The short code is what is shown; a stored value not on
  the scale is shown as it is.
- **Cache**: `collection_instances` holds one row per copy with its grades and notes. `collection
  sync` replaces it along with `collection`, and `grade` updates the row of the copy it wrote, and caches the release's other copies as it
  read them, so that a release's copies are cached all together or not at all. A
  copy counts as graded only when both its media and sleeve are; notes do not count. While a
  cached release has no cached copy, as after the migration until the next sync, the number
  ungraded is reported as unknown.
- **Prompts**: `grade` reads the release's copies live, since the cache may be stale, and asks which
  one when there are several. It asks for the media, the sleeve and then the notes, each showing
  the current value. Enter keeps a value and `-` clears it; an unknown code, or a sleeve-only code
  for the media, is asked again. Only the fields that changed are written, one request each.
- **In `add`**: the same prompts, before the rip. The copies are read live: with one or more, the
  chosen copy is graded from its current values; with none, the new copy is graded from empty
  values if the answer was to add it, and nothing is asked otherwise. A collection that cannot be
  read is warned about, and the rip goes on. At import, after any add to the collection, the
  changes are written to the chosen copy, or to the copy just added. When the new copy's instance
  is not known, the only copy in the collection is graded; with none or several, nothing is
  written. A failure to write is a warning naming `spindle grade <id>`, never a failed import, and
  so is a failure to update the cache once Discogs has the grades, which names `collection sync`.
  The standalone `import` grades nothing.

## Database

SQLite at `/mnt/music/sorted/spindle.db`.

- `releases`: Discogs release ID, master ID, archive path, label, catalogue number, artist, title,
  origin, how it was matched, the saved review document, timestamps.
- `discs`: release, disc number, table of contents, AccurateRip disc IDs, whether AccurateRip has
  an entry for the disc, rip log, timestamps, and how long the rip took.
- `tracks`: disc, track number, CRC32 per pass, how long each of the first two passes took,
  AccurateRip checksums, verification result.
- `collection`: a cache of the owner's Discogs collection, one row per release.
- `collection_instances`: every copy in the collection, by Discogs instance ID, with its release,
  folder, media and sleeve grades and notes. A release owned twice has two rows.
- `pending_collection`: what an import owes the Discogs collection, by release, kept until done:
  whether the release is still to be added and whether that request may have been sent, and the
  grades `add` asked for, as the copy's instance ID (null for the new copy, or the only one) and
  the changed fields as JSON.

Origin is one of `cd`, `digital`, `unknown`. New rips are `cd`. Some existing releases were bought
as downloads, which is why origin is recorded.

## Commands

| Command | Does |
|---|---|
| `search --barcode X` / `--catno X` | Lists candidate CD releases, collection matches first |
| `check <id>` | Runs the duplicate check alone |
| `rip <id> [--disc N]` | Rips and verifies one disc into staging |
| `encode <id>` | Encodes staged WAVs to FLAC |
| `tag <id>` | Writes tags and cover, running the review first if none was accepted |
| `import <id>` | Moves the release into the archive and records it |
| `add --id/--barcode/--catno [--resume]` | Chains everything for one CD |
| `backfill [--redo <path>]` | Matches existing releases to Discogs IDs |
| `retag <path>` | Re-runs review, tags and naming for one existing release |
| `collection sync` | Refreshes the cached Discogs collection, grades included |
| `grade <id>` | Grades the media and sleeve of one copy of a release in the Discogs collection |
| `status` | Read-only summary of progress |
| `status --ungraded` | Also lists the collection items without both grades |
| `db rebuild` | Regenerates release rows from tags |

## Out of scope

- The MP3 mirror at `/mnt/music/sorted/compressed`.
- Discogs marketplace listings.
- Ripping hidden audio before track one. It is detected and warned about only.
- Re-encoding or AccurateRip-verifying the existing archive.
