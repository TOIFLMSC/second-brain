import argparse
import os
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine, delete, select, update
from sqlalchemy.orm import Session

from second_brain.backup import backup_url, create_key, read_key, restore_backup, write_backup
from second_brain.brief_models import BriefRestoreFence, BriefSchedule
from second_brain.brief_schedule import TIMEZONE, report_day
from second_brain.db import Owner, OwnerSession
from second_brain.retention_sweep import sweep_recovered
from second_brain.revocation_journal import Journal, JournalUnavailable
from second_brain.revocation_models import PublicationDeletionReceipt, RevocationReceipt
from second_brain.revoke import (
    apply_publication_deletion,
    apply_tombstone,
    record_retention_receipts,
    trusted_snapshot,
)
from second_brain.rss_models import RssSubscription
from second_brain.settings import configured_journal
from second_brain.telegram.bot_models import PersonalBotDraft, PersonalBotLink


def replay(
    db: Session, journal: Journal, *, minimum_epoch: int, reset_sessions: bool = True
) -> int:
    """Apply receipts in an isolated database before any runtime consumer can read it."""
    workspace_id = db.scalar(select(Owner.workspace_id))
    if workspace_id != journal.workspace_id:
        raise JournalUnavailable("Restored workspace does not match the revocation journal")
    snapshot = trusted_snapshot(db, journal, minimum_epoch=minimum_epoch)
    applied_publications = set(db.scalars(
        select(PublicationDeletionReceipt.receipt_id).where(PublicationDeletionReceipt.workspace_id == workspace_id)
    ))
    # Resolve album membership before a source-wide purge removes its document map.
    for deletion in snapshot.deletions:
        if deletion.receipt_id not in applied_publications:
            apply_publication_deletion(db, journal, deletion)
    applied = set(
        db.scalars(
            select(RevocationReceipt.source_id).where(
                RevocationReceipt.workspace_id == workspace_id
            )
        )
    )
    for entry in sorted(snapshot.entries, key=lambda value: value.source_id):
        if entry.source_id not in applied:
            apply_tombstone(db, journal, entry)
    record_retention_receipts(db, journal, snapshot)
    sweep_recovered(db, journal, snapshot)
    if reset_sessions:
        schedule = db.get(BriefSchedule, workspace_id)
        fence = report_day(datetime.now(UTC), schedule.timezone if schedule is not None else TIMEZONE)
        existing_fence = db.get(BriefRestoreFence, workspace_id)
        if existing_fence is None:
            db.add(BriefRestoreFence(workspace_id=workspace_id, blocked_through=fence))
        else:
            fence = max(fence, existing_fence.blocked_through)
            existing_fence.blocked_through = fence
        if schedule is not None:
            # An older archive may predate the most recent attempted send.
            # Prevent reopening today's slot even after a new chat is confirmed.
            if schedule.last_run_day is None or schedule.last_run_day < fence:
                schedule.last_run_day = fence
            schedule.state, schedule.next_due_at = "paused", None
            schedule.version += 1
        db.execute(update(RssSubscription).where(
            RssSubscription.workspace_id == workspace_id, RssSubscription.address.is_not(None),
        ).values(paused=True, state="paused", generation=RssSubscription.generation + 1,
                 lease_id=None, lease_until=None, etag=None, last_modified=None, sample_keys=None)).close()
        db.execute(delete(PersonalBotDraft).where(PersonalBotDraft.workspace_id == workspace_id))
        db.execute(delete(PersonalBotLink).where(PersonalBotLink.workspace_id == workspace_id))
        db.execute(delete(OwnerSession).where(OwnerSession.workspace_id == workspace_id))
    if trusted_snapshot(db, journal, minimum_epoch=snapshot.epoch).epoch != snapshot.epoch:
        raise JournalUnavailable("Revocation journal advanced during restore")
    return snapshot.epoch


def main() -> None:
    parser = argparse.ArgumentParser(description="Maintain local Second Brain recovery artifacts")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("create-key").add_argument("path", type=Path)
    commands.add_parser("init-journal").add_argument("path", type=Path)
    for action in ("backup", "restore"):
        command = commands.add_parser(action)
        command.add_argument("path", type=Path)
        command.add_argument("--key-file", required=True, type=Path)
        command.add_argument("--pg-bin", type=Path)
        if action == "restore":
            command.add_argument("--minimum-epoch", type=int, required=True)
            command.add_argument("--proof-file", type=Path)
    args = parser.parse_args()
    if args.action == "create-key":
        create_key(args.path)
    elif args.action == "init-journal":
        url = backup_url(os.environ["SECOND_BRAIN_MIGRATION_DATABASE_URL"])
        engine = create_engine(url, hide_parameters=True)
        try:
            with engine.connect() as conn:
                workspace_id = conn.scalar(select(Owner.workspace_id))
                if workspace_id is None:
                    raise JournalUnavailable("Configure the local owner before initializing")
            journal = Journal.initialize(args.path, workspace_id)
            print(f"Journal ID: {journal.journal_id}")
        finally:
            engine.dispose()
    else:
        config = configured_journal()
        if config is None:
            raise JournalUnavailable("Revocation journal is not configured")
        key = read_key(args.key_file)
        if args.action == "backup":
            manifest = write_backup(
                os.environ["SECOND_BRAIN_MIGRATION_DATABASE_URL"],
                args.path,
                key,
                config,
                bin_dir=args.pg_bin,
            )
            print(f"Encrypted backup written at epoch {manifest.epoch}.")
        else:
            epoch = restore_backup(
                os.environ["SECOND_BRAIN_RESTORE_DATABASE_URL"],
                args.path,
                key,
                config,
                minimum_epoch=args.minimum_epoch,
                bin_dir=args.pg_bin,
                proof_file=args.proof_file,
            )
            print(f"Isolated restore complete at epoch {epoch}. Runtime access remains disabled.")


if __name__ == "__main__":
    main()
