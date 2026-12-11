# Contributing

Thanks for helping. This project is small on purpose: one process, few dependencies, explicit behaviour.

## Setup

```sh
python -m venv .venv && . .venv/bin/activate
pip install "musegadget @ git+https://github.com/facebookincubator/muse-gadget-sdk@e1daf8d6da2065692204311d57d9ac4bab690e97#subdirectory=linux"
pip install -e '.[dev]'
```

`ffmpeg` must be on `PATH` for the media tests.

## Checks

```sh
ruff check . && ruff format --check . && mypy src && pytest
```

CI runs the same commands on Python 3.11-3.13.

## Tests

- `tests/test_api.py` drives the HTTP layer against `tests/fake_muse.py`, an in-memory Muse.
- `tests/test_backend_replay.py` drives the real `MuseBackend` against a fake `LinkSession` that replays a
  recorded side-chat turn (`tests/fixtures/`). New fixtures must be sanitized: replace every id, path and
  name, and never include personal content.
- Changes to the Muse layer should also be checked live with `scripts/live_e2e.py` and described in the PR.

## Guidelines

- Keep the native API and the OpenAI-compatible surface coherent; update `openapi.py` and `docs/api.md`
  together (a test fails if a route is missing from the spec).
- Errors use the OpenAI shape via `jerr()`; messages are short English sentences that tell the caller what
  to fix.
- Never log tokens or message text.
- Configuration goes through `MGW_*` variables with defaults in `config.py` and an entry in `.env.example`.
- Commit messages: imperative mood, one topic per commit.
