"""Inspect local pilot readiness without starting the reader, bot or model worker."""

import argparse
import hmac
import json
import os
import struct
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import UUID

from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from telethon.sessions import StringSession

from second_brain.analysis.extract import AnalysisInput
from second_brain.analysis.provider import AnalysisRuntime, OpenAIProvider
from second_brain.backup import backup_url, read_key, unseal
from second_brain.capture_models import Cursor, PilotSourceGrant
from second_brain.db import Owner
from second_brain.pilot_approval import (
    PilotApproval,
    PilotSelection,
    PilotSourceScope,
    PilotTarget,
    PrivatePilotSourceScope,
    read_approval,
    read_selection,
    source_scope,
)
from second_brain.pilot_endpoint_proof import (
    EndpointCredentials,
    EndpointProof,
    read_endpoint_proof,
)
from second_brain.policy import AccessMode, CaptureScope, admit
from second_brain.projects import active_confirmed_snapshots, project_digest
from second_brain.restore_proof import read_restore_proof
from second_brain.revocation_journal import JournalSnapshot, JournalUnavailable
from second_brain.revocation_models import RetentionApprovalReceipt, RetentionMaintenancePass
from second_brain.revoke import checked_journal, is_revoked
from second_brain.settings import Settings
from second_brain.source_access import load_grant, private_pilot_grant
from second_brain.telegram.bot_config import BotConfig, matches_bot_credential
from second_brain.telegram.bot_models import PersonalBotLink
from second_brain.telegram.bridge import Bridge
from second_brain.telegram.delivery import confirmed
from second_brain.telegram.models import TelegramBinding
from second_brain.telegram.session_file import SessionFile, telegram_api

BACKUP_MAX_AGE = timedelta(days=1)
APPROVAL_GATES = (
    "retention_approval_and_enforcement", "source_processing_authorization", "encrypted_storage_and_budget_approval",
)
LIVE_GATE = "live_endpoint_verification"


@dataclass(frozen=True)
class Check:
    name: str
    state: Literal["pass", "blocked", "pending"]


@dataclass(frozen=True)
class DatabaseIdentity:
    workspace_id: UUID
    database: str
    journal_id: UUID
    epoch: int
    schema_revision: str
    source_scope: PilotSourceScope | PrivatePilotSourceScope | None = None
    hosted_projects: tuple[tuple[UUID, int, str], ...] = ()
    retention: tuple[int, str, datetime] | None = None
    maintenance: tuple[int, datetime, datetime] | None = None
    deleted_message_ids: frozenset[int] = frozenset()
    pilot_grant_digest: str | None = None
    pilot_grant_limits: tuple[tuple[int, ...], UUID, int, str, datetime, int, str] | None = None
    private_reader_id: int | None = None


@dataclass(frozen=True)
class RecoveryEvidence:
    archive_digest: str
    archive_created_at: datetime


@dataclass(frozen=True)
class LocalGrouping:
    approval: PilotApproval
    identity: DatabaseIdentity
    settings: Settings = field(repr=False)


