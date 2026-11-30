# spindle

Read [docs/design.md](docs/design.md) first. It is the agreed design.

## Checks

```sh
uv run ruff check
uv run ruff format --check
uv run pytest
```

## Safety rules

- Never write to, move or delete anything under `/mnt/music`. Tests use temporary directories.
- Never run `cdparanoia`, `eject` or anything else against `/dev/sr0`. Tests fake external tools.
- Never call the live Discogs or AccurateRip services from tests. Use recorded fixtures.
- Never commit a token or a config file containing one.

## Conventions

- Only `src/spindle/tools.py` calls `subprocess`, so tests can replace external tools with fakes.
- Every change goes on a branch and through a pull request.
