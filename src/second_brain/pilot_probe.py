"""Verify live pilot endpoints without reading posts or sending a card."""

import argparse
import asyncio
import hmac
import logging
import os
import struct
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import (
    AbstractContextManager,
    ExitStack,
    asynccontextmanager,
    contextmanager,
    suppress,
)
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import file_digest
from pathlib import Path
from uuid import UUID

import httpx
from alembic.util.exc import CommandError
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from telethon import errors, functions
from telethon.sessions import StringSession

from second_brain.analysis.budget import record_usage, remaining, reserve
from second_brain.analysis.extract import AnalysisInput
from second_brain.analysis.provider import AnalysisRuntime, OpenAIProvider, SubmissionDenied
from second_brain.backup import read_key
from second_brain.pilot_approval import PilotSelection, read_approval, read_selection
from second_brain.pilot_endpoint_proof import (
    EndpointCredentials,
    EndpointProof,
    write_endpoint_proof,
)
from second_brain.preflight import (
    DatabaseIdentity,
    LocalGrouping,
    LocalPilot,
    inspect_database,
    inspect_local_pilot,
    provider_ready,
    telegram_files_ready,
    text_only_runtime,
    validate_approval,
    verified_restore,
)
from second_brain.restore_proof import read_restore_proof
from second_brain.settings import Settings
from second_brain.telegram.bot_config import BotConfig
from second_brain.telegram.bot_poll import TelegramBotAPI
from second_brain.telegram.directory import DirectoryError
from second_brain.telegram.mtproto_directory import MtprotoDirectory
from second_brain.telegram.pilot_intake import resolve_approved_peer
from second_brain.telegram.scoped_client import ScopedTelegramClient
from second_brain.telegram.service import connect_user


class ProbeUnavailable(RuntimeError):
    """The selected configuration or an endpoint could not be verified."""


PILOT_ERRORS = (
    OSError, ValueError, RuntimeError, TypeError, SQLAlchemyError, CommandError, struct.error, DirectoryError, HTTPException,
    BufferError, errors.RPCError, errors.BadMessageError, errors.AuthKeyNotFound, errors.TypeNotFoundError,
)


def configure_pilot_logging() -> None:
    # Bot API URLs include credentials, and MTProto errors can contain raw frames.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telethon").setLevel(logging.CRITICAL + 1)


