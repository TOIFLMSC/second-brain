from collections.abc import Iterator
from datetime import datetime
from typing import Annotated, cast
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy import CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, String, false
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Connection
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


class Base(DeclarativeBase):
    pass


class Owner(Base):
    __tablename__ = "owners"
    __table_args__ = (CheckConstraint("id = 1", name="single_owner"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    workspace_id: Mapped[UUID] = mapped_column(unique=True)
    password_hash: Mapped[str] = mapped_column(String(160))


class OwnerSession(Base):
    __tablename__ = "owner_sessions"

    token_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class Project(Base):
    __tablename__ = "projects"

    workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey("owners.workspace_id"), primary_key=True
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    question: Mapped[str] = mapped_column(String(2000))
    goal: Mapped[str | None] = mapped_column(String(2000))
    constraints: Mapped[list[str]] = mapped_column(JSONB)
    confirmed_revision: Mapped[int | None]
    draft_dirty: Mapped[bool] = mapped_column(server_default=false())
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ProjectSnapshot(Base):
    __tablename__ = "project_snapshots"
    __table_args__ = (
        ForeignKeyConstraint(["workspace_id", "project_id"], ["projects.workspace_id", "projects.id"]),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    question: Mapped[str] = mapped_column(String(2000))
    goal: Mapped[str | None] = mapped_column(String(2000))
    constraints: Mapped[list[str]] = mapped_column(JSONB)
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CodexProjectLink(Base):
    __tablename__ = "codex_project_links"
    __table_args__ = (
        ForeignKeyConstraint(["workspace_id", "project_id"], ["projects.workspace_id", "projects.id"]),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    codex_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    project_id: Mapped[UUID]


def get_db(request: Request) -> Iterator[Session]:
    factory = cast(sessionmaker[Session], request.app.state.session_factory)
    with factory() as db:
        remote = getattr(request.state, "remote_owner", None)
        if remote is not None:
            remote.bind(db)
        yield db


Db = Annotated[Session, Depends(get_db)]


def grant_runtime_privileges(connection: Connection, role: str, schema: str = "public") -> None:
    quote = connection.dialect.identifier_preparer.quote_identifier
    principal = quote(role)
    namespace = quote(schema)
    connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA {namespace} TO {principal}")
    for table, allowed in {
        "alembic_version": "SELECT",
        "owners": "SELECT, INSERT",
        "owner_sessions": "SELECT, INSERT, DELETE",
        "projects": (
            "SELECT, INSERT, UPDATE (confirmed_revision, name, question, goal, constraints, "
            "draft_dirty, archived_at)"
        ),
        "project_snapshots": "SELECT, INSERT",
        "codex_project_links": "SELECT, INSERT",
        "capture_sources": "SELECT",
        "capture_grants": "SELECT",
        "pilot_source_grants": "SELECT",
        "capture_cursors": (
            "SELECT, UPDATE (confirmed_through, checked_at, has_gap, highest_seen, "
            "verified_later, generation, unsettled_albums, initial_after, transport_through, album_attempts)"
        ),
        "capture_documents": "SELECT, INSERT",
        "capture_revisions": "SELECT, INSERT",
        "capture_retired_positions": "SELECT",
        "capture_retired_deliveries": "SELECT",
        "capture_retired_job_stages": "SELECT",
        "capture_ocr_snapshots": "SELECT, INSERT",
        "captures": "SELECT, INSERT",
        "capture_jobs": (
            "SELECT, INSERT, UPDATE (state, attempts, available_at, lease_until, "
            "lease_key, last_error, generation, created_at)"
        ),
        "revocation_receipts": "SELECT",
        "publication_deletion_receipts": "SELECT",
        "retention_approval_receipts": "SELECT",
        "retention_sweep_receipts": "SELECT",
        "retention_maintenance_passes": "SELECT",
        "ideas": "SELECT, INSERT",
        "proposals": "SELECT, INSERT",
        "proposal_contents": "SELECT, INSERT",
        "proposal_fragments": "SELECT, INSERT",
        "proposal_documents": "SELECT, INSERT",
        "linked_observations": (
            "SELECT, INSERT, UPDATE (generation, reviewed_generation, background, final_url, media_type, fetched_at, "
            "text, digest, pdf_pages, pdf_ocr_pages)"
        ),
        "linked_rechecks": "SELECT, INSERT, UPDATE (next_due, lease_key, lease_until, last_checked_at, outcome)",
        "analysis_budget": "SELECT, INSERT, UPDATE (total, background)",
        "pilot_analysis_attempts": "SELECT, INSERT, UPDATE (attempt_id, state, proposal_id)",
        "decisions": "SELECT, INSERT",
        "decision_details": "SELECT, INSERT",
        "manual_capture_bindings": "SELECT, INSERT",
        "telegram_bindings": (
            "SELECT, UPDATE (blocked_reason, paused, generation)"
        ),
        "telegram_catalog_registrations": "SELECT, INSERT",
        "telegram_pilot_messages": "SELECT, INSERT",
        "telegram_batch_versions": "SELECT, INSERT",
        "telegram_batch_members": "SELECT, INSERT",
        "telegram_batch_operations": "SELECT, INSERT",
        "telegram_batch_analysis_attempts": "SELECT, INSERT, UPDATE (attempt_id, approval_digest, state)",
        "telegram_batch_analysis_results": "SELECT, INSERT",
        "telegram_batch_analysis_inputs": "SELECT, INSERT",
        "telegram_observations": (
            "SELECT, INSERT, UPDATE (original_source_id, original_capture_id, "
            "original_peer_id, original_message_id, original_linked_at)"
        ),
        "telegram_verified_windows": "SELECT, INSERT, UPDATE (covered_from, covered_until, confirmed_pts)",
        "telegram_topic_watches": (
            "SELECT, INSERT, UPDATE (through_id, pending_upper, page_before, history_ready, analyzed_through, "
            "checked_at, analysis_state, budget_day, requests_today, retry_after, research_progress)"
        ),
        "telegram_topic_watch_messages": "SELECT, INSERT",
        "telegram_topic_watch_findings": "SELECT, INSERT, UPDATE (reviewed_at, feedback)",
        "telegram_topic_rechecks": "SELECT, INSERT",
        "codex_research_turns": "SELECT, INSERT, UPDATE (usage, return_progress)",
        "manual_research_findings": "SELECT, INSERT",
        "research_steps": "SELECT, INSERT",
        "research_preferences": "SELECT, INSERT",
        "research_decisions": "SELECT, INSERT",
        "dot_reviews": "SELECT, INSERT",
        "brief_event_links": "SELECT, INSERT",
        "brief_schedules": "SELECT, INSERT, UPDATE (version, local_time, state, bot_id, link_id, next_due_at, last_run_day)",
        "brief_schedule_actions": "SELECT, INSERT",
        "brief_runs": "SELECT, INSERT, UPDATE (state, coverage_complete, message_id, delivered_at)",
        "brief_restore_fences": "SELECT",
        "brief_feedback": "SELECT, INSERT",
        "brief_grouping_actions": "SELECT, INSERT",
        "pilot_comparisons": "SELECT, INSERT",
        "pilot_comparison_scopes": "SELECT, INSERT",
        "pilot_ballots": "SELECT, INSERT",
        "pilot_window_importance": "SELECT, INSERT, UPDATE (recorded_at, important)",
        "pilot_observations": "SELECT, INSERT",
        "rss_subscriptions": (
            "SELECT, UPDATE (generation, paused, redirect_blocked, state, sequence, first_success, last_success, last_attempt, "
            "due_at, lease_id, lease_until, sample_keys, etag, last_modified)"
        ),
        "rss_editions": "SELECT, INSERT, UPDATE (digest)",
        "rss_checks": "SELECT, INSERT",
        "telegram_album_parts": (
            "SELECT, INSERT, UPDATE (position, occurred_at, observed_at, mode, body, photo_id, photo_edited_at, "
            "pdf_document_id, pdf_edited_at, pdf_size)"
        ),
        "telegram_capture_photos": "SELECT, INSERT",
        "telegram_capture_pdfs": "SELECT, INSERT",
        "telegram_pdf_snapshots": "SELECT, INSERT",
        "personal_bot_links": "SELECT, INSERT, UPDATE (challenge_digest, session_digest, expires_at, user_id, chat_id), DELETE",
        "personal_bot_updates": "SELECT, INSERT, DELETE",
        "personal_bot_update_fences": "SELECT, INSERT, DELETE",
        "personal_bot_deliveries": "SELECT, INSERT, UPDATE (state, attempted_at, message_id, observed_card_message_id)",
        "personal_bot_poll_health": "SELECT, INSERT, UPDATE (last_success, gap_after, gap_until)",
        "personal_bot_actions": "SELECT, INSERT, UPDATE (prompt_message_id, expires_at), DELETE",
        "personal_bot_receipt_codes": "SELECT, INSERT",
        "personal_bot_drafts": (
            "SELECT, INSERT, UPDATE (version, stage, step, prompt_message_id, reason, constraint_index, "
            "return_condition, expires_at), DELETE"
        ),
    }.items():
        target = f"{namespace}.{quote(table)}"
        connection.exec_driver_sql(f"GRANT {allowed} ON {target} TO {principal}")
    connection.exec_driver_sql(
        f"GRANT EXECUTE ON FUNCTION {namespace}.purge_capture_source("
        f"uuid, uuid, uuid, uuid, bigint, timestamptz) TO {principal}"
    )
    register_source = (f"{namespace}.register_telegram_source("
                       "uuid, uuid, uuid, bigint, text, text, text, boolean, text, bigint, bigint, jsonb, timestamptz)")
    connection.exec_driver_sql(f"REVOKE ALL ON FUNCTION {register_source} FROM PUBLIC")
    connection.exec_driver_sql(f"GRANT EXECUTE ON FUNCTION {register_source} TO {principal}")
    connection.exec_driver_sql(
        f"GRANT EXECUTE ON FUNCTION {namespace}.replace_telegram_scope("
        f"uuid, uuid, integer, uuid, bigint, jsonb, timestamptz) TO {principal}"
    )
    connection.exec_driver_sql(
        f"GRANT EXECUTE ON FUNCTION {namespace}.register_rss_source("
        f"uuid, uuid, uuid, text, text, text, text, timestamptz) TO {principal}"
    )
    for function in ("telegram_deletion_groups", "telegram_deletion_documents", "purge_telegram_publication"):
        connection.exec_driver_sql(f"GRANT EXECUTE ON FUNCTION {namespace}.{function} TO {principal}")
