"""Read exact approved Telegram posts without opening a channel coverage feed."""

import re
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from datetime import UTC, datetime
from uuid import UUID

from pydantic import HttpUrl, SecretStr
from sqlalchemy.orm import Session, sessionmaker
from telethon import functions, types

from second_brain.captures import Envelope, Receipt, capture, digest
from second_brain.pilot_approval import (
    PilotApproval,
    PilotSelection,
    PilotSourceScope,
    PrivatePilotSourceScope,
    private_origin,
)
from second_brain.policy import AccessMode, CaptureScope
from second_brain.retention_access import lock_retention_policy
from second_brain.revocation_journal import JournalConfig
from second_brain.revoke import checked_journal
from second_brain.source_access import PilotIntake, lock_source, lock_telegram_peer
from second_brain.telegram.batch_store import open_scope, refresh_batches
from second_brain.telegram.bot import lock_bot
from second_brain.telegram.models import TelegramPilotMessage
from second_brain.telegram.mtproto_directory import MtprotoDirectory, public_usernames
from second_brain.telegram.mtproto_events import decode_message, forum_reply
from second_brain.telegram.normalize import (
    Intent,
    MessageKey,
    Observation,
    Peer,
    PeerKind,
    Role,
    SourceRule,
    normalize,
)
from second_brain.telegram.reader import remember_observation

POSTS_PER_REQUEST = 100
PRIVATE_INVITE = re.compile(r"https://t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]{1,128})")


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


def private_forum(channel: object, peer_id: int) -> bool:
    return bool(
        isinstance(channel, types.Channel) and channel.id == peer_id and channel.megagroup and channel.forum
        and not (channel.left or channel.min or channel.noforwards or channel.restricted
                 or channel.monoforum or channel.broadcast or public_usernames(channel))
    )


def private_observation(message: types.Message, peer: Peer, topic_id: int, order: int) -> Observation | None:
    header = message.reply_to
    if header is not None and (
        not isinstance(header, types.MessageReplyHeader)
        or header.reply_to_scheduled or header.reply_to_msg_id is None
        or not 0 < header.reply_to_msg_id < message.id
        or header.reply_to_peer_id is not None and (
            not isinstance(header.reply_to_peer_id, types.PeerChannel) or header.reply_to_peer_id.channel_id != peer.id
        )
    ):
        return None
    decoded = decode_message(message, peer, 0, AccessMode.REFERENCE, revision_order=order)
    if (
        decoded is None or decoded.topic_id != topic_id or decoded.copy_protected or not message.message.strip()
        or "\0" in message.message
    ):
        return None
    intent = Intent.SELECTION if decoded.forwarded else Intent.COMMENT if decoded.reply_to else Intent.PUBLICATION
    return Observation(
        place=decoded.message, intent=intent, position=0, occurred_at=decoded.occurred_at,
        address=private_origin(peer.id, topic_id, message.id), mode=AccessMode.ANALYZE,
        topic_id=topic_id, original=decoded.message if intent is Intent.PUBLICATION else None,
        reply_to=MessageKey(peer.id, decoded.reply_to) if decoded.reply_to is not None else None,
        text=message.message, revision_order=order, edited_at=decoded.edited_at, grouped_id=decoded.grouped_id,
    )


