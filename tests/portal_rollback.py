"""Run in an isolated Python process using the legacy read-only portal."""

import json
import sys
from contextlib import nullcontext
from pathlib import Path

import pyotp
from fastapi.testclient import TestClient

sys.path.insert(0, sys.argv[1])

from second_brain.portal.protection import Credentials, Store
from second_brain.portal.reader import Page
from second_brain.portal.server import Portal

stage, directory = sys.argv[2], Path(sys.argv[3])
host = "return.example.test"
clock = lambda: 1800000000.0 + {"old": 0, "candidate": 30, "rollback": 60}[stage]
store = Store(directory / "trust.sqlite3", bytes(32), bytes(range(32)), clock)
user = {"login": "fixture", "password": "synthetic browser password", "pin": "135790"}
if stage == "old":
    store.initialize()
    otp = pyotp.TOTP(pyotp.random_base32())
    codes = store.enroll(otp.secret, Credentials(**user, code=otp.at(clock())), clock() + 600)
    previous = {"code": codes[0], "extra": codes[1]}
else:
    previous = json.load(sys.stdin)


class Source:
    def read(self, section):
        return Page([{"title": "Synthetic project"}], 0, lambda _: nullcontext())


options = {"assets": Path(sys.argv[1]) / "second_brain/portal/web"} if stage == "candidate" else {}
app = Portal(store, Source(), host, "x-sb-client-ip", clock, **options)
origin = "https://" + host
with TestClient(
    app, base_url=origin, headers={"origin": origin, "x-sb-client-ip": "192.0.2.2"}
) as browser:
    if stage != "old":
        browser.cookies.set("__Host-sb-web", previous["cookie"], domain=host, path="/")
        assert browser.post("/read/projects", json={}, headers=previous["auth"]).status_code == 401
    state = browser.get("/access/state").json()
    assert state["step"] == ("password" if stage == "old" else "pin")

    def step(body):
        response = browser.post(
            "/access/step",
            json=body,
            headers={
                "x-flow": state["flow"],
                "x-window": state["window"],
                "x-csrf-token": state["csrf"],
            },
        )
        assert response.status_code == 200
        state.update(response.json())

    if stage == "old":
        step({"login": user["login"], "password": user["password"]})
        step({"code": previous["code"]})
    step({"pin": user["pin"]})
    assert bool(state.get("workspace")) == (stage == "candidate")
    auth = {"x-window": state["window"], "x-csrf-token": state["csrf"]}
    assert browser.post("/read/projects", headers=auth, json={}).status_code == 200
    assert browser.get("/workspace.js").status_code == (200 if stage == "candidate" else 404)
    with store.tx(write=False) as db:
        assert db.execute("SELECT count(*) FROM devices").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM recovery").fetchone()[0] == 7
    if stage == "rollback":
        assert browser.post("/access/logout", headers=auth, json={}).status_code == 200
        assert browser.get("/access/state").json()["step"] == "password"
        print(json.dumps({"status": "ok"}))
    else:
        print(json.dumps({"auth": auth, "cookie": browser.cookies.get("__Host-sb-web")}))
