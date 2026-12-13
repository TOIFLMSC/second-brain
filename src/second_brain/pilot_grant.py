"""Issue an exact-post pilot grant with the local maintenance account."""

import argparse
import os
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from second_brain.backup import backup_url
from second_brain.capture_models import Cursor, Grant, PilotSourceGrant, Revision, Source
from second_brain.pilot_approval import (
    PilotApproval,
    PilotSelection,
    PrivatePilotSourceScope,
    read_approval,
    read_selection,
    source_scope,
)
from second_brain.policy import AccessMode
from second_brain.projects import active_confirmed_snapshots, project_digest
from second_brain.retention_access import lock_retention_policy
from second_brain.revocation_journal import JournalConfig, JournalUnavailable
from second_brain.revocation_models import RetentionApprovalReceipt
from second_brain.revoke import checked_journal, is_revoked, publication_deleted
from second_brain.settings import configured_journal
from second_brain.source_access import (
    lock_source,
    lock_telegram_peer,
    pilot_restriction,
)
from second_brain.telegram.models import TelegramBinding


class PilotGrantUnavailable(ValueError):
    """The owner-approved pilot grant cannot be issued on this binding."""


def issue_grant(
    db: Session, config: JournalConfig, selection: PilotSelection, approval: PilotApproval,
    *, previous_approval: PilotApproval | None = None,
) -> bool:
    selected = approval.source_scope
    private = isinstance(selected, PrivatePilotSourceScope)
    key = selection.workspace_id, selection.source_id
    lock_telegram_peer(db, selection.workspace_id, selected.peer_kind, selection.peer_id)
    lock_source(db, *key)
    lock_retention_policy(db, selection.workspace_id)
    journal, snapshot = checked_journal(db, config, selection.workspace_id)
    now = datetime.now(UTC)
    if not approval.current(selection, journal.journal_id, now) or (
        not selected.grant_starts_at <= now or selected.grant_expires_at != approval.expires_at
        or is_revoked(snapshot, selection.source_id)
    ):
        raise PilotGrantUnavailable("The selected scope is outside the approved window")
    binding = db.get(TelegramBinding, key, populate_existing=True)
    cursor = db.get(Cursor, key, populate_existing=True)
    source = db.get(Source, key, populate_existing=True)
    if (
        binding is None or binding.paused or binding.blocked_reason is not None
        or (binding.policy_ref, binding.generation, binding.peer_id)
        != (selection.policy_ref, selection.generation, selection.peer_id)
        or cursor is None or cursor.generation != selection.generation
        or source is None or source.kind != "telegram" or source.is_public == private or not source.enabled
    ):
        raise PilotGrantUnavailable("The Telegram binding changed")
    if isinstance(selected, PrivatePilotSourceScope):
        binding_matches = (
            binding.username is None and binding.forum and binding.peer_kind == selected.peer_kind
            and binding.role == selected.role and binding.topic_id == selected.topic_id
            and binding.owner_id is None
        )
        private_identity: tuple[int | None, int | None] = (selected.topic_id, approval.reader_user_id)
    else:
        binding_matches = (
            binding.username is not None
            and source_scope(binding, selected.grant_starts_at, selected.grant_expires_at) == selected
            and (selected.role != "collection" or selected.owner_id is not None)
            and (selected.owner_id is None or selected.owner_id == approval.reader_user_id)
        )
        private_identity = (None, None)
    if (
        not binding_matches
        or any(publication_deleted(snapshot, binding.peer_kind, binding.peer_id, message) for message in approval.message_ids)
    ):
        raise PilotGrantUnavailable("The approved message scope changed")
    policy = snapshot.retention[-1] if snapshot.retention else None
    if (
        policy is None or (policy.version, policy.rules.digest) != (approval.retention_version, approval.retention_digest)
        or db.get(RetentionApprovalReceipt, (selection.workspace_id, policy.version)) is None
    ):
        raise PilotGrantUnavailable("The approved retention policy changed")
    projects = active_confirmed_snapshots(db, selection.workspace_id)
    if tuple((item.project_id, item.revision, project_digest(item)) for item in projects) != (
        (approval.project_id, approval.project_revision, approval.project_digest),
    ):
        raise PilotGrantUnavailable("The confirmed project context changed")
    grant = db.get(Grant, (*key, selection.policy_ref), populate_existing=True)
    if grant is None or grant.revoked_at is not None:
        raise PilotGrantUnavailable("The registry grant is unavailable")
    existing = pilot_restriction(db, binding)
    if existing is not None:
        same_scope = (
            existing.source_id == selection.source_id
            and (existing.policy_ref, existing.generation, existing.peer_kind, existing.peer_id)
            == (selection.policy_ref, selection.generation, binding.peer_kind, binding.peer_id)
            and (existing.project_id, existing.project_revision, existing.project_digest, existing.expires_at)
            == (approval.project_id, approval.project_revision, approval.project_digest, approval.expires_at)
            and (existing.retention_version, existing.retention_digest) == (approval.retention_version, approval.retention_digest)
            and (existing.private_topic_id, existing.private_reader_id) == private_identity
            and (grant.mode, grant.starts_at, grant.expires_at)
            == (AccessMode.DENY.value, selected.grant_starts_at, selected.grant_expires_at)
        )
        if same_scope and existing.approval_digest == approval.digest and tuple(existing.message_ids) == approval.message_ids:
            return False
        if private and same_scope and previous_approval is not None:
            changeable = {"message_ids", "consent_reference", "approved_at"}
            if (
                previous_approval.digest == existing.approval_digest
                and previous_approval.message_ids == tuple(existing.message_ids)
                and set(previous_approval.message_ids) < set(approval.message_ids)
                and previous_approval.approved_at <= approval.approved_at
                and previous_approval.model_dump(exclude=changeable) == approval.model_dump(exclude=changeable)
            ):
                with journal.guard_epoch(snapshot.epoch):
                    existing.message_ids = list(approval.message_ids)
                    existing.approval_digest = approval.digest
                    db.flush()
                return True
        raise PilotGrantUnavailable("This peer already has a different pilot restriction")
    if previous_approval is not None:
        raise PilotGrantUnavailable("There is no private pilot grant to extend")
    siblings = db.scalars(select(TelegramBinding).where(
        TelegramBinding.workspace_id == selection.workspace_id, TelegramBinding.source_id != selection.source_id,
        TelegramBinding.peer_kind == binding.peer_kind, TelegramBinding.peer_id == binding.peer_id,
    ))
    for sibling in siblings:
        sibling_grant = db.get(Grant, (selection.workspace_id, sibling.source_id, sibling.policy_ref))
        if (
            sibling_grant is not None and not is_revoked(snapshot, sibling.source_id)
            and sibling_grant.mode != AccessMode.DENY.value and sibling_grant.revoked_at is None
            and sibling_grant.expires_at > max(now, sibling_grant.starts_at)
        ):
            raise PilotGrantUnavailable("The peer already has a readable source scope")
    if grant.mode != AccessMode.DENY.value or db.scalar(select(Revision.id).where(
        Revision.workspace_id == selection.workspace_id, Revision.source_id == selection.source_id,
    ).limit(1)) is not None:
        raise PilotGrantUnavailable("The pilot requires a fresh denied binding")
    with journal.guard_epoch(snapshot.epoch):
        db.add(PilotSourceGrant(
            workspace_id=selection.workspace_id, source_id=selection.source_id, policy_ref=selection.policy_ref,
            peer_kind=binding.peer_kind, peer_id=binding.peer_id, generation=selection.generation,
            message_ids=list(approval.message_ids), project_id=approval.project_id, project_revision=approval.project_revision,
            project_digest=approval.project_digest, retention_version=approval.retention_version,
            retention_digest=approval.retention_digest, expires_at=approval.expires_at, approval_digest=approval.digest,
            private_topic_id=private_identity[0], private_reader_id=private_identity[1],
        ))
        grant.starts_at = selected.grant_starts_at
        grant.expires_at = selected.grant_expires_at
        db.flush()
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Record the owner-approved Telegram pilot grant locally")
    parser.add_argument("--selection", required=True, type=Path)
    parser.add_argument("--approval", required=True, type=Path)
    parser.add_argument("--extend-from", type=Path, help="Previously issued approval for the same private topic")
    args = parser.parse_args()
    try:
        selection, approval = read_selection(args.selection), read_approval(args.approval)
        config = configured_journal()
        if config is None:
            raise JournalUnavailable("The local revocation journal is required")
        url = backup_url(os.environ["SECOND_BRAIN_MIGRATION_DATABASE_URL"])
        engine = create_engine(url, hide_parameters=True, connect_args={"passfile": os.devnull, "connect_timeout": 4})
        try:
            with Session(engine) as db, db.begin():
                previous = read_approval(args.extend_from) if args.extend_from is not None else None
                created = issue_grant(db, config, selection, approval, previous_approval=previous)
        finally:
            engine.dispose()
    except (ValueError, KeyError, OSError, RuntimeError, SQLAlchemyError):
        parser.exit(1, "Pilot grant denied. Check the approval, binding, journal and maintenance database.\n")
    print("Scoped pilot grant recorded." if created else "Scoped pilot grant already recorded.")


if __name__ == "__main__":
    main()
