# Contributing to Eve

## Set up

Eve needs Python 3.11 or newer.

```bash
python -m venv .venv
. .venv/bin/activate
pip install --require-hashes -r requirements.lock
pip install "pytest>=8,<10"
```

## Make a change

1. Branch from `main` and keep the change to one subject.
2. Read [AGENTS.md](AGENTS.md) for the module layout, encoding rules and test
   tiers. UI changes also follow [docs/UI_DESIGN_SYSTEM.md](docs/UI_DESIGN_SYSTEM.md).
3. Schema changes are Alembic revisions under `alembic/versions/`.
4. Add a new document to [docs/README.md](docs/README.md).
5. Raise the patch number of `APP_VERSION` in `app.py` and add a
   `CHANGELOG.md` entry when code or behavior changes.

## Test

```bash
python scripts/affected_tests.py --tier 1 --changed <paths>
python scripts/check_tracked_artifacts.py
```

The pull request runs the full suite, CodeQL, Gitleaks, pip-audit and Trivy.

## Data rules

Never commit credentials, databases, backups, customer data or real server
addresses. In examples and tests use `example.com`, the `203.0.113.0/24` range
and made-up phone numbers.

Report a vulnerability as described in [SECURITY.md](SECURITY.md), not in an
issue.
