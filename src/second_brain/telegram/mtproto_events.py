"""Translate Telethon's wire objects while preserving the distinction between state and events."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from telethon import types

from second_brain.analysis.pdf import PDF_TYPE
from second_brain.policy import AccessMode
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.normalize import ActorKind, EventKind, MessageKey, Peer, Update


def channel_id(message: object) -> int | None:
    peer_id = getattr(message, "peer_id", None)
    return peer_id.channel_id if isinstance(peer_id, types.PeerChannel) else None


def forum_reply(message: types.Message, peer: Peer) -> tuple[int | None, int | None]:
    reply = message.reply_to
    topic = 1 if peer.forum else None
    if not isinstance(reply, types.MessageReplyHeader):
        return topic, None
    if reply.reply_to_peer_id is not None and (
        not isinstance(reply.reply_to_peer_id, types.PeerChannel) or reply.reply_to_peer_id.channel_id != peer.id
    ):
        return topic if not peer.forum else None, None
    direct = reply.reply_to_msg_id
    if peer.forum and reply.forum_topic:
        topic = reply.reply_to_top_id or direct
        if topic is None or not 0 < topic < message.id:
            return None, None
        if topic == direct:
            direct = None
    return topic, direct if direct is not None and 0 < direct < message.id else None


def decode_message(
    message: object, peer: Peer, position: int, mode: AccessMode, *, revision_order: int,
    first_possible_position: int | None = None,
) -> Update | None:
    if isinstance(message, (types.MessageEmpty, types.MessageService)) or not isinstance(message, types.Message):
        return None
    if channel_id(message) != peer.id or not 0 < message.id or message.date is None:
        return None
    if message.date.utcoffset() is None:
        return None
    actor = message.from_id
    if isinstance(actor, types.PeerUser):
        actor_kind, actor_id = ActorKind.USER, actor.user_id
    elif isinstance(actor, types.PeerChannel):
        actor_kind, actor_id = ActorKind.CHANNEL, actor.channel_id
    else:
        actor_kind, actor_id = ActorKind.UNKNOWN, None
    topic, reply_to = forum_reply(message, peer)
    forwarded = message.fwd_from is not None
    original = None
    if (
        isinstance(message.fwd_from, types.MessageFwdHeader)
        and isinstance(message.fwd_from.from_id, types.PeerChannel)
        and message.fwd_from.channel_post is not None and message.fwd_from.channel_post > 0
    ):
        original = MessageKey(message.fwd_from.from_id.channel_id, message.fwd_from.channel_post)
    protected = bool(peer.copy_protected or message.noforwards or message.restriction_reason)
    body = message.message if mode is AccessMode.ANALYZE and not forwarded and not protected else None
    photo = None
    pdf = None
    if mode is AccessMode.ANALYZE and not forwarded and not protected:
        media = message.media
        if (
            isinstance(media, types.MessageMediaPhoto) and isinstance(media.photo, types.Photo)
            and not message.ttl_period and not media.ttl_seconds and not media.spoiler
        ):
            photo = media.photo.id
        elif (
            isinstance(media, types.MessageMediaDocument) and isinstance(media.document, types.Document)
            and not message.ttl_period and not media.ttl_seconds and not media.spoiler
            and media.document.mime_type.strip().lower() == PDF_TYPE
        ):
            pdf = media.document
    return Update(
        message=MessageKey(peer.id, message.id), position=position, occurred_at=message.date,
        kind=EventKind.REPLY if reply_to is not None else EventKind.MESSAGE, actor_kind=actor_kind,
        actor_id=actor_id, topic_id=topic, text=body, forwarded=forwarded, original=original,
        reply_to=reply_to, grouped_id=message.grouped_id, copy_protected=protected,
        revision_order=revision_order, first_possible_position=first_possible_position,
        edited_at=message.edit_date, photo_id=photo,
        pdf_document_id=pdf.id if pdf is not None else None, pdf_size=pdf.size if pdf is not None else None,
    )


@dataclass(frozen=True)
class RawUpdate:
    peer_id: int
    coverage: VerifiedRange
    updates: tuple[Update, ...]


def unambiguous_positions(updates: Iterable[RawUpdate]) -> tuple[tuple[RawUpdate, ...], bool]:
    spans: dict[VerifiedRange, RawUpdate] = {}
    conflicting: set[VerifiedRange] = set()
    for update in updates:
        if spans.setdefault(update.coverage, update) != update:
            conflicting.add(update.coverage)
    farthest = None
    for span in sorted(spans):
        if farthest is not None and farthest.through > span.after:
            conflicting.update((farthest, span))
        if farthest is None or farthest.through < span.through:
            farthest = span
    return tuple(spans[span] for span in sorted(spans) if span not in conflicting), bool(conflicting)


def positioned_peer(raw: object) -> int | None:
    if isinstance(raw, (types.UpdateNewChannelMessage, types.UpdateEditChannelMessage)):
        return channel_id(raw.message)
    if isinstance(raw, (
        types.UpdateDeleteChannelMessages, types.UpdateChannelTooLong, types.UpdatePinnedChannelMessages,
        types.UpdateChannelWebPage,
    )):
        return raw.channel_id
    return None


def decode_raw(raw: object, peer: Peer, mode: AccessMode, *, now: datetime | None = None) -> RawUpdate | None:
    if positioned_peer(raw) != peer.id or not isinstance(raw, (
        types.UpdateNewChannelMessage, types.UpdateEditChannelMessage, types.UpdateDeleteChannelMessages,
        types.UpdatePinnedChannelMessages, types.UpdateChannelWebPage,
    )):
        return None
    # Telethon can synthesize UpdateNewChannelMessage without a position during its own catch-up.
    if not 0 < raw.pts_count <= raw.pts <= 2**31 - 1:
        return None
    coverage = VerifiedRange(raw.pts - raw.pts_count, raw.pts)
    if isinstance(raw, (types.UpdatePinnedChannelMessages, types.UpdateChannelWebPage)):
        return RawUpdate(peer.id, coverage, ())
    if isinstance(raw, types.UpdateDeleteChannelMessages):
        occurred_at = now or datetime.now(UTC)
        updates = tuple(Update(
            message=MessageKey(peer.id, message_id), position=raw.pts, occurred_at=occurred_at,
            kind=EventKind.DELETE,
        ) for message_id in raw.messages if message_id > 0)
        return RawUpdate(peer.id, coverage, updates) if updates and len(updates) == len(raw.messages) else None
    if isinstance(raw, types.UpdateNewChannelMessage) and getattr(raw.message, "edit_date", None) is not None:
        return None
    message = decode_message(
        raw.message, peer, raw.pts, mode,
        revision_order=raw.pts + 1 if isinstance(raw, types.UpdateEditChannelMessage) else 1,
    )
    if message is None and not isinstance(raw.message, types.MessageService):
        return None
    return RawUpdate(peer.id, coverage, (message,) if message is not None else ())


@dataclass(frozen=True)
class DifferencePage:
    updates: tuple[Update, ...]
    observed: int
    verified: int
    final: bool
    usable: bool = True


def content_state(update: Update) -> Update:
    return replace(update, position=1, revision_order=None, first_possible_position=None)


def decode_difference(response: object, peer: Peer, after: int, mode: AccessMode) -> DifferencePage:
    if isinstance(response, types.updates.ChannelDifferenceTooLong):
        dialog = response.dialog
        pts = getattr(dialog, "pts", None)
        if not isinstance(getattr(dialog, "peer", None), types.PeerChannel) or dialog.peer.channel_id != peer.id:
            return DifferencePage((), after, after, True, usable=False)
        if not isinstance(pts, int) or not after < pts <= 2**31 - 1:
            return DifferencePage((), after, after, True, usable=False)
        return DifferencePage((), pts, after, True)
    if isinstance(response, types.updates.ChannelDifferenceEmpty):
        return DifferencePage(
            (), max(after, response.pts), after, True, usable=bool(response.final) and response.pts >= after,
        )
    if not isinstance(response, types.updates.ChannelDifference) or not after < response.pts <= 2**31 - 1:
        return DifferencePage((), after, after, True, usable=False)

    complete = bool(response.other_updates or response.new_messages)
    positioned_updates = []
    received_at = datetime.now(UTC)
    for raw in response.other_updates:
        positioned = decode_raw(raw, peer, mode, now=received_at)
        if positioned is None or not after <= positioned.coverage.after < positioned.coverage.through <= response.pts:
            # Unknown or unpositioned updates are not evidence of a complete interval.
            complete = False
        else:
            positioned_updates.append(positioned)
    clean, conflicting = unambiguous_positions(positioned_updates)
    complete = complete and not conflicting
    explicit = [item for span in clean for item in span.updates]

    same_page = {(item.message.message_id, content_state(item)) for item in explicit if item.kind is not EventKind.DELETE}
    snapshots = []
    for message in response.new_messages:
        if isinstance(message, types.MessageService) and channel_id(message) == peer.id:
            continue
        # The response certifies a page, not an individual event position for these snapshots.
        item = decode_message(message, peer, response.pts, mode, revision_order=1, first_possible_position=after + 1)
        if item is None:
            complete = False
        elif getattr(message, "edit_date", None) is not None:
            if (item.message.message_id, content_state(item)) not in same_page:
                complete = False
        else:
            snapshots.append(item)
    return DifferencePage(
        (*snapshots, *explicit), response.pts, response.pts if complete else after,
        bool(response.final) or not complete,
    )
