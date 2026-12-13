"""Deliver one published pilot proposal to the approved personal chat."""

import argparse
import asyncio
import os
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.redaction import redacted
from second_brain.capture_models import Revision
from second_brain.decision_models import (
    Decision,
    Idea,
    PilotAnalysisAttempt,
    Proposal,
    ProposalContent,
)
from second_brain.ideas import idea_proposals
from second_brain.pilot_analysis import AnalysisTarget, load_target
from second_brain.pilot_endpoint_proof import EndpointCredentials
from second_brain.pilot_import import require_endpoint
from second_brain.pilot_probe import (
    PILOT_ERRORS,
    ProbeInputs,
    ProbeUnavailable,
    configure_pilot_logging,
    locked_pilot_connection,
)
from second_brain.preflight import BACKUP_MAX_AGE, LocalPilot, inspect_local_pilot
from second_brain.retention_access import operational_expired, retention_observed
from second_brain.retention_policy import expired
from second_brain.revocation_journal import JournalUnavailable
from second_brain.revoke import proposal_available
from second_brain.telegram.bot import lock_link
from second_brain.telegram.bot_models import PersonalBotAction, PersonalBotDelivery, PersonalBotLink
from second_brain.telegram.bot_poll import send_proposal_card
from second_brain.telegram.buttons import PILOT_DECLINE, Markup, action_button
from second_brain.telegram.delivery import (
    BotSendUnknown,
    confirmed,
    create_delivery,
    saved_delivery,
)

type SendPilotCard = Callable[[int, str, Markup | None, Callable[[], None]], int]


@dataclass(frozen=True)
class PilotCard:
    target: AnalysisTarget
    proposal: Proposal
    content: ProposalContent
    link: PersonalBotLink


@dataclass(frozen=True)
class DeliveryOutcome:
    state: str
    code: str
    repeated: bool = False


def load_card(db: Session, local: LocalPilot, message_id: int, proposal_id: UUID) -> PilotCard:
    approval = local.approval
    selection = approval.selection
    workspace = selection.workspace_id
    link = confirmed(lock_link(db, workspace, local.bot), local.bot)
    if link is None or (link.link_id, link.user_id, link.chat_id) != (
        selection.link_id, selection.owner_user_id, selection.chat_id,
    ):
        raise ProbeUnavailable("The approved recipient changed")
    target = load_target(db, local, message_id)
    attempt = db.get(PilotAnalysisAttempt, target.key)
    if attempt is None or (attempt.state, attempt.approval_digest, attempt.proposal_id) != (
        "published", approval.digest, proposal_id,
    ):
        raise ProbeUnavailable("Select the proposal published for the approved edition")
    proposal = db.scalar(select(Proposal).where(Proposal.workspace_id == workspace, Proposal.id == proposal_id))
    if proposal is None:
        raise ProbeUnavailable("The selected proposal is unavailable")
    idea = db.get(Idea, (workspace, proposal.idea_id))
    content = db.get(ProposalContent, (workspace, proposal.idea_id, proposal.version))
    if (
        idea is None or content is None
        or (idea.source_id, idea.document_id, idea.project_id, idea.project_revision) != (
            selection.source_id, target.revision.document_id, approval.project_id, approval.project_revision,
        )
        or (content.source_id, content.policy_ref, content.revision_id, content.analysis_provider) != (
            selection.source_id, selection.policy_ref, target.revision.id, approval.budget.provider,
        )
        or proposal.source_order != target.revision.source_order
        or content.media_input is not False
        or db.scalar(idea_proposals(idea).limit(1)) != proposal
        or not proposal_available(db, target.snapshot, content, now=datetime.now(UTC))
    ):
        raise ProbeUnavailable("The selected proposal is no longer available")
    return PilotCard(target, proposal, content, link)


def card_message(title: str, code: str) -> str:
    title = " ".join(title.split())
    return (
        f"{title}\n\n{code}\n\n"
        "В Second Brain откройте «Решения». Введите код в поле «Причина решения или код» и нажмите «Найти»."
    )


