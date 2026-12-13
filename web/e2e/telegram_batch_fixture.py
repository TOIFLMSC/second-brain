"""Insert a synthetic post-import state for tests of the real batch API."""

import json
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from second_brain.analysis.provider import AnalysisRuntime, OpenAIProvider
from second_brain.capture_models import Capture, Document, Grant, PilotSourceGrant, Revision
from second_brain.db import Project, ProjectSnapshot
from second_brain.pilot_approval import PilotApproval, private_origin
from second_brain.pilot_probe import ProbeUnavailable
from second_brain.preflight import DatabaseIdentity, LocalPilot, RecoveryEvidence
from second_brain.projects import project_digest
from second_brain.retention import approve
from second_brain.retention_policy import RetentionRules
from second_brain.revocation_journal import Journal, JournalSnapshot
from second_brain.settings import Settings
from second_brain.sources import insert_source
from second_brain.telegram.batch_store import open_scope, refresh_batches
from second_brain.telegram.batch_web import WebBatchRunner
from second_brain.telegram.bot_config import BotConfig
from second_brain.telegram.bot_models import PersonalBotLink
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


@dataclass
class AnalysisFixture:
    local: LocalPilot
    archived_projects: tuple[UUID, ...]
    released: Event = field(default_factory=Event)
    awaiting_body: Event = field(default_factory=Event)
    calls: int = 0

    def respond(self, request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)
        source = json.loads(sent["input"])
        assert sent["store"] is False and len(source["fragments"]) == 4
        assert [row["message"] for row in source["fragments"]] == [1, 2, 3, 4]
        self.calls += 1
        approval = self.local.approval
        proposal = {
            "project_id": str(approval.project_id), "project_revision": approval.project_revision,
            "title": "Проверить место до переноса", "benefit": "Папка синхронизации станет меньше.",
            "counterargument": "Раздельное хранение требует проверки ссылок.", "check": "Сравнить размер учебной папки.",
            "uncertainty": "Эффект зависит от состава файлов.", "missing_evidence": None,
            "evidence": [{"fragment": number, "quote": ROWS[number - 1][-1]} for number in (1, 2)],
        }
        result = json.dumps({
            "status": "completed", "model": approval.budget.model, "usage": {"total_tokens": 30},
            "output": [{"type": "message", "role": "assistant", "status": "completed", "content": [
                {"type": "output_text", "text": json.dumps({"proposals": [proposal]})},
            ]}],
        }).encode()
        fixture = self

        class HeldBody(httpx.SyncByteStream):
            def __iter__(self):
                fixture.awaiting_body.set()
                if not fixture.released.wait(40):
                    raise httpx.ReadTimeout("Synthetic analysis body was not released")
                yield result

        return httpx.Response(200, stream=HeldBody())


class BrowserBatchAnalysis:
    def __init__(self) -> None:
        self.states: dict[tuple[UUID, UUID], AnalysisFixture] = {}
        self.runner = WebBatchRunner(self.prepare, configured=lambda workspace, source: (workspace, source) in self.states)

    @contextmanager
    def prepare(self, workspace: UUID, source: UUID):
        item = self.states.get((workspace, source))
        if item is None:
            raise ProbeUnavailable("The synthetic source is unavailable")
        yield item.local, lambda: None

    def seed(self, db: Session, workspace_id: UUID, project: ProjectSnapshot, journal: Journal, settings: Settings) -> UUID:
        config = settings.revocations
        assert config is not None
        snapshot = journal.snapshot()
        if not snapshot.retention:
            keep = 30 * 86400
            approve(db, config, workspace_id, RetentionRules(
                telegram_text_seconds=keep, manual_capture_seconds=keep, media_seconds=keep,
                derived_seconds=keep, operational_seconds=keep,
            ), expected_version=0)
            snapshot = journal.snapshot()
        source_id = seed_batches(db, workspace_id, project, snapshot)
        grant = db.get(PilotSourceGrant, (workspace_id, source_id))
        assert grant is not None and grant.private_topic_id is not None and grant.private_reader_id is not None
        registry = db.get(Grant, (workspace_id, source_id, grant.policy_ref))
        assert registry is not None
        bot = BotConfig(3731, "fixture_analysis_bot", 3732)
        link, chat = uuid4(), 3733
        now = datetime.now(UTC)
        approval = PilotApproval.model_validate({
            "selection": {"workspace_id": workspace_id, "source_id": source_id, "policy_ref": grant.policy_ref,
                          "generation": grant.generation, "peer_id": grant.peer_id, "bot_id": bot.bot_id,
                          "owner_user_id": bot.owner_user_id, "chat_id": chat, "link_id": link},
            "journal_id": journal.journal_id, "source_scope": {"username": None, "peer_kind": "supergroup", "role": "collection",
                "topic_id": grant.private_topic_id, "grant_starts_at": registry.starts_at, "grant_expires_at": registry.expires_at},
            "reader_user_id": grant.private_reader_id, "message_ids": grant.message_ids, "consent_reference": "synthetic-consent",
            "project_id": project.project_id, "project_revision": project.revision, "project_digest": grant.project_digest,
            "retention_version": grant.retention_version, "retention_digest": grant.retention_digest,
            "sweep_interval_seconds": 600, "encrypted_storage_reference": "synthetic-storage",
            "budget": {"provider": "openai", "model": "fixture-openai", "daily_token_limit": 30000, "currency": "USD",
                       "daily_minor_units": 100, "accounting_reference": "synthetic-billing"},
            "approved_at": now, "expires_at": grant.expires_at,
        })
        grant.approval_digest = approval.digest
        db.add(PersonalBotLink(workspace_id=workspace_id, bot_id=bot.bot_id, link_id=link,
                               expected_user_id=bot.owner_user_id, user_id=bot.owner_user_id, chat_id=chat))
        ids = tuple(db.scalars(select(Project.id).where(Project.workspace_id == workspace_id, Project.archived_at.is_(None),
                                                       Project.id != project.project_id)))
        db.execute(update(Project).where(Project.workspace_id == workspace_id, Project.id.in_(ids)).values(archived_at=now))
        local = LocalPilot(
            approval, DatabaseIdentity(workspace_id, "synthetic", journal.journal_id, snapshot.epoch, "041_telegram_batch_analysis"),
            RecoveryEvidence("a" * 64, now), settings,
            AnalysisRuntime(OpenAIProvider("synthetic-value", approval.budget.model), approval.budget.daily_token_limit,
                            frozenset({source_id})), bot, f"{bot.bot_id}:" + "0" * 22, b"synthetic-key".ljust(32, b"z"),
        )
        fixture = AnalysisFixture(local, ids)
        provider = OpenAIProvider("synthetic-value", approval.budget.model, transport=httpx.MockTransport(fixture.respond))
        fixture.local = replace(local, runtime=replace(local.runtime, provider=provider))
        self.states[(workspace_id, source_id)] = fixture
        return source_id

    def cleanup(self, db: Session, workspace: UUID, source: UUID) -> None:
        fixture = self.states.pop((workspace, source), None)
        if fixture is not None:
            fixture.released.set()
            db.execute(update(Project).where(Project.workspace_id == workspace, Project.id.in_(fixture.archived_projects))
                       .values(archived_at=None))
            link = db.get(PersonalBotLink, (workspace, fixture.local.bot.bot_id))
            if link is not None:
                db.delete(link)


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
