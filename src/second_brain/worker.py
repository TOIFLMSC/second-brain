import argparse
import logging
from datetime import UTC, datetime
from time import sleep

from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from second_brain.capture_models import Revision
from second_brain.captures import load_grant, lock_source
from second_brain.jobs import Lease, claim, complete, retry, settle
from second_brain.policy import AccessMode, CaptureScope, admit
from second_brain.settings import Settings

logger = logging.getLogger(__name__)


def prepare(factory: sessionmaker[Session], lease: Lease) -> None:
    scope = CaptureScope(lease.workspace_id, lease.source_id, lease.policy_ref)
    with factory.begin() as db:
        lock_source(db, scope.workspace_id, scope.source_id)
        now = datetime.now(UTC)
        if admit(scope, AccessMode.ANALYZE, load_grant(db, scope), now=now).denied:
            settle(db, lease, state="failed", reason="grant_unavailable")
            return
        # A4 only verifies that a permitted revision exists. Analysis is a later stage.
        revision_id = db.scalar(
            select(Revision.id).where(
                Revision.workspace_id == scope.workspace_id,
                Revision.source_id == scope.source_id,
                Revision.id == lease.revision_id,
                Revision.policy_ref == scope.policy_ref,
                Revision.mode == AccessMode.ANALYZE.value,
            )
        )
        if revision_id is None:
            settle(db, lease, state="failed", reason="revision_unavailable")
        else:
            complete(db, lease)


def run_once(factory: sessionmaker[Session]) -> bool:
    with factory.begin() as db:
        lease = claim(db, now=datetime.now(UTC))
    if lease is None:
        return False
    try:
        prepare(factory, lease)
    except OperationalError:
        try:
            with factory.begin() as db:
                retry(db, lease)
        except OperationalError:
            # A disconnected database leaves the lease for recovery after its deadline.
            logger.warning("Capture retry could not be recorded")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Process local Second Brain capture jobs")
    parser.add_argument("--once", action="store_true", help="claim at most one available job")
    args = parser.parse_args()
    settings = Settings.from_env()
    engine = create_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        if args.once:
            run_once(factory)
            return
        while True:
            if not run_once(factory):
                sleep(1)
    except KeyboardInterrupt:
        return
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
