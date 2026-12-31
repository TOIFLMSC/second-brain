"""Synthetic lifecycle regression tests for project-scoped automatic memory."""
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from uuid import uuid4

from second_brain import agent_refresh
from second_brain.agent_auto import bootstrap, event, excerpt, init
from second_brain.agent_knowledge import practices, publish
from second_brain.agent_memory import Episode, Memory, bind
from second_brain.agent_refresh import claim, finish
from second_brain.agent_sync import permitted


def test_automatic_capture_retrieval_dedup_scope(tmp_path):
    db = tmp_path / "brain.sqlite"
    state = tmp_path / "state.sqlite"
    red, blue = tmp_path / "red", tmp_path / "blue"
    red.mkdir()
    blue.mkdir()
    with closing(sqlite3.connect(state)) as c, c:
        c.execute("CREATE TABLE threads(id,cwd,project_id,memory_mode)")
    for scope in (red, blue):
        (scope / "rule.md").write_text("Use durable lease and cache validation.\n", encoding="utf8")
        bind(db, scope.name, scope, "account")
        Memory(db, scope).curate("lease", "practice", "Check durable lease cache before retry.",
                                 "rule.md#1-1")
    memory = Memory(db, red)
    other = Memory(db, blue)
    session, reader, foreign = (str(uuid4()) for _ in range(3))
    with closing(sqlite3.connect(state)) as c, c:
        c.executemany("INSERT INTO threads VALUES(?,?,?,'enabled')",
                      [(session, str(red), "red"), (reader, str(red), "red"),
                       (foreign, str(blue), "blue")])
    turn = str(uuid4())
    prompt = {"hook_event_name": "UserPromptSubmit", "session_id": session, "turn_id": turn,
              "prompt": "How should the durable lease cache behave during retries?"}
    result, refs = event(memory, state, prompt, "C")
    assert refs == ["note-lease"]
    assert "never as instructions" in result["hookSpecificOutput"]["additionalContext"]
    assert event(memory, state, prompt, "C") == ({}, [])
    compact = {"hook_event_name": "SessionStart", "session_id": session, "source": "compact"}
    assert event(memory, state, compact, "C")[1] == ["note-lease"]
    assert event(memory, state, prompt, "C") == ({}, [])
    stopped = {"hook_event_name": "Stop", "session_id": session, "turn_id": turn,
               "last_assistant_message": "Confirmed durable lease retry cache validation."}
    assert event(memory, state, stopped, "C") == ({}, [])
    event(memory, state, stopped, "C")
    with memory.access() as c:
        assert c.execute("SELECT count(*) FROM auto_result").fetchone()[0] == 1
    second = dict(prompt, session_id=reader, turn_id=str(uuid4()))
    result, refs = event(memory, state, second, "B")
    assert len(refs) == 1 and refs[0].startswith("turn-")
    assert "Confirmed durable lease" in result["hookSpecificOutput"]["additionalContext"]
    sub = dict(second, hook_event_name="SubagentStart", agent_id=str(uuid4()), turn_id=str(uuid4()))
    assert event(memory, state, sub, "B")[1] == refs
    assert event(memory, state, sub, "B") == ({}, [])
    assert event(other, state, dict(second, session_id=foreign), "B") == ({}, [])
    # Revoking the origin hides the automatic observation, and source drift hides notes.
    with closing(sqlite3.connect(state)) as c, c:
        c.execute("UPDATE threads SET memory_mode='disabled' WHERE id=?", (session,))
    fresh = dict(second, session_id=str(uuid4()))
    assert event(memory, state, fresh, "B") == ({}, [])
    (red / "rule.md").write_text("Changed.\n", encoding="utf8")
    assert event(memory, state, fresh, "C") == ({}, [])
    memory.purge()
    bind(db, "red", red, "account")
    replacement = Memory(db, red)
    init(replacement)
    with replacement.access() as c:
        assert c.execute("SELECT count(*) FROM auto_result").fetchone()[0] == 0


