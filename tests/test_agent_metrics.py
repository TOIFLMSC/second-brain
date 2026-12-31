import asyncio
import json
import os
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import date
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from second_brain import agent_metrics, agent_report
from second_brain.agent_auto import init
from second_brain.agent_memory import Memory, bind, connection
from second_brain.agent_metrics import exclude, ingest, initialize, now_ms, record_hook
from second_brain.agent_report import aggregates, bounds, make_report
from second_brain.codex_projects import CodexProject


def event(kind, payload):
    return (
        json.dumps(
            {"timestamp": "2026-12-23T12:00:00+00:00", "type": kind, "payload": payload}
        ).encode()
        + b"\n"
    )


def start(turn, root, stamp):
    return event(
        "event_msg",
        {"type": "task_started", "turn_id": turn, "root_turn_id": root, "started_at": stamp},
    )


def tokens(inp, cached, out):
    return event(
        "event_msg",
        {
            "type": "token_count",
            "info": {
                "total_token_usage": {
                    "input_tokens": inp,
                    "cached_input_tokens": cached,
                    "output_tokens": out,
                    "total_tokens": inp + out,
                    "reasoning_output_tokens": 0,
                    "cache_write_input_tokens": 0,
                }
            },
        },
    )


def done(turn, root, stamp, ms):
    return event(
        "event_msg",
        {
            "type": "task_complete",
            "turn_id": turn,
            "root_turn_id": root,
            "completed_at": stamp,
            "duration_ms": ms,
        },
    )


def test_incremental_rollout_and_root_grouping(tmp_path):
    db = tmp_path / "brain.sqlite"
    root = tmp_path / "red"
    root.mkdir()
    bind(db, "red", root, "account")
    m = Memory(db, root)
    initialize(db)
    init(m)
    parent, child, turn, sub, next_turn = (str(uuid4()) for _ in range(5))
    stamp = now_ms()
    first = start(turn, turn, stamp)
    first += event("turn_context", {"turn_id": turn, "model": "verified-model", "effort": "medium"})
    first += tokens(50, 20, 5) + tokens(100, 30, 10)
    tool = event(
        "response_item",
        {"type": "function_call", "call_id": "one", "arguments": "SYNTHETIC PRIVATE"},
    )
    first += tool + tool + done(turn, turn, stamp + 1000, 1000)
    second = start(next_turn, next_turn, stamp + 2000) + tokens(140, 50, 15)
    final = done(next_turn, next_turn, stamp + 3000, 1000)
    log = tmp_path / "parent.jsonl"
    log.write_bytes(first + second + final[:-1])
    assert ingest(m, parent, parent, log, 0)[0] == 1
    with log.open("ab") as f:
        f.write(b"\n")
    assert ingest(m, parent, parent, log, 0)[0] == 1
    assert ingest(m, parent, parent, log, 0)[0] == 0
    child_log = tmp_path / "child.jsonl"
    child_log.write_bytes(
        start(sub, turn, stamp) + tokens(40, 10, 5) + done(sub, turn, stamp + 900, 900)
    )
    assert ingest(m, child, parent, child_log, 0)[0] == 1
    h = {"hook_event_name": "UserPromptSubmit", "session_id": parent, "turn_id": turn}
    output = {"hookSpecificOutput": {"additionalContext": "SYNTHETIC PRIVATE"}}
    record_hook(m, h, "C", output, ["note-cache"], 10, False)
    record_hook(
        m,
        dict(h, hook_event_name="SubagentStart", turn_id=sub, agent_id=child),
        "C",
        output,
        ["shared-abc"],
        20,
        False,
    )
    data = aggregates(db, stamp - 1000, stamp + 5000)["summary"]
    assert data["turns"] == 2
    assert data["child_turns"] == 1
    assert data["total_tokens"] == 110 + 45 + 45
    assert data["fresh_tokens"] == 70 + 30 + 20
    assert data["wall_ms"] == 2000
    assert data["tool_calls"] == 1
    assert data["c_turns"] == 1 and data["c_deliveries"] == 2 and data["c_shared"] == 1
    assert data["c_total_tokens"] == 155
    with connection(db) as conn:
        assert "SYNTHETIC PRIVATE" not in str(list(conn.iterdump()))
    exclude(db, [parent], "test")
    assert aggregates(db, stamp - 1000, stamp + 5000)["summary"]["turns"] == 0


