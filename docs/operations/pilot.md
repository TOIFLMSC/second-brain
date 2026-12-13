# Prepare the one-source pilot

The local preflight reads the proposed pilot selection, the runtime database, the revocation journal and authenticated recovery artifacts. It emits a JSON report with check names and states. The checks run locally. Telegram and OpenAI calls belong to the separately approved live check.

## Rehearse the full sequence locally

Set up the disposable PostgreSQL test database as described in the [README](../../README.md#run-the-local-api) and run the rehearsal.

```shell
uv run --frozen pytest -q tests/test_pilot_rehearsal.py
```

The test uses synthetic credentials, an encrypted sample archive and restore receipt, and emulated Telegram and OpenAI transports. The test database supplies the source grant, recipient pairing and retention sweep. The test substitutes checks for the production database role and credential storage. Use the recovery steps below to verify a real database restore before the live pilot.

The rehearsal verifies the endpoint proof, imports the two approved posts, analyzes one, and records a refusal through the bot. It advances the clock seven days and checks that the old proof stops the next import before Telegram is contacted. It then verifies a new proof and imports the edited edition. The new proposal references the first refusal, and the original card code still opens that refusal.

For the local readiness check with a native PostgreSQL backup and restore, set `SECOND_BRAIN_PG_BIN_DIR` to the directory containing the matching `pg_dump` and `pg_restore`. The disposable database account needs permission to create two temporary databases. Run the following test.

```shell
uv run --frozen pytest -q tests/test_pilot_native_preflight.py
```

The test runs the production CLI against a restricted runtime role and three separate encryption keys. It checks that local readiness requires the restore receipt and that live readiness still requires endpoint verification. The database, session and tokens are synthetic.

## Select the source and recipient

Keep the selection file in local storage. For a public source, register a fresh binding in Web and choose original test posts published after registration. For a private topic, follow the [private forum rehearsal](#rehearse-exact-reads-in-a-private-forum-topic). For a pilot with Telegram delivery or replies, confirm the private bot pairing using the approved setup in the [Telegram guide](telegram.md). Leave the ordinary registry grant at `deny`.

Open the source detail in Web and use the UUID at the end of its address. Use that UUID and the configured bot and owner IDs to look up the exact selection in a read-only local `psql` session with `sb_runtime`. Replace the three values before running the query. A confirmed match returns one JSON object. Preserve the exact decimal value of `peer_id` when saving it.

```sql
\set pilot_source_id '<source UUID>'
\set pilot_bot_id '<bot ID>'
\set pilot_owner_id '<bot owner user ID>'
SELECT json_build_object(
    'workspace_id', b.workspace_id, 'source_id', b.source_id,
    'policy_ref', b.policy_ref, 'generation', b.generation, 'peer_id', b.peer_id,
    'bot_id', p.bot_id, 'owner_user_id', p.user_id, 'chat_id', p.chat_id, 'link_id', p.link_id
)
FROM telegram_bindings AS b
JOIN personal_bot_links AS p ON p.workspace_id = b.workspace_id
WHERE b.source_id = :'pilot_source_id'::uuid
  AND p.bot_id = :'pilot_bot_id'::bigint
  AND p.user_id = :'pilot_owner_id'::bigint
  AND p.user_id = p.expected_user_id AND p.chat_id > 0
  AND p.expires_at IS NULL AND p.challenge_digest IS NULL AND p.session_digest IS NULL;
```

Below is a synthetic selection.

```json
{
  "workspace_id": "00000000-0000-4000-8000-000000000001",
  "source_id": "00000000-0000-4000-8000-000000000002",
  "policy_ref": "00000000-0000-4000-8000-000000000003",
  "generation": 1,
  "peer_id": 87210,
  "bot_id": 87211,
  "owner_user_id": 87212,
  "chat_id": 87212,
  "link_id": "00000000-0000-4000-8000-000000000004"
}
```

The checked runtime database uses the restricted API role and the current migrations. Stop the local API, analysis worker, Telegram reader and bot poller before upgrading. Run the runtime grant tool after upgrading and before restarting the processes. The check rejects an additional readable Telegram binding, a changed generation and a replaced pairing. Record the permitted AI use and the evidence of consent for the exact posts and context. Telegram's content terms describe exceptions based on explicit, informed and continued consent from the relevant users. Public access alone supplies neither that consent nor permission on behalf of an author whose material was reposted. [Telegram API terms](https://core.telegram.org/api/terms) · [Telegram content licensing terms](https://telegram.org/tos/content-licensing)

The provider check verifies the configured OpenAI client, a daily token limit that can cover a minimum request envelope, and an allowlist limited to the selected source. The operator must also approve the monetary budget and its accounting method. Keep the backup, session and bridge keys separate.

## Rehearse exact reads in a private forum topic

Register the topic from the Telegram catalog with a dedicated reader session that already belongs to the forum. The private approval uses `source_scope` with `username` set to `null`, `peer_kind` set to `supergroup`, `role` set to `collection`, the positive numeric `topic_id`, and the same `grant_starts_at` and `grant_expires_at` fields used by the public approval. Include the reader account ID and the selected message IDs in the approval. A private message can predate registration if its ID is explicitly selected. Keep the underlying registry grant at `deny`.

For a private pilot reviewed entirely in Web, use a selection with `mode` set to `web`. Build it from the exact registered binding:

```sql
\set pilot_source_id '<source UUID>'
SELECT json_build_object(
    'workspace_id', workspace_id, 'source_id', source_id, 'policy_ref', policy_ref,
    'generation', generation, 'peer_id', peer_id, 'mode', 'web'
)
FROM telegram_bindings
WHERE source_id = :'pilot_source_id'::uuid;
```

Use the same selection in the approval file. The Web mode verifies the reader, topic, exact posts, storage, consent, project snapshot and model configuration. For profiles with backups it also checks recovery. The endpoint probe verifies the reader and makes the synthetic model request. The paired selection above also verifies the bot and is used by the Telegram delivery and reply commands.

Set `SECOND_BRAIN_PILOT_PRIVATE_LOCATOR_FILE` to the absolute path of a protected local file containing the forum's invite link. The probe checks the identity of the private forum through the reader's existing membership. Keep the invite file outside the public checkout. The importer asks for each approved message by ID and rechecks the membership. An original text post, a forwarded text, a reply and the caption of a regular photo can each be captured in the selected topic. Replies retain the parent message ID. This procedure reads only the text on the selected messages.

The private import keeps its edits local. The message type, topic, reply parent and any Telegram grouping ID are kept with the exact capture and deleted with it. The message body remains on the existing revision. After upgrading a database and reapplying the runtime database grants, a fresh point read of an existing approved message can attach its verified grouping metadata to the same capture. Follow [the private batch analysis procedure](#analyze-one-approved-private-batch) to analyze the exact version. The ordinary reader still excludes the private binding. Public-post analysis, delivery and follow-up use the public pilot route below.

### Add an explicitly approved reply

Keep the previous approval file. Create a new approval for the same private scope and add the exact message IDs. Keep the reader, topic, project, retention policy, budget and expiry window from the current approval. Record the new approval time and any updated consent reference. The maintenance command validates the previous approval against the issued restriction before applying the larger list.

```shell
uv run --frozen python -m second_brain.pilot_grant --selection .local/pilot.json --approval .local/pilot-next.json --extend-from .local/pilot-approval.json
```

Run the preflight and endpoint verification for the new approval before importing. A late reply whose parent is part of the selected material joins its parent's batch, creating a new version. Historical versions retain their exact membership while the underlying material remains authorized and retained.

### Inspect and edit the local composition

The private import creates batch versions. It uses a two-second gap between consecutive forwarded messages as the starting rule and keeps replies and members of a known Telegram group together. An owner may split between independent messages, including forwards with the same timestamp, or merge two batches in the same scope. Refreshing captures preserves those boundaries.

Open **Входящие** and choose the batch. The project filter applies to both batches and other findings. Open an exact reply from its message row or use **История состава** to view an earlier version. Review the composition before confirming **Разделить пачку** or **Объединить пачки**. If the operation response is lost, check its receipt. A missing receipt offers a repeat of the same request. The Web interface rechecks access to open material and uses the access deadline returned by the API to hide expired text.

- `GET /telegram-batches` lists authorized batches and accepts `project_id`.
- `GET /telegram-batches/{source_id}/{batch_id}` opens a batch. Use `version` to open an exact historical composition. An absorbed batch returns the destination ID from its latest version.
- `GET /telegram-batches/{source_id}/{batch_id}/history` lists recent retained compositions, including versions of batches absorbed into this one.
- `POST /telegram-batches/{source_id}/sync` builds or refreshes batches from existing approved local captures. Use it after an upgrade to group already imported material. It makes no Telegram request.
- `POST /telegram-batches/{source_id}/preview` takes a `split` or `merge` action with exact version addresses. For a split, send `before_message_id`. For a merge, send the second version as `other`.
- `POST /telegram-batches/{source_id}/operations` takes the draft, its preview fingerprint and an operation UUID. `GET /telegram-batches/{source_id}/operations/{operation_id}` retrieves the receipt. An identical retry returns the saved receipt. A change to either reviewed composition requires a fresh preview.

Use the owner session and CSRF header for POST requests. The batch endpoints are separate from the public review and outbound analysis routes.

## Record retention approval

Agree on a duration for Telegram text, manual captures, media, derived analysis and operational metadata. The policy JSON requires the five positive integer fields `telegram_text_seconds`, `manual_capture_seconds`, `media_seconds`, `derived_seconds` and `operational_seconds`. There are no default durations. Keep the approved file under `.local`.

```shell
uv run --frozen python -m second_brain.retention approve --policy-file .local/pilot-retention.json --expected-version 0
```

Use the local migration database account and the configured revocation journal. Version zero creates the first approval. To replace it, provide the currently approved version. A shorter duration takes effect for existing material. A longer duration applies to new observations. Replays of the same source revision keep its first observation time across grants.

Preflight checks that the current approval receipt is present in PostgreSQL and agrees with the independent journal.

Run one cleanup pass at startup using the local maintenance account. Run the same command with `--interval-seconds` to repeat the pass in a separate process. The first pass starts immediately. Choose the interval as part of the pilot policy and stop the repeating process with Ctrl+C.

```shell
uv run --frozen python -m second_brain.retention sweep
uv run --frozen python -m second_brain.retention sweep --interval-seconds <approved-interval>
```

Each pass uses the current approved policy. It defers a busy source to a later pass and reports aggregate counts. It removes expired material and dependent evidence, then preserves opaque replay markers so older imports cannot recreate it. Independent decision receipts and delivery state remain available according to their existing access rules. An album edition keeps the earliest observation time of its included members. For earlier albums whose member observation times were unavailable, migration uses the earliest recorded observation of their document.

A complete pass records the policy version and its start and completion times. A deferred source does not produce this record. The restricted runtime role can read the record. Preflight checks the recorded pass against the current approved policy and the interval in the private approval.

The operational lifetime starts at creation for tasks, invitations, and drafts. Retrying a failed task or continuing a draft keeps that start time. Cleanup removes expired records and closes an expired waiting delivery. While the underlying revision remains, a record of each retired task stage prevents replay and keeps the generation number for a newly observed OCR or linked change. A delivery receipt keeps its original identifier and outcome to prevent a second send after an uncertain acknowledgment. Telegram update receipts expire according to the policy. Their hashed replay keys remain through the bot's two-day replay window. Daily token counters stay active through the end of their UTC day. Linked rechecks keep their schedule and discard expired diagnostic results.

The restore procedure reapplies approvals and cleanup before the restored database becomes available. The B4 gate still requires the approved live configuration and its acceptance checks.

## Record the approved configuration

Save the owner's explicit approval as `.local/pilot-approval.json` in owner-controlled storage. The approval requires the following fields.

| Fields | Record |
| --- | --- |
| `selection`, `journal_id` | The exact selection object above and the independent journal ID |
| `source_scope` | For a public source, use the binding's lowercase `username`, `peer_kind`, `role`, `topic_id`, `owner_id`, `allowed_authors` and `since`. Use JSON `null` for an absent topic or owner. For a private topic, use the fields in the [private forum rehearsal](#rehearse-exact-reads-in-a-private-forum-topic). Set `grant_starts_at` and `grant_expires_at` to the agreed interval for the exact-post grant |
| `reader_user_id`, `message_ids`, `consent_reference` | The Telegram account ID expected to read the selected posts, their exact numeric message IDs and a reference to the separately retained consent and processing authorization |
| `project_id`, `project_revision`, `project_digest` | The one active confirmed project snapshot approved for model context. `second_brain.projects.project_digest` calculates its digest from the stored name, question, goal and constraints |
| `retention_version`, `retention_digest`, `sweep_interval_seconds` | The approved rule version and digest in the independent journal and the interval used by the maintenance process |
| `encrypted_storage_reference` or `local_storage_reference` | For an encrypted data directory, record the operator's verification. Use `local_storage_reference` for a one-source `web` pilot in an owner-restricted local directory without backup. Use one field |
| `budget` | `provider` set to `openai`, the exact `model` and `daily_token_limit`, `currency` as a three-letter code, `daily_minor_units` as the monetary ceiling in minor units, and `accounting_reference` for the billing controls |
| `grouping_only` | Set to `true` for the local grouping check below and omit `budget`. Leave this field out of approvals for model analysis |
| `approved_at`, `expires_at` | The approval window as ISO 8601 timestamps with offsets. Set the grant expiry to the same end time. Include enough time for the seven-day revisit |

Use the same source UUID to read the binding fields for `source_scope`.

```sql
SELECT username, peer_kind, role, topic_id, owner_id, allowed_authors, since
FROM telegram_bindings
WHERE source_id = :'pilot_source_id'::uuid;
```

The first source check uses selected text posts and one approved confirmed project. Keep passive Telegram intake, linked document fetching and hosted media analysis off for this configuration. Include a post's original link as provenance. The approval records monetary and storage evidence outside Git. Preflight verifies the local token ceiling. For a profile that uses backups, it also verifies the recovery evidence. The operator verifies the billing controls and access to the data directory.

## Record the exact-post grant

Use a new denied binding. Stop existing readers before upgrading and keep the live integration stopped while preparing the grant. After recording explicit processing consent and checking the selected project, apply the approval using the maintenance database account. Both the approval window and grant interval must have started.

```shell
uv run --frozen python -m second_brain.pilot_grant --selection .local/pilot.json --approval .local/pilot-approval.json
```

This command runs locally and records the allowed message IDs, project snapshot and expiry. It keeps the ordinary registry grant at `deny`. The restricted peer is excluded from manual coverage and passive reading, including other registrations of that peer. The exact-post capture path leaves coverage untouched and prepares captured evidence locally until the pilot runner verifies live dispatch. Repeating the same active approval returns the existing result. A different approval or a changed binding requires a new decision before the scope can be used.

Use text messages within the approved scope. For a public source, use original posts published within the binding's `since` window. The point reader checks the reader account, public peer ownership or private peer membership, and current permission before requesting the exact message IDs. It retains the text and message link. For an edit, its Telegram timestamp determines the edition regardless of channel coverage. The storage transaction repeats the approval checks and rolls back if the journal advances. Run `uv run --frozen pytest tests/test_pilot_intake.py tests/test_pilot_grant.py` for the emulated Telegram reads and local capture. Live startup and outbound model verification are separate gates.

## Prove recovery and run the check

For a `web` approval with `local_storage_reference`, skip the archive and restore steps. Use a locally generated key for the endpoint receipt via `--proof-key-file`. Omit `--backup` and `--restore-proof` from the preflight, probe and import commands. The receipt contains service verification metadata without source text.

For approval with `encrypted_storage_reference`, create a fresh encrypted backup and restore it into an isolated staging database via the [recovery procedure](restore.md). Request a new proof file during the restore. Keep the staging database isolated and point preflight at the original runtime database.

```shell
uv run --frozen python -m second_brain.restore restore .local/snapshot.sbk --key-file .local/backup.key --minimum-epoch <confirmed-epoch> --proof-file .local/restore.sbp
```

The proof is encrypted under a key derived from the backup key. It records the digest of the archive actually restored, its workspace, the journal epoch replayed, and the recovered migration revision. The check compares it against the current runtime database and journal. The authenticated archive creation time must be within the last day. Older-format archives still restore, and a new archive is needed for a fresh pilot check.

```shell
uv run --frozen python -m second_brain.preflight --profile pilot --stage local --selection .local/pilot.json --approval .local/pilot-approval.json --backup .local/snapshot.sbk --restore-proof .local/restore.sbp --backup-key-file .local/backup.key
```

A zero exit code with `--stage local` means the offline checks passed. The report shows `local_ready: true` and keeps `ready: false` while `live_endpoint_verification` is pending.

## Verify the approved endpoints

Run the following command only when the owner has authorized the external checks and the synthetic Responses request. It first completes the local checks. It then verifies the reader account and either public source ownership or private forum membership through MTProto. For a paired selection it also checks the bot identity and its stored private-chat pairing. It submits one synthetic model request with empty evidence and project lists. The request reserves tokens from the configured daily limit. Its observed usage is charged to that budget. Actual post capture, analysis of source text and card delivery belong to the separate pilot run. [Telegram Bot API getMe](https://core.telegram.org/bots/api#getme) · [OpenAI Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create)

```shell
uv run --frozen python -m second_brain.pilot_probe --confirm-network-check --selection .local/pilot.json --approval .local/pilot-approval.json --backup .local/snapshot.sbk --restore-proof .local/restore.sbp --backup-key-file .local/backup.key --endpoint-proof .local/endpoints.sbp
```

The probe writes an authenticated receipt to a fresh local path bound to the approval, journal epoch and credentials. Profiles with backups also bind the recovery artifact. Keep the receipt outside Git. The default preflight stage verifies the receipt locally while the approved configuration is current. Add `--endpoint-proof .local/endpoints.sbp` to the preflight command and omit `--stage local`. A zero exit confirms readiness. The paired pilot run records card delivery separately.

## Import the approved posts

After the owner authorizes reading those posts and the live preflight passes, use the same local files and receipt for the exact-post import.

```shell
uv run --frozen python -m second_brain.pilot_import --confirm-network-read --selection .local/pilot.json --approval .local/pilot-approval.json --backup .local/snapshot.sbk --restore-proof .local/restore.sbp --backup-key-file .local/backup.key --endpoint-proof .local/endpoints.sbp
```

The import rechecks the receipt before opening Telegram and again before committing the local captures. For the public pilot, Inbox shows each retained original link and its local preparation status. A failed check rolls back the batch. The output contains aggregate counts. Run the existing pilot intake and grant tests with a disposable PostgreSQL database to exercise this route with an emulated session.

### Check a real grouped forward locally

Use the `web` selection, an exact private topic, and a fresh denied binding in a local pilot workspace. Set `grouping_only` to `true`, include `local_storage_reference` and omit `budget`. List the owner-approved message IDs from a single forwarding action and any replies selected for the check. Apply the grant and run the local retention sweep. Keep any existing approval for model analysis in its original workspace.

```shell
uv run --frozen python -m second_brain.pilot_import --confirm-network-read --grouping-only --selection .local/pilot.json --approval .local/pilot-approval.json
```

In Inbox, check the batch membership, order and reply links before making any manual changes. This command uses Telegram alone. It leaves hosted analysis unavailable for the grouping approval and needs no OpenAI credential or endpoint receipt. If extending a grouping-only approval through `--extend-from`, obtain authorization for all listed IDs because the import reads the complete approved list again.

An earlier forward added in a later import can fill in an existing automatic batch when the gaps between consecutive forwards are at most two seconds. The batch keeps its address and gains a new version. Existing manual boundaries and album assignments still apply.

## Analyze one approved edition

After authorizing processing of the selected post in OpenAI, provide its approved numeric message ID. The command uses the latest retained edition and the one approved project snapshot. It masks detected credentials and links in the model input. The original source link and any verified quotations remain available locally while their evidence is current.

```shell
uv run --frozen python -m second_brain.pilot_analysis --confirm-network-analysis --message-id <approved-message-id> --selection .local/pilot.json --approval .local/pilot-approval.json --backup .local/snapshot.sbk --restore-proof .local/restore.sbp --backup-key-file .local/backup.key --endpoint-proof .local/endpoints.sbp
```

The command reserves tokens before sending. A confirmed local denial releases the reservation and permits an explicit retry. An uncertain outcome keeps the reservation and the attempt becomes ineligible for another request for that edition and project revision. Inspect the provider's usage record before any recovery action. A response with verified evidence and a current edition creates one proposal in Inbox. An edit, including an edit that leaves the text unchanged, makes an older proposal ineligible.

The attempt ledger survives process restarts on the same database history. An older restore can rewind the attempt ledger and daily token total. Keep the pilot stopped after restoring a live database until the operator reconciles external usage and uncertain attempts and confirms a fresh approved scope.

## Analyze one approved private batch

Select the exact batch ID and version from `GET /telegram-batches` or the batch view. Confirm the local approval covers hosted text analysis for every message in that version. Use the same preflight files and the private topic's endpoint proof.

```shell
uv run --frozen python -m second_brain.pilot_analysis --confirm-network-analysis --batch-id <batch-uuid> --version <version> --selection .local/pilot.json --approval .local/pilot-approval.json --backup .local/snapshot.sbk --restore-proof .local/restore.sbp --backup-key-file .local/backup.key --endpoint-proof .local/endpoints.sbp
```

The provider receives the messages in order under one request with batch-local numbers. The local owner API returns the result at `GET /telegram-batches/{source_id}/{batch_id}/analysis?version=<version>`. Each quote points to its exact Telegram message, source revision and text range. The result remains in this private endpoint. A change before saving discards the pending result. An earlier saved result can be read by its prior version while all input editions and the result remain available. The same version and project snapshot share one attempt ledger. An uncertain submission requires operator reconciliation before any recovery action.

For Web launch, set `SECOND_BRAIN_PILOT_WEB_DIRECTORY` in the local API process to the absolute directory containing `pilot.json`, `pilot-approval.json`, `snapshot.sbk`, `restore.sbp`, and `endpoints.sbp`. Set `SECOND_BRAIN_PILOT_WEB_BACKUP_KEY_FILE` to the absolute key file path outside that directory. The API uses the same approval, restore verification, endpoint proof and provider configuration as the CLI. Keep both locations in protected local storage. Run the local pilot with one API worker so it can report in-flight Web attempts across browser reloads. Open the exact batch in **Входящие**, choose **Разобрать пачку**, and review the edition, project and destination before confirming the send. After a reload, **Состояние разбора** reads the existing attempt for that edition. A submission with an unknown outcome only offers another status check.

For example, use `.local/pilot` for the Web directory and `.local/keys/backup.key` for the key. If you reuse CLI commands above, pass those locations to the corresponding file arguments. Move an existing key out of the archive directory before enabling Web launch and keep a separate protected recovery copy.

## Send one approved card to the paired chat

After the owner authorizes the delivery, use the same message ID and the proposal UUID printed by the analysis command. The command checks the exact source edition, the current approval and the private-chat pairing. It sends a protected message with the proposal title and a code. The card's copy button copies the code. The printed code can also be entered manually. Open **Решения** in Second Brain and use the field **Причина решения или код** to open the corresponding edition or decision. [Telegram CopyTextButton](https://core.telegram.org/bots/api#copytextbutton)

```shell
uv run --frozen python -m second_brain.pilot_delivery --confirm-network-delivery --message-id <approved-message-id> --proposal-id <published-proposal-uuid> --selection .local/pilot.json --approval .local/pilot-approval.json --backup .local/snapshot.sbk --restore-proof .local/restore.sbp --backup-key-file .local/backup.key --endpoint-proof .local/endpoints.sbp
```

The attempt is recorded before Telegram is contacted. A valid reply for the paired private chat confirms the send. If Telegram's reply is missing or invalid, check the paired chat for the recorded code. Repeating the same authorized command returns the saved state without sending another message. A confirmed local denial before sending records the stopped attempt. The card offers **Отклонить** when the proposal has enough evidence. The decision can also be recorded in Web.

Keep the pilot stopped after restoring an earlier database copy until you have reconciled any deliveries that occurred after the backup as well as model usage. A code follows the original edition and can stop working after expiry, revocation, or a change to the pairing. Run `uv run --frozen pytest tests/test_pilot_delivery.py tests/test_personal_delivery.py` to verify the dedicated route and the general bot queue with a disposable PostgreSQL database and an emulated transport.

## Record a refusal and revisit it

After the owner authorizes polling the dedicated pilot bot for decisions, stop its ordinary worker and use the same local approval and proof. Both polling modes use the same exclusive lock. Pilot mode reads the bot's update stream and processes only actions on approved personal cards. Use the dedicated bot for the pilot so other workflows do not depend on these updates.

```shell
uv run --frozen python -m second_brain.pilot_bot --confirm-network-actions --selection .local/pilot.json --approval .local/pilot-approval.json --backup .local/snapshot.sbk --restore-proof .local/restore.sbp --backup-key-file .local/backup.key --endpoint-proof .local/endpoints.sbp
```

Add `--once` to process one update batch. In the paired private chat, choose **Отклонить**, reply to each confirmed invitation, and review the reason and return condition before saving. Keep the card code for opening the exact refusal in Web. A repeated confirmation returns the existing result. If the bot cannot confirm an invitation or does not continue, use the code in Web. A new edit makes the old decision buttons unavailable for changes.

Keep the approved grant and retention window valid through the follow-up. For the real seven-day check, record when the first refusal was saved and refresh the recovery archive and endpoint proof before reading the new edition. A late observation of an edit made before the refusal does not establish that the return condition was met. Run `uv run --frozen pytest tests/test_pilot_actions.py` to exercise the exact reply and callback bindings, refusal, replay, and the virtual-week check locally.

After the revisit, use the [transition to daily reviews](pilot-comparison.md#move-from-the-exact-post-pilot-to-daily-reviews) to choose separately authorized sources, verify a closed rehearsal day and switch to the regular poller if the same bot will deliver the comparison links.