@dataclass(frozen=True)
class LocalPilot:
    approval: PilotApproval
    identity: DatabaseIdentity
    recovery: RecoveryEvidence | None
    settings: Settings = field(repr=False)
    runtime: AnalysisRuntime
    bot: BotConfig | None
    bot_credential: str = field(repr=False)
    backup_key: bytes = field(repr=False)

    @property
    def delivery_selection(self) -> PilotSelection:
        if not isinstance(self.approval.selection, PilotSelection):
            raise TypeError("The pilot has no approved Telegram delivery recipient")
        return self.approval.selection

    @property
    def delivery_bot(self) -> BotConfig:
        if self.bot is None or not isinstance(self.approval.selection, PilotSelection):
            raise ValueError("The pilot has no approved Telegram delivery recipient")
        return self.bot

    @property
    def archive_digest(self) -> str | None:
        return self.recovery.archive_digest if self.recovery else None

    @property
    def ready_until(self) -> datetime:
        if self.recovery is None:
            return self.approval.expires_at
        return min(self.approval.expires_at, self.recovery.archive_created_at + BACKUP_MAX_AGE)

    @property
    def provider(self) -> OpenAIProvider:
        provider = self.runtime.provider
        if not isinstance(provider, OpenAIProvider):
            raise TypeError("The pilot requires the approved OpenAI provider")
        return provider

    def credential_digest(self, credentials: EndpointCredentials) -> str:
        return credentials.digest(self.backup_key, self.provider, self.settings.database_url)

    def proof_matches(self, proof: EndpointProof, credentials: EndpointCredentials, *, now: datetime) -> bool:
        return proof.matches(
            self.approval, self.credential_digest(credentials), archive_digest=self.archive_digest,
            archive_created_at=self.recovery.archive_created_at if self.recovery else None, epoch=self.identity.epoch,
            schema_revision=self.identity.schema_revision, now=now, max_age=BACKUP_MAX_AGE,
        )


def check(name: str, ok: bool) -> Check:
    return Check(name, "pass" if ok else "blocked")


def source_ready(
    db: Session, selection: PilotTarget, snapshot: JournalSnapshot, *, now: datetime,
) -> bool:
    bindings = db.scalars(select(TelegramBinding).where(
        TelegramBinding.workspace_id == selection.workspace_id,
        TelegramBinding.paused.is_(False), TelegramBinding.blocked_reason.is_(None),
    ))
    selected = False
    for binding in bindings:
        if is_revoked(snapshot, binding.source_id):
            continue
        scope = CaptureScope(selection.workspace_id, binding.source_id, binding.policy_ref)
        grant = load_grant(db, scope, source_kind="telegram")
        if binding.source_id == selection.source_id and binding.username is None:
            pilot = db.get(PilotSourceGrant, (selection.workspace_id, binding.source_id))
            if pilot is not None:
                grant = private_pilot_grant(db, scope, pilot, binding)
        if binding.source_id != selection.source_id:
            if grant is not None and not admit(scope, AccessMode.REFERENCE, grant, now=max(now, grant.starts_at)).denied:
                return False
            continue
        cursor = db.get(Cursor, (selection.workspace_id, binding.source_id))
        selected = (
            (binding.policy_ref, binding.generation, binding.peer_id)
            == (selection.policy_ref, selection.generation, selection.peer_id)
            and cursor is not None and cursor.generation == selection.generation
            and not admit(scope, AccessMode.ANALYZE, grant, now=now).denied
        )
    return selected


def bound_source_scope(db: Session, selection: PilotTarget) -> PilotSourceScope | PrivatePilotSourceScope | None:
    binding = db.get(TelegramBinding, (selection.workspace_id, selection.source_id))
    scope = CaptureScope(selection.workspace_id, selection.source_id, selection.policy_ref)
    if binding is None:
        return None
    if binding.username is None:
        pilot = db.get(PilotSourceGrant, (selection.workspace_id, selection.source_id))
        if pilot is None or pilot.private_topic_id is None:
            return None
        private_grant = private_pilot_grant(db, scope, pilot, binding)
        if private_grant is None:
            return None
        return PrivatePilotSourceScope(
            username=None, peer_kind="supergroup", role="collection", topic_id=pilot.private_topic_id,
            grant_starts_at=private_grant.starts_at, grant_expires_at=private_grant.expires_at,
        )
    grant = load_grant(db, scope, source_kind="telegram")
    if grant is None:
        return None
    return source_scope(binding, grant.starts_at, grant.expires_at)


def recipient_ready(db: Session, selection: PilotSelection, bot: BotConfig | None) -> bool:
    if bot is None or (bot.bot_id, bot.owner_user_id) != (selection.bot_id, selection.owner_user_id):
        return False
    link = confirmed(db.get(PersonalBotLink, (selection.workspace_id, bot.bot_id)), bot)
    return link is not None and (link.link_id, link.user_id, link.chat_id) == (
        selection.link_id, selection.owner_user_id, selection.chat_id,
    )


