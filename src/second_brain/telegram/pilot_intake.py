"""Read exact approved Telegram posts without opening a channel coverage feed."""

from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from datetime import UTC, datetime

from pydantic import HttpUrl, SecretStr
from sqlalchemy.orm import Session, sessionmaker
from telethon import functions, types

from second_brain.captures import Envelope, Receipt, capture, digest
from second_brain.pilot_approval import PilotApproval
from second_brain.policy import AccessMode
from second_brain.retention_access import lock_retention_policy
from second_brain.revocation_journal import JournalConfig
from second_brain.revoke import checked_journal
from second_brain.source_access import PilotIntake, lock_source, lock_telegram_peer
from second_brain.telegram.bot import lock_bot
from second_brain.telegram.mtproto_directory import MtprotoDirectory
from second_brain.telegram.mtproto_events import decode_message, forum_reply
from second_brain.telegram.normalize import Intent, Observation, Peer, Role, SourceRule, normalize

POSTS_PER_REQUEST = 100


class PilotIntakeUnavailable(RuntimeError):
    """The selected account, posts or approval could not be verified."""


def point_revision(date: datetime, edit_date: datetime | None) -> int:
    if date.utcoffset() is None:
        raise PilotIntakeUnavailable("pilot_message_changed")
    if edit_date is None:
        return 1
    if edit_date.utcoffset() is None or edit_date < date:
        raise PilotIntakeUnavailable("pilot_message_changed")
    # Point reads carry edit time but no message PTS. Equal-time conflicting
    # bodies deliberately collide at capture's source-order check.
    return max(2, int(edit_date.timestamp()))


def original_in_topic(message: types.Message, peer: Peer) -> bool:
    header = message.reply_to
    if header is None:
        return True
    if not peer.forum or not isinstance(header, types.MessageReplyHeader) or not header.forum_topic or header.quote:
        return False
    origin = header.reply_to_peer_id
    if origin is not None and (not isinstance(origin, types.PeerChannel) or origin.channel_id != peer.id):
        return False
    topic, reply = forum_reply(message, peer)
    return topic is not None and reply is None and header.reply_to_msg_id == topic


def exact_observations(response: object, ids: tuple[int, ...], peer: Peer, rule: SourceRule) -> dict[int, Observation]:
    if (
        not isinstance(response, (types.messages.ChannelMessages, types.messages.Messages))
        or getattr(response, "inexact", False) or len(response.messages) != len(ids)
    ):
        raise PilotIntakeUnavailable("pilot_message_changed")
    for chat in response.chats:
        if chat.id == peer.id and (
            not isinstance(chat, types.Channel) or chat.left or chat.noforwards or chat.restricted
            or not chat.min and not chat.creator
        ):
            raise PilotIntakeUnavailable("pilot_peer_mismatch")
    found = {}
    expected = frozenset(ids)
    for message in response.messages:
        if (
            isinstance(message, (types.MessageEmpty, types.MessageService)) or not isinstance(message, types.Message)
            or message.id not in expected or message.id in found
            or message.date is None or message.fwd_from is not None or message.grouped_id is not None
            or not original_in_topic(message, peer)
            or message.ttl_period or message.media is not None and not isinstance(
                message.media, (types.MessageMediaEmpty, types.MessageMediaWebPage),
            )
        ):
            raise PilotIntakeUnavailable("pilot_message_changed")
        order = point_revision(message.date, message.edit_date)
        decoded = decode_message(message, peer, 0, AccessMode.ANALYZE, revision_order=order)
        observation = normalize(decoded, rule, peer, AccessMode.ANALYZE) if decoded is not None else None
        if observation is None or observation.mode is not AccessMode.ANALYZE or observation.intent is not Intent.PUBLICATION:
            raise PilotIntakeUnavailable("pilot_message_changed")
        found[message.id] = observation
    return found


async def resolve_approved_peer(directory: MtprotoDirectory, approval: PilotApproval) -> tuple[Peer, types.InputChannel]:
    if directory.account_id != approval.reader_user_id:
        raise PilotIntakeUnavailable("pilot_reader_mismatch")
    source = approval.source_scope
    channel = await directory.channel(source.username)
    peer = directory.peer(source.username, channel)
    if (
        not channel.creator or peer.copy_protected or Role(source.role) not in directory.roles(channel)
        or (peer.id, peer.kind) != (approval.selection.peer_id, source.peer_kind)
        or source.topic_id is not None and not peer.forum
    ):
        raise PilotIntakeUnavailable("pilot_peer_mismatch")
    return peer, directory.input_channel(channel)