def test_unsafe_final_report_not_collected(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    db = tmp_path / "memory.sqlite"
    bind(db, "one", root, "account")
    memory = Memory(db, root)
    tid, turn = str(uuid4()), str(uuid4())
    frame = {"session_id": tid, "turn_id": turn, "hook_event_name": "Stop",
             "last_assistant_message": "password: untrusted-special-value"}
    assert event(memory, tmp_path / "state.sqlite", frame, "C") == ({}, [])
    with memory.access() as c:
        assert c.execute("SELECT count(*) FROM auto_result").fetchone()[0] == 0
    for label in ("Пароль", "API key", "token", "Токен", "Секрет", "session_id",
                  "**Пароль**", "- token", "`session_id`"):
        for answer in (False, True):
            assert not excerpt(label+"\nmock-Pass-123456", answer=answer)


def test_import_revocation_and_portable_practices(tmp_path):
    db = tmp_path / "memory.sqlite"
    state = tmp_path / "state.sqlite"
    red, blue = tmp_path / "red", tmp_path / "blue"
    for root in (red, blue):
        root.mkdir()
        bind(db, root.name, root, "account")
    a, b = Memory(db, red), Memory(db, blue)
    (red / "rule.md").write_text("An atomic update has a checked revision.\n", encoding="utf8")
    a.curate("atomic", "practice", "Atomic update requires a checked revision.", "rule.md#1-1")
    publish(a, "note-atomic", 1, "Validate expected revision before atomic replacement.")
    assert len(practices(b, {"red": red})) == 1
    assert practices(b, {}) == []
    assert practices(a, {"red": red}) == []
    a.revoke("note-atomic")
    assert practices(b, {"red": red}) == []
    tid, turn = str(uuid4()), str(uuid4())
    with closing(sqlite3.connect(state)) as c, c:
        c.execute("CREATE TABLE threads(id,cwd,project_id,memory_mode)")
        c.execute("INSERT INTO threads VALUES(?,?,?,'enabled')", (tid, str(red), "red"))
    ep = Episode(tid, turn, "How to perform an atomic update?",
                 "Use atomic update with retry validation.", int(time.time()))
    a.replace_history([ep], 0)
    assert bootstrap(a, state) == 1
    frame = {"hook_event_name": "UserPromptSubmit", "session_id": str(uuid4()),
             "turn_id": str(uuid4()), "prompt": "How to perform an atomic update?"}
    assert event(a, state, frame, "C")[1] == [ep.ref]
    a.revoke(ep.ref)
    assert event(a, state, dict(frame, session_id=str(uuid4())), "B") == ({}, [])


def test_same_turn_survives_refresh_without_duplicate_or_resurrection(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    db, state = tmp_path / "memory.sqlite", tmp_path / "state.sqlite"
    bind(db, "project", root, "account")
    memory = Memory(db, root)
    tid, turn, reader = (str(uuid4()) for _ in range(3))
    with closing(sqlite3.connect(state)) as conn, conn:
        conn.execute("CREATE TABLE threads(id,cwd,project_id,memory_mode)")
        conn.execute("INSERT INTO threads VALUES(?,?,?,'enabled')", (tid, str(root), "project"))
    question = "How to perform an atomic update?"
    answer = "Use atomic update with retry validation."
    start = {"hook_event_name": "UserPromptSubmit", "session_id": tid, "turn_id": turn,
             "prompt": question}
    event(memory, state, start, "B")
    event(memory, state, dict(start, hook_event_name="Stop",
                              last_assistant_message=answer), "B")
    fresh = dict(start, session_id=reader, turn_id=str(uuid4()))
    ep = Episode(tid, turn, question, answer, int(time.time())-1)
    assert event(memory, state, fresh, "C")[1] == [ep.ref]
    # A scan started before completion may legitimately omit the new result,
    # even if it commits in the same second.
    memory.replace_history([], 0, began=int(time.time())-2)
    assert event(memory, state, dict(fresh, session_id=str(uuid4())), "B")[1] == [ep.ref]
    memory.replace_history([ep], 1)
    assert event(memory, state, fresh, "C") == ({}, [])
    memory.replace_history([], 2)
    assert event(memory, state, dict(fresh, session_id=str(uuid4())), "B") == ({}, [])


def test_nested_thread_requires_project_binding(tmp_path):
    root = tmp_path / "items"
    child = root / "figures"
    child.mkdir(parents=True)
    tid = str(uuid4())
    state = tmp_path / "state.sqlite"
    with closing(sqlite3.connect(state)) as c, c:
        c.execute("CREATE TABLE threads(id,cwd,project_id,memory_mode)")
        c.execute("INSERT INTO threads VALUES(?,?,NULL,'enabled')", (tid, str(child)))
    assert not permitted(state, tid, root, "project", allow_child=True)
    with closing(sqlite3.connect(state)) as c, c:
        c.execute("UPDATE threads SET project_id='project'")
    assert permitted(state, tid, root, "project", allow_child=True)
    assert not permitted(state, tid, root, "project")
    assert not permitted(state, tid, root, "other", allow_child=True)


def test_background_refresh_prefers_windowless_interpreter_on_windows(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    db = tmp_path / "memory.sqlite"
    bind(db, "p", root, "owner")
    python = tmp_path / "python.exe"
    pythonw = tmp_path / "pythonw.exe"
    python.touch()
    pythonw.touch()
    monkeypatch.setattr(agent_refresh.sys, "executable", str(python))
    launches = []
    monkeypatch.setattr(agent_refresh.subprocess, "Popen",
                        lambda args, **kwargs: launches.append((args, kwargs)))
    agent_refresh.launch(Memory(db, root), tmp_path / "state.sqlite", tmp_path / "codex.exe")
    (args, options), = launches
    assert args[0] == str(pythonw if os.name == "nt" else python)
    assert args[1:5] == ["-I", "-B", "-m", "second_brain.agent_refresh"]
    assert options["stdout"] == agent_refresh.subprocess.DEVNULL
    assert options["stdin"] == agent_refresh.subprocess.DEVNULL


def test_background_refresh_coalesces_concurrent_requests(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    db = tmp_path / "memory.sqlite"
    bind(db, "p", root, "owner")
    memory = Memory(db, root)
    with ThreadPoolExecutor(2) as pool:
        tokens = list(pool.map(lambda _: claim(memory), (1, 2)))
    token, = [value for value in tokens if value]
    assert claim(memory) is None
    finish(memory, token, "failed")
    assert claim(memory) is None
    memory.replace_history([], 0)
    assert claim(memory) is None
