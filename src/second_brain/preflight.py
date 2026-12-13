"""Inspect local pilot readiness without starting the reader, bot or model worker."""

import argparse
import hmac
import json
import os
import struct
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from telethon.sessions import StringSession

from second_brain.analysis.extract import AnalysisInput
from second_brain.analysis.provider import AnalysisRuntime, OpenAIProvider
from second_brain.backup import backup_url, read_key, unseal
from second_brain.capture_models import Cursor
from second_brain.db import Owner
from second_brain.policy import AccessMode, CaptureScope, admit
from second_brain.restore_proof import read_restore_proof
from second_brain.revocation_journal import JournalSnapshot, JournalUnavailable
from second_brain.revocation_models import RetentionApprovalReceipt
from second_brain.revoke import checked_journal, is_revoked
from second_brain.settings import Settings
from second_brain.source_access import load_grant
from second_brain.telegram.bot_config import MAX_TELEGRAM_ID, BotConfig, matches_bot_credential
from second_brain.telegram.bot_models import PersonalBotLink
from second_brain.telegram.bridge import Bridge
from second_brain.telegram.delivery import confirmed
from second_brain.telegram.models import TelegramBinding
from second_brain.telegram.session_file import SessionFile, telegram_api

MAX_SELECTION_BYTES = 8192
BACKUP_MAX_AGE = timedelta(days=1)
TelegramId = Annotated[int, Field(strict=True, gt=0, le=MAX_TELEGRAM_ID)]


