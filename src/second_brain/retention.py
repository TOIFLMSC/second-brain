"""Record operator-approved retention and run local maintenance."""

import argparse
import json
import os
from datetime import datetime
from pathlib import Path
from time import sleep
from uuid import UUID

from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from second_brain.backup import backup_url
from second_brain.db import Owner
from second_brain.retention_policy import RetentionApproval, RetentionRules
from second_brain.retention_sweep import sweep_local
from second_brain.revocation_journal import JournalConfig, JournalUnavailable
from second_brain.revoke import checked_journal, record_retention_receipts, trusted_snapshot
from second_brain.settings import configured_journal

MAX_POLICY_BYTES = 4096


def approve(
    db: Session, config: JournalConfig, workspace_id: UUID, rules: RetentionRules,
    *, expected_version: int, now: datetime | None = None,
) -> RetentionApproval:
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"second-brain:retention:{workspace_id}"},
    ).close()
    journal, _ = checked_journal(db, config, workspace_id)
    entry = journal.approve_retention(rules, expected_version=expected_version, now=now)
    snapshot = trusted_snapshot(db, journal, minimum_epoch=entry.epoch)
    record_retention_receipts(db, journal, snapshot)
    trusted_snapshot(db, journal, minimum_epoch=entry.epoch)
    return entry


def load_rules(path: Path) -> RetentionRules:
    with path.open("rb") as stream:
        body = stream.read(MAX_POLICY_BYTES + 1)
    if len(body) > MAX_POLICY_BYTES:
        raise ValueError("Invalid retention rules")
    return RetentionRules.model_validate(json.loads(body, object_pairs_hook=unique_policy_fields))


def unique_policy_fields(items: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError("Duplicate retention policy field")
    return fields


def main() -> None:
    parser = argparse.ArgumentParser(description="Maintain local Second Brain retention")
    commands = parser.add_subparsers(dest="action", required=True)
    command = commands.add_parser("approve")
    command.add_argument("--policy-file", type=Path, required=True)
    command.add_argument("--expected-version", type=int, required=True)
    sweep = commands.add_parser("sweep")
    sweep.add_argument("--interval-seconds", type=int, default=0, help="repeat after this interval, or run once with zero")
    args = parser.parse_args()
    if args.action == "sweep" and not 0 <= args.interval_seconds <= 86400:
        parser.error("--interval-seconds must be between 0 and 86400")
    try:
        config = configured_journal()
        if config is None:
            raise JournalUnavailable("Configure the revocation journal before maintaining retention")
        url = backup_url(os.environ["SECOND_BRAIN_MIGRATION_DATABASE_URL"])
        engine = create_engine(url, hide_parameters=True, connect_args={"passfile": os.devnull})
        try:
            with Session(engine) as db, db.begin():
                workspace_id = db.scalar(select(Owner.workspace_id))
                if workspace_id is None:
                    raise JournalUnavailable("Configure the local owner before maintaining retention")
                if args.action == "approve":
                    approved = approve(
                        db, config, workspace_id, load_rules(args.policy_file), expected_version=args.expected_version,
                    )
            if args.action == "approve":
                print(f"Retention version {approved.version} recorded at journal epoch {approved.epoch}.")
            else:
                factory = sessionmaker(engine)
                while True:
                    retired, skipped = sweep_local(factory, config, workspace_id)
                    print(f"Retired {retired} source editions and deferred {skipped} sources.", flush=True)
                    if args.interval_seconds == 0:
                        if skipped:
                            raise JournalUnavailable("Another transaction is using a source")
                        break
                    sleep(args.interval_seconds)
        finally:
            engine.dispose()
    except KeyboardInterrupt:
        return
    except (ValueError, KeyError, OSError, RuntimeError, SQLAlchemyError):
        parser.exit(1, "Retention maintenance failed. Check the approved policy, journal and maintenance database.\n")


if __name__ == "__main__":
    main()
