"""Persist closed album snapshots through the existing capture pipeline."""

from collections.abc import Sequence
from dataclasses import asdict, replace
from datetime import datetime
from uuid import UUID

from pydantic import HttpUrl, SecretStr
from sqlalchemy import func, literal, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from second_brain.capture_models import Capture, Cursor, Document, Revision
from second_brain.captures import Envelope, capture, digest
from second_brain.policy import AccessMode, CaptureScope
from second_brain.revocation_journal import JournalConfig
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
) -> tuple[Observation, ...]:
    part = TelegramAlbumPart
    body = part.body if mode is AccessMode.ANALYZE else literal(None)
    rows = db.execute(select(
        part.message_id, part.position, part.occurred_at, part.topic_id, body.label("body"),
        part.photo_id, part.photo_edited_at, part.pdf_document_id, part.pdf_edited_at, part.pdf_size,
    ).where(
        part.workspace_id == scope.workspace_id, part.source_id == scope.source_id,
        part.policy_ref == scope.policy_ref, part.grouped_id == grouped_id,
        part.intent == Intent.PUBLICATION,
    ).order_by(part.message_id))
    return tuple(Observation(
        place=MessageKey(peer.id, row.message_id), intent=Intent.PUBLICATION, position=row.position,
        occurred_at=row.occurred_at, address=f"https://t.me/{peer.username.lower()}/{row.message_id}",
        mode=AccessMode.ANALYZE if row.body is not None else AccessMode.REFERENCE, topic_id=row.topic_id,
        original=MessageKey(peer.id, row.message_id), grouped_id=grouped_id, text=row.body,
        photo=(PhotoReference(row.message_id, row.photo_id, grouped_id, row.photo_edited_at)
               if mode is AccessMode.ANALYZE and row.photo_id is not None else None),
        pdf=(PdfReference(row.message_id, row.pdf_document_id, grouped_id, row.pdf_edited_at, row.pdf_size)
             if mode is AccessMode.ANALYZE and row.pdf_document_id is not None and row.pdf_size is not None else None),
    ) for row in rows)


def write_parts(
    db: Session, scope: CaptureScope, grouped_id: int, document_id: UUID, parts: Sequence[Observation],
) -> None:
    if not parts:
        return
    stmt = insert(TelegramAlbumPart).values([
        {
            "workspace_id": scope.workspace_id, "source_id": scope.source_id, "policy_ref": scope.policy_ref,
            "message_id": part.place.message_id, "grouped_id": grouped_id, "topic_id": part.topic_id,
            "document_id": document_id, "position": part.position, "occurred_at": part.occurred_at,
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
            "position", "occurred_at", "mode", "body", "photo_id", "photo_edited_at",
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
    ))


def capture_album(
    db: Session, config: JournalConfig | None, scope: CaptureScope, peer: Peer,
    grouped_id: int, observations: list[Observation], mode: AccessMode, *, owner_selected: bool,
) -> bool:
    """Return true for a new album edition. Apply part updates under the caller's source lock."""
    previous = stored_parts(db, scope, peer, grouped_id, mode)
    known = {part.place.message_id: part for part in previous}
    album = Album(peer.id, grouped_id, parts=previous)
    editions = []
    for member in observations:
        position = member.revision_order if member.revision_order is not None else member.position
        recorded = known.get(member.place.message_id)
        photo = member.photo
        pdf = member.pdf
        if recorded is not None and recorded.position == position and recorded.photo is None:
            photo = None
        if recorded is not None and recorded.position == position and recorded.pdf is None:
            pdf = None
        editions.append(replace(
            member, position=position, first_possible_position=None, revision_order=None, edited_at=None,
            photo=photo, pdf=pdf, mode=AccessMode.ANALYZE if photo or pdf else member.mode,
            text=(member.text or "") if photo or pdf else member.text,
        ))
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
        last_order = db.scalar(select(func.max(Revision.source_order)).where(
            Revision.workspace_id == scope.workspace_id, Revision.source_id == scope.source_id,
            Revision.document_id == document.id,
        )) if document is not None else None
        order = (last_order or 0) + 1
        note = "\n\n".join(part.text for part in album.parts if part.text)
        occurred: datetime = min(part.occurred_at for part in album.parts)
        result, duplicate = capture(
            db, scope.workspace_id, Envelope(
                source_id=scope.source_id, policy_ref=scope.policy_ref, external_key=external_key,
                delivery_key=f"{external_key}:{scope.policy_ref.hex}:{order}", source_order=order,
                occurred_at=occurred, origin=HttpUrl(album.parts[0].address), owner_selected=owner_selected,
                operation="analyze" if note else "reference", note=SecretStr(note) if note else None,
            ), config, source_kind="telegram", content_provenance=digest(content), photos=photos, pdfs=pdfs,
        )
        if result.capture_id is None or duplicate:
            raise ValueError("Album capture lost its current authorization or edition")
        db.flush()
        receipt = db.get(Capture, (scope.workspace_id, scope.source_id, result.capture_id))
        if receipt is None:
            raise ValueError("Album capture is missing")
        document = db.get(Document, (scope.workspace_id, scope.source_id, receipt.document_id))
    if document is None:
        raise ValueError("Album document is missing")
    write_parts(db, scope, grouped_id, document.id, [
        part for part in album.parts if known.get(part.place.message_id) != part
    ])
    return changed
