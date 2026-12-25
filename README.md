# spindle

A command line tool that takes an audio CD from the drive to a tagged FLAC release in a music
archive, using [Discogs](https://www.discogs.com) for metadata. It rips with `cdparanoia`, verifies
the rip, encodes with `flac`, tags, and records what it did in a SQLite database.

The project is at an early stage. These commands are implemented:

- `spindle search --barcode <digits>` or `--catno <text>`, optionally narrowed with `--artist` and
  `--title`, lists matching CD releases on Discogs. `*` marks one in your collection.
- `spindle collection sync` caches your Discogs collection, including each copy's media and sleeve
  grades and notes. The first run fetches each CD to get its barcodes, so it takes about a minute
  for every 60 CDs.
- `spindle grade <discogs-id>` grades a release in your Discogs collection, of any format. It asks
  which copy if you own more than one, then for the media condition, the sleeve condition and the
  notes, each showing the current value: type a short code such as `VG+` or `NM`, press Enter to
  keep the value or type `-` to clear it. The changes are written to the Discogs collection, which
  holds the grades, and to the local cache.
- `spindle rip <discogs-id> [--disc N]` rips the audio tracks of the disc in the drive into
  `<staging_dir>/<discogs-id>/CD<N>/`. Each track is checked against
  [AccurateRip](http://www.accuraterip.com); a track AccurateRip does not confirm, or any track of a
  disc it does not know, is ripped a second time and the passes compared. `--no-accuraterip` skips
  the lookup and always rips twice. `--force` replaces a completed rip. It ends by naming the
  tracks AccurateRip did not confirm, so that none of them scrolls past unnoticed.
- `spindle encode <discogs-id>` encodes the staged WAVs to FLAC, keeping the WAVs. FLACs that are
  already up to date are left alone.
- `spindle tag <discogs-id>` writes the tags and the cover into the staged FLACs and renames them.
  If no accepted review matches the staged discs, it first shows a summary of the Discogs metadata
  to accept, edit (as TOML, in `$VISUAL`, `$EDITOR` or `nvim`) or quit. `--review` asks even when
  one does match. `--yes` accepts without asking, and fails if an edit would be needed.
- `spindle check <discogs-id>` says whether a release is already in the archive: `present`,
  `placeholder`, `other-pressing`, `possible-match` or `absent`. It exits 1 for `present`, 2 if it
  cannot tell, and 0 otherwise.
- `spindle import <discogs-id>` moves a tagged release into the archive, records it and deletes its
  staging directory, WAVs included. It will not put files beside existing FLACs without `--force`.
  If the release is not in your Discogs collection it offers to add it; `--yes` skips the question
  and does not add.
- `spindle add --id <discogs-id>`, `--barcode <digits>` or `--catno <text>` does all of the above
  for the CD in the drive, asking every question before it starts ripping, the media and sleeve
  grades and notes included. The grades are saved to your Discogs collection when the release is
  imported, to the copy added then if it was not already there. For a set, it ejects
  after each disc and prints the command for the next, ending with `--disc N`. After a failure,
  `--resume` carries on from what is staged. Once the release is imported it names the unconfirmed
  tracks of every one of its discs, including the discs ripped by earlier runs.
- `spindle status` summarises progress, including how many collection items are not yet graded.
  `--missing` lists the collection CDs not yet archived, and `--ungraded` lists the items without
  both a media and a sleeve grade.
- `spindle db rebuild` records the releases already in the archive in the database.

Unconfirmed results are the only thing spindle colours, in those blocks and in the `status`
counts: yellow for `self-verified`, red for `unverified`. Setting `NO_COLOR` to anything non-empty
turns it off, and the codes are left out anyway when the output is not a terminal.

`backfill` and `retag` are not implemented yet. See [docs/design.md](docs/design.md).

## Requirements

- Linux with a CD drive
- [uv](https://docs.astral.sh/uv/) and Python 3.13 or later
- `libdiscid`, `cdparanoia`, `flac` and `eject`

On Arch Linux:

```sh
sudo pacman -S uv libdiscid cdparanoia flac util-linux
```

## Install

```sh
uv tool install git+https://github.com/jacderida/spindle
spindle --help
```

To work on the code instead:

```sh
git clone git@github.com:jacderida/spindle.git
cd spindle
uv sync
uv run spindle --help
```

## Configuration

spindle reads `~/.config/spindle/config.toml`. Set `SPINDLE_CONFIG` to use a different file, which
must then exist. Every key is optional; these are the defaults:

```toml
archive_dir = "/mnt/music/sorted/archive"
staging_dir = "/mnt/music/incoming/wav"
database    = "/mnt/music/sorted/spindle.db"
device      = "/dev/sr0"
read_offset = 6   # drive read offset in samples; +6 is AccurateRip's figure for the iHAS124 E

[discogs]
token = "your-personal-access-token"   # no default
```

A Discogs token is needed only by commands that call Discogs. Create one under Settings, then
Developers, on Discogs. The `DISCOGS_TOKEN` environment variable takes precedence over the file.
Because the file holds a secret, restrict it with `chmod 600`.

## Checks

```sh
uv run ruff check
uv run ruff format --check
uv run pytest
```

## Licence

[MIT](LICENSE)
