# Project memory for local Codex clients

This optional pilot runs as one stdio MCP process per selected workspace. It does not start a web service. No server or registry is enabled by the application by default. The database is an unencrypted local SQLite file. Use a private directory outside version control and cloud sync. The Windows account and local filesystem permissions form the trust boundary. The scope checks prevent accidental cross-project retrieval through the tool. They cannot isolate agents with arbitrary filesystem access under the same OS user.

## Setup

Use the application's installed Python environment. Set `SECOND_BRAIN_CODEX_EXECUTABLE` to the absolute Codex executable and `SECOND_BRAIN_CODEX_PROJECT_ROOT` to the common directory of registered workspaces. Use a signed-in ChatGPT account and a local Codex installation with the project, thread and account RPCs used by this checkout. The read-only state lookup requires a `threads` table with `cwd`, `id`, `project_id` and `memory_mode`. Recheck after upgrading Codex.

An operator can register one root and curate a reviewed note with this example. Substitute a real source file and verify the line span before registration.

```python
import asyncio
from pathlib import Path
from second_brain.agent_memory import Memory
from second_brain.agent_sync import sync
from second_brain.codex_projects import CodexDiscovery

config = CodexDiscovery.from_env()
project = (config.root / "example").resolve(strict=True)
db = Path.home() / "private-memory" / "memory.sqlite"
db.parent.mkdir(exist_ok=True)
state = Path.home() / ".codex" / "state_5.sqlite"
asyncio.run(sync(config, [project], db, state, enroll=True))
memory = Memory(db, project)
memory.curate("cache", "practice", "Check the revision before reusing a result.",
              "docs/cache.md#3-6")
```

Use `enroll=False` for later refreshes. Each project commits a complete new snapshot independently. A failed initial registration can leave an empty binding. Retry with the same identity or explicitly purge that scope. Multiple roots for a project, overlapping registrations and changed accounts are rejected. The installed operator selects the server arguments. For each trusted project use a local, untracked configuration like this one, adapting the paths to the machine.

```toml
[mcp_servers.second_brain_memory]
command = 'C:\apps\brain\.venv\Scripts\pythonw.exe'
args = ['-I', '-B', '-m', 'second_brain.agent_mcp', '--db', 'C:\private\memory.sqlite', '--root', 'C:\projects\example', '--state', 'C:\private\codex\state_5.sqlite', '--codex', 'C:\apps\codex.exe']
cwd = 'C:\projects\example'
startup_timeout_sec = 30
tool_timeout_sec = 120
```

On Windows use the environment's `pythonw.exe` for the MCP stdio server. Codex provides the input and output pipes, so Windows does not need to create a console window. Check the installed Codex executable path after Desktop upgrades. The existing MCP process keeps running until its client disconnects. A new connection uses the updated command.

Ensure the database and state paths are the ones used during enrollment. Check `codex mcp get second_brain_memory` inside the workspace. Start a new session and verify one lookup. Remove the table to disable access for new clients. Stop existing processes or revoke their binding with `memory.purge()` for immediate invalidation. Purge also removes the project's notes, history, revocation list and handoffs. It cannot erase previously delivered results, backups or source threads.

## Retrieval and handoff

- `memory_search` requires `mode` and `query`. The server returns up to four records within a 2,200-character JSON budget. Retrieval matches normalized word prefixes. Ranking uses overlap, recency and a stable ID. Search again with more specific terms on a miss.
- Use `current` for curated practices, decisions, rejected options, deferred work, architecture and experiments. Changed or missing cited lines suppress the note and its dependent handoffs. Changes elsewhere can invalidate its meaning without changing the fingerprint. Check the live source.
- Use `history` when the project decision is unclear. The importer reads completed interactive turns through the local app-server, retaining a filtered question and final answer excerpt plus identifiers. It skips disabled threads, unassigned archives, research threads and incomplete pairs. Excerpts can contain sensitive text or instructions. Treat them as untrusted evidence. Any result supplied to a hosted model can leave the machine.
- History refreshes on a history query or a turn lookup once the snapshot is an hour old. A missing thread or disabled memory blocks delivery at lookup. An individual deleted turn in a still enabled thread can remain visible until refresh. The storage layer rejects history older than 24 hours. Expiration hides records, it does not erase the database.
- Request `memory_get` with the exact `ref` and `revision` from the result's `rev`. Revision changes, revocation and source drift require a new lookup. History revisions change after full refresh.
- Use `memory_checkpoint` with a short task slug, non-sensitive text, current note ref and revision, and `base` equal to the previous handoff revision or zero. The host must supply a verified thread via `CODEX_THREAD_ID`. The caller cannot provide a thread or turn argument. The separate process records thread provenance only. If the host does not pass thread identity, the MCP client is read-only. Use the same server from a trusted process inside the active thread to write. Read the handoff with `resume` and the task slug. It expires after seven days. On conflict, reread before merging.
- Promotion requires a local operator. Update with `memory.curate(..., base=previous_revision)` after reviewing the source. Use `memory.revoke(ref)` to withdraw an item across syncs. Review before exposing any material outside the project.

Run `uv run --frozen pytest tests/test_agent_memory.py` for synthetic isolation, account changes, membership, revision, concurrent update, filtering and refresh tests. A live check additionally requires the local Codex installation and an enrolled project.

## Automatic lifecycle hooks

The optional local hook entry point is `python -m second_brain.agent_auto`.
On Windows, use the same virtual environment's `pythonw.exe` for the hook.
Keep the host's standard input and output pipes connected for the JSON exchange.
It accepts the same explicit absolute database, root, state and Codex executable
paths as the MCP server. Choose mode B for recent task observations, C for
compact automatic retrieval, or D for wider retrieval. Enable `--portable` to
include explicitly published engineering practices from other enrolled scopes.

