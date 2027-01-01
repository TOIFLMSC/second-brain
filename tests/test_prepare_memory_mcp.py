import json
import ssl
import sys

import pytest

from second_brain.agent_memory import bind
from tools.prepare_memory_mcp import prepare


def test_provision_binds_private_clients_to_existing_grants(tmp_path):
    state = tmp_path / "state"
    state.touch()
    entries = []
    for name in ("one", "two"):
        root = tmp_path / name
        root.mkdir()
        db = tmp_path / "memo.sqlite"
        bind(db, name, root, "demo")
        entries.append(
            {
                "root": str(root),
                "project": name,
                "write": name == "one",
                "state": str(state),
                "db": str(db),
                "codex": str(tmp_path / "fixture"),
            }
        )
    (tmp_path / "fixture").touch()
    plan = {"port": 19763, "bindings": entries}
    bundle = tmp_path / "bundle"
    for override in (
        {"project": "two"},
        {"root": "."},
        {"codex": "missing"},
        {"write": 1},
        {"token": "extra"},
    ):
        with pytest.raises(ValueError):
            prepare(dict(plan, bindings=[dict(entries[0], **override)]), bundle)
        assert not bundle.exists()
    with pytest.raises(ValueError):
        prepare(plan, tmp_path / "one" / "inside")
    prepare(plan, bundle)
    server = json.loads((bundle / "server.json").read_bytes())
    assert len({e["token"] for e in server["bindings"]}) == 2
    assert len({e["grant"] for e in server["bindings"]}) == 2
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(server["cert"], server["key"])
    for i, item in enumerate(server["bindings"]):
        client = json.loads((bundle / f"client-{i}.json").read_bytes())
        assert client == {
            "port": plan["port"],
            "cert": server["cert"],
            "root": entries[i]["root"],
            "token": item["token"],
            "write": entries[i]["write"],
        }
    if sys.platform != "win32":
        assert (bundle.stat().st_mode & 0o077) == 0
    with pytest.raises(FileExistsError):
        prepare(plan, bundle)
