from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from second_brain.revocation_journal import Journal, JournalUnavailable

NOW = datetime(2026, 12, 12, 12, tzinfo=UTC)


def test_missing_journal_fails_closed_without_creating_file(tmp_path):
    path = tmp_path / "missing.sqlite3"
    journal = Journal(path, uuid4(), uuid4())
    with pytest.raises(JournalUnavailable):
        journal.snapshot()
    with pytest.raises(JournalUnavailable):
        journal.record(uuid4(), now=NOW)
    assert not path.exists()


def test_journal_is_bound_to_workspace_and_identity(tmp_path):
    workspace_id = uuid4()
    journal = Journal.initialize(tmp_path / "ledger.sqlite3", workspace_id)
    assert journal.snapshot().epoch == 0
    with pytest.raises(FileExistsError):
        Journal.initialize(journal.path, workspace_id)
    for wrong in (
        Journal(journal.path, uuid4(), journal.journal_id),
        Journal(journal.path, workspace_id, uuid4()),
    ):
        with pytest.raises(JournalUnavailable):
            wrong.snapshot()


def test_same_source_reuses_receipt_under_concurrent_writes(tmp_path):
    journal = Journal.initialize(tmp_path / "ledger.sqlite3", uuid4())
    source_id = uuid4()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(journal.record, source_id, now=NOW + timedelta(seconds=index))
            for index in range(2)
        ]
    first, second = [future.result(timeout=10) for future in futures]
    assert first == second
    assert first.source_id == source_id
    assert first.epoch == 1
    assert journal.snapshot(minimum_epoch=1).entries == (first,)


def test_restore_needs_the_expected_epoch(tmp_path):
    journal = Journal.initialize(tmp_path / "ledger.sqlite3", uuid4())
    first = journal.record(uuid4(), now=NOW)
    second = journal.record(uuid4(), now=NOW)
    assert journal.snapshot(minimum_epoch=first.epoch).entries == (first, second)
    with pytest.raises(JournalUnavailable):
        journal.snapshot(minimum_epoch=second.epoch + 1)


def test_corrupt_file_fails_closed(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    path.write_text("invalid sqlite content", encoding="utf-8")
    with pytest.raises(JournalUnavailable):
        Journal(path, uuid4(), uuid4()).snapshot()
