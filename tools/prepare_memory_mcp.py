"""Provision a fresh, private local bundle from explicit, already enrolled projects."""

import argparse
import ipaddress
import json
import os
import secrets
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from second_brain.agent_memory import canonical


def certificate() -> tuple[bytes, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Local project memory")])
    san = x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(san, critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    return (
        cert.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )


def binding(entry: dict) -> dict:
    if set(entry) != {"root", "db", "state", "codex", "project", "write"}:
        raise ValueError("Expected explicit project, paths and write policy")
    if type(entry["write"]) is not bool:
        raise ValueError("Invalid write policy")
    root = canonical(Path(entry["root"]))
    for name in ("db", "state", "codex"):
        path = Path(entry[name])
        if not path.is_file() or path.resolve(strict=True) != path:
            raise ValueError("Expected an existing canonical file")
    with closing(sqlite3.connect(Path(entry["db"]).as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT account, grant_id FROM scope WHERE root=? AND id=?",
            (str(root), entry["project"]),
        ).fetchone()
    if not row or not all(row):
        raise ValueError("Missing project grant")
    return dict(entry, token=secrets.token_hex(32), account=row[0], grant=row[1])


def prepare(plan: dict, directory: Path) -> None:
    if set(plan) != {"port", "bindings"} or not isinstance(plan["bindings"], list):
        raise ValueError("Expected port and explicit project bindings")
    port = plan["port"]
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("Invalid port")
    entries = [binding(entry) for entry in plan["bindings"]]
    roots = {Path(e["root"]) for e in entries}
    if not entries or len(roots) != len(entries):
        raise ValueError("Provide one binding per project directory")
    canonical(directory.parent)
    if directory.name in {"", ".."} or any(directory.is_relative_to(root) for root in roots):
        raise ValueError("Use a private directory outside project roots")
    directory.mkdir(mode=0o700)
    cert, key = certificate()
    public = directory / "loopback.pem"
    private = directory / "loopback.key"

    def save(path: Path, data: bytes) -> None:
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600),
            "wb",
        ) as f:
            f.write(data)

    save(private, key)
    save(public, cert)
    shared = {"port": port, "cert": str(public)}
    for index, e in enumerate(entries):
        client = dict(shared, root=e["root"], token=e["token"], write=e["write"])
        save(directory / f"client-{index}.json", json.dumps(client).encode())
    server = dict(shared, key=str(private), bindings=entries)
    save(directory / "server.json", json.dumps(server).encode())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        prepare(json.loads(args.plan.read_text(encoding="utf-8-sig")), args.directory)
    except (TypeError, ValueError, OSError, sqlite3.Error, KeyError, RuntimeError):
        parser.error("Check private destination, paths and existing project grants")


if __name__ == "__main__":
    main()
