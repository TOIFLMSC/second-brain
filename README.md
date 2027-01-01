# Second Brain

Second Brain turns selected findings into decisions you can revisit. A review links a source, an open question in one project and a proposed check. The decision log records the reason and the evidence available at the time.

The local API and Web interface support sign-in, project passports, source capture, decision history, and a registry for Telegram and public RSS. The browser acceptance suite uses fictional sources. The [Telegram pilot guide](docs/operations/pilot.md) covers the local rehearsal and the steps for the first live run.

```mermaid
flowchart LR
    Source[Selected source] --> Capture[Capture and check permissions]
    Capture --> Evidence[Evidence and project question]
    Evidence --> Review[Owner review]
    Review --> Log[Decision log]
    Log --> Revisit[Revisit on new evidence]
```

In a synthetic example, a reminder tool gets a new export option. A project lacks a way to restore its reminders. Second Brain can propose testing the export with sample reminders and record why the owner postponed it. A later source revision can reopen that decision if it addresses the original reason.

Source adapters read selected public sources under the owner's confirmed processing scope. Personal data, session files and actual integration credentials belong in the operator's local environment.

## Check a clone

Use Git and Python 3.12. Run from the repository root.

```shell
python -m unittest discover -s tests -p "test_public[._]*py"
python tools/check_public.py --release
python tools/check_cases.py fixtures/demo.jsonl
```

Use a full clone for release. For [daily checks](CONTRIBUTING.md) against a confirmed published ancestor, run `python -m tools.check_daily origin/main` from the repository root.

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

### PowerShell setup

Docker Compose reads `.env` for `POSTGRES_PASSWORD`. The application, Alembic and Vite read process environment variables. Set them in the terminals that run those commands. With the Compose database already started, open the maintenance console with `docker compose exec db psql -U sb_local -d second_brain_dev` to create the runtime role in step 2.

```powershell
$env:SECOND_BRAIN_MIGRATION_DATABASE_URL = 'postgresql+psycopg://sb_local:<encoded-password>@127.0.0.1:55432/second_brain_dev'
$env:SECOND_BRAIN_DATABASE_URL = 'postgresql+psycopg://sb_runtime:<encoded-password>@127.0.0.1:55432/second_brain_dev'
```