def provider_ready(runtime: AnalysisRuntime | None, source_id: UUID) -> bool:
    if (
        runtime is None or type(runtime.provider) is not OpenAIProvider or runtime.provider.transport is not None
        or runtime.hosted_sources != {source_id} or runtime.daily_token_limit is None or not runtime.provider.model.strip()
    ):
        return False
    smallest_request = AnalysisInput("https://example.invalid", (), ())
    # Even an empty envelope must fit the worker's background allocation.
    return runtime.provider.estimate(smallest_request) <= runtime.daily_token_limit * 4 // 5


def text_only_intake(settings: Settings | None) -> bool:
    return (
        settings is not None and not (settings.telegram_photo_sources or settings.telegram_pdf_sources)
        and os.environ.get("SECOND_BRAIN_TELEGRAM_PASSIVE") != "1"
    )


def text_only_runtime(settings: Settings | None, runtime: AnalysisRuntime | None) -> bool:
    return (
        text_only_intake(settings) and runtime is not None and runtime.fetcher is None
        and not (runtime.ocr_sources or runtime.native_pdf_sources or runtime.pdf_ocr_sources)
    )


def recovery_ready(
    backup: Path, proof_file: Path, key: bytes, identity: DatabaseIdentity, *, now: datetime | None = None,
) -> bool:
    return verified_restore(backup, proof_file, key, identity, now=now) is not None


def verified_restore(
    backup: Path, proof_file: Path, key: bytes, identity: DatabaseIdentity, *, now: datetime | None = None,
) -> RecoveryEvidence | None:
    proof = read_restore_proof(proof_file, key)
    if (proof.workspace_id, proof.journal_id, proof.epoch, proof.schema_revision) != (
        identity.workspace_id, identity.journal_id, identity.epoch, identity.schema_revision,
    ):
        return None
    artifact = backup.read_bytes()
    if not hmac.compare_digest(proof.archive_digest, sha256(artifact).hexdigest()):
        return None
    manifest, dump = unseal(key, artifact)
    checked_at = datetime.now(UTC) if now is None else now
    if (
        not dump.startswith(b"PGDMP") or (manifest.workspace_id, manifest.journal_id, manifest.database)
        != (identity.workspace_id, identity.journal_id, identity.database)
        or manifest.epoch > proof.epoch or manifest.created_at is None
        or not checked_at - BACKUP_MAX_AGE < manifest.created_at <= proof.completed_at <= checked_at
    ):
        return None
    return RecoveryEvidence(proof.archive_digest, manifest.created_at)


