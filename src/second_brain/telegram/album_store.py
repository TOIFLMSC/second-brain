"""Persist closed album snapshots through the existing capture pipeline."""

from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime
from uuid import UUID

from pydantic import HttpUrl, SecretStr
from sqlalchemy import case, func, literal, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from second_brain.capture_models import Capture, Cursor, Document, RetiredPosition, Revision
from second_brain.captures import Envelope, capture, digest
from second_brain.policy import AccessMode, CaptureScope
from second_brain.retention_policy import RemovalKey, expired
from second_brain.revocation_journal import JournalConfig, JournalSnapshot
from second_brain.revoke import checked_journal
from second_brain.telegram.album import MAX_ALBUM_MEMBERS, Album, AlbumProbe, PendingPart
from second_brain.telegram.models import TelegramAlbumPart
from second_brain.telegram.normalize import (
    Intent,
    MessageKey,
    Observation,
    PdfReference,
    Peer,
    PhotoReference,
)

PartKey = tuple[int, AccessMode, str | None]


def probe_key(probe: AlbumProbe) -> str:
    return digest(asdict(probe))


def saturated_albums(
    db: Session, scope: CaptureScope, cursor: Cursor, *, only_group: int | None = None,
) -> tuple[AlbumProbe, ...]:
    through = cursor.transport_through
    if through is None or not cursor.unsettled_albums:
        return ()
    groups = {int(group): marker for group, marker in cursor.unsettled_albums.items()
              if only_group is None or only_group == int(group)}
    if not groups:
        return ()
    part = TelegramAlbumPart
    known: dict[int, set[int]] = {group: set() for group in groups}
    for group, message in db.execute(select(part.grouped_id, part.message_id).where(
        part.workspace_id == scope.workspace_id, part.source_id == scope.source_id,
        part.policy_ref == scope.policy_ref, part.grouped_id.in_(groups),
    )):
        known[group].add(message)
    probes = []
    for group, marker in sorted(groups.items()):
        members = known[group] | {int(message) for message in marker}
        if len(members) != MAX_ALBUM_MEMBERS or any(item["latest"] > through for item in marker.values()):
            continue
        pending = tuple(sorted((
            PendingPart(int(message), item["first"], item["latest"], item["intent"],
                        item.get("revision_order"), item.get("edited_at"))
            for message, item in marker.items()
        ), key=lambda item: item.message_id))
        probes.append(AlbumProbe(group, through, tuple(sorted(members)), pending))
    return tuple(probes)


def signature(parts: Sequence[Observation]) -> tuple[PartKey, ...]:
    return tuple((part.place.message_id, part.mode, part.text) for part in parts)


def stored_parts(
    db: Session, scope: CaptureScope, peer: Peer, grouped_id: int, mode: AccessMode,
    snapshot: JournalSnapshot, now: datetime,
) -> tuple[tuple[Observation, ...], dict[tuple[int, int], datetime], dict[int, int]]:
    part = TelegramAlbumPart
    where_group = (
        part.workspace_id == scope.workspace_id, part.source_id == scope.source_id,
        part.grouped_id == grouped_id, part.intent == Intent.PUBLICATION,
    )
    ages = {(message, position): observed for message, position, observed in db.execute(select(
        part.message_id, part.position, func.min(part.observed_at),
    ).where(*where_group).group_by(part.message_id, part.position))}
    latest: dict[int, int] = {}
    for (message, position), observed in ages.items():
        latest[message] = max(position, latest.get(message, 0))
        ages[message, position] = part_age(scope.source_id, message, position, snapshot, observed)
    allowed = [
        key for key, observed in ages.items()
        if part_retained(scope.source_id, *key, snapshot, observed, now, media=False)
    ]
    media_keys = [
        key for key in allowed if part_retained(scope.source_id, *key, snapshot, ages[key], now, media=True)
    ] if mode is AccessMode.ANALYZE else []
    authorized_media = tuple_(part.message_id, part.position).in_(media_keys)
    body = part.body if mode is AccessMode.ANALYZE else literal(None)
    rows = db.execute(select(
        part.message_id, part.position, part.occurred_at, part.topic_id, body.label("body"),
        case((authorized_media, part.photo_id)).label("photo_id"),
        case((authorized_media, part.photo_edited_at)).label("photo_edited_at"),
        case((authorized_media, part.pdf_document_id)).label("pdf_document_id"),
        case((authorized_media, part.pdf_edited_at)).label("pdf_edited_at"),
        case((authorized_media, part.pdf_size)).label("pdf_size"),
    ).where(
        *where_group, part.policy_ref == scope.policy_ref, tuple_(part.message_id, part.position).in_(allowed),
    ).order_by(part.message_id))
    observations = (Observation(
        place=MessageKey(peer.id, row.message_id), intent=Intent.PUBLICATION, position=row.position,
        occurred_at=row.occurred_at, address=f"https://t.me/{peer.username.lower()}/{row.message_id}",
        mode=AccessMode.ANALYZE if row.body is not None else AccessMode.REFERENCE,
        topic_id=row.topic_id, original=MessageKey(peer.id, row.message_id), grouped_id=grouped_id,
        text=row.body if mode is AccessMode.ANALYZE else None,
        photo=(PhotoReference(row.message_id, row.photo_id, grouped_id, row.photo_edited_at)
               if mode is AccessMode.ANALYZE and row.photo_id is not None else None),
        pdf=(PdfReference(row.message_id, row.pdf_document_id, grouped_id, row.pdf_edited_at, row.pdf_size)
             if mode is AccessMode.ANALYZE and row.pdf_document_id is not None and row.pdf_size is not None else None),
    ) for row in rows)
    visible = tuple(
        version for item in observations
        if (version := retained_part(item, scope.source_id, snapshot, ages[item.place.message_id, item.position], now))
        is not None
    )
    return visible, ages, latest