def deliver_approved_card(
    local: LocalPilot, factory: sessionmaker[Session], message_id: int, proposal_id: UUID,
    require: Callable[[], None], send: SendPilotCard,
) -> DeliveryOutcome:
    selection = local.approval.selection
    require()
    with ExitStack() as guard, factory.begin() as db:
        card = load_card(db, local, message_id, proposal_id)
        existing = saved_delivery(db, card.proposal, card.link)
        if existing is not None:
            return DeliveryOutcome(existing.state, existing.code, repeated=True)
        if db.get(Decision, (card.proposal.workspace_id, card.proposal.idea_id, card.proposal.version)) is not None:
            raise ProbeUnavailable("The selected proposal already has a decision")
        guard.enter_context(card.target.journal.guard_epoch(card.target.snapshot.epoch))
        now = datetime.now(UTC)
        reserved = create_delivery(db, card.proposal, card.link, now=now, attempted=True)
        decline = action_button(db, reserved, PILOT_DECLINE, "Отклонить", now) if card.content.missing_evidence is None else None
        delivery_id, code = reserved.id, reserved.code

    sending_started = False
    try:
        with factory.begin() as db:
            card = load_card(db, local, message_id, proposal_id)
            row = db.get(PersonalBotDelivery, delivery_id, with_for_update=True)
            if row is None or (row.link_id, row.idea_id, row.version, row.state) != (
                card.link.link_id, card.proposal.idea_id, card.proposal.version, "unknown",
            ):
                raise ProbeUnavailable("The reserved card changed")
            reserved_at = row.queued_at
            if db.get(Decision, (card.proposal.workspace_id, card.proposal.idea_id, card.proposal.version)) is not None:
                raise ProbeUnavailable("The selected proposal already has a decision")
            if redacted(card.content.title) != card.content.title:
                raise ProbeUnavailable("The card title contains protected text")
            text = card_message(card.content.title, code)
            keyboard: list[list[dict[str, object]]] = [[{"text": "Скопировать код", "copy_text": {"text": code}}]]
            if decline is not None:
                keyboard.append([dict(decline)])
            markup: Markup = {"inline_keyboard": keyboard}
            target = card.target
            observed = db.scalar(select(retention_observed(target.snapshot, Revision)).where(
                Revision.workspace_id == target.revision.workspace_id,
                Revision.source_id == target.revision.source_id,
                Revision.id == target.revision.id,
            ))
            if observed is None:
                raise ProbeUnavailable("The selected edition has no retention start")

            def require_current() -> None:
                try:
                    require()
                except PILOT_ERRORS:
                    raise ProbeUnavailable("Pilot proof changed before the request body") from None
                now = datetime.now(UTC)
                if (
                    not local.approval.current(selection, target.journal.journal_id, now)
                    or now >= local.recovery.archive_created_at + BACKUP_MAX_AGE
                    or expired(target.snapshot.retention, observed, "telegram", "derived", now=now)
                    or operational_expired(target.snapshot, reserved_at, now=now)
                ):
                    raise ProbeUnavailable("The approved card expired before sending")

            def before_body() -> None:
                nonlocal sending_started
                if sending_started:
                    raise BotSendUnknown("Could not confirm Telegram card delivery")
                require_current()
                sending_started = True

            with target.journal.guard_epoch(target.snapshot.epoch):
                require_current()
                sent_id = send(selection.chat_id, text, markup, before_body)
                if not sending_started or type(sent_id) is not int or not 0 < sent_id < 2**63:
                    raise BotSendUnknown("Could not confirm Telegram card delivery")
            row.state, row.message_id = "sent", sent_id
            if decline is not None:
                action = db.get(PersonalBotAction, UUID(hex=decline["callback_data"]))
                if action is None:
                    raise ProbeUnavailable("The reserved action changed")
                action.prompt_message_id = sent_id
    except BotSendUnknown:
        return DeliveryOutcome("unknown", code)
    except (ProbeUnavailable, JournalUnavailable, HTTPException, OSError, ValueError):
        if sending_started:
            return DeliveryOutcome("unknown", code)
        with factory.begin() as db:
            row = db.get(PersonalBotDelivery, delivery_id, with_for_update=True)
            if row is not None and row.state == "unknown":
                row.state, row.attempted_at = "unavailable", None
        return DeliveryOutcome("unavailable", code)
    return DeliveryOutcome("sent", code)


def print_outcome(outcome: DeliveryOutcome) -> None:
    if outcome.repeated:
        print("Existing attempt.")
    if outcome.state == "sent":
        print(f"Telegram confirmed the send. Card code {outcome.code}.")
    elif outcome.state == "unknown":
        print(f"Telegram did not confirm delivery. Check the paired chat for card code {outcome.code}.")
    else:
        print("Pilot delivery was stopped before sending.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Explicitly deliver one approved pilot card", allow_abbrev=False)
    parser.add_argument("--confirm-network-delivery", action="store_true", required=True)
    parser.add_argument("--message-id", type=int, required=True)
    parser.add_argument("--proposal-id", type=UUID, required=True)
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
        if local is None or args.message_id not in local.approval.message_ids:
            raise ProbeUnavailable("Complete local preflight and select the approved card")
        credentials = EndpointCredentials.from_env(local.bot, local.bot_credential, local.approval)
        engine = create_engine(
            local.settings.database_url, hide_parameters=True, connect_args={"passfile": os.devnull, "connect_timeout": 4},
        )
        try:
            with locked_pilot_connection(engine, local.identity.workspace_id) as verify_connection:
                def require() -> None:
                    verify_connection()
                    require_endpoint(local, credentials, inputs, args.endpoint_proof)

                async def post(chat_id: int, text: str, markup: Markup | None, before_body: Callable[[], None]) -> int:
                    async with httpx.AsyncClient(
                        base_url=f"https://api.telegram.org/bot{credentials.bot_credential}/",
                        trust_env=False, follow_redirects=False,
                    ) as client:
                        return await send_proposal_card(client, chat_id, text, markup, before_body=before_body)

                def send(chat_id: int, text: str, markup: Markup | None, before_body: Callable[[], None]) -> int:
                    return asyncio.run(post(chat_id, text, markup, before_body))

                outcome = deliver_approved_card(local, sessionmaker(engine), args.message_id, args.proposal_id, require, send)
        finally:
            engine.dispose()
    except PILOT_ERRORS:
        parser.exit(1, "Pilot delivery failed. Check local readiness and any recorded attempt.\n")
    print_outcome(outcome)
    if outcome.state != "sent":
        parser.exit(1)


if __name__ == "__main__":
    main()