class PilotSelection(BaseModel):
    """Pin the intended source and confirmed personal pairing outside Git."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    workspace_id: UUID
    source_id: UUID
    policy_ref: UUID
    generation: int = Field(strict=True, gt=0)
    peer_id: int = Field(strict=True, gt=0, le=2**63 - 1)
    bot_id: TelegramId
    owner_user_id: TelegramId
    chat_id: TelegramId
    link_id: UUID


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


def check(name: str, ok: bool) -> Check:
    return Check(name, "pass" if ok else "blocked")


def read_selection(path: Path) -> PilotSelection:
    with path.open("rb") as stream:
        body = stream.read(MAX_SELECTION_BYTES + 1)
    if len(body) > MAX_SELECTION_BYTES:
        raise ValueError("Invalid pilot selection")
    return PilotSelection.model_validate_json(body)


def source_ready(
    db: Session, selection: PilotSelection, snapshot: JournalSnapshot, *, now: datetime,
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
        if binding.source_id != selection.source_id:
            if not admit(scope, AccessMode.REFERENCE, grant, now=now).denied:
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


def recovery_ready(
    backup: Path, proof_file: Path, key: bytes, identity: DatabaseIdentity, *, now: datetime,
) -> bool:
    proof = read_restore_proof(proof_file, key)
    if (proof.workspace_id, proof.journal_id, proof.epoch, proof.schema_revision) != (
        identity.workspace_id, identity.journal_id, identity.epoch, identity.schema_revision,
    ):
        return False
    artifact = backup.read_bytes()
    if not hmac.compare_digest(proof.archive_digest, sha256(artifact).hexdigest()):
        return False
    manifest, dump = unseal(key, artifact)
    return (
        dump.startswith(b"PGDMP")
        and (manifest.workspace_id, manifest.journal_id, manifest.database)
        == (identity.workspace_id, identity.journal_id, identity.database)
        and manifest.epoch <= proof.epoch
        and manifest.created_at is not None
        and now - BACKUP_MAX_AGE < manifest.created_at <= proof.completed_at <= now
    )


def inspect_database(
    settings: Settings, selection: PilotSelection, bot: BotConfig | None, now: datetime,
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
            role_ok = db.scalar(text("""
                SELECT NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls)
                    AND NOT has_table_privilege(rolname, 'public.capture_revisions', 'DELETE,TRUNCATE')
                    AND NOT has_any_column_privilege(rolname, 'public.capture_revisions', 'UPDATE')
                    AND NOT has_table_privilege(rolname, 'public.capture_grants', 'DELETE,TRUNCATE')
                    AND NOT has_any_column_privilege(rolname, 'public.capture_grants', 'INSERT,UPDATE')
                    AND NOT has_table_privilege(rolname, 'public.capture_sources', 'DELETE,TRUNCATE')
                    AND NOT has_any_column_privilege(rolname, 'public.capture_sources', 'INSERT,UPDATE')
                    AND NOT EXISTS (
                        SELECT 1 FROM unnest(ARRAY[
                            'public.retention_approval_receipts', 'public.retention_sweep_receipts',
                            'public.capture_retired_positions', 'public.capture_retired_deliveries',
                            'public.capture_retired_job_stages'
                        ]) AS tables(name)
                        WHERE NOT has_table_privilege(rolname, tables.name, 'SELECT')
                           OR has_table_privilege(rolname, tables.name, 'DELETE,TRUNCATE')
                           OR has_any_column_privilege(rolname, tables.name, 'INSERT,UPDATE')
                    )
                FROM pg_roles WHERE rolname = current_user AND rolname = 'sb_runtime'
            """))
            heads = MigrationContext.configure(db.connection()).get_current_heads()
            checkout = ScriptDirectory(Path(__file__).resolve().parents[2] / "migrations").get_heads()
            if not owner_matches or role_ok is not True or len(heads) != 1 or tuple(checkout) != heads:
                return [check("runtime_database", False)], None
            results = [check("runtime_database", True)]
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
            results.append(check("telegram_scope_grant", source_ready(db, selection, snapshot, now=now)))
            for name, sources in (
                ("photo_scope", settings.telegram_photo_sources),
                ("pdf_scope", settings.telegram_pdf_sources),
            ):
                results.append(check(name, sources <= {selection.source_id}))
            identity = DatabaseIdentity(selection.workspace_id, url.database, journal.journal_id, snapshot.epoch, heads[0])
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


def run_checks(selection_file: Path, backup: Path, proof: Path, backup_key_file: Path) -> list[Check]:
    now = datetime.now(UTC)
    # These are explicit B4 gates. The local inspection cannot grant permission to start the live pilot.
    remaining = [
        Check("retention_approval_and_enforcement", "pending"),
        Check("source_processing_authorization", "pending"),
        Check("encrypted_storage_and_budget_approval", "pending"),
        Check("live_endpoint_verification", "pending"),
    ]
    results: list[Check] = []
    try:
        selection = read_selection(selection_file)
    except (OSError, ValueError):
        return [check("pilot_selection", False), *remaining]
    results.append(check("pilot_selection", True))
    try:
        bot = BotConfig.from_env()
    except ValueError:
        bot = None
    results.append(check(
        "bot_credential_config",
        bot is not None and matches_bot_credential(bot, os.environ.get("SECOND_BRAIN_PERSONAL_BOT_TOKEN", "")),
    ))
    try:
        db_results, identity = inspect_database(Settings.from_env(), selection, bot, now)
        results.extend(db_results)
    except (ValueError, RuntimeError, SQLAlchemyError, OSError, CommandError):
        results.append(check("runtime_database", False))
        identity = None

    try:
        results.append(check("hosted_provider_config", provider_ready(AnalysisRuntime.from_env(), selection.source_id)))
    except (ValueError, RuntimeError, OSError):
        results.append(check("hosted_provider_config", False))
    backup_key = None
    try:
        backup_key = read_key(backup_key_file)
        restored = identity is not None and recovery_ready(backup, proof, backup_key, identity, now=now)
    except (OSError, ValueError, RuntimeError):
        restored = False
    results.append(check("recent_isolated_restore", restored))
    results.extend(telegram_files_ready(backup_key))
    return [*results, *remaining]


def main() -> None:
    parser = argparse.ArgumentParser(description="Check local Second Brain pilot readiness")
    parser.add_argument("--profile", choices=("pilot",), required=True)
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--restore-proof", type=Path, required=True)
    parser.add_argument("--backup-key-file", type=Path, required=True)
    args = parser.parse_args()
    checks = run_checks(args.selection, args.backup, args.restore_proof, args.backup_key_file)
    ready = all(result.state == "pass" for result in checks)
    print(json.dumps({"profile": args.profile, "ready": ready, "checks": [asdict(item) for item in checks]}))
    raise SystemExit(0 if ready else 1)


if __name__ == "__main__":
    main()
