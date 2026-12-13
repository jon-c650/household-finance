# Development

## Run the tests and a local copy

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

To click around locally without Docker, run `.venv/bin/python scripts/dev.py` and open http://localhost:5050. It uses a throwaway SQLite database in `dev/` and creates a `demo` login whose password is in `dev/settings.json`. Never use it for real data.

Tests default to isolated temporary SQLite files for fast checks. To exercise PostgreSQL, set `HOUSEHOLD_TEST_POSTGRES` to a connection string for a disposable PostgreSQL server or test database with permission to create schemas. Each test creates and drops its own schema. No institution credentials or real data are used by the tests.

## Build the image from source

`compose.yaml` uses the published image. To build from a checkout instead, add `compose.build.yaml`:

```bash
docker compose -f compose.yaml -f compose.build.yaml up -d --build --wait
```

## Deploy from a checkout

`scripts/deploy.sh user@server [/opt/stacks/household-finance]` runs the tests, makes a backup on the server, copies the code over and rebuilds from it. It's for an install you're changing yourself; everyone else updates with `install.sh`.

## How the image is published

Every push to `main` runs the tests on SQLite and PostgreSQL. When they pass, GitHub builds the image for Intel/AMD and ARM, publishes it as `ghcr.io/jon-c650/household-finance:latest` (and a `sha-…` tag per commit). Pushing a version tag such as `v1.0.0` publishes the same image as `1.0.0` and `1.0` too, and then does a fresh install with `install.sh` on a clean machine to check it works. See [.github/workflows/tests.yml](../.github/workflows/tests.yml).
