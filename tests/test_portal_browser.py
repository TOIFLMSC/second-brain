"""Opt-in browser test with a synthetic HTTPS origin and an in-process ASGI app."""

import json
import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pyotp
from fastapi.testclient import TestClient

from second_brain.portal.protection import Credentials, Store
from second_brain.portal.reader import Page
from second_brain.portal.server import Portal

HOST = "owner.example.test"
IP = "x-sb-client-ip"


class Synthetic:
    def read(self, section):
        if section == "decisions":
            return Page([], 0, lambda _: nullcontext())
        return Page([{"title": "Экспорт напоминаний", "summary": "<img src=x>"}], 0, lambda _: nullcontext())


def main():
    folder = Path(sys.argv[1])
    store = Store(folder / "trust.sqlite3", bytes(32), bytes(range(32)))
    store.initialize()
    otp = pyotp.TOTP(pyotp.random_base32())
    login = {"login": "fixture", "password": "synthetic password only", "pin": "135790"}
    codes = store.enroll(
        otp.secret, Credentials(**login, code=otp.now()), store.clock() + 600
    )
    with (
        TestClient(Portal(store, Synthetic(), HOST, IP), base_url="https://" + HOST) as client,
        subprocess.Popen(
            ["node", str(Path(__file__).with_suffix(".cjs"))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={**os.environ, "NODE_PATH": os.environ.get(
                "NODE_PATH", str(Path.cwd() / "web" / "node_modules")
            )},
        ) as process,
    ):
        assert process.stdin and process.stdout
        print(json.dumps({**login, "codes": codes}), file=process.stdin, flush=True)
        for raw in process.stdout:
            request = json.loads(raw)
            headers = request["headers"]
            headers[IP] = "192.0.2.7"
            client.cookies.clear()
            response = client.request(
                request["method"], request["url"], headers=headers, content=request["body"]
            )
            print(json.dumps({
                "status": response.status_code,
                "headers": dict(response.headers),
                "body": response.text,
            }), file=process.stdin, flush=True)
        if process.wait(timeout=5):
            raise SystemExit("Browser verification failed")


if __name__ == "__main__":
    main()
