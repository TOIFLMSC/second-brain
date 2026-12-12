# Second Brain

Second Brain turns selected findings into decisions you can revisit. A review links a source, an open question in one project and a proposed check. The decision log records the reason and the evidence available at the time.

The local API supports owner setup, sign-in, project drafts and explicit confirmation. The repository includes synthetic evaluation cases. The decision route and integrations are in development.

```mermaid
flowchart LR
    Source[Selected source] --> Capture[Capture and check permissions]
    Capture --> Evidence[Evidence and project question]
    Evidence --> Review[Owner review]
    Review --> Log[Decision log]
    Log --> Revisit[Revisit on new evidence]
```

In a synthetic example, a reminder tool gets a new export option. A project lacks a way to restore its reminders. Second Brain can propose testing the export with sample reminders and record why the owner postponed it. A later source revision can reopen that decision if it addresses the original reason.

Source adapters are planned for selected public sources where processing is permitted. Personal data, session files and actual integration credentials belong in the operator's local environment.

## Check a clone

Use Git and Python 3.12. Run from the repository root.

```shell
python -m unittest discover -s tests -p test_public.py
python tools/check_public.py
python tools/check_public.py --history
python tools/check_cases.py fixtures/demo.jsonl
```

Read [CONTRIBUTING.md](CONTRIBUTING.md) for the UI workflow and [SECURITY.md](SECURITY.md) for reporting a security issue.
The [evaluation rubric](docs/evaluation/rubric.md) describes the cases and how they are scored.

## Run the local API

Use Python 3.12, uv and PostgreSQL 17. Docker Compose can start PostgreSQL on `127.0.0.1:55432`. On Windows, an isolated native PostgreSQL cluster on loopback works too.

1. Copy the database settings from [.env.example](.env.example). Set a fresh local database password and start the database with `docker compose up -d db` if you use Compose. Create a separate disposable database with a name ending in `_test` for the backend suite.
2. Connect with a PostgreSQL administrator and create the restricted API role in `psql`. Run `CREATE ROLE sb_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;` and set its password using `\password sb_runtime`. Keep that role separate from the account that owns the database schema.
3. Use `postgresql+psycopg` URLs to loopback addresses. Set `SECOND_BRAIN_MIGRATION_DATABASE_URL` to the migration account and `SECOND_BRAIN_DATABASE_URL` to the `sb_runtime` account. Run `uv sync --frozen`, `uv run --frozen alembic upgrade head` and `uv run --frozen python tools/grant_db_runtime.py`.
4. Set `SECOND_BRAIN_BOOTSTRAP_TOKEN` to a random value of at least 32 characters for first setup. Run `uv run --frozen uvicorn second_brain.app:create_default_app --factory --host 127.0.0.1`. The API schema is available at `http://127.0.0.1:8000/openapi.json`.
5. From a local HTTP client that retains cookies, submit JSON with `token` and a strong `passphrase` to `POST /owner/bootstrap`. Restart the service without the bootstrap token after setup. Future sign-in uses `POST /session` with the passphrase. Use the response field `csrf_token` as the value of the `X-CSRF-Token` header for project writes and logout.

For `uv run --frozen pytest -q`, set `SECOND_BRAIN_TEST_DATABASE_URL` to a migration account for the disposable test database and `SECOND_BRAIN_TEST_RUNTIME_PASSWORD` to the test server's restricted role password. Run `uv run --frozen ruff check .` and `uv run --frozen mypy src` for the remaining backend checks.

## Capture and prepare

The local API accepts material from a registered manual source with a current grant. The capture request names the source and grant, supplies an external document key and a delivery key, and includes the source revision order and occurrence time. The server records when it observed the capture. Repeating the same delivery returns the existing receipt. A reference-only capture stores its origin URL and creates no analysis job.

Initialize the independent revocation journal after signing in as the local owner. Use the commands in [Restore and revocation](docs/operations/restore.md) before enabling capture or the worker.

Each observed position in the source timeline keeps its own evidence record. Consecutive matching content skips preparation. A late position can reveal a transition and schedule preparation for the now-distinct successor. Existing receipts retain their original status. The predecessor first observed and the predecessor known at a later cutoff can differ.

`uv run --frozen pytest tests/test_capture.py -q` provisions synthetic sources in the test database and exercises the capture route, revisions and concurrent job claims.

Run `uv run --frozen python -m second_brain.worker --once` to process at most one available preparation job. This stage verifies the reference to permitted material locally. Signed-in owners can inspect exhausted jobs at `GET /captures/jobs/failed`.
