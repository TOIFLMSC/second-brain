"""Import exactly the approved Telegram posts after endpoint verification."""

import argparse
import asyncio
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from second_brain.captures import Receipt
from second_brain.pilot_approval import PrivatePilotSourceScope
from second_brain.pilot_endpoint_proof import EndpointCredentials, read_endpoint_proof
from second_brain.pilot_probe import (
    PILOT_ERRORS,
    ProbeInputs,
    ProbeUnavailable,
    check_current,
    configure_pilot_logging,
    locked_pilot_connection,
    open_reader,
)
from second_brain.preflight import LocalPilot, inspect_local_pilot
from second_brain.telegram.pilot_intake import read_approved_posts, store_approved_posts


def require_endpoint(
    local: LocalPilot, credentials: EndpointCredentials, inputs: ProbeInputs, endpoint_path: Path,
) -> None:
    check_current(local, credentials, inputs)
    proof = read_endpoint_proof(endpoint_path, local.backup_key)
    if not local.proof_matches(proof, credentials, now=datetime.now(UTC)):
        raise ProbeUnavailable("Pilot endpoint proof is no longer current")


async def import_approved_posts(
    local: LocalPilot, credentials: EndpointCredentials, factory: sessionmaker[Session], require: Callable[[], None],
) -> tuple[tuple[Receipt, bool], ...]:
    config = local.settings.revocations
    if config is None:
        raise ProbeUnavailable("The pilot requires a revocation journal")

    async def allowed() -> bool:
        require()
        return True

    @contextmanager
    def permit_reads() -> Iterator[None]:
        require()
        with config.open(local.identity.workspace_id).guard_epoch(local.identity.epoch):
            require()
            yield

    require()
    async with open_reader(local, credentials, require, permit_reads=permit_reads) as directory:
        if isinstance(local.approval.source_scope, PrivatePilotSourceScope):
            observations = await read_approved_posts(directory, local.approval, allowed, credentials.private_invite)
        else:
            observations = await read_approved_posts(directory, local.approval, allowed)
    require()
    return store_approved_posts(factory, config, local.approval, observations, before_commit=require)


def main() -> None:
    parser = argparse.ArgumentParser(description="Explicitly import the verified pilot posts", allow_abbrev=False)
    parser.add_argument("--confirm-network-read", action="store_true", required=True)
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--approval", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--restore-proof", type=Path, required=True)
    parser.add_argument("--backup-key-file", type=Path, required=True)
    parser.add_argument("--endpoint-proof", type=Path, required=True)
    args = parser.parse_args()
    configure_pilot_logging()
    try:
        inputs = ProbeInputs(args.selection, args.approval, args.backup, args.restore_proof, args.backup_key_file)
        _, local = inspect_local_pilot(inputs.selection, inputs.backup, inputs.restore_proof, inputs.backup_key, inputs.approval)
        if local is None:
            raise ProbeUnavailable("Complete the local preflight before reading the selected posts")
        credentials = EndpointCredentials.from_env(local.bot, local.bot_credential, local.approval)
        engine = create_engine(
            local.settings.database_url, hide_parameters=True, connect_args={"passfile": os.devnull, "connect_timeout": 4},
        )
        try:
            with locked_pilot_connection(engine, local.identity.workspace_id) as verify_connection:
                def require() -> None:
                    require_endpoint(local, credentials, inputs, args.endpoint_proof)
                    verify_connection()

                results = asyncio.run(import_approved_posts(local, credentials, sessionmaker(engine), require))
        finally:
            engine.dispose()
    except PILOT_ERRORS:
        parser.exit(1, "Pilot import failed. Check the approval, endpoint proof and selected posts.\n")
    stored = sum(receipt.capture_id is not None and not replay for receipt, replay in results)
    replays = sum(replay for _, replay in results)
    expired = sum(receipt.status == "expired" for receipt, _ in results)
    print(f"Pilot import recorded {stored} captures, {replays} repeats, and {expired} expired entries.")


if __name__ == "__main__":
    main()