def inspect_database(
    settings: Settings, selection: PilotTarget, bot: BotConfig | None, now: datetime,
) -> tuple[list[Check], DatabaseIdentity | None]:
    url = backup_url(settings.database_url)
    if settings.synthetic_proposals or settings.bootstrap_token is not None or (
        url.database is None or url.database.endswith(("_test", "_restore")) or url.username != "sb_runtime"
    ):
        return [check("runtime_database", False)], None
    engine = create_engine(
        url, hide_parameters=True, connect_args={"passfile": os.devnull, "connect_timeout": 4},
    )
    try:
        with Session(engine) as db, db.begin():
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            owner_matches = db.scalar(select(Owner.workspace_id)) == selection.workspace_id
            heads = MigrationContext.configure(db.connection()).get_current_heads()
            checkout = ScriptDirectory(Path(__file__).resolve().parents[2] / "migrations").get_heads()
            if not owner_matches or len(heads) != 1 or tuple(checkout) != heads:
                return [check("runtime_database", False)], None
            role_ok = db.scalar(text("""
                SELECT NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls)
                    AND NOT has_table_privilege(rolname, 'public.capture_revisions', 'DELETE,TRUNCATE')
                    AND NOT has_any_column_privilege(rolname, 'public.capture_revisions', 'UPDATE')
                    AND NOT has_table_privilege(rolname, 'public.capture_grants', 'DELETE,TRUNCATE')
                    AND NOT has_any_column_privilege(rolname, 'public.capture_grants', 'INSERT,UPDATE')
                    AND NOT has_table_privilege(rolname, 'public.capture_sources', 'DELETE,TRUNCATE')
                    AND NOT has_any_column_privilege(rolname, 'public.capture_sources', 'INSERT,UPDATE')
                    AND has_table_privilege(rolname, 'public.pilot_analysis_attempts', 'SELECT')
                    AND has_table_privilege(rolname, 'public.pilot_analysis_attempts', 'INSERT')
                    AND NOT has_table_privilege(rolname, 'public.pilot_analysis_attempts', 'UPDATE,DELETE,TRUNCATE')
                    AND NOT EXISTS (
                        SELECT 1 FROM unnest(ARRAY['attempt_id', 'state', 'proposal_id']) AS expected(name)
                        WHERE NOT has_column_privilege(rolname, 'public.pilot_analysis_attempts', expected.name, 'UPDATE')
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM unnest(ARRAY[
                            'workspace_id', 'source_id', 'policy_ref', 'document_digest', 'source_order',
                            'project_id', 'project_revision', 'approval_digest'
                        ]) AS fixed(name)
                        WHERE has_column_privilege(rolname, 'public.pilot_analysis_attempts', fixed.name, 'UPDATE')
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM unnest(ARRAY[
                            'public.retention_approval_receipts', 'public.retention_sweep_receipts',
                            'public.capture_retired_positions', 'public.capture_retired_deliveries',
                            'public.capture_retired_job_stages', 'public.retention_maintenance_passes',
                            'public.pilot_source_grants'
                        ]) AS tables(name)
                        WHERE NOT has_table_privilege(rolname, tables.name, 'SELECT')
                           OR has_table_privilege(rolname, tables.name, 'DELETE,TRUNCATE')
                           OR has_any_column_privilege(rolname, tables.name, 'INSERT,UPDATE')
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM unnest(ARRAY[
                            'public.telegram_batch_analysis_attempts', 'public.telegram_batch_analysis_results',
                            'public.telegram_batch_analysis_inputs'
                        ]) AS tables(name)
                        WHERE NOT has_table_privilege(rolname, tables.name, 'SELECT')
                           OR NOT has_table_privilege(rolname, tables.name, 'INSERT')
                           OR has_table_privilege(rolname, tables.name, 'UPDATE,DELETE,TRUNCATE,TRIGGER,MAINTAIN')
                           OR has_any_column_privilege(rolname, tables.name,
                               'REFERENCES,SELECT WITH GRANT OPTION,INSERT WITH GRANT OPTION,UPDATE WITH GRANT OPTION')
                           OR (tables.name <> 'public.telegram_batch_analysis_attempts'
                               AND has_any_column_privilege(rolname, tables.name, 'UPDATE'))
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM unnest(ARRAY['attempt_id', 'approval_digest', 'state']) AS expected(name)
                        WHERE NOT has_column_privilege(rolname, 'public.telegram_batch_analysis_attempts', expected.name, 'UPDATE')
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM unnest(ARRAY[
                            'workspace_id', 'source_id', 'batch_id', 'version', 'project_id', 'project_revision'
                        ]) AS fixed(name)
                        WHERE has_column_privilege(rolname, 'public.telegram_batch_analysis_attempts', fixed.name, 'UPDATE')
                    )
                FROM pg_roles WHERE rolname = current_user AND rolname = 'sb_runtime'
            """))
            if role_ok is not True:
                return [check("runtime_database", False)], None
            results = [check("runtime_database", True)]
            if isinstance(selection, PilotSelection):
                results.append(check("personal_recipient", recipient_ready(db, selection, bot)))
            try:
                journal, snapshot = checked_journal(db, settings.revocations, selection.workspace_id)
            except JournalUnavailable:
                return [*results, check("revocation_journal", False)], None
            results.append(check("revocation_journal", True))
            approval = snapshot.retention[-1] if snapshot.retention else None
            witnessed = approval is not None and db.get(
                RetentionApprovalReceipt, (selection.workspace_id, approval.version),
            ) is not None
            results.append(check("retention_policy_approval", witnessed))
            source_ok = source_ready(db, selection, snapshot, now=now)
            results.append(check("telegram_scope_grant", source_ok))
            for name, sources in (
                ("photo_scope", settings.telegram_photo_sources),
                ("pdf_scope", settings.telegram_pdf_sources),
            ):
                results.append(check(name, sources <= {selection.source_id}))
            selected_scope = bound_source_scope(db, selection) if source_ok else None
            projects = active_confirmed_snapshots(db, selection.workspace_id)
            maintenance = db.get(RetentionMaintenancePass, selection.workspace_id)
            pilot = db.get(PilotSourceGrant, (selection.workspace_id, selection.source_id))
            issued = pilot is not None and (pilot.generation, pilot.policy_ref, pilot.peer_id, pilot.peer_kind) == (
                selection.generation, selection.policy_ref, selection.peer_id,
                selected_scope.peer_kind if selected_scope is not None else None,
            )
            identity = DatabaseIdentity(
                selection.workspace_id, url.database, journal.journal_id, snapshot.epoch, heads[0],
                selected_scope,
                tuple((project.project_id, project.revision, project_digest(project)) for project in projects),
                (approval.version, approval.rules.digest, approval.approved_at) if witnessed and approval else None,
                (maintenance.policy_version, maintenance.started_at, maintenance.completed_at) if maintenance else None,
                frozenset(entry.message_id for entry in snapshot.deletions if selected_scope is not None and (
                    entry.peer_kind, entry.peer_id,
                ) == (selected_scope.peer_kind, selection.peer_id)),
                pilot.approval_digest if issued and pilot is not None else None,
                (tuple(pilot.message_ids), pilot.project_id, pilot.project_revision, pilot.project_digest, pilot.expires_at,
                 pilot.retention_version, pilot.retention_digest)
                if issued and pilot is not None else None,
                pilot.private_reader_id if issued and pilot is not None else None,
            )
            return results, identity
    finally:
        engine.dispose()