async def read_approved_posts(
    directory: MtprotoDirectory, approval: PilotApproval, allowed: Callable[[], Awaitable[bool]],
) -> tuple[Observation, ...]:
    async def require_permission() -> None:
        approved = await allowed()
        now = datetime.now(UTC)
        if not approved or now < source.grant_starts_at or not approval.current(approval.selection, approval.journal_id, now):
            raise PilotIntakeUnavailable("pilot_approval_changed")

    source = approval.source_scope
    role = Role(source.role)

    async def resolve_peer() -> tuple[Peer, types.InputChannel]:
        await require_permission()
        resolved = await resolve_approved_peer(directory, approval)
        await require_permission()
        return resolved

    if directory.account_id != approval.reader_user_id:
        raise PilotIntakeUnavailable("pilot_reader_mismatch")
    peer, address = await resolve_peer()
    rule = SourceRule(peer.id, peer.username, role, source.since, source.topic_id, source.owner_id,
                      frozenset(source.allowed_authors))
    observations: list[Observation] = []
    for start in range(0, len(approval.message_ids), POSTS_PER_REQUEST):
        ids = approval.message_ids[start:start + POSTS_PER_REQUEST]
        await require_permission()
        response = await directory.call(functions.channels.GetMessagesRequest(
            address, [types.InputMessageID(message_id) for message_id in ids],
        ))
        await require_permission()
        found = exact_observations(response, ids, peer, rule)
        verified_peer, address = await resolve_peer()
        if verified_peer != peer:
            raise PilotIntakeUnavailable("pilot_peer_mismatch")
        observations.extend(found[message_id] for message_id in ids)
    return tuple(observations)


def store_approved_posts(
    factory: sessionmaker[Session], config: JournalConfig, approval: PilotApproval, observations: tuple[Observation, ...],
    *, before_commit: Callable[[], None] | None = None,
) -> tuple[tuple[Receipt, bool], ...]:
    selection, source = approval.selection, approval.source_scope
    if tuple(item.place.message_id for item in observations) != approval.message_ids:
        raise PilotIntakeUnavailable("pilot_message_changed")
    receipts: list[tuple[Receipt, bool]] = []
    with ExitStack() as guard, factory.begin() as db:
        lock_bot(db, selection.workspace_id, selection.bot_id)
        lock_telegram_peer(db, selection.workspace_id, source.peer_kind, selection.peer_id)
        lock_source(db, selection.workspace_id, selection.source_id)
        lock_retention_policy(db, selection.workspace_id)
        journal, snapshot = checked_journal(db, config, selection.workspace_id)
        if not approval.current(selection, journal.journal_id, datetime.now(UTC)):
            raise PilotIntakeUnavailable("pilot_approval_changed")
        for item in observations:
            order, message_id = item.revision_order, item.place.message_id
            if (
                order is None or order != point_revision(item.occurred_at, item.edited_at) or item.position != 0
                or item.place.peer_id != selection.peer_id or item.text is None
                or item.occurred_at < source.since or source.topic_id is not None and item.topic_id != source.topic_id
                or item.intent is not Intent.PUBLICATION or item.mode is not AccessMode.ANALYZE
                or item.grouped_id is not None or item.photo or item.pdf or item.reply_to is not None
                or item.original != item.place
            ):
                raise PilotIntakeUnavailable("pilot_message_changed")
            result = capture(
                db, selection.workspace_id, Envelope(
                    source_id=selection.source_id, policy_ref=selection.policy_ref,
                    external_key=f"telegram:{message_id}", delivery_key=f"telegram:{message_id}:{order}",
                    source_order=order, occurred_at=item.occurred_at, origin=HttpUrl(item.address),
                    owner_selected=source.role == Role.COLLECTION, operation="analyze", note=SecretStr(item.text),
                    project_id=approval.project_id,
                ), config, source_kind="telegram", pilot=PilotIntake(message_id, approval.digest),
                delivery_provenance=digest(item.intent.value, item.topic_id, item.place.peer_id, message_id, None),
            )
            if result[0].status == "denied":
                raise PilotIntakeUnavailable("pilot_approval_changed")
            receipts.append(result)
        db.flush()
        guard.enter_context(journal.guard_epoch(snapshot.epoch))
        if before_commit is not None:
            before_commit()
    return tuple(receipts)
