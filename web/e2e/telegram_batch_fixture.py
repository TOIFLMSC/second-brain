"""Insert a synthetic post-import state for tests of the real batch API."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from second_brain.capture_models import Capture, Document, Grant, PilotSourceGrant, Revision
from second_brain.db import ProjectSnapshot
from second_brain.pilot_approval import private_origin
from second_brain.projects import project_digest
from second_brain.revocation_journal import JournalSnapshot
from second_brain.sources import insert_source
from second_brain.telegram.batch_store import open_scope, refresh_batches
from second_brain.telegram.directory import ResolvedSource
from second_brain.telegram.models import TelegramBinding, TelegramPilotMessage
from second_brain.telegram.normalize import Peer, PeerKind, Role

ROWS = (
    (101, 0, "selection", None, "Кэш для рабочего vault", "Вымышленный кэш размещён вне хранилища заметок."),
    (102, 0, "selection", None, "Порог размера вложения", "Вымышленная серия проверяет запас места."),
    (103, 6, "selection", None, "Отдельный архив", "Вымышленный архив проверяется отдельно."),
    (104, 7, "selection", None, "Второе устройство", "Вымышленный пример для проверки синхронизации."),
    (106, 840, "comment", 102, "Поздний ответ", "Вымышленный ответ относится к порогу размера."),
    (108, 900, "comment", 106, "Ответ на поздний ответ", "Вымышленное уточнение продолжает цепочку."),
)


def seed_batches(db: Session, workspace_id: UUID, project: ProjectSnapshot, snapshot: JournalSnapshot) -> UUID:
    now = datetime.now(UTC).replace(microsecond=0)
    peer_id = 100_000 + (uuid4().int % 2_000_000_000)
    peer = Peer(peer_id, "", PeerKind.SUPERGROUP, public=False, forum=True)
    topic, reader = 81, 17001
    source_id = insert_source(db, workspace_id, ResolvedSource(peer, "Учебная тема", (Role.COLLECTION,)),
                              Role.COLLECTION, topic, [])
    key = workspace_id, source_id
    binding = db.get(TelegramBinding, key)
    assert binding is not None
    grant = db.get(Grant, (*key, binding.policy_ref))
    assert grant is not None
    grant.starts_at, grant.expires_at = now - timedelta(minutes=5), now + timedelta(days=2)
    retention = snapshot.retention[-1] if snapshot.retention else None
    db.add(PilotSourceGrant(
        workspace_id=workspace_id, source_id=source_id, policy_ref=binding.policy_ref,
        peer_kind=binding.peer_kind, peer_id=peer_id, generation=binding.generation, message_ids=[row[0] for row in ROWS],
        project_id=project.project_id, project_revision=project.revision, project_digest=project_digest(project),
        retention_version=retention.version if retention else 1, retention_digest=retention.rules.digest if retention else "0" * 64,
        expires_at=grant.expires_at, approval_digest="0" * 64, private_topic_id=topic, private_reader_id=reader,
    ))
    for message_id, seconds, intent, parent, title, body in ROWS:
        document_id, revision_id, capture_id = uuid4(), uuid4(), uuid4()
        occurred = now - timedelta(hours=1) + timedelta(seconds=seconds)
        origin = private_origin(peer_id, topic, message_id)
        db.add(Document(workspace_id=workspace_id, source_id=source_id, id=document_id, external_key=f"telegram:{message_id}"))
        db.flush()
        db.add(Revision(
            workspace_id=workspace_id, source_id=source_id, id=revision_id, document_id=document_id,
            policy_ref=binding.policy_ref, source_order=1, occurred_at=occurred, observed_at=now,
            mode="analyze", origin=origin, local_only=True, telegram_topic_id=topic, body=f"{title}\n{body}", digest="0" * 64,
        ))
        db.flush()
        db.add(Capture(
            workspace_id=workspace_id, source_id=source_id, id=capture_id, document_id=document_id, revision_id=revision_id,
            policy_ref=binding.policy_ref, delivery_key=f"telegram:{message_id}:1", receipt_digest="0" * 64,
            source_order=1, occurred_at=occurred, observed_at=now, owner_selected=True,
            project_id=project.project_id, status="accepted", late=False,
        ))
        db.flush()
        db.add(TelegramPilotMessage(
            workspace_id=workspace_id, source_id=source_id, capture_id=capture_id,
            message_id=message_id, topic_id=topic, intent=intent, reply_to_message_id=parent,
        ))
    db.flush()
    scope = open_scope(db, workspace_id, source_id, snapshot)
    assert scope is not None
    refresh_batches(db, scope)
    return source_id