def telegram_files_ready(backup_key: bytes | None) -> list[Check]:
    try:
        session = SessionFile.from_env()
        telegram_api()
        session_ok = StringSession(session.read()).auth_key is not None
    except (OSError, ValueError, RuntimeError, struct.error):
        return [check("telegram_session_artifact", False), check("separate_keys", False)]
    try:
        bridge = Bridge.from_env()
        secrets = [read_key(session.key_path)]
        if backup_key is not None and bridge is not None:
            secrets.extend((backup_key, bytes.fromhex(bridge.key)))
        return [check("telegram_session_artifact", session_ok), check("separate_keys", len(set(secrets)) == 3)]
    except (OSError, ValueError, RuntimeError):
        return [check("telegram_session_artifact", session_ok), check("separate_keys", False)]


def approval_checks(
    approval_file: Path | None, selection: PilotTarget, identity: DatabaseIdentity | None,
    runtime: AnalysisRuntime | None, *, now: datetime, storage_checked: bool, text_only: bool,
) -> list[Check]:
    if approval_file is None:
        return [Check(name, "pending") for name in APPROVAL_GATES]
    try:
        approval = read_approval(approval_file)
    except (OSError, ValueError):
        return [check(name, False) for name in APPROVAL_GATES]
    return validate_approval(approval, selection, identity, runtime, now=now, storage_checked=storage_checked, text_only=text_only)


