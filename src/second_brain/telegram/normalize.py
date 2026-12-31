"""Normalize trusted adapter observations without ingesting unrelated payloads."""

import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum

from second_brain.analysis.pdf import MAX_PDF_BYTES
from second_brain.policy import AccessMode

HANDLE = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")


class Role(StrEnum):
    COLLECTION = "collection"
    EDITORIAL = "editorial"
    FEED = "feed"


class PeerKind(StrEnum):
    CHANNEL = "channel"
    SUPERGROUP = "supergroup"
    OTHER = "other"


class ActorKind(StrEnum):
    USER = "user"
    CHANNEL = "channel"
    ANONYMOUS = "anonymous"
    UNKNOWN = "unknown"


class EventKind(StrEnum):
    MESSAGE = "message"
    REPLY = "reply"
    DELETE = "delete"


class Intent(StrEnum):
    PUBLICATION = "publication"
    SELECTION = "selection"
    COMMENT = "comment"
    DELETE = "delete"


@dataclass(frozen=True)
class Peer:
    id: int
    username: str
    kind: PeerKind
    public: bool
    forum: bool = False
    copy_protected: bool = False


@dataclass(frozen=True)
class SourceRule:
    peer_id: int
    username: str
    role: Role
    since: datetime
    topic_id: int | None = None
    owner_id: int | None = None
    allowed_authors: frozenset[int] = frozenset()
    paused: bool = False


@dataclass(frozen=True)
class MessageKey:
    peer_id: int
    message_id: int


@dataclass(frozen=True)
class PhotoReference:
    message_id: int
    photo_id: int
    grouped_id: int | None
    edited_at: datetime | None

    def fingerprint(self) -> tuple[int, int, int | None, str | None]:
        edited = self.edited_at.astimezone(UTC).isoformat() if self.edited_at is not None else None
        return self.message_id, self.photo_id, self.grouped_id, edited


@dataclass(frozen=True)
class PdfReference:
    message_id: int
    document_id: int
    grouped_id: int | None
    edited_at: datetime | None
    size: int

    def fingerprint(self) -> tuple[int, int, int | None, str | None, int]:
        edited = self.edited_at.astimezone(UTC).isoformat() if self.edited_at is not None else None
        return self.message_id, self.document_id, self.grouped_id, edited, self.size


@dataclass(frozen=True)
class Update:
    message: MessageKey
    position: int
    occurred_at: datetime
    kind: EventKind = EventKind.MESSAGE
    actor_kind: ActorKind = ActorKind.UNKNOWN
    actor_id: int | None = None
    topic_id: int | None = None
    text: str | None = field(default=None, repr=False)
    forwarded: bool = False
    original: MessageKey | None = None
    reply_to: int | None = None
    grouped_id: int | None = None
    copy_protected: bool = False
    revision_order: int | None = None
    first_possible_position: int | None = None
    edited_at: datetime | None = None
    photo_id: int | None = None
    pdf_document_id: int | None = None
    pdf_size: int | None = None


@dataclass(frozen=True)
class Observation:
    place: MessageKey
    intent: Intent
    position: int
    occurred_at: datetime
    address: str
    mode: AccessMode
    topic_id: int | None
    original: MessageKey | None = None
    reply_to: MessageKey | None = None
    grouped_id: int | None = None
    text: str | None = field(default=None, repr=False)
    revision_order: int | None = None
    first_possible_position: int | None = None
    edited_at: datetime | None = None
    photo: PhotoReference | None = None
    pdf: PdfReference | None = None


def public_handle(address: str) -> str:
    value = address.strip()
    value = value.removeprefix("@") if value.startswith("@") else value.removeprefix("https://t.me/")
    if not HANDLE.fullmatch(value):
        raise ValueError("A public Telegram username is required")
    return value.lower()


