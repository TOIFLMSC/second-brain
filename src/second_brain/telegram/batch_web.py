"""Bind the private batch pilot to an authenticated local Web command."""

import os
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Lock
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from second_brain.analysis.extract import AnalysisInvalid
from second_brain.analysis.provider import ProviderUnavailable, SubmissionDenied
from second_brain.auth import Identity, active_owner_session, lock_owner_session
from second_brain.pilot_approval import PrivatePilotSourceScope, read_approval, read_selection
from second_brain.pilot_endpoint_proof import EndpointCredentials
from second_brain.pilot_import import require_endpoint
from second_brain.pilot_probe import (
    PILOT_ERRORS,
    ProbeInputs,
    ProbeUnavailable,
    configure_pilot_logging,
    locked_pilot_connection,
)
from second_brain.preflight import LocalPilot, inspect_local_pilot
from second_brain.settings import Settings
from second_brain.telegram.batch_analysis import analyze_approved_batch

type ActiveKey = tuple[UUID, UUID, UUID, int]
type Prepare = Callable[[UUID, UUID], AbstractContextManager[tuple[LocalPilot, Callable[[], None]]]]


class WebPreparationUnavailable(RuntimeError):
    """The Web command ended before its submission permit opened."""


class WebBatchRunner:
    def __init__(self, prepare: Prepare, *, configured: Callable[[UUID, UUID], bool] | None = None) -> None:
        self.prepare = prepare
        self.scope_enabled = configured
        self._active: set[ActiveKey] = set()
        self._lock = Lock()

    def configured(self, workspace: UUID, source: UUID) -> bool:
        return self.scope_enabled is None or self.scope_enabled(workspace, source)

    def active(self, key: ActiveKey) -> bool:
        with self._lock:
            return key in self._active

    def run(self, factory: sessionmaker[Session], identity: Identity, source: UUID, batch: UUID, version: int,
            *, current: Callable[[], bool] | None = None) -> str:
        workspace = identity.workspace_id
        key = workspace, source, batch, version
        with self._lock:
            if key in self._active:
                return "running"
            self._active.add(key)

        def authorize(db: Session) -> None:
            lock_owner_session(db, identity.token_digest)
            if (active_owner_session(db, identity.token_digest).workspace_id != workspace
                    or (current is not None and not current())):
                raise HTTPException(401, "Owner session required")

        admitted = False

        def submission() -> None:
            nonlocal admitted
            admitted = True

        try:
            with self.prepare(workspace, source) as (local, require):
                selection = local.approval.selection
                if (selection.workspace_id, selection.source_id) != (workspace, source):
                    raise ProbeUnavailable("The local pilot selected another source")
                return analyze_approved_batch(local, factory, batch, version, require, authorize=authorize, on_submission=submission).state
        except SubmissionDenied:
            return "retryable"
        except ProviderUnavailable:
            return "unknown"
        except AnalysisInvalid:
            return "discarded"
        except HTTPException:
            raise
        except PILOT_ERRORS:
            if not admitted:
                raise WebPreparationUnavailable("The local pilot denied preparation") from None
            raise
        finally:
            with self._lock:
                self._active.discard(key)

    @classmethod
    def from_settings(cls, settings: Settings) -> "WebBatchRunner | None":
        root, key = settings.pilot_web_directory, settings.pilot_web_backup_key
        if root is None or key is None or not root.is_absolute() or not key.is_absolute():
            return None

        def protected_inputs() -> tuple[ProbeInputs, Path]:
            directory = root.resolve()
            backup = (directory / "snapshot.sbk").resolve()
            backup_key = key.resolve()
            if backup_key.is_relative_to(directory) or backup_key.is_relative_to(backup.parent):
                raise ProbeUnavailable("The backup key must remain separate from the archive")
            return (ProbeInputs(directory / "pilot.json", directory / "pilot-approval.json", backup,
                                directory / "restore.sbp", backup_key), directory / "endpoints.sbp")

        try:
            protected_inputs()
        except PILOT_ERRORS:
            return None
        configure_pilot_logging()

        def configured(workspace: UUID, source: UUID) -> bool:
            try:
                inputs, _ = protected_inputs()
                selection = read_selection(inputs.selection)
                approval = read_approval(inputs.approval)
                return (
                    not approval.grouping_only and approval.selection == selection
                    and (selection.workspace_id, selection.source_id) == (workspace, source)
                )
            except PILOT_ERRORS:
                return False

        @contextmanager
        def prepare(workspace: UUID, source: UUID) -> Iterator[tuple[LocalPilot, Callable[[], None]]]:
            inputs, endpoint = protected_inputs()
            _, local = inspect_local_pilot(inputs.selection, inputs.backup, inputs.restore_proof, inputs.backup_key, inputs.approval)
            if (local is None or local.settings != replace(settings, personal_bot=None)
                or not isinstance(local.approval.source_scope, PrivatePilotSourceScope)
                or (local.approval.selection.workspace_id, local.approval.selection.source_id) != (workspace, source)):
                raise ProbeUnavailable("The local private pilot is unavailable")
            credentials = EndpointCredentials.from_env(local.bot, local.bot_credential, local.approval)
            # The pilot uses a session advisory lock. Closing a dedicated connection
            # releases it even when the unlock statement itself cannot run.
            control = create_engine(settings.database_url, poolclass=NullPool, hide_parameters=True,
                                    connect_args={"passfile": os.devnull, "connect_timeout": 4})
            try:
                with locked_pilot_connection(control, workspace) as verify:
                    def require() -> None:
                        if protected_inputs() != (inputs, endpoint):
                            raise ProbeUnavailable("The local pilot storage paths changed")
                        require_endpoint(local, credentials, inputs, endpoint)
                        verify()

                    yield local, require
            finally:
                control.dispose()

        return cls(prepare, configured=configured)