def test_counter_reset_and_missing_baseline(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_metrics, "TAIL", 256)
    db = tmp_path / "brain.sqlite"
    root = tmp_path / "p"
    root.mkdir()
    bind(db, "p", root, "a")
    m = Memory(db, root)
    initialize(db)
    sid, t1, t2 = (str(uuid4()) for _ in range(3))
    stamp = now_ms()
    log = tmp_path / "large.jsonl"
    log.write_bytes(
        b"x" * 1000
        + b"\n"
        + start(t1, t1, stamp)
        + tokens(100, 20, 10)
        + done(t1, t1, stamp + 10, 10)
    )
    _, partial, _ = ingest(m, sid, sid, log, 0)
    assert partial == 1
    monkeypatch.setattr(agent_metrics, "TAIL", 1_000_000)
    other = tmp_path / "other.jsonl"
    other.write_bytes(
        start(t1, t1, stamp)
        + tokens(100, 20, 10)
        + tokens(50, 10, 5)
        + done(t1, t1, stamp + 10, 10)
        + start(t2, t2, stamp + 20)
        + tokens(60, 12, 7)
        + done(t2, t2, stamp + 30, 10)
    )
    sid2 = str(uuid4())
    assert ingest(m, sid2, sid2, other, 0)[0] == 2
    with connection(db) as conn:
        vals = {
            r["turn"]: r["total_tokens"]
            for r in conn.execute(
                "SELECT turn,total_tokens FROM metric_turn WHERE session=?", (sid2,)
            )
        }
    assert vals[t1] is None and vals[t2] == 12


def test_collect_account_project_and_child_scope(tmp_path, monkeypatch):
    db = tmp_path / "brain.sqlite"
    root = tmp_path / "red"
    root.mkdir()
    bind(db, "red", root, "account")
    initialize(db)
    home = tmp_path / "codex"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    state = home / "state.sqlite"
    parent, child, foreign, bad = (str(uuid4()) for _ in range(4))
    turn, sub = str(uuid4()), str(uuid4())
    stamp = now_ms()
    with closing(sqlite3.connect(state)) as c, c:
        c.execute(
            "CREATE TABLE threads(id,cwd,project_id,source,creator_account_id,created_at,"
            "updated_at,rollout_path,memory_mode)"
        )
        c.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id)")
        for sid, account, turn_id, root_turn in [
            (parent, "same", turn, turn),
            (child, "same", sub, turn),
            (foreign, "foreign", sub, turn),
            (bad, "same", sub, turn),
        ]:
            path = (tmp_path if sid == bad else sessions) / (sid + ".jsonl")
            path.write_bytes(
                start(turn_id, root_turn, stamp)
                + tokens(8, 3, 2)
                + done(turn_id, root_turn, stamp + 30, 30)
            )
            c.execute(
                "INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    str(root),
                    "red",
                    "exec",
                    account,
                    stamp // 1000,
                    stamp // 1000,
                    str(path),
                    "enabled",
                ),
            )
        c.executemany(
            "INSERT INTO thread_spawn_edges VALUES(?,?)",
            [(parent, s) for s in (child, foreign, bad)],
        )

    @asynccontextmanager
    async def session(*args, **kwargs):
        yield object()

    async def account(_):
        return "account"

    async def catalog(*_):
        return [CodexProject("red", "Red", roots=(root,))]

    async def pages(_rpc, _method, _params):
        yield {"id": parent, "cwd": str(root), "projectId": "red", "source": "exec"}

    monkeypatch.setattr(agent_metrics, "codex_session", session)
    monkeypatch.setattr(agent_metrics, "identity", account)
    monkeypatch.setattr(agent_metrics, "catalog", catalog)
    monkeypatch.setattr(agent_metrics, "pages", pages)
    report = asyncio.run(agent_metrics.collect(db, state, tmp_path / "codex.exe"))
    assert report[0]["processed"] == 2 and report[0]["missing"] == 2
    assert (
        asyncio.run(agent_metrics.collect(db, state, tmp_path / "codex.exe"))[0]["processed"] == 0
    )
    data = aggregates(db, stamp - 100, stamp + 1000)["summary"]
    assert data["turns"] == 1 and data["total_tokens"] == 0
    assert data["token_coverage"] == 0 and data["partial_tokens"] == 20
    assert data["child_turns"] == 1
    assert data["unknown_turns"] == 1
    # A child whose first event is only partially written must also keep
    # the parent's total unmeasured, even when every other child is present.
    pending, pending_turn = str(uuid4()), str(uuid4())
    pending_log = sessions / (pending + ".jsonl")
    pending_log.write_bytes(start(pending_turn, turn, stamp)[:-1])
    with closing(sqlite3.connect(state)) as c, c:
        c.execute("DELETE FROM thread_spawn_edges WHERE child_thread_id IN (?,?)", (foreign, bad))
        c.execute("INSERT INTO thread_spawn_edges VALUES(?,?)", (parent, pending))
        c.execute(
            "INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?)",
            (
                pending,
                str(root),
                "red",
                "exec",
                "same",
                stamp // 1000,
                stamp // 1000,
                str(pending_log),
                "enabled",
            ),
        )
    assert asyncio.run(agent_metrics.collect(db, state, tmp_path / "codex.exe"))[0]["missing"] == 1
    data = aggregates(db, stamp - 100, stamp + 1000)["summary"]
    assert data["token_coverage"] == 0 and data["incomplete_children"] == 1
    with pending_log.open("ab") as f:
        f.write(b"\n" + tokens(8, 3, 2) + done(pending_turn, turn, stamp + 30, 30))
    assert asyncio.run(agent_metrics.collect(db, state, tmp_path / "codex.exe"))[0]["missing"] == 0
    data = aggregates(db, stamp - 100, stamp + 1000)["summary"]
    assert data["token_coverage"] == 1 and data["total_tokens"] == 30


