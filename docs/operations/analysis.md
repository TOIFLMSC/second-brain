# Grounded text analysis

The capture worker can match a permitted text revision against the confirmed project snapshots in the same workspace. It stores a hypothesis only after checking its quoted fragments against the source text. The result appears in the existing idea and inbox API. A source revocation or publication deletion removes the quotation fragments together with the proposal content.

The worker's ordinary local preparation remains available with no provider configured. To enable the OpenAI Responses provider, apply the current database migrations, rerun `python tools/grant_db_runtime.py`, and set the following only in the worker environment.

| Variable | Value |
|---|---|
| `SECOND_BRAIN_ANALYSIS_PROVIDER` | `openai` |
| `OPENAI_API_KEY` | API key supplied through the worker's local environment |
| `SECOND_BRAIN_OPENAI_MODEL` | Model available to that API project with Structured Outputs |
| `SECOND_BRAIN_HOSTED_ANALYSIS_SOURCES` | Comma-separated Second Brain source UUIDs approved for hosted processing |
| `SECOND_BRAIN_ANALYSIS_DAILY_TOKEN_LIMIT` | Positive daily token allocation per workspace in UTC |

Enabling the provider authorizes transmission of approved source text and the current confirmed project names, questions, goals and constraints. The worker also requires a current analyze grant. It keeps the origin URL local and masks links and detected credentials in the submitted text. The API request uses `store=false` and supplies no tools. [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create) · [Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs)

The local allocation reserves twenty percent for manually selected captures from manual sources. The worker reserves an estimate before each request and reconciles it with reported usage when available. It retains the reservation if the outcome is unknown. This allocation tracks tokens locally. API billing follows the provider's [pricing](https://openai.com/api/pricing/).

Run `uv run --frozen python -m second_brain.worker` to process the queue or add `--once` to process one available job. Previously completed preparation jobs do not replay automatically after enabling analysis. The text stage uses the saved revision. Media download, OCR, fetching linked documents and reconsidering earlier refusal reasons are separate stages.

Tests use a local provider fixture and an HTTP transport double. They do not require a key or send a request to an external model.