def exact_observations(
    response: object, ids: tuple[int, ...], peer: Peer, rule: SourceRule | PrivatePilotSourceScope,
) -> dict[int, Observation]:
    if (
        not isinstance(response, (types.messages.ChannelMessages, types.messages.Messages))
        or getattr(response, "inexact", False) or len(response.messages) != len(ids)
    ):
        raise PilotIntakeUnavailable("pilot_message_changed")
    for chat in response.chats:
        if chat.id == peer.id and (
            not isinstance(chat, types.Channel) or chat.left or chat.noforwards or chat.restricted
            or not chat.min and (not chat.creator if peer.public else not private_forum(chat, peer.id))
        ):
            raise PilotIntakeUnavailable("pilot_peer_mismatch")
    found = {}
    expected = frozenset(ids)
    for message in response.messages:
        if (
            isinstance(message, (types.MessageEmpty, types.MessageService)) or not isinstance(message, types.Message)
            or message.id not in expected or message.id in found
            or message.date is None or peer.public and (
                message.fwd_from is not None or message.grouped_id is not None or not original_in_topic(message, peer)
            )
            or message.ttl_period
        ):
            raise PilotIntakeUnavailable("pilot_message_changed")
        media = message.media
        # An explicitly selected private photo can supply its caption through the text-only path.
        if (
            media is not None and not isinstance(media, (types.MessageMediaEmpty, types.MessageMediaWebPage))
            and not (isinstance(rule, PrivatePilotSourceScope) and isinstance(media, types.MessageMediaPhoto)
                     and not (media.ttl_seconds or media.spoiler))
        ):
            raise PilotIntakeUnavailable("pilot_message_changed")
        order = point_revision(message.date, message.edit_date)
        if isinstance(rule, SourceRule):
            decoded = decode_message(message, peer, 0, AccessMode.ANALYZE, revision_order=order)
            observation = normalize(decoded, rule, peer, AccessMode.ANALYZE) if decoded is not None else None
            if observation is not None and observation.intent is not Intent.PUBLICATION:
                observation = None
        else:
            observation = private_observation(message, peer, rule.topic_id, order)
        if observation is None or observation.mode is not AccessMode.ANALYZE:
            raise PilotIntakeUnavailable("pilot_message_changed")
        found[message.id] = observation
    return found


