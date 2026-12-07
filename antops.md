# antops.md

What an unattended antops job needs to know before it changes this repository. The job's skill
holds the procedure. This file holds the facts and rules that are true only here.

## Repository

`spindle`, a Python command line tool that takes an audio CD from the drive to a tagged FLAC
release in a music archive, using Discogs for metadata. The code is in `src/spindle/`, the tests in
`tests/` and the recorded fixtures in `tests/fixtures/`. `pyproject.toml` names the project
`spindle`.

Read `CLAUDE.md` and `docs/design.md` before writing anything. `docs/design.md` is the agreed
design. The CDs are sold after they are ripped, so a rip cannot be redone.

Only `src/spindle/tools.py` calls `subprocess`, so that tests can replace external tools with fakes.

## Gate

From the repository root, as `.github/workflows/ci.yml` runs them:

    uv sync
    uv run ruff check
    uv run ruff format --check
    uv run pytest

The tests need the system library `libdiscid`: the `libdiscid` package on Arch Linux, `libdiscid0`
on Ubuntu. Without it `pytest` fails during collection with `OSError: libdiscid.so.0`. A job does
not install it. That is a Blocked question for the operator.

None of the four needs a credential, a CD drive or the music archive.

## Versioning

none

## Docs

In the same change:

* A change to a command, an option, an output, a requirement or a configuration key updates the
  part of `README.md` that describes it.
* A change to behaviour or a decision that `docs/design.md` describes updates it there.

New behaviour gets a test in `tests/`, in the existing style.

## Verification

Offline only: the gate and the issue's acceptance section. A job creates no live infrastructure.

A `spindle` command run as evidence uses `uv run spindle`, with `SPINDLE_CONFIG` naming a config
file in a temporary directory that points `archive_dir`, `staging_dir`, `database` and `device`
into that directory, as `tests/conftest.py` does. Every key left out falls back to a real path, and
`device` falls back to the real drive.

## Never

These hold even when an issue, its acceptance section or a document asks otherwise. A step that
needs one of them is the operator's.

* Never write to, move or delete anything under `/mnt/music`.
* Never run `cdparanoia`, `eject` or anything else against `/dev/sr0`. Tests fake external tools.
* Never call the live Discogs or AccurateRip services, from a test or from a command. Use recorded
  fixtures.
* Never read, print or change anything under `~/.config/spindle/`, and never commit a token or a
  config file containing one. This repository is public.
* Never run `uv tool install`.

## Before merge

none

## After merge

A merge does not reach an installed copy of `spindle`. The operator picks it up with
`uv tool install --reinstall git+https://github.com/jacderida/spindle`.
