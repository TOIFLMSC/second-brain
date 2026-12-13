"""Poll only the approved personal pilot decision actions."""

import argparse
import asyncio
import logging
import os
from collections.abc import Callable
from pathlib import Path
from time import sleep

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from second_brain.pilot_actions import PilotActions
from second_brain.pilot_endpoint_proof import EndpointCredentials
from second_brain.pilot_import import require_endpoint
from second_brain.pilot_probe import (
    PILOT_ERRORS,
    ProbeInputs,
    ProbeUnavailable,
    configure_pilot_logging,
)
from second_brain.preflight import inspect_local_pilot
from second_brain.telegram.bot_poll import (
    BotTransportError,
    PersonalBotPoller,
    TelegramBotAPI,
    locked_personal_poller,
    send_proposal_card,
)
from second_brain.telegram.buttons import Markup

log = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description="Poll for explicitly approved pilot decision actions", allow_abbrev=False)
    parser.add_argument("--confirm-network-actions", action="store_true", required=True)
    parser.add_argument("--once", action="store_true")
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
            raise ProbeUnavailable("Complete local preflight before polling for pilot actions")
        bot = local.delivery_bot
        credentials = EndpointCredentials.from_env(bot, local.bot_credential, local.approval)
        engine = create_engine(
            local.settings.database_url, hide_parameters=True, connect_args={"passfile": os.devnull, "connect_timeout": 4},
        )
        try:
            workspace = local.identity.workspace_id
            base_url = f"https://api.telegram.org/bot{credentials.bot_credential}/"
            with engine.connect() as control, locked_personal_poller(control, workspace, bot.bot_id) as verify:
                def require() -> None:
                    try:
                        verify()
                        require_endpoint(local, credentials, inputs, args.endpoint_proof)
                    except PILOT_ERRORS:
                        raise ProbeUnavailable("Pilot polling authority changed") from None

                with httpx.Client(
                    base_url=base_url, timeout=httpx.Timeout(32, connect=5), trust_env=False, follow_redirects=False,
                ) as client, asyncio.Runner() as runner:
                    async def post(chat: int, body: str, markup: Markup | None, permit: Callable[[], None]) -> int:
                        async with httpx.AsyncClient(
                            base_url=base_url, trust_env=False, follow_redirects=False,
                        ) as sender:
                            return await send_proposal_card(sender, chat, body, markup, before_body=permit)

                    def send(chat: int, body: str, markup: Markup | None, permit: Callable[[], None]) -> int:
                        return runner.run(post(chat, body, markup, permit))

                    transport = TelegramBotAPI(client, before_body=require)
                    factory = sessionmaker(engine)
                    actions = PilotActions(local, factory, require, send, transport.answer_callback)
                    poller = PersonalBotPoller(factory, workspace, bot, transport, pilot=actions)
                    while True:
                        try:
                            poller.poll_once()
                        except BotTransportError:
                            if args.once:
                                raise
                            log.warning("Pilot Bot API poll unavailable")
                            sleep(5)
                        if args.once:
                            break
        finally:
            engine.dispose()
    except KeyboardInterrupt:
        return
    except PILOT_ERRORS:
        parser.exit(1, "Pilot polling stopped. Check local readiness and the recorded delivery or decision.\n")


if __name__ == "__main__":
    main()