async def resolve_approved_peer(
    directory: MtprotoDirectory, approval: PilotApproval, private_invite: str | None = None,
) -> tuple[Peer, types.InputChannel]:
    if directory.account_id != approval.reader_user_id:
        raise PilotIntakeUnavailable("pilot_reader_mismatch")
    source = approval.source_scope
    if isinstance(source, PrivatePilotSourceScope):
        invite = PRIVATE_INVITE.fullmatch(private_invite or "")
        if invite is None:
            raise PilotIntakeUnavailable("pilot_private_invite_missing")
        peer_id = approval.selection.peer_id
        resolved = await directory.call(functions.messages.CheckChatInviteRequest(invite[1]))
        if not isinstance(resolved, types.ChatInviteAlready) or not private_forum(resolved.chat, peer_id):
            raise PilotIntakeUnavailable("pilot_peer_mismatch")
        address = directory.input_channel(resolved.chat)
        current = await directory.call(functions.channels.GetChannelsRequest([address]))
        if (
            not isinstance(current, (types.messages.Chats, types.messages.ChatsSlice))
            or len(current.chats) != 1 or not private_forum(current.chats[0], peer_id)
        ):
            raise PilotIntakeUnavailable("pilot_peer_mismatch")
        return Peer(peer_id, "", PeerKind.SUPERGROUP, public=False, forum=True), directory.input_channel(current.chats[0])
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
    private_invite: str | None = None,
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
        resolved = await resolve_approved_peer(directory, approval, private_invite)
        await require_permission()
        return resolved

    if directory.account_id != approval.reader_user_id:
        raise PilotIntakeUnavailable("pilot_reader_mismatch")
    peer, address = await resolve_peer()
    private = isinstance(source, PrivatePilotSourceScope)
    if isinstance(source, PrivatePilotSourceScope):
        rule: SourceRule | PrivatePilotSourceScope = source
    else:
        rule = SourceRule(peer.id, peer.username, role, source.since, source.topic_id, source.owner_id,
                          frozenset(source.allowed_authors))
    batch_size = 1 if private else POSTS_PER_REQUEST
    observations: list[Observation] = []
    for start in range(0, len(approval.message_ids), batch_size):
        ids = approval.message_ids[start:start + batch_size]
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
    private = isinstance(source, PrivatePilotSourceScope)
    if tuple(item.place.message_id for item in observations) != approval.message_ids:
        raise PilotIntakeUnavailable("pilot_message_changed")
    receipts: list[tuple[Receipt, bool]] = []
    with ExitStack() as guard, factory.begin() as db:
        if isinstance(selection, PilotSelection):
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
                or isinstance(source, PilotSourceScope) and item.occurred_at < source.since
                or source.topic_id is not None and item.topic_id != source.topic_id
                or item.mode is not AccessMode.ANALYZE or item.photo or item.pdf
                or not private and (item.intent is not Intent.PUBLICATION or item.grouped_id is not None
                                    or item.reply_to is not None or item.original != item.place)
            ):
                raise PilotIntakeUnavailable("pilot_message_changed")
            if isinstance(source, PrivatePilotSourceScope) and (
                not item.text.strip() or item.address != private_origin(selection.peer_id, source.topic_id, message_id)
                or item.intent not in (Intent.PUBLICATION, Intent.SELECTION, Intent.COMMENT)
                or item.original != (item.place if item.intent is Intent.PUBLICATION else None)
                or item.reply_to is not None and (
                    item.intent is Intent.PUBLICATION or item.reply_to.peer_id != selection.peer_id
                    or not 0 < item.reply_to.message_id < message_id
                )
                or item.intent is Intent.COMMENT and item.reply_to is None
            ):
                raise PilotIntakeUnavailable("pilot_message_changed")
            provenance = digest(item.intent.value, item.topic_id, item.place.peer_id, message_id,
                                item.reply_to.message_id if item.reply_to else None)
            if item.grouped_id is not None:
                provenance = digest(provenance, item.grouped_id)
            result = capture(
                db, selection.workspace_id, Envelope(
                    source_id=selection.source_id, policy_ref=selection.policy_ref,
                    external_key=f"telegram:{message_id}", delivery_key=f"telegram:{message_id}:{order}",
                    source_order=order, occurred_at=item.occurred_at, origin=HttpUrl(item.address),
                    owner_selected=source.role == Role.COLLECTION, operation="analyze", note=SecretStr(item.text),
                    project_id=approval.project_id,
                ), config, source_kind="telegram", pilot=PilotIntake(message_id, approval.digest),
                delivery_provenance=provenance, telegram_topic_id=item.topic_id if private else None,
            )
            if result[0].status == "denied":
                raise PilotIntakeUnavailable("pilot_approval_changed")
            if isinstance(source, PrivatePilotSourceScope) and (capture_id := result[0].capture_id) is not None:
                db.flush()
                scope = CaptureScope(selection.workspace_id, selection.source_id, selection.policy_ref)
                remember_private_message(db, scope, capture_id, source.topic_id, item)
                if item.intent in (Intent.SELECTION, Intent.COMMENT):
                    remember_observation(db, item, scope, capture_id, None, None,
                                         duplicate=result[1], provenance=provenance, now=datetime.now(UTC))
            receipts.append(result)
        db.flush()
        if private:
            batch_scope = open_scope(db, selection.workspace_id, selection.source_id, snapshot)
            if batch_scope is None:
                raise PilotIntakeUnavailable("pilot_approval_changed")
            refresh_batches(db, batch_scope)
            db.flush()
        guard.enter_context(journal.guard_epoch(snapshot.epoch))
        if before_commit is not None:
            before_commit()
    return tuple(receipts)


def remember_private_message(
    db: Session, scope: CaptureScope, capture_id: UUID, topic_id: int, item: Observation,
) -> None:
    key = scope.workspace_id, scope.source_id, capture_id
    parent = item.reply_to.message_id if item.reply_to else None
    row = db.get(TelegramPilotMessage, key)
    expected = item.place.message_id, topic_id, item.intent, parent, item.grouped_id
    if row is None:
        db.add(TelegramPilotMessage(
            workspace_id=scope.workspace_id, source_id=scope.source_id, capture_id=capture_id,
            message_id=item.place.message_id, topic_id=topic_id, intent=item.intent,
            reply_to_message_id=parent, grouped_id=item.grouped_id,
        ))
    elif (row.message_id, row.topic_id, row.intent, row.reply_to_message_id, row.grouped_id) != expected:
        raise PilotIntakeUnavailable("pilot_message_changed")