def retained_part(
    item: Observation, source_id: UUID, snapshot: JournalSnapshot, observed: datetime, now: datetime,
) -> Observation | None:
    if not part_retained(source_id, item.place.message_id, item.position, snapshot, observed, now, media=False):
        return None
    if not part_retained(source_id, item.place.message_id, item.position, snapshot, observed, now, media=True):
        return replace(item, photo=None, pdf=None, mode=item.mode if item.text else AccessMode.REFERENCE,
                       text=item.text or None)
    return item


def part_retained(
    source_id: UUID, message_id: int, position: int, snapshot: JournalSnapshot, observed: datetime, now: datetime,
    *, media: bool,
) -> bool:
    key = RemovalKey.for_value(source_id, "album_media" if media else "album_part", str(message_id))
    return (
        position > snapshot.removal_bounds.get((source_id, key.kind, key.digest), 0)
        and not expired(snapshot.retention, observed, "telegram", "media" if media else "material", now=now)
    )


def part_age(source_id: UUID, message_id: int, position: int, snapshot: JournalSnapshot, observed: datetime) -> datetime:
    key = RemovalKey.for_value(source_id, "album_observation", str(message_id), position)
    return min(observed, snapshot.observation_ages.get(key, observed))


def write_parts(
    db: Session, scope: CaptureScope, grouped_id: int, document_id: UUID, parts: Sequence[Observation],
    *, now: datetime, ages: Mapping[tuple[int, int], datetime],
) -> None:
    if not parts:
        return
    stmt = insert(TelegramAlbumPart).values([
        {
            "workspace_id": scope.workspace_id, "source_id": scope.source_id, "policy_ref": scope.policy_ref,
            "message_id": part.place.message_id, "grouped_id": grouped_id, "topic_id": part.topic_id,
            "document_id": document_id, "position": part.position, "occurred_at": part.occurred_at,
            "observed_at": ages.get((part.place.message_id, part.position), now),
            "intent": part.intent.value,
            "mode": part.mode.value, "body": part.text,
            "photo_id": part.photo.photo_id if part.photo else None,
            "photo_edited_at": part.photo.edited_at if part.photo else None,
            "pdf_document_id": part.pdf.document_id if part.pdf else None,
            "pdf_edited_at": part.pdf.edited_at if part.pdf else None,
            "pdf_size": part.pdf.size if part.pdf else None,
        }
        for part in parts
    ])
    db.execute(stmt.on_conflict_do_update(
        index_elements=["workspace_id", "source_id", "policy_ref", "message_id"],
        set_={column: getattr(stmt.excluded, column) for column in (
            "position", "occurred_at", "observed_at", "mode", "body", "photo_id", "photo_edited_at",
            "pdf_document_id", "pdf_edited_at", "pdf_size",
        )},
        where=stmt.excluded.position > TelegramAlbumPart.position,
    ))


def remember_grouped_action(
    db: Session, scope: CaptureScope, grouped_id: int, document_id: UUID, item: Observation,
) -> None:
    # This membership survives removal of a link to a revoked original. The action's text
    # belongs to its own capture and does not become an album caption.
    write_parts(db, scope, grouped_id, document_id, (
        replace(item, mode=AccessMode.REFERENCE, text=None, photo=None, pdf=None),
    ), now=datetime.now(UTC), ages={})


