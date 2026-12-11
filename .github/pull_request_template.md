## What and why

## How it was tested
- [ ] `ruff check . && ruff format --check .`
- [ ] `mypy src`
- [ ] `pytest`
- [ ] live check against a real Muse (if the Muse layer changed): which tests, results

## Checklist
- [ ] OpenAPI spec (`src/muse_gateway/openapi.py`) and `docs/api.md` updated for API changes
- [ ] `.env.example` and docs updated for new settings
- [ ] `CHANGELOG.md` entry
- [ ] no tokens, hostnames, IPs or personal data in code, tests, fixtures or docs
