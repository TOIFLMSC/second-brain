import argparse
import logging
from datetime import UTC, datetime, timedelta
from time import sleep

from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.extract import AnalysisInvalid
from second_brain.analysis.processor import analyze_lease
from second_brain.analysis.provider import AnalysisRuntime, ProviderUnavailable
from second_brain.analysis.recheck import RecheckRuntime, run_recheck_once
from second_brain.db import Owner
from second_brain.jobs import LOCAL_PREPARATION, Lease, claim, complete, owns_lease, retry, settle
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.revocation_journal import JournalConfig, JournalUnavailable
from second_brain.revoke import can_publish, checked_journal
from second_brain.rss_fetch import RssFetcher
from second_brain.rss_reader import run_due_feed
from second_brain.settings import Settings

logger = logging.getLogger(__name__)


def prepare(factory: sessionmaker[Session], lease: Lease, config: JournalConfig | None) -> None:
    scope = CaptureScope(lease.workspace_id, lease.source_id, lease.policy_ref)
    with factory.begin() as db:
        if not can_publish(db, config, [EvidenceRef(scope, lease.revision_id)], AccessMode.ANALYZE):
            settle(db, lease, state="failed", reason="grant_unavailable")
            return
        # A4 only verifies that a permitted revision exists. Analysis is a later stage.
        _, snapshot = checked_journal(db, config, lease.workspace_id)
        if owns_lease(db, lease, snapshot):
            complete(db, lease)


def run_once(
    factory: sessionmaker[Session], config: JournalConfig | None = None, *, analysis: AnalysisRuntime | None = None,
) -> bool:
    if config is None:
        return False
    with factory.begin() as db:
        workspace_id = db.scalar(select(Owner.workspace_id))
        snapshot = None
        if workspace_id is not None:
            try:
                _, snapshot = checked_journal(db, config, workspace_id)
            except JournalUnavailable:
                pass  # The leased job is postponed by the existing journal failure path below.
        lease = claim(
            db, now=datetime.now(UTC), snapshot=snapshot,
            ocr_sources=analysis.ocr_sources if analysis is not None else frozenset(),
            linked_sources=analysis.hosted_sources if analysis is not None and analysis.fetcher else frozenset(),
            native_pdf_analysis_sources=analysis.native_pdf_sources if analysis is not None else frozenset(),
            slow_analysis_sources=analysis.fetcher.pdf_ocr_sources if analysis is not None and analysis.fetcher
            else frozenset(),
        )
    if lease is None:
        return False
    try:
        if lease.stage != LOCAL_PREPARATION and analysis is not None and (
            analysis.hosted_sources is None or lease.source_id in analysis.hosted_sources
        ):
            analyze_lease(factory, lease, config, analysis)
        else:
            prepare(factory, lease, config)
    except AnalysisInvalid:
        with factory.begin() as db:
            settle(db, lease, state="failed", reason="analysis_invalid")
    except JournalUnavailable:
        with factory.begin() as db:
            settle(
                db,
                lease,
                state="ready",
                reason="journal_unavailable",
                delay=timedelta(seconds=15),
                refund_attempt=True,
            )
    except (OperationalError, ProviderUnavailable):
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
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--recheck-linked", action="store_true", help="run periodic linked citation rechecks")
    mode.add_argument("--poll-rss", action="store_true", help="check due owner-registered RSS feeds")
    args = parser.parse_args()
    settings = Settings.from_env()
    rechecks = RecheckRuntime.from_env() if args.recheck_linked else None
    if (rechecks is not None or args.poll_rss) and settings.revocations is None:
        parser.error("Scheduled source checks require the local revocation journal")
    analysis = AnalysisRuntime.from_env() if rechecks is None and not args.poll_rss else None
    engine = create_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        if args.poll_rss and settings.revocations is not None:
            fetcher = RssFetcher()
            while True:
                try:
                    work = run_due_feed(factory, settings.revocations, fetcher)
                except (JournalUnavailable, OperationalError):
                    logger.warning("RSS check deferred until local state is available")
                    work = False
                if args.once:
                    return
                if not work:
                    sleep(15)
        if rechecks is not None and settings.revocations is not None:
            while True:
                run_recheck_once(factory, settings.revocations, rechecks)
                if args.once:
                    return
                sleep(15)
        if args.once:
            run_once(factory, settings.revocations, analysis=analysis)
            return
        while True:
            if not run_once(factory, settings.revocations, analysis=analysis):
                sleep(1)
    except KeyboardInterrupt:
        return
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