def approved_scope_checks(
    approval: PilotApproval, selection: PilotTarget, identity: DatabaseIdentity | None,
    *, now: datetime, text_only: bool,
) -> list[Check]:
    gates = APPROVAL_GATES[:2]
    if identity is None or not approval.current(selection, identity.journal_id, now):
        return [check(name, False) for name in gates]
    retention_ok = False
    if identity.retention is not None and identity.maintenance is not None:
        version, digest, approved_at = identity.retention
        swept_version, started_at, completed_at = identity.maintenance
        retention_ok = (
            version == swept_version == approval.retention_version and digest == approval.retention_digest
            and approved_at <= started_at <= completed_at <= now
            and now - started_at <= timedelta(seconds=approval.sweep_interval_seconds)
        )
    source = approval.source_scope
    reader_matches = identity.private_reader_id == approval.reader_user_id if isinstance(source, PrivatePilotSourceScope) else (
        (source.role != "collection" or source.owner_id is not None)
        and (source.owner_id is None or approval.reader_user_id == source.owner_id)
    )
    source_ok = (
        text_only and identity.source_scope == approval.source_scope
        and identity.pilot_grant_digest == approval.digest
        and identity.pilot_grant_limits == (
            approval.message_ids, approval.project_id, approval.project_revision, approval.project_digest, approval.expires_at,
            approval.retention_version, approval.retention_digest,
        )
        and reader_matches
        and identity.deleted_message_ids.isdisjoint(approval.message_ids)
        and identity.hosted_projects == ((approval.project_id, approval.project_revision, approval.project_digest),)
    )
    return [check(name, ok) for name, ok in zip(gates, (retention_ok, source_ok), strict=True)]


def validate_approval(
    approval: PilotApproval, selection: PilotTarget, identity: DatabaseIdentity | None,
    runtime: AnalysisRuntime | None, *, now: datetime, storage_checked: bool, text_only: bool,
) -> list[Check]:
    budget = approval.budget
    budget_ok = (
        identity is not None and approval.current(selection, identity.journal_id, now)
        and storage_checked and not approval.grouping_only and budget is not None
        and runtime is not None and isinstance(runtime.provider, OpenAIProvider)
        and provider_ready(runtime, selection.source_id)
        and (runtime.provider.name, runtime.provider.model, runtime.daily_token_limit)
        == (budget.provider, budget.model, budget.daily_token_limit)
    )
    gate = APPROVAL_GATES[2] if approval.local_storage_reference is None else "local_storage_and_budget_approval"
    return [*approved_scope_checks(approval, selection, identity, now=now, text_only=text_only), check(gate, budget_ok)]


def inspect_local_grouping(selection_file: Path, approval_file: Path) -> LocalGrouping:
    selection, approval = read_selection(selection_file), read_approval(approval_file)
    if not approval.grouping_only or approval.selection != selection:
        raise ValueError("A matching grouping-only approval is required")
    settings = Settings.from_env()
    checks, identity = inspect_database(settings, selection, None, datetime.now(UTC))
    checks.extend(approved_scope_checks(
        approval, selection, identity, now=datetime.now(UTC), text_only=text_only_intake(settings),
    ))
    if identity is None or any(row.state != "pass" for row in checks):
        raise ValueError("The exact local grouping scope is unavailable")
    return LocalGrouping(approval, identity, settings)