Use the two respective passwords, URL-encoded where needed. For native PostgreSQL, use the loopback port and the maintenance account and database you created. After owner bootstrap, stop the API before `Remove-Item Env:SECOND_BRAIN_BOOTSTRAP_TOKEN`. Configure the [revocation journal](docs/operations/restore.md#set-up-the-journal) and start the API again. Pure local startup can leave the Telegram bridge and bot environment variables unset. After restarting, sign in through Web and open **Входящие** to check the application path.

## Capture and prepare

The local API accepts material from a registered manual source with a current grant. The capture request names the source and grant, supplies an external document key and a delivery key, and includes the source revision order and occurrence time. The server records when it observed the capture. Repeating the same delivery returns the existing receipt. A reference-only capture stores its origin URL and creates no analysis job.

Initialize the independent revocation journal after signing in as the local owner. Use the commands in [Restore and revocation](docs/operations/restore.md) before enabling capture or the worker.

Each observed position in the source timeline keeps its own evidence record. Consecutive matching content skips preparation. A late position can reveal a transition and schedule preparation for the now-distinct successor. Existing receipts retain their original status. The predecessor first observed and the predecessor known at a later cutoff can differ.

`uv run --frozen pytest tests/test_capture.py -q` provisions synthetic sources in the test database and exercises the capture route, revisions and concurrent job claims.

Run `uv run --frozen python -m second_brain.worker --once` to process at most one available preparation job. By default the worker verifies the reference to permitted material locally. An optional provider can [match grounded text to confirmed projects](docs/operations/analysis.md). Signed-in owners can inspect exhausted jobs at `GET /captures/jobs/failed`.

## Review a proposal and record a decision

A passport has an optional goal for compatibility with existing projects. Editing a passport leaves its last confirmed snapshot available. Confirming a changed draft creates a new snapshot. Archiving stops proposal publication and new decisions and keeps prior receipts.

- Use `GET /ideas/{id}` for the latest proposal. Set `as_of` to an ISO 8601 timestamp with an offset for the edition available at that time. The source must still be permitted when the request runs.
- Submit an owner refusal to `POST /decisions` with `proposal_id`, `expected_version`, an `action_key` UUID, a `reason` and a `return_condition`. A retry with the same fields returns the original receipt. A new action against a replaced edition returns 409. An owner can also select a confirmed project constraint by its zero-based `project_constraint_index` in place of a free-text reason.
- Read `GET /decisions/{id}` or search `GET /decisions` with `q` and an ISO calendar `date` in UTC. Revocation keeps the receipt date and status and removes the proposal and evidence-dependent text from responses and search. A selected constraint remains available from its confirmed passport.

On a disposable local environment, set `SECOND_BRAIN_ENABLE_SYNTHETIC_PROPOSALS=1` to enable `POST /testing/proposals`. It accepts an allowed `capture_id`, confirmed `project_id`, `title`, `summary` and `next_step`. Pass the same `idea_id` and a later capture from the same document to add a new edition. Requests require the owner session and CSRF. Outside this mode, the route returns 404.

## Run the Web interface

Start the local API and configure its owner account and revocation journal as above. The Web interface uses Node 24.22.3 and pnpm 11.25.0. In a separate terminal, install the locked package versions and start the local development server.

```shell
pnpm --dir web install --frozen-lockfile
pnpm --dir web dev
```

Open [the local Web interface](http://127.0.0.1:5173) and sign in with the owner's passphrase. The development server proxies API requests to `http://127.0.0.1:8000`. Set `SECOND_BRAIN_WEB_API_ORIGIN` in the Web terminal before starting it if the API uses another loopback port.

For a local Codex installation, you can [discover new projects automatically](docs/operations/codex-discovery.md) and review their drafts in Projects.

For already enrolled projects, [shared memory on Windows](docs/operations/shared-memory.md) explains the optional local MCP service, private client profiles and stdio rollback.

### Enable manual captures

After initializing the owner and journal, use the local maintenance shell to authorize the manual source for material you select and have permission to process. The PowerShell example uses a 30-day grant. Choose an expiry with a UTC offset.

```powershell
$expires = (Get-Date).ToUniversalTime().AddDays(30).ToString('o')
uv run --frozen python -m second_brain.manual_source --expires-at $expires
```

The command returns the source ID, grant ID and effective expiry. A repeat with one active grant returns that grant. After expiry or revocation a new grant has a new source ID, so earlier evidence keeps its own access history. Open **Входящие → Добавить находку** and save a permitted note with its source URL. The same manual grant supports [personal Telegram notes](docs/operations/telegram.md#capture-a-personal-note-or-question) once their approved bot workflow is active.

- `GET /inbox` returns the latest authorized proposals and captured materials with separate preparation states. It accepts a project filter, page size and continuation cursor.
- `POST /inbox/captures` takes a request UUID, title, HTTPS origin, note and optional project. The server chooses the manual grant. The same UUID and input return the original receipt.
- `POST /inbox/captures/{id}/retry` returns a failed preparation job to the queue under current authorization. Reference-only captures show the source URL without the note.
- `GET /ideas/{id}?version=1` opens that exact version under current authorization.
- **Сегодня** opens the daily brief. Follow the [daily brief guide](docs/operations/brief.md) for filters, evidence relationships and coverage states. Open **Сравнить обзоры** to rate a project-ranked and a general review for a closed day. The [review pilot guide](docs/operations/pilot-comparison.md) covers the transition from the exact-post pilot and the measured schedule.

The Sources section separates a verified Telegram identity, the current processing grant and the confirmed coverage. A new source or a change to its topic or author list requires a new processing grant. Previous evidence retains its original grant and can remain available in Inbox. The browser suite injects a directory with fictional sources. Follow the [local Telegram reader setup](docs/operations/telegram.md) for a dedicated MTProto session.

Public RSS uses the same Sources section and appears in the daily coverage. Follow [RSS setup and coverage](docs/operations/rss.md) for the polling command and supported addresses.

For browser acceptance, configure the disposable PostgreSQL test database as above. Use Playwright's installed Chromium, or set `SECOND_BRAIN_CHROME_PATH` to a local Chrome executable.

```shell
pnpm --dir web typecheck
pnpm --dir web test
pnpm --dir web build
pnpm --dir web exec playwright install chromium
pnpm --dir web exec playwright test
```

The browser suite uses loopback ports 8737 and 8738 and creates a separate synthetic test schema. It exercises the API for manual capture, version conflicts, decision search, source registration, coverage reconciliation and revocation.