def peer_stop_reason(rule: SourceRule, peer: Peer) -> str | None:
    if peer.id != rule.peer_id:
        return "address_reassigned"
    if not peer.public or peer.kind not in (PeerKind.CHANNEL, PeerKind.SUPERGROUP):
        return "not_public"
    if not HANDLE.fullmatch(peer.username) or peer.username.casefold() != rule.username.casefold():
        return "address_changed"
    if peer.copy_protected:
        return "copy_restricted"
    if rule.topic_id is not None and not (peer.kind is PeerKind.SUPERGROUP and peer.forum):
        return "topic_unavailable"
    if rule.role is Role.EDITORIAL and peer.kind is not PeerKind.CHANNEL:
        return "wrong_channel_type"
    if rule.paused:
        return "paused"
    return None


def normalize(
    update: Update, rule: SourceRule, peer: Peer, allowed_mode: AccessMode
) -> Observation | None:
    """Keep provenance separately from the text each current grant permits."""
    location = update.message
    if (
        allowed_mode is AccessMode.DENY
        or peer_stop_reason(rule, peer) is not None
        or location.peer_id != peer.id
        or location.message_id <= 0
        or update.position < 0
        or update.occurred_at.utcoffset() is None
        or rule.since.utcoffset() is None
    ):
        return None
    base = Observation(
        place=location, intent=Intent.PUBLICATION, position=update.position,
        occurred_at=update.occurred_at, address=f"https://t.me/{peer.username.lower()}/{location.message_id}",
        topic_id=update.topic_id, mode=AccessMode.REFERENCE, grouped_id=update.grouped_id,
        revision_order=update.revision_order, first_possible_position=update.first_possible_position,
        edited_at=update.edited_at,
    )
    if update.kind is EventKind.DELETE:
        return replace(base, intent=Intent.DELETE)
    if update.occurred_at < rule.since or update.copy_protected:
        return None
    if rule.topic_id is not None and update.topic_id != rule.topic_id:
        return None
    if rule.role is Role.COLLECTION and (
        update.actor_kind is not ActorKind.USER
        or update.actor_id is None
        or (
            update.actor_id != rule.owner_id
            and update.actor_id not in rule.allowed_authors
        )
    ):
        return None
    if update.forwarded or update.original is not None:
        original = update.original
        if original is not None and (original.peer_id <= 0 or original.message_id <= 0):
            original = None
        return replace(base, intent=Intent.SELECTION, original=original)
    content = update.text if allowed_mode is AccessMode.ANALYZE else None
    if content is not None and (not content.strip() or "\0" in content):
        content = None
    mode = AccessMode.ANALYZE if content is not None else AccessMode.REFERENCE
    attachment_allowed = (
        allowed_mode is AccessMode.ANALYZE and 0 < location.message_id <= 2**31 - 1
        and (update.edited_at is None or update.edited_at.utcoffset() is not None)
    )
    photo = None
    if attachment_allowed and update.photo_id is not None and 0 < update.photo_id <= 2**63 - 1:
        photo = PhotoReference(location.message_id, update.photo_id, update.grouped_id, update.edited_at)
    pdf = None
    if (
        attachment_allowed and update.pdf_document_id is not None and 0 < update.pdf_document_id <= 2**63 - 1
        and update.pdf_size is not None and 0 < update.pdf_size <= MAX_PDF_BYTES
    ):
        pdf = PdfReference(location.message_id, update.pdf_document_id, update.grouped_id,
                           update.edited_at, update.pdf_size)
    if update.kind is EventKind.REPLY:
        if update.reply_to is None or update.reply_to <= 0 or update.reply_to == location.message_id:
            return None
        return replace(
            base, intent=Intent.COMMENT, mode=mode,
            reply_to=MessageKey(peer.id, update.reply_to), text=content, photo=photo, pdf=pdf,
        )
    return replace(
        base, mode=mode, original=location, grouped_id=update.grouped_id, text=content, photo=photo, pdf=pdf,
    )