def inspect_local_pilot(
    selection_file: Path, backup: Path | None, proof: Path | None, backup_key_file: Path, approval_file: Path | None = None,
) -> tuple[list[Check], LocalPilot | None]:
    now = datetime.now(UTC)
    results: list[Check] = []
    try:
        selection = read_selection(selection_file)
    except (OSError, ValueError):
        return [check("pilot_selection", False), *(Check(name, "pending") for name in APPROVAL_GATES)], None
    results.append(check("pilot_selection", True))
    bot, bot_credential = None, ""
    if isinstance(selection, PilotSelection):
        try:
            bot = BotConfig.from_env()
        except ValueError:
            pass
        bot_credential = os.environ.get("SECOND_BRAIN_PERSONAL_BOT_TOKEN", "")
        results.append(check("bot_credential_config", bot is not None and matches_bot_credential(bot, bot_credential)))
    try:
        settings = Settings.from_env()
        db_results, identity = inspect_database(settings, selection, bot, now)
        results.extend(db_results)
    except (ValueError, RuntimeError, SQLAlchemyError, OSError, CommandError):
        results.append(check("runtime_database", False))
        settings, identity = None, None

    runtime = None
    try:
        runtime = AnalysisRuntime.from_env()
        results.append(check("hosted_provider_config", provider_ready(runtime, selection.source_id)))
    except (ValueError, RuntimeError, OSError):
        results.append(check("hosted_provider_config", False))
    approval = None
    if approval_file is not None:
        try:
            approval = read_approval(approval_file)
        except (OSError, ValueError):
            pass
    local_only = approval is not None and approval.selection == selection and approval.local_storage_reference is not None
    backup_key = None
    recovery = None
    try:
        backup_key = read_key(backup_key_file)
        if not local_only and identity is not None and backup is not None and proof is not None:
            recovery = verified_restore(backup, proof, backup_key, identity)
    except (OSError, ValueError, RuntimeError):
        pass
    if not local_only:
        results.append(check("recent_isolated_restore", recovery is not None))
    files = telegram_files_ready(backup_key)
    results.extend(files)
    if approval_file is None:
        return [*results, *(Check(name, "pending") for name in APPROVAL_GATES)], None
    if approval is None:
        return [*results, *(check(name, False) for name in APPROVAL_GATES)], None
    results.extend(validate_approval(
        approval, selection, identity, runtime, now=datetime.now(UTC), text_only=text_only_runtime(settings, runtime),
        storage_checked=(local_only or recovery is not None) and all(item.state == "pass" for item in files),
    ))
    if (
        settings is None or runtime is None or identity is None or backup_key is None
        or any(result.state != "pass" for result in results)
    ):
        return results, None
    return results, LocalPilot(approval, identity, recovery, settings, runtime, bot, bot_credential, backup_key)


def run_checks(
    selection_file: Path, backup: Path | None, proof: Path | None, backup_key_file: Path, approval_file: Path | None = None,
    endpoint_file: Path | None = None,
) -> list[Check]:
    results, local = inspect_local_pilot(selection_file, backup, proof, backup_key_file, approval_file)
    if endpoint_file is None:
        return [*results, Check(LIVE_GATE, "pending")]
    ok = False
    if local is not None:
        try:
            credentials = EndpointCredentials.from_env(local.bot, local.bot_credential, local.approval)
            endpoint = read_endpoint_proof(endpoint_file, local.backup_key)
            ok = local.proof_matches(endpoint, credentials, now=datetime.now(UTC))
        except (OSError, ValueError, RuntimeError, TypeError, struct.error):
            pass
    return [*results, check(LIVE_GATE, ok)]


def main() -> None:
    parser = argparse.ArgumentParser(description="Check local Second Brain pilot readiness")
    parser.add_argument("--profile", choices=("pilot",), required=True)
    parser.add_argument("--stage", choices=("local", "live"), default="live")
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--restore-proof", type=Path)
    parser.add_argument("--backup-key-file", "--proof-key-file", type=Path, required=True)
    parser.add_argument("--approval", type=Path)
    parser.add_argument("--endpoint-proof", type=Path)
    args = parser.parse_args()
    checks = run_checks(args.selection, args.backup, args.restore_proof, args.backup_key_file, args.approval, args.endpoint_proof)
    ready = all(result.state == "pass" for result in checks)
    local_ready = all(result.state == "pass" for result in checks if result.name != LIVE_GATE)
    print(json.dumps({
        "profile": args.profile, "ready": ready, "local_ready": local_ready, "checks": [asdict(item) for item in checks],
    }))
    raise SystemExit(0 if (local_ready if args.stage == "local" else ready) else 1)


if __name__ == "__main__":
    main()
