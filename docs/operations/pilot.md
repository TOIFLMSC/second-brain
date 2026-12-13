# Prepare the one-source pilot

The local preflight reads the proposed pilot selection, the runtime database, the revocation journal and authenticated recovery artifacts. It emits a JSON report with check names and states. Telegram and OpenAI calls belong to the separately approved live check.

## Select the source and recipient

Keep the selection file under `.local`. Populate it from the actual workspace, the registered Telegram binding, its grant and the confirmed personal bot pairing. Below is a synthetic example. Use an exact decimal integer for `peer_id`.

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

The checked runtime database uses the restricted API role and the current migrations. Stop the local API, analysis worker, Telegram reader and bot poller before upgrading. Run the runtime grant tool after upgrading and before restarting the processes. The check rejects an additional readable Telegram binding, a changed generation and a replaced pairing. A candidate source needs an active analyze grant. The owner must separately confirm the permissions for the actual source and processing operations, including any external model use. Consult the current platform terms before granting those permissions. [Telegram API terms](https://core.telegram.org/api/terms) · [Telegram content licensing terms](https://telegram.org/tos/content-licensing)

The provider check verifies the configured OpenAI client, a daily token limit that can cover a minimum request envelope, and an allowlist limited to the selected source. The operator must also approve the monetary budget and its accounting method. Keep the backup, session and bridge keys separate.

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

The operational lifetime starts at creation for tasks, invitations, and drafts. Retrying a failed task or continuing a draft keeps that start time. Cleanup removes expired records and closes an expired waiting delivery. While the underlying revision remains, a record of each retired task stage prevents replay and keeps the generation number for a newly observed OCR or linked change. A delivery receipt keeps its original identifier and outcome to prevent a second send after an uncertain acknowledgment. Telegram update receipts expire according to the policy. Their hashed replay keys remain through the bot's two-day replay window. Daily token counters stay active through the end of their UTC day. Linked rechecks keep their schedule and discard expired diagnostic results.

The restore procedure reapplies approvals and cleanup before the restored database becomes available. The B4 gate still requires the approved live configuration and its acceptance checks.

## Prove recovery and run the check

Create a fresh encrypted backup and restore it into an isolated staging database via the [recovery procedure](restore.md). Request a new proof file during the restore.

```shell
uv run --frozen python -m second_brain.restore restore .local/snapshot.sbk --key-file .local/backup.key --minimum-epoch <confirmed-epoch> --proof-file .local/restore.sbp
```

The proof is encrypted under a key derived from the backup key. It records the digest of the archive actually restored, its workspace, the journal epoch replayed, and the recovered migration revision. The check compares it against the current runtime database and journal. The authenticated archive creation time must be within the last day. Older-format archives still restore, and a new archive is needed for a fresh pilot check.

```shell
uv run --frozen python -m second_brain.preflight --profile pilot --selection .local/pilot.json --backup .local/snapshot.sbk --restore-proof .local/restore.sbp --backup-key-file .local/backup.key
```

A blocked or pending check gives a nonzero exit code. This implementation completes the local inspection. Retention enforcement, source processing approval, storage and budget approval, and live endpoint verification are still pending. The report therefore cannot authorize a live start.