@contextmanager
def locked_pilot_connection(engine: Engine, workspace_id: UUID) -> Iterator[Callable[[], None]]:
    lock_key = {"key": f"second-brain:pilot-operation:{workspace_id}"}
    with engine.connect() as control:
        if not control.scalar(text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"), lock_key):
            raise ProbeUnavailable("A pilot operation is already running")
        lock_backend = control.scalar(text("SELECT pg_backend_pid()"))
        control.commit()

        def verify_connection() -> None:
            if control.scalar(text("SELECT pg_backend_pid()")) != lock_backend:
                raise ProbeUnavailable("The pilot operation lock was lost")
            control.commit()

        try:
            yield verify_connection
        finally:
            with suppress(SQLAlchemyError):
                control.execute(text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"), lock_key).close()


@dataclass(frozen=True)
class ProbeInputs:
    selection: Path
    approval: Path
    backup: Path | None
    restore_proof: Path | None
    backup_key: Path


def authority(identity: DatabaseIdentity) -> tuple[object, ...]:
    return identity.workspace_id, identity.database, identity.journal_id, identity.epoch, identity.schema_revision


def check_current(local: LocalPilot, credentials: EndpointCredentials, inputs: ProbeInputs) -> None:
    approval = local.approval
    now = datetime.now(UTC)
    if not hmac.compare_digest(read_key(inputs.backup_key), local.backup_key):
        raise ProbeUnavailable("Pilot proof key changed")
    if local.recovery is not None:
        if inputs.backup is None or inputs.restore_proof is None:
            raise ProbeUnavailable("Pilot recovery files are missing")
        with inputs.backup.open("rb") as archive:
            backup_digest = file_digest(archive, "sha256").hexdigest()
        if backup_digest != local.recovery.archive_digest:
            raise ProbeUnavailable("Pilot recovery files changed")
        restore = read_restore_proof(inputs.restore_proof, local.backup_key)
        if (restore.workspace_id, restore.journal_id, restore.epoch, restore.schema_revision, restore.archive_digest) != (
            local.identity.workspace_id, local.identity.journal_id, local.identity.epoch, local.identity.schema_revision,
            local.recovery.archive_digest,
        ) or not local.recovery.archive_created_at <= restore.completed_at <= now:
            raise ProbeUnavailable("Pilot recovery proof changed")
    elif approval.local_storage_reference is None:
        raise ProbeUnavailable("Pilot local storage approval is missing")
    checks, current = inspect_database(local.settings, approval.selection, local.bot, now)
    if current is None or authority(current) != authority(local.identity) or any(row.state != "pass" for row in checks):
        raise ProbeUnavailable("Pilot database authority changed")
    bot = BotConfig.from_env() if isinstance(approval.selection, PilotSelection) else None
    settings, runtime = Settings.from_env(), AnalysisRuntime.from_env()
    if (
        bot != local.bot or settings != local.settings or runtime is None or not isinstance(runtime.provider, OpenAIProvider)
        or not provider_ready(runtime, approval.selection.source_id) or not text_only_runtime(settings, runtime)
    ):
        raise ProbeUnavailable("Pilot runtime configuration changed")
    current_credentials = EndpointCredentials.from_env(
        local.bot, os.environ.get("SECOND_BRAIN_PERSONAL_BOT_TOKEN", ""), approval,
    )
    if not hmac.compare_digest(
        current_credentials.digest(local.backup_key, runtime.provider, settings.database_url), local.credential_digest(credentials),
    ):
        raise ProbeUnavailable("Pilot credentials changed")
    storage_checked = all(row.state == "pass" for row in telegram_files_ready(local.backup_key))
    if read_selection(inputs.selection) != approval.selection or read_approval(inputs.approval).digest != approval.digest:
        raise ProbeUnavailable("Pilot approval changed")
    now = datetime.now(UTC)
    if now >= local.ready_until or any(row.state != "pass" for row in validate_approval(
        approval, approval.selection, current, runtime, now=now, storage_checked=storage_checked, text_only=True,
    )):
        raise ProbeUnavailable("Pilot approval or local evidence expired")


@asynccontextmanager
async def open_reader(
    local: LocalPilot | LocalGrouping, credentials: EndpointCredentials, require: Callable[[], None],
    *, permit_reads: Callable[[], AbstractContextManager[None]] | None = None,
) -> AsyncIterator[MtprotoDirectory]:
    async def before_rpc() -> None:
        require()

    require()
    client = ScopedTelegramClient(
        StringSession(credentials.reader_session), credentials.reader_api_id, credentials.reader_api_hash,
        before_rpc=before_rpc, one_shot=True,
    )
    try:
        user = await connect_user(client)
        if type(user.id) is not int or user.id != local.approval.reader_user_id:
            raise ProbeUnavailable("Unexpected Telegram reader account")

        async def rpc(request: object) -> object:
            require()
            if isinstance(request, functions.channels.GetMessagesRequest):
                if permit_reads is None:
                    raise ProbeUnavailable("This pilot operation cannot read post content")
                with permit_reads():
                    return await asyncio.wait_for(client(request), timeout=12)
            return await asyncio.wait_for(client(request), timeout=12)

        yield MtprotoDirectory(rpc, user.id)
    finally:
        await asyncio.wait_for(client.disconnect(), timeout=5)


async def verify_reader(local: LocalPilot, credentials: EndpointCredentials, require: Callable[[], None]) -> None:
    async with open_reader(local, credentials, require) as directory:
        await resolve_approved_peer(directory, local.approval, credentials.private_invite)
        require()


def verify_bot(local: LocalPilot, credentials: EndpointCredentials, require: Callable[[], None]) -> None:
    with httpx.Client(
        base_url=f"https://api.telegram.org/bot{credentials.bot_credential}/", timeout=httpx.Timeout(15, connect=5),
        trust_env=False, follow_redirects=False,
    ) as client:
        bot_api = TelegramBotAPI(client)
        require()
        bot_api.verify_identity(local.delivery_bot)
        require()


def verify_model(
    local: LocalPilot, factory: sessionmaker[Session], require: Callable[[], None],
) -> tuple[str, int]:
    provider = local.provider
    config = local.settings.revocations
    if config is None:
        raise ProbeUnavailable("The pilot requires a revocation journal")
    request = AnalysisInput("https://example.invalid", (), ())
    require()
    with factory.begin() as db:
        reservation = reserve(
            db, local.identity.workspace_id, datetime.now(UTC).date(), tokens=provider.estimate(request),
            limit=local.approval.hosted_budget.daily_token_limit, background=True,
        )
    if reservation is None:
        raise ProbeUnavailable("Pilot token budget unavailable")

    @contextmanager
    def permit() -> Iterator[None]:
        with ExitStack() as guards:
            try:
                require()
                guards.enter_context(config.open(local.identity.workspace_id).guard_epoch(local.identity.epoch))
                require()
                if datetime.now(UTC).date() != reservation.day:
                    raise ProbeUnavailable("Pilot token reservation expired")
            except (OSError, ValueError, RuntimeError, TypeError, SQLAlchemyError, CommandError, struct.error):
                raise SubmissionDenied("pilot_approval_changed") from None
            yield

    try:
        result = provider.analyze(request, permit=permit)
    except SubmissionDenied:
        with factory.begin() as db:
            record_usage(db, reservation, 0)
        raise
    if result.used_tokens is None:
        raise ProbeUnavailable("The synthetic response did not report usage")
    with factory.begin() as db:
        record_usage(db, reservation, result.used_tokens)
    if result.output.proposals:
        raise ProbeUnavailable("Unexpected synthetic model response")
    return result.model, result.used_tokens


async def probe_endpoints(
    local: LocalPilot, credentials: EndpointCredentials, factory: sessionmaker[Session], require: Callable[[], None],
) -> EndpointProof:
    require()
    request = AnalysisInput("https://example.invalid", (), ())
    with factory() as db:
        available = remaining(
            db, local.identity.workspace_id, datetime.now(UTC).date(),
            limit=local.approval.hosted_budget.daily_token_limit, background=True,
        )
    if available < local.provider.estimate(request):
        raise ProbeUnavailable("Pilot token budget unavailable")
    await verify_reader(local, credentials, require)
    if isinstance(local.approval.selection, PilotSelection):
        verify_bot(local, credentials, require)
    model, used = verify_model(local, factory, require)
    require()
    return EndpointProof(
        approval_digest=local.approval.digest, credential_digest=local.credential_digest(credentials),
        archive_digest=local.archive_digest, journal_id=local.identity.journal_id,
        epoch=local.identity.epoch, schema_revision=local.identity.schema_revision,
        response_model=model, probe_tokens=used, completed_at=datetime.now(UTC),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Explicitly verify the approved pilot endpoints", allow_abbrev=False)
    parser.add_argument("--confirm-network-check", action="store_true", required=True)
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--approval", type=Path, required=True)
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--restore-proof", type=Path)
    parser.add_argument("--backup-key-file", "--proof-key-file", type=Path, required=True)
    parser.add_argument("--endpoint-proof", type=Path, required=True)
    args = parser.parse_args()
    configure_pilot_logging()
    try:
        inputs = ProbeInputs(
            args.selection, args.approval, args.backup, args.restore_proof, args.backup_key_file,
        )
        _, local = inspect_local_pilot(args.selection, args.backup, args.restore_proof, args.backup_key_file, args.approval)
        if local is None or os.path.lexists(args.endpoint_proof) or not args.endpoint_proof.parent.is_dir():
            raise ProbeUnavailable("Complete the local preflight and select a fresh proof path")
        credentials = EndpointCredentials.from_env(local.bot, local.bot_credential, local.approval)
        engine = create_engine(
            local.settings.database_url, hide_parameters=True, connect_args={"passfile": os.devnull, "connect_timeout": 4},
        )
        try:
            with locked_pilot_connection(engine, local.identity.workspace_id) as verify_connection:
                def require() -> None:
                    check_current(local, credentials, inputs)
                    verify_connection()

                if os.path.lexists(args.endpoint_proof):
                    raise ProbeUnavailable("An endpoint proof already exists at the selected path")
                receipt = asyncio.run(probe_endpoints(local, credentials, sessionmaker(engine), require))
                if local.recovery is not None and (
                    inputs.backup is None or inputs.restore_proof is None
                    or verified_restore(inputs.backup, inputs.restore_proof, local.backup_key, local.identity) != local.recovery
                ):
                    raise ProbeUnavailable("The verified recovery artifact changed")
                require()
                write_endpoint_proof(args.endpoint_proof, local.backup_key, receipt)
        finally:
            engine.dispose()
    except PILOT_ERRORS:
        parser.exit(1, "Pilot endpoint verification failed. Check local readiness and service access.\n")
    print("Pilot endpoints verified. An authenticated proof was written locally.")


if __name__ == "__main__":
    main()
