import asyncio
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from shutil import copyfile
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from conftest import seeded_capture
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from test_analysis import (
    BODY,
    QUOTE,
    LinkedFixtureProvider,
    enqueue,
    process,
    seed_projects,
    stored_idea,
)
from test_analysis_fetch import fixture_text
from test_capture import send
from test_linked_pdf import fixture_pdf, pdf_fetcher, pdf_response
from test_linked_recheck import runtime_context
from test_ocr import screenshot
from test_ocr_analysis import CAPTION, OCRFixture, OCRProvider, ocr_runtime, step, upload_ocr
from test_pdf_ocr import FixturePdfOcr, ScannedProvider, make_scan_reader, raster_pdf
from test_reader import FEED, apply, event, register
from test_revocation import stored_reference
from test_telegram_pdfs import FixturePdfTransport, PageProvider, make_pdf_reader, pdf_wire

from second_brain.analysis.provider import AnalysisRuntime
from second_brain.analysis.recheck import run_recheck_once
from second_brain.backup import (
    BackupError,
    Manifest,
    backup_url,
    create_key,
    pg_env,
    pg_execute,
    read_key,
    restore_backup,
    seal,
    unseal,
    write_backup,
)
from second_brain.capture_models import Capture
from second_brain.captures import Envelope, capture
from second_brain.db import grant_runtime_privileges
from second_brain.policy import AccessMode
from second_brain.preflight import PilotSelection, inspect_database, recovery_ready
from second_brain.proposal_store import current_evidence
from second_brain.restore_proof import read_restore_proof
from second_brain.retention import approve
from second_brain.retention_policy import RetentionRules
from second_brain.retention_sweep import sweep_local
from second_brain.revocation_journal import JournalConfig, JournalUnavailable
from second_brain.revoke import can_publish
from second_brain.settings import Settings, local_database_url
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.normalize import EventKind
from second_brain.telegram.reader import ReadBatch, read_batch


def test_authenticated_backup_hides_manifest_and_payload(tmp_path):
    key_path = tmp_path / "key"
    create_key(key_path)
    with pytest.raises(FileExistsError):
        create_key(key_path)
    key = read_key(key_path)
    manifest = Manifest(uuid4(), uuid4(), 3, "synthetic_database")
    dump = b"PGDMP synthetic only evidence marker"
    artifact = seal(key, manifest, dump)
    assert dump not in artifact and b"synthetic_database" not in artifact
    assert unseal(key, artifact) == (manifest, dump)
    assert seal(key, manifest, dump) != artifact