def test_calendar_report_boundaries(tmp_path):
    zone = ZoneInfo("Europe/Moscow")
    begin, end, start, last = bounds("daily", zone, date(2026, 12, 28))
    assert start == date(2026, 12, 25) and last == date(2026, 12, 28)
    assert end - begin == 3 * 86400_000
    begin, end, start, last = bounds("weekly", zone, date(2026, 12, 23))
    assert start == date(2026, 12, 14) and last == date(2026, 12, 21)
    assert end - begin == 7 * 86400_000
    db = tmp_path / "brain.sqlite"
    root = tmp_path / "red"
    root.mkdir()
    bind(db, "red", root, "account")
    path = make_report(db, tmp_path / "reports", "today", "Europe/Moscow", True)
    assert path.is_file() and path.with_suffix(".json").is_file()
    assert "Сбор не завершён" in path.read_text(encoding="utf8")


def test_missing_counter_cannot_charge_next_turn():
    parser = agent_metrics.new_parser(True)
    session, a, b, c, d = (str(uuid4()) for _ in range(5))
    stamp = now_ms()
    measurements = {}
    chunks = [
        start(a, a, stamp),
        tokens(90, 0, 10),
        done(a, a, stamp + 10, 10),
        start(b, b, stamp + 20),
        done(b, b, stamp + 30, 10),
        start(c, c, stamp + 40),
        tokens(280, 0, 20),
        done(c, c, stamp + 50, 10),
        start(d, d, stamp + 60),
        tokens(300, 0, 20),
        done(d, d, stamp + 70, 10),
    ]
    for chunk in chunks:
        row = agent_metrics.parse_line(parser, json.loads(chunk), session, session)
        if row:
            measurements[row["turn"]] = row["total_tokens"]
    assert measurements == {a: 100, b: None, c: None, d: 20}


