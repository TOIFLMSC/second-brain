"""Provision the owner-selected source for manual captures using the maintenance role."""

import argparse
import json
import os
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from second_brain.backup import backup_url
from second_brain.capture_models import Grant, Source
from second_brain.db import Owner
from second_brain.policy import AccessMode
from second_brain.revocation_journal import JournalConfig, JournalUnavailable
from second_brain.revoke import checked_journal
from second_brain.settings import configured_journal
from second_brain.source_access import manual_analysis_grants

EXPIRY_ERROR = "Enter a future ISO 8601 expiry with a UTC offset."


class ManualSourceUnavailable(ValueError):
    pass


def provision(db: Session, config: JournalConfig | None, expires_at: datetime) -> dict[str, str]:
    workspace = db.scalar(select(Owner.workspace_id))
    if workspace is None:
        raise ManualSourceUnavailable("Initialize the local owner before provisioning a manual source.")
    # Serialize provisioning without blocking foreign-key checks on the owner row.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {
        "key": f"second-brain:manual-source:{workspace}",
    }).close()
    journal, snapshot = checked_journal(db, config, workspace)
    with journal.guard_epoch(snapshot.epoch):
        now = datetime.now(UTC)
        if expires_at.utcoffset() is None or expires_at <= now:
            raise ManualSourceUnavailable(EXPIRY_ERROR)
        existing = db.scalars(manual_analysis_grants(workspace, snapshot, now).limit(2)).all()
        if len(existing) > 1:
            raise ManualSourceUnavailable("Manual capture grants overlap. Review the existing grants before retrying.")
        if existing:
            grant = existing[0]
        else:
            if db.scalar(manual_analysis_grants(workspace, snapshot, now, before=expires_at).limit(1)) is not None:
                raise ManualSourceUnavailable("Manual capture grants overlap. Review the existing grants before retrying.")
            source_id = uuid4()
            db.add(Source(workspace_id=workspace, id=source_id, kind="manual", enabled=True, is_public=True))
            db.flush()
            grant = Grant(workspace_id=workspace, source_id=source_id, id=uuid4(), mode=AccessMode.ANALYZE.value,
                          starts_at=now, expires_at=expires_at)
            db.add(grant)
        receipt = {"source_id": str(grant.source_id), "policy_ref": str(grant.id),
                   "expires_at": grant.expires_at.astimezone(UTC).isoformat()}
        db.commit()
    return receipt


def parse_expiry(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(EXPIRY_ERROR) from None
    if result.utcoffset() is None or result <= datetime.now(UTC):
        raise argparse.ArgumentTypeError(EXPIRY_ERROR)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Provision the local source for manual captures.",
                                     epilog="An existing active grant is returned with its current expiry.")
    parser.add_argument("--expires-at", metavar="TIME", type=parse_expiry, required=True,
                        help="Future ISO 8601 time with a UTC offset.")
    args = parser.parse_args()
    try:
        config = configured_journal()
    except ValueError:
        parser.exit(1, "Initialize and configure the local revocation journal.\n")
    if config is None:
        parser.exit(1, "Initialize and configure the local revocation journal.\n")
    try:
        url = backup_url(os.environ["SECOND_BRAIN_MIGRATION_DATABASE_URL"])
        engine = create_engine(url, hide_parameters=True, connect_args={"passfile": os.devnull, "connect_timeout": 4})
        try:
            with Session(engine) as db:
                receipt = provision(db, config, args.expires_at)
        finally:
            engine.dispose()
    except ManualSourceUnavailable as error:
        parser.exit(1, f"{error}\n")
    except JournalUnavailable:
        parser.exit(1, "Initialize and configure the local revocation journal.\n")
    except (ValueError, KeyError, OSError, RuntimeError, SQLAlchemyError):
        parser.exit(1, "Check the local migration database URL and maintenance role.\n")
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