def test_tampering_and_wrong_keys_fail_before_restore(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    create_key(first)
    create_key(second)
    key = read_key(first)
    artifact = seal(key, Manifest(uuid4(), uuid4(), 0, "source_db"), b"PGDMP synthetic")
    mutated = bytearray(artifact)
    mutated[-1] ^= 1
    for wrong_artifact, wrong_key in (
        (artifact, read_key(second)),
        (bytes(mutated), key),
        (artifact[:-8], key),
    ):
        with pytest.raises(BackupError, match="authentication"):
            unseal(wrong_key, wrong_artifact)


def test_database_name_cannot_be_a_pg_connection_string():
    with pytest.raises(BackupError, match="explicit local database"):
        backup_url("postgresql+psycopg://user@localhost/host=example.test")


def test_backup_tools_share_endpoint_and_inherit_no_app_secrets(monkeypatch):
    monkeypatch.setenv("PGPORT", "9876")
    url = "postgresql+psycopg://user@localhost/localdb"
    with pytest.raises(BackupError, match="libpq connection overrides"):
        backup_url(url)
    monkeypatch.delenv("PGPORT")
    monkeypatch.setenv("SECOND_BRAIN_BOOTSTRAP_TOKEN", "synthetic-token")
    resolved = backup_url(url)
    assert resolved.port == 5432
    environment = pg_env(resolved)
    assert environment["PGPORT"] == "5432" and environment["PGHOST"] == "localhost"
    assert "SECOND_BRAIN_BOOTSTRAP_TOKEN" not in environment


@pytest.mark.parametrize("kind", ["manual", "retention", "retention_after_archive", "album_source",
                                 "album_publication", "linked", "pdf", "native_pdf",
                                 "native_scan", "ocr"])
def test_real_encrypted_restore_replays_later_revocations(tmp_path, kind):
    pg_tools = os.environ.get("SECOND_BRAIN_PG_BIN_DIR")
    if not pg_tools:
        pytest.skip("Set SECOND_BRAIN_PG_BIN_DIR to run the native pg_dump/pg_restore check")
    bin_dir = Path(pg_tools)
    maintenance = local_database_url(os.environ["SECOND_BRAIN_TEST_DATABASE_URL"])
    assert maintenance.database and maintenance.database.endswith("_test")
    suffix = uuid4().hex[:12]
    source_name, target_name = f"sb_a5_{suffix}_source", f"sb_a5_{suffix}_restore"
    source_url, target_url = (
        maintenance.set(database=source_name),
        maintenance.set(database=target_name),
    )
    admin = create_engine(maintenance, hide_parameters=True, isolation_level="AUTOCOMMIT")
    source_engine = create_engine(source_url, hide_parameters=True)
    target_engine = create_engine(target_url, hide_parameters=True)
    created = []
    try:
        with admin.connect() as conn:
            for name in (source_name, target_name):
                conn.execute(text(f"CREATE DATABASE {name}"))
                created.append(name)
            conn.execute(text(f"REVOKE CONNECT ON DATABASE {target_name} FROM PUBLIC, sb_runtime"))
        with source_engine.begin() as conn:
            config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
            config.attributes["connection"] = conn
            command.upgrade(config, "head")
            grant_runtime_privileges(conn, "sb_runtime")
        runtime = source_url.set(
            username="sb_runtime", password=os.environ["SECOND_BRAIN_TEST_RUNTIME_PASSWORD"]
        ).render_as_string(hide_password=False)
        source = source_url.render_as_string(hide_password=False)
        target = target_url.render_as_string(hide_password=False)
        artifact, key_path, proof_file = tmp_path / "snapshot.sbk", tmp_path / "backup.key", tmp_path / "restore.sbp"
        create_key(key_path)
        key = read_key(key_path)
        with seeded_capture(runtime, tmp_path) as context:
            if kind.startswith("album"):
                album_source = register(context, FEED)
                result = apply(context, album_source, FEED, (
                    event(message=101, position=12, grouped_id=71, text="synthetic restore body",
                          photo_id=7001 if kind == "album_source" else None),
                    event(message=102, position=13, grouped_id=71, text=None),
                    event(message=103, position=14, grouped_id=71, text=None),
                ), VerifiedRange(10, 14), closed_albums={71})
                assert result.accepted == 1
                source_id = album_source[1]
                if kind == "album_source":
                    with source_engine.connect() as conn:
                        assert conn.scalar(text("SELECT count(*) FROM telegram_capture_photos")) == 1
            elif kind in ("linked", "pdf"):
                seed_projects(context)
                enqueue(context, body="Synthetic note https://docs.example.test/restore")
                is_pdf = kind == "pdf"

                def response(body):
                    return pdf_response(fixture_pdf(body)) if is_pdf else fixture_text(body)

                fetcher = pdf_fetcher(lambda _: response(BODY), initial=True, allowed=is_pdf)
                assert process(context, LinkedFixtureProvider(), fetcher=fetcher)

                def changed_page(_):
                    return response(f"{BODY} A synthetic change for restore.")

                factory, config, runtime = runtime_context(context, changed_page)
                assert run_recheck_once(factory, config, replace(runtime, fetcher=pdf_fetcher(
                    changed_page, allowed=is_pdf,
                )))
                with source_engine.connect() as conn:
                    assert conn.scalar(text("SELECT pdf_pages IS NOT NULL FROM proposal_documents")) == is_pdf
                    assert conn.scalar(text("SELECT pdf_pages IS NOT NULL FROM linked_observations")) == is_pdf
                    assert conn.scalar(text("SELECT count(*) FROM linked_rechecks")) == 1
                source_id = context[3]["source_id"]
            elif kind in ("native_pdf", "native_scan"):
                seed_projects(context)
                publication = register(context, FEED)
                scanned = kind == "native_scan"
                data = raster_pdf(screenshot()) if scanned else fixture_pdf(BODY)
                update = event(message=101, text=None, pdf_document_id=7001, pdf_size=len(data))
                assert apply(context, publication, FEED, (update,), VerifiedRange(10, 12)).accepted == 1
                transport = FixturePdfTransport({101: pdf_wire(update, len(data))}, data)
                reader = (make_scan_reader(context, publication, transport.client, FixturePdfOcr()) if scanned
                          else make_pdf_reader(context, publication, transport.client))
                assert asyncio.run(reader.work_once())
                approved = frozenset({publication[1]})
                assert step(context)
                provider = ScannedProvider() if scanned else PageProvider()
                assert step(context, AnalysisRuntime(
                    provider, 500, approved, native_pdf_sources=approved, pdf_ocr_sources=approved if scanned else frozenset(),
                ))
                with source_engine.connect() as conn:
                    assert conn.scalar(text("SELECT count(*) FROM telegram_capture_pdfs")) == 1
                    assert conn.scalar(text("SELECT count(*) FROM telegram_pdf_snapshots")) == 1
                    assert conn.scalar(text("SELECT telegram_message_id FROM proposal_documents")) == 101
                    assert conn.scalar(text("SELECT pdf_ocr_pages IS NOT NULL FROM proposal_documents")) == scanned
                source_id = publication[1]
            elif kind == "ocr":
                client, headers, _, envelope = context
                seed_projects(context)
                capture_id = enqueue(context, body=CAPTION)

                class SingleLineOCR(OCRFixture):
                    def recognize(self, image):
                        result = super().recognize(image)
                        return replace(result, lines=result.lines[:1])

                client.app.state.ocr_engine = SingleLineOCR()
                path, _ = upload_ocr(context, capture_id)
                assert step(context)
                assert step(context, ocr_runtime(context, OCRProvider()))
                idea_path = f"/ideas/{stored_idea(context)}"
                proposal = client.get(idea_path).json()
                proof = QUOTE.replace("12", "18")
                decision = client.post("/decisions", headers=headers, json={
                    "proposal_id": proposal["proposal_id"], "expected_version": 1,
                    "action_key": str(uuid4()), "reason": "Проверка синтетического импорта отложена.",
                    "return_condition": proof,
                })
                decision.raise_for_status()
                edited = client.patch(path, headers=headers, json={
                    "expected_version": 1, "lines": {"1": proof + "."},
                })
                edited.raise_for_status()
                assert step(context, ocr_runtime(context, OCRProvider()))
                assert client.get(idea_path).json()["revisit"] == {
                    "state": "condition_observed", "previous_decision_id": decision.json()["id"],
                    "return_proof_ordinal": 1,
                }
                with source_engine.connect() as conn:
                    assert conn.scalar(text("SELECT count(*) FROM capture_ocr_snapshots")) == 2
                    assert conn.scalar(text("SELECT count(*) FROM proposal_fragments WHERE ocr_version = 1")) == 1
                    assert conn.scalar(text(
                        "SELECT count(*) FROM proposal_contents WHERE revisit_state = 'condition_observed'"
                    )) == 1
                source_id = envelope["source_id"]
            else:
                source_id = context[3]["source_id"]
                if kind == "retention_after_archive":
                    retained_feed = register(context, FEED)
                else:
                    assert send(context, note="synthetic restore body").status_code == 201
                if kind == "retention":
                    retained_ref = stored_reference(context)
                    with source_engine.begin() as conn:
                        conn.execute(text("UPDATE capture_revisions SET observed_at = :old"), {
                            "old": datetime.now(UTC) - timedelta(minutes=5),
                        })
            journal = context[0].app.state.settings.revocations
            if kind == "album_publication":
                # Create an archive from the schema immediately before publication receipts existed.
                with source_engine.begin() as conn:
                    config.attributes["connection"] = conn
                    command.downgrade(config, "005_albums")
                manifest = Manifest(album_source[0], journal.journal_id, 0, source_name)
                archive = pg_execute(source_url, "pg_dump", [
                    "--format=custom", "--no-owner", "--no-acl", "--schema=public",
                ], bin_dir=bin_dir)
                artifact.write_bytes(seal(key, manifest, archive))
                with source_engine.begin() as conn:
                    config.attributes["connection"] = conn
                    command.upgrade(config, "head")
                    grant_runtime_privileges(conn, "sb_runtime")
            else:
                manifest = write_backup(source, artifact, key, journal, bin_dir=bin_dir)
            assert manifest.epoch == 0 and b"synthetic restore body" not in artifact.read_bytes()
            old_path = tmp_path / "old-journal.sqlite3"
            copyfile(journal.path, old_path)
            expected_epoch = 1
            if kind == "album_publication":
                ledger = journal.open(album_source[0])
                original = ledger.record_publication(FEED.kind.value, FEED.id, 102, (), now=datetime.now(UTC))
                outcome = apply(context, album_source, FEED, (
                    event(message=102, position=13, grouped_id=71, text=None),
                    event(message=102, position=16, kind=EventKind.DELETE),
                ), VerifiedRange(10, 16), closed_albums={71})
                assert outcome.coverage and outcome.coverage.through == 16
                assert original.epoch == 1 and [entry.grouped_ids for entry in ledger.snapshot().deletions] == [(), (71,)]
                expected_epoch = 2
            elif kind in ("retention", "retention_after_archive"):
                if kind == "retention_after_archive":
                    assert send(context, source_order=2).status_code == 201
                    archived_album = event(message=201, position=12, grouped_id=91, text="Retired synthetic caption")
                    archived_photo = event(message=101, position=13, photo_id=7001, text="Retained synthetic caption")
                    partial_album = event(
                        message=301, position=14, grouped_id=92, photo_id=7002, text="Retained synthetic album caption",
                    )
                    assert apply(context, retained_feed, FEED, (archived_album, archived_photo, partial_album),
                                 VerifiedRange(10, 14), closed_albums={91, 92}).accepted == 3
                    with source_engine.begin() as conn:
                        old_observation = {"old": datetime.now(UTC) - timedelta(minutes=5)}
                        conn.execute(text("UPDATE capture_revisions SET observed_at = :old"), old_observation)
                        conn.execute(text("UPDATE telegram_album_parts SET observed_at = :old"), old_observation)
                        very_old = {"old": datetime.now(UTC) - timedelta(hours=2)}
                        conn.execute(text(
                            "UPDATE capture_revisions SET observed_at = :old WHERE body = 'Retired synthetic caption'",
                        ), very_old)
                        conn.execute(text("UPDATE telegram_album_parts SET observed_at = :old WHERE grouped_id = 91"), very_old)
                with Session(source_engine) as db, db.begin():
                    accepted_policy = approve(db, journal, manifest.workspace_id, RetentionRules(
                        telegram_text_seconds=3600 if kind == "retention_after_archive" else 60,
                        manual_capture_seconds=60, media_seconds=30,
                        derived_seconds=60, operational_seconds=600,
                    ), expected_version=0)
                    assert accepted_policy.epoch == expected_epoch
                if kind == "retention_after_archive":
                    assert sweep_local(sessionmaker(source_engine), journal, manifest.workspace_id) == (2, 0)
                    expected_epoch = journal.open(manifest.workspace_id).snapshot().epoch
                    assert expected_epoch > accepted_policy.epoch
            else:
                response = context[0].post(f"/sources/{source_id}/revoke", headers=context[1])
                response.raise_for_status()
                assert response.json()["epoch"] == 1
            unavailable = JournalConfig(tmp_path / "missing.sqlite3", journal.journal_id)
            with pytest.raises(JournalUnavailable):
                restore_backup(
                    target, artifact, key, unavailable, minimum_epoch=expected_epoch, bin_dir=bin_dir, proof_file=proof_file,
                )
            assert not proof_file.exists()
            old = JournalConfig(old_path, journal.journal_id)
            with pytest.raises(JournalUnavailable):
                restore_backup(target, artifact, key, old, minimum_epoch=expected_epoch, bin_dir=bin_dir)
            with admin.connect() as conn:
                conn.execute(text(f"GRANT CONNECT ON DATABASE {target_name} TO sb_runtime"))
            with pytest.raises(BackupError, match="isolated"):
                restore_backup(target, artifact, key, journal, minimum_epoch=expected_epoch, bin_dir=bin_dir)
            with admin.connect() as conn:
                conn.execute(text(f"REVOKE CONNECT ON DATABASE {target_name} FROM sb_runtime"))
            with target_engine.connect() as conn:
                assert conn.scalar(text("SELECT to_regclass('public.owners')")) is None
            # Release the observer connection before the staging isolation check.
            target_engine.dispose()
            assert (
                restore_backup(
                    target, artifact, key, journal, minimum_epoch=expected_epoch, bin_dir=bin_dir, proof_file=proof_file,
                )
                == expected_epoch
            )
            witness = read_restore_proof(proof_file, key)
            assert witness.archive_digest == sha256(artifact.read_bytes()).hexdigest()
            assert witness.epoch == expected_epoch and witness.workspace_id == manifest.workspace_id
            assert witness.journal_id == manifest.journal_id
            if kind == "retention_after_archive":
                with Session(target_engine) as db, db.begin():
                    assert db.scalar(text("SELECT count(*) FROM capture_retired_positions")) == 0
                    assert db.scalar(text("SELECT epoch FROM retention_sweep_receipts")) == expected_epoch
                    incoming = Envelope.model_validate({**context[3], "source_order": 2})
                    for attempt in (incoming, incoming.model_copy(update={"delivery_key": "new-transport-delivery"})):
                        receipt, _ = capture(db, manifest.workspace_id, attempt, journal)
                        assert receipt.status == "denied" and receipt.capture_id is None
                    late = incoming.model_copy(update={"source_order": 1, "delivery_key": "late-edition"})
                    receipt, _ = capture(db, manifest.workspace_id, late, journal)
                    assert receipt.status == "accepted" and receipt.late
                    db.flush()
                    written = db.get(Capture, (manifest.workspace_id, late.source_id, receipt.capture_id))
                    assert not current_evidence(db, manifest.workspace_id, late.source_id, written.revision_id)
                    fresh = incoming.model_copy(update={"source_order": 3, "delivery_key": "new-edition"})
                    receipt, _ = capture(db, manifest.workspace_id, fresh, journal)
                    assert receipt.status == "accepted"
                    ordinary = event(message=105, position=16, text="Fresh synthetic post")
                    batch = read_batch(db, manifest.workspace_id, retained_feed[1], journal, ReadBatch(
                        FEED, 1, (archived_album, archived_photo, partial_album, ordinary),
                        VerifiedRange(10, 16), closed_albums={91, 92},
                    ))
                    assert batch.accepted == 3 and batch.repeats == 1 and batch.coverage.through == 16
                    assert db.scalar(text("SELECT count(*) FROM telegram_capture_photos")) == 0
                    captions = db.scalars(text("SELECT body FROM capture_revisions WHERE retention_start < observed_at")).all()
                    assert {archived_photo.text, partial_album.text} <= set(captions)
                return
            if kind == "retention":
                with Session(target_engine) as db:
                    assert db.scalar(text("SELECT count(*) FROM capture_revisions")) == 0
                    assert db.scalar(text("SELECT count(*) FROM capture_jobs")) == 0
                    assert db.scalar(text("SELECT count(*) FROM capture_retired_positions")) == 1
                    assert db.scalar(text("SELECT count(*) FROM capture_retired_deliveries")) == 1
                    assert db.scalar(text("SELECT epoch FROM retention_approval_receipts")) == expected_epoch
                    assert not can_publish(db, journal, [retained_ref], AccessMode.ANALYZE)
                    with pytest.raises(JournalUnavailable):
                        can_publish(db, old, [retained_ref], AccessMode.ANALYZE)
                return
            if kind == "manual":
                assert manifest.created_at is not None
                selection = PilotSelection(
                    workspace_id=manifest.workspace_id, source_id=uuid4(), policy_ref=uuid4(), generation=1, peer_id=1,
                    bot_id=2, owner_user_id=3, chat_id=3, link_id=uuid4(),
                )
                now = datetime.now(UTC)
                result, identity = inspect_database(Settings(runtime, revocations=journal), selection, None, now)
                assert identity is not None and {item.name: item.state for item in result}["runtime_database"] == "pass"
                assert recovery_ready(artifact, proof_file, key, identity, now=now)
                with source_engine.begin() as conn:
                    conn.execute(text("GRANT UPDATE (expires_at) ON public.capture_grants TO sb_runtime"))
                result, identity = inspect_database(Settings(runtime, revocations=journal), selection, None, now)
                assert identity is None and {item.name: item.state for item in result}["runtime_database"] == "blocked"
            with target_engine.connect() as conn:
                for table in (
                    "capture_revisions", "capture_jobs", "captures", "telegram_album_parts",
                    "owner_sessions", "proposal_fragments", "proposal_documents", "linked_observations",
                    "linked_rechecks",
                    "capture_ocr_snapshots",
                    "telegram_capture_photos",
                    "telegram_capture_pdfs", "telegram_pdf_snapshots",
                ):
                    assert conn.scalar(text(f"SELECT count(*) FROM public.{table}")) == 0
                assert conn.scalar(text("SELECT count(*) FROM public.owners")) == 1
                table = "publication_deletion_receipts" if kind == "album_publication" else "revocation_receipts"
                assert conn.scalars(text(f"SELECT epoch FROM public.{table} ORDER BY epoch")).all() == list(
                    range(1, expected_epoch + 1)
                )
                if kind == "album_publication":
                    assert conn.scalars(text("SELECT affected_groups FROM public.publication_deletion_receipts")).all() == [
                        [71], [71],
                    ]
                assert not conn.scalar(
                    text(
                        "SELECT has_database_privilege('sb_runtime', current_database(), 'CONNECT')"
                    )
                )
                assert not conn.scalar(
                    text(
                        "SELECT has_function_privilege('sb_runtime', "
                        "'public.purge_capture_source(uuid,uuid,uuid,uuid,bigint,timestamptz)', "
                        "'EXECUTE')"
                    )
                )
    finally:
        source_engine.dispose()
        target_engine.dispose()
        try:
            with admin.connect() as conn:
                for name in reversed(created):
                    conn.execute(text(f"DROP DATABASE {name}"))
        finally:
            admin.dispose()