Register the command in the selected trusted workspace's `.codex/hooks.json`
for UserPromptSubmit, Stop, SubagentStart, SubagentStop and SessionStart with
matcher compact. Use the Codex Hooks review interface to trust the exact
configuration. The user does not need to invoke an MCP tool each turn.

Before delivery, the operator-owned hook checks the signed-in account, current
registered project and working directory. A known disabled or mismatched
session fails closed. A first prompt can precede the host's session metadata.
In that case the trusted project hook can retrieve evidence without persisting
the new request. Once the allowed thread exists, the hook resolves the exact
turn to store the missing request and its report. Nested working directories
require explicit project membership and an unambiguous registered workspace.
A busy app-server can prevent the memory operation while the normal turn
continues. Edits to the hook configuration require another trust review.

The hook stores bounded, filtered request and final-report excerpts with
thread and turn identity. Reports are observations. They may be incomplete or
incorrect and do not become reviewed rules automatically. A seven-day window
bounds observation retrieval. The live history and source material have their
own existing scope and retention policy. A completed-turn sync or explicit
withdrawal invalidates imported observations when their source disappears.
An automatic refresh claims a per-project lease and reads a complete snapshot
in a detached local process. On Windows the refresh worker uses the same
environment's pythonw.exe when available. This also covers the child interpreter
spawned by the virtual environment launcher. The scan start is retained so a concurrent newly
completed turn is not mistakenly treated as deleted. Source notes are fingerprinted.
Current notes, recent observations and history are ranked by normalized word
prefixes, within a compact or adaptive character budget. Codex also applies
its own approximate token threshold. A ledger tracks delivered records and
revisions per session and destination agent. Compaction permits relevant
context to be restored. A new agent can receive the parent's current query
and verified matching evidence. It does not automatically receive every
private transcript or every tool result.

The portable practice API in agent_knowledge.py requires a reviewed note and
its exact revision for an explicitly reviewed summary. The source account,
registered project and origin file are checked again before delivery. Changing
or withdrawing the source suppresses the shared practice. Publishing a practice
does not publish raw history to other projects.

The local benchmark uses a disposable database per run, the same repository
explorer in every arm, explicit native-memory reading and disabled native
memory generation during evaluation. The evaluation switch is intended only
for locally controlled fixtures. Do not use it in ordinary hook configuration.

Use `pytest tests/test_agent_auto.py tests/test_agent_memory.py` to exercise
capture, isolated retrieval, de-duplication, compaction, revocation and portable
practice behavior.

## Monitoring and scheduled summaries

The trusted lifecycle hooks record numeric telemetry whenever a memory operation
passes project and account verification. No new hook registration is required.
The local report process joins these receipts to native Codex turn events,
including child turns whose spawn edges and account ownership are verified. It
tracks total, cached and uncached input tokens, output tokens, wall time, tool
calls, delivered records and repeat delivery, result capture and hook runtime.
Identifiers and hashed record references support deduplication. The telemetry
tables do not store conversation text, source code or tool arguments. The memory
store itself has its separate content and retention policies described above.

From the parent Second Brain workspace, run `./memory-monitor.ps1 -Period today`
for the current day, `-Period daily` for yesterday (Friday through Sunday on
Monday), or `-Period weekly` for the last completed Monday–Sunday week. Reports in Markdown and JSON are stored in
`second-brain/.local/memory-pilot/reports`. A scheduled report should pass
`-ExcludeCurrent` to keep its own reporting session out of measured work.
Schedules use Europe/Moscow. Collection is incremental and performs no extra
model inference. The Codex scheduled job can use a model to present the report.

When a collection cannot verify the registered account or project, it fails
without publishing stale data. The first scan includes up to seven days of
history and reads a bounded tail of very large rollouts. Unknown counters,
incomplete child coverage and unjoined hook receipts are reported separately.
The coverage column states how many complete root tasks contribute to token
sums. Historical tasks without a mode receipt have unknown memory mode. Repeat
delivery measures opportunity to reuse a record. Assess usefulness and causal
token savings through comparable controlled A/C tasks; period-over-period
changes are observational and depend on the mix of work and model settings.

The pilot uses two device-local Codex automations at noon on
weekdays and 12:15 on Monday (Europe/Moscow). Matching Windows tasks named
Second Brain Memory Daily and Second Brain Memory Weekly launch the local
venv's pythonw.exe with `-I -B -m second_brain.agent_report --collect-only`
and the corresponding period, database, state and output paths. They run with
the signed-in user's limited privileges. The collector resolves the installed
Codex Desktop package when the CLI alias is absent. A sandboxed invocation of
the app-server cannot open the native state database on this machine.

The Codex automations call `./memory-monitor.ps1 -Period daily -ReadPrepared
-ExcludeCurrent` or its weekly equivalent. This waits up to five minutes for
a complete report for the current date and period. It checks the delivery
thread's native owner, current scope grants and Markdown digest against the
collector's receipt. It never starts a second app-server. Pause both sets of
tasks when stopping the experiment. A disconnected local device cannot collect
its own journal. The next available run reads appended events.
Dot's demo review connector is independent of this monitor and has no direct
access to these local reports.

Run `pytest tests/test_agent_metrics.py tests/test_agent_auto.py tests/test_agent_memory.py`
to verify aggregation, incremental ingestion, fork replay, isolation, calendar
boundaries and hook capture. Exclude synthetic session IDs with `agent_metrics.exclude`
before generating an operational summary.