def test_rotated_continuation_has_unknown_first_delta(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    db = tmp_path / "brain.sqlite"
    bind(db, "project", root, "a")
    m = Memory(db, root)
    initialize(db)
    sid, first, second = (str(uuid4()) for _ in range(3))
    stamp = now_ms()
    path = tmp_path / "session.jsonl"
    path.write_bytes(
        start(first, first, stamp) + tokens(90, 0, 10) + done(first, first, stamp + 20, 20)
    )
    assert ingest(m, sid, sid, path, 0)[0] == 1
    st = path.stat()
    replacement = tmp_path / "replacement.jsonl"
    replacement.write_bytes(
        start(second, second, stamp) + tokens(115, 0, 10) + done(second, second, stamp + 20, 20)
    )
    os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(replacement, path)
    assert ingest(m, sid, sid, path, 0)[0] == 1
    data = aggregates(db, stamp - 10, stamp + 1000)["summary"]
    assert data["turns"] == 2 and data["token_coverage"] == 1
    assert data["total_tokens"] == 100


def test_archiving_same_rollout_preserves_measured_baseline(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    db = tmp_path / "brain.sqlite"
    bind(db, "p", root, "a")
    m = Memory(db, root)
    initialize(db)
    sid, turn = str(uuid4()), str(uuid4())
    stamp = now_ms()
    before, after = tmp_path / "session.jsonl", tmp_path / "archive.jsonl"
    before.write_bytes(
        start(turn, turn, stamp) + tokens(90, 0, 10) + done(turn, turn, stamp + 20, 20)
    )
    assert ingest(m, sid, sid, before, 0)[0] == 1
    os.replace(before, after)
    assert ingest(m, sid, sid, after, 0)[0] == 0
    data = aggregates(db, stamp - 10, stamp + 1000)["summary"]
    assert data["token_coverage"] == 1 and data["total_tokens"] == 100


def test_replayed_parent_turn_not_counted_as_child(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    db = tmp_path / "brain.sqlite"
    bind(db, "p", root, "account")
    m = Memory(db, root)
    initialize(db)
    parent, child, turn, child_turn = (str(uuid4()) for _ in range(4))
    stamp = now_ms()
    inherited = start(turn, turn, stamp) + tokens(90, 0, 10) + done(turn, turn, stamp + 20, 20)
    log = tmp_path / "parent.jsonl"
    log.write_bytes(inherited)
    ingest(m, parent, parent, log, 0)
    log2 = tmp_path / "child.jsonl"
    log2.write_bytes(
        inherited
        + start(child_turn, turn, stamp)
        + tokens(120, 0, 20)
        + done(child_turn, turn, stamp + 15, 15)
    )
    ingest(m, child, parent, log2, 0)
    data = aggregates(db, stamp - 10, stamp + 1000)["summary"]
    assert data["turns"] == 1 and data["child_turns"] == 1
    assert data["total_tokens"] == 140


def test_spawned_agent_first_counter_after_replayed_abort():
    parent, child, root, own = (str(uuid4()) for _ in range(4))
    stamp = now_ms()
    shared = json.loads(tokens(20, 5, 2))
    shared["payload"]["info"]["last_token_usage"] = shared["payload"]["info"]["total_token_usage"]
    parser = agent_metrics.new_parser(True)
    chunks = [
        json.loads(event("session_meta", {"id": child, "forked_from_id": parent})),
        json.loads(start(root, root, stamp)),
        json.loads(event("event_msg", {"type": "turn_aborted", "turn_id": root})),
        json.loads(start(own, root, stamp + 5)),
        shared,
        json.loads(done(own, root, stamp + 10, 5)),
    ]
    row = None
    for chunk in chunks:
        row = agent_metrics.parse_line(parser, chunk, child, parent)
    assert row is not None and row["total_tokens"] == 22


def test_fork_replay_across_reporting_periods(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    db = tmp_path / "brain.sqlite"
    bind(db, "p", root, "account")
    m = Memory(db, root)
    initialize(db)
    first, fork, turn = (str(uuid4()) for _ in range(3))
    stamp = now_ms()
    for sid, started in ((first, stamp), (fork, stamp + 1000)):
        log = tmp_path / (sid + ".jsonl")
        log.write_bytes(
            start(turn, turn, started) + tokens(90, 0, 10) + done(turn, turn, started + 20, 20)
        )
        ingest(m, sid, sid, log, 0)
        with connection(db) as conn:
            conn.execute(
                "INSERT INTO metric_member VALUES(?,?,?,?,?,?,?,?)",
                (m.project, sid, sid, started, started + 20, 1, 0, None),
            )
    assert aggregates(db, stamp, stamp + 1000)["summary"]["turns"] == 1
    assert aggregates(db, stamp + 1000, stamp + 2000)["summary"]["turns"] == 0


def test_prepared_report_requires_fresh_complete_pair(tmp_path):
    db = tmp_path / "brain.sqlite"
    root = tmp_path / "red"
    root.mkdir()
    bind(db, "red", root, "account")
    output = tmp_path / "reports"
    zone = "Europe/Moscow"
    binding = agent_report.report_binding(db, "owner")
    for kind in ("daily", "weekly"):
        path = make_report(db, output, kind, zone, False, binding)
        assert agent_report.prepared_report(output, kind, zone, binding, 0) == (
            path,
            path.read_text(encoding="utf8"),
        )
        with pytest.raises(TimeoutError):
            agent_report.prepared_report(
                output, kind, zone, agent_report.report_binding(db, "other"), 0
            )
        receipt = path.with_suffix(".json")
        path.write_text("Different report", encoding="utf8")
        os.utime(path, (1, 1))
        with pytest.raises(TimeoutError):
            agent_report.prepared_report(output, kind, zone, binding, 0)
        make_report(db, output, kind, zone, False, binding)
        os.utime(receipt, (1, 1))
        with pytest.raises(TimeoutError):
            agent_report.prepared_report(output, kind, zone, binding, 0)
        make_report(db, output, kind, zone, True, binding)
        with pytest.raises(TimeoutError):
            agent_report.prepared_report(output, kind, zone, binding, 0)


def test_report_fails_closed_when_account_unverified(tmp_path, monkeypatch):
    async def denied(*_):
        raise PermissionError("wrong account")

    def forbidden(*_):
        pytest.fail("Report must not read prior account's data")

    monkeypatch.setattr(agent_report, "collect", denied)
    monkeypatch.setattr(agent_report, "make_report", forbidden)
    monkeypatch.setattr(
        "sys.argv",
        [
            "report",
            "--db",
            str(tmp_path / "db"),
            "--state",
            str(tmp_path / "state"),
            "--codex",
            str(tmp_path / "codex"),
            "--output",
            str(tmp_path / "out"),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        agent_report.main()
    assert exc.value.code == 2