def capture_album(
    db: Session, config: JournalConfig | None, scope: CaptureScope, peer: Peer,
    grouped_id: int, observations: list[Observation], mode: AccessMode, *, owner_selected: bool,
) -> bool:
    """Return true for a new album edition. Apply part updates under the caller's source lock."""
    _, snapshot = checked_journal(db, config, scope.workspace_id)
    now = datetime.now(UTC)
    previous, ages, latest = stored_parts(db, scope, peer, grouped_id, mode, snapshot, now)
    known = {part.place.message_id: part for part in previous}
    album = Album(peer.id, grouped_id, parts=previous)
    editions = []
    for member in observations:
        position = member.revision_order if member.revision_order is not None else member.position
        key = member.place.message_id, position
        ages[key] = part_age(scope.source_id, *key, snapshot, ages.get(key, now))
        if snapshot.retention and position < latest.get(member.place.message_id, 0):
            continue
        recorded = known.get(member.place.message_id)
        photo = member.photo
        pdf = member.pdf
        if recorded is not None and recorded.position == position and recorded.photo is None:
            photo = None
        if recorded is not None and recorded.position == position and recorded.pdf is None:
            pdf = None
        version = retained_part(replace(
            member, position=position, first_possible_position=None, revision_order=None, edited_at=None,
            photo=photo, pdf=pdf, mode=AccessMode.ANALYZE if photo or pdf else member.mode,
            text=(member.text or "") if photo or pdf else member.text,
        ), scope.source_id, snapshot, ages.get(key, now), now)
        if version is not None:
            editions.append(version)
    for part in sorted(editions, key=lambda member: member.position):
        album = album.apply(part)

    external_key = f"telegram:album:{grouped_id}"
    where_document = (
        Document.workspace_id == scope.workspace_id, Document.source_id == scope.source_id,
        Document.external_key == external_key,
    )
    document = db.scalar(select(Document).where(*where_document))
    content = signature(album.parts)
    photos = tuple(part.photo for part in album.parts if part.photo is not None)
    pdfs = tuple(part.pdf for part in album.parts if part.pdf is not None)
    changed = content != signature(previous) or photos != tuple(
        part.photo for part in previous if part.photo is not None
    ) or pdfs != tuple(part.pdf for part in previous if part.pdf is not None)
    if changed:
        edition_key = RemovalKey.for_value(scope.source_id, "edition", external_key)
        last_order = max(
            snapshot.removal_bounds.get((scope.source_id, kind, edition_key.digest), 0)
            for kind in ("edition", "observation")
        )
        if document is not None:
            for entry in (Revision, RetiredPosition):
                last_order = max(last_order, db.scalar(select(func.max(entry.source_order)).where(
                    entry.workspace_id == scope.workspace_id, entry.source_id == scope.source_id,
                    entry.document_id == document.id,
                )) or 0)
        order = last_order + 1
        note = "\n\n".join(part.text for part in album.parts if part.text)
        occurred: datetime = min(part.occurred_at for part in album.parts)
        result, duplicate = capture(
            db, scope.workspace_id, Envelope(
                source_id=scope.source_id, policy_ref=scope.policy_ref, external_key=external_key,
                delivery_key=f"{external_key}:{scope.policy_ref.hex}:{order}", source_order=order,
                occurred_at=occurred, origin=HttpUrl(album.parts[0].address), owner_selected=owner_selected,
                operation="analyze" if note else "reference", note=SecretStr(note) if note else None,
            ), config, source_kind="telegram", content_provenance=digest(content), photos=photos, pdfs=pdfs,
            album_retention_start=min(ages.get((part.place.message_id, part.position), now) for part in album.parts),
        )
        if result.capture_id is None or duplicate:
            raise ValueError("Album capture lost its current authorization or edition")
        db.flush()
        receipt = db.get(Capture, (scope.workspace_id, scope.source_id, result.capture_id))
        if receipt is None:
            raise ValueError("Album capture is missing")
        document = db.get(Document, (scope.workspace_id, scope.source_id, receipt.document_id))
    if document is None and not album.parts:
        return False
    if document is None:
        raise ValueError("Album document is missing")
    write_parts(db, scope, grouped_id, document.id, [
        part for part in album.parts if known.get(part.place.message_id) != part
    ], now=now, ages=ages)
    return changed
