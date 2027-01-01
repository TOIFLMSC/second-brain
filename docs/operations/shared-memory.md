# Shared project memory on Windows

One local Windows user runs one memory service. Each client starts a small Python standard
library bridge. The original `second_brain.agent_mcp` command remains available. The
bridge keeps the project working directory and the host thread context of local stdio.
It needs no global certificate installation, proxy configuration or client secrets in TOML.
Only the service loads the application and opens memory databases.

## Trust and prerequisites

Use a trusted machine, local NTFS storage, Python 3.12 and the locked environment.
The Windows user and their private configuration are trusted. Anyone who can read a
client file can present that project's bearer credential, including a thread header for
a write-enabled profile. Do not share these files with other users, models, remote
connectors or untrusted processes. The service cannot authenticate two mutually hostile
programs running with the same Windows permissions. Keep the server, executable, script,
certificate and profiles outside writable untrusted checkouts. Never forward the port.

Use only projects that were already enrolled by the operator. No command below enrolls
a root, creates a grant, migrates a database or edits an existing client. Keep the
owner's state and the Codex executable consistent with the previous stdio registration.
Check the current executable after Desktop upgrades. An obsolete path prevents startup.
Stop if an account, project ID, root or grant differs from the approved inventory.

## Create a bundle

Prepare an owner-only directory outside all repositories. Verify its inherited Windows ACL
before writing anything. Never place the plan or bundle in version control. A local plan
looks like this (fictional paths and IDs).

```json
{
  "port": 18443,
  "bindings": [
    {
      "root": "C:/Projects/Example",
      "db": "C:/Private/memory.sqlite",
      "state": "C:/Private/state.sqlite",
      "codex": "C:/Programs/Codex/codex.exe",
      "project": "example",
      "write": true
    }
  ]
}
```

Use one entry per canonical root. Set `write` to false for a read-only bridge.
From the release directory with the locked environment installed, run

```powershell
& .venv/Scripts/python.exe -I -B tools/prepare_memory_mcp.py C:/Private/plan.json C:/Private/bundle
```

The destination must be new. The tool reads the enrolled account and grant from SQLite,
generates a fresh loopback certificate valid for one year and creates a separate random
credential for each entry. Keep the server file and private key with the service.
Give each trusted launcher only its indexed client file (starting at zero) and the public
certificate. Keep absolute paths unchanged. Check the ACL again. Rotate before expiry
or immediately after suspected disclosure by preparing a new bundle and switching the
service and bridges together. Stop the old service to invalidate its sessions and tokens.
Changing a file alone does not revoke an in-memory credential.

## Start and register

Start exactly once under the intended Windows user through the local process manager.
Use an absolute path to the release virtual environment's pythonw.exe, a stable trusted
working directory and a private log destination. The service command is

```text
C:/Release/.venv/Scripts/pythonw.exe -I -B -m second_brain.agent_mcp_http --config C:/Private/bundle/server.json
```

Register a single service and the existing memory database once. Do not register
per-client bridges, test databases or transient Codex children. Check the service tree
(including the virtual environment launcher), the loopback listener and the absence of
duplicate entries. Keep the existing startup policy.

For each approved project, replace only the old server block in its trusted local
configuration. Preserve timeouts, tool policies and other servers. Use the matching
base interpreter for the small bridge. A Codex TOML example follows.

```toml
[mcp_servers.second_brain_memory]
command = "C:/Python312/pythonw.exe"
args = ["-I", "-B", "-S", "C:/Release/tools/memory_bridge.py", "--config", "C:/Private/bundle/client-0.json"]
cwd = "C:/Projects/Example"
startup_timeout_sec = 30
tool_timeout_sec = 120
```

A local Amp stdio entry uses the same command, args and cwd in its MCP settings.
Use a separate read-only binding for a project that has no authorized writer.
Never infer an active thread from timestamps. A client without a host-supplied
`CODEX_THREAD_ID` can read the permitted project, but cannot submit checkpoints.
A checkpoint requires an eligible thread in the current account, an enabled consent
record and current evidence. Tool inputs never select the project or thread.

## Protocol and lifecycle

The private endpoint is `https://127.0.0.1:18443/mcp` with the configured port.
It implements the JSON response option of
[Streamable HTTP](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)
for 2025-03-26, 2025-06-18 and 2025-11-25. It rejects browser origins and other hosts.
GET returns 405. The bridge verifies the pinned certificate before sending credentials.
Every request carries the project bearer credential. The negotiated session also binds
the thread and protocol version. A session ID alone conveys no authority.

The service checks account and catalog on each tool call and validates the database
grant inside each transaction. A burst shares each Codex subprocess for up to eight
sequential calls. A second worker can drain the regular queue under contention.
History has its own worker. Each executable has independent queues. SQLite retains
at most one idle connection per database for 30 seconds plus the cleanup interval.
State permissions are read afresh. Allow idle handles to close before replacing files.

The service accepts 256 sessions and 32 simultaneous calls, at most eight per session.
The 110-second call budget includes queueing. A request body is limited to 256 KiB.
A bridge closes its session on EOF. An abandoned session expires after 30 idle minutes.
The bridge negotiates a fresh session after a stale session response. It can repeat a
read after a 404. It never retries a checkpoint automatically. When a response was lost,
check the saved revision before making another change. Cancellation cannot undo a
transaction that already committed.

## Verification and rollback

Use disposable fixtures to check tool discovery, project separation, consent, expiry,
concurrent calls, cancellation and transport errors.

```shell
uv run --frozen pytest -q tests/test_agent_memory.py tests/test_agent_mcp_http.py tests/test_prepare_memory_mcp.py tests/test_memory_bridge.py
```

Retain the prior package and exact client blocks. Compare each block with its expected
version before changing it and reread the parsed settings afterward. Verify each
selected root in a new session. If the service stops, restart it through the process
manager. Previously connected bridges can renegotiate. If the service is unavailable
at initialization, reconnect the client after the service starts.

To roll back, restore only the changed server block, checking the executable still
exists. Point the previous stdio command at the current database, state and approved
root. Do not restore stale database copies. Drain existing bridge sessions before
stopping the shared service. Recheck the listener and the process manager.
