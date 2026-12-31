"""Synthetic browser proof. This file never runs a server, uses only in-memory test clients."""

import asyncio
import json
import os
import subprocess
import sys
from base64 import b64encode
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from conftest import capture_context as context_fixture
from conftest import database_url as database_fixture
from conftest import decision_context as decision_fixture
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import update
from telethon import types
from test_brief_comparison import comparison_case as comparison_fixture
from test_brief_feedback import post
from test_decisions import new_project, publish, refusal
from test_pilot_analysis import configured
from test_portal_access import HOST, IP, USER, client, unlock
from test_portal_reader import fixture_transaction
from test_reader import FEED
from test_telegram_batch_analysis import result_bytes, scoped_batch
from test_telegram_batches import (
    directory_fixture,
    import_posts,
    pilot_setup,
    private_batch,
    telegram_posts,
    visible_batches,
)
from test_topic_watch import PEER, READER, commit, cursor, notice, page, watch_target

from second_brain.auth import COOKIE, digest
from second_brain.capture_models import Revision
from second_brain.portal.full import FullClient
from second_brain.portal.protection import Store
from second_brain.portal.server import Portal
from second_brain.telegram import research_media as rm
from second_brain.telegram.batch_web import WebBatchRunner
from second_brain.telegram.qr_types import QrStatus
from second_brain.telegram.topic_watch_models import ManualFinding, TopicMessage

__all__ = ["directory_fixture", "pilot_setup", "private_batch", "scoped_batch"]
pytest_plugins = ("test_portal_access", "test_topic_watch")
capture_context = context_fixture
database_url = database_fixture
decision_context = decision_fixture
comparison_case = comparison_fixture
here = Path(__file__).resolve().parent
web = Path(os.environ["PORTAL_CANDIDATE"]) / "src/second_brain/portal/dist" if os.getenv("PORTAL_CANDIDATE") else Path("web/dist")


def mock_reader(monkeypatch, factory, settings, target, entry):
    data = b"0000ftyp" + bytes(range(256))*1600
    doc = types.Document(20, 11, b"ref", entry.occurred_at, "video/mp4", len(data), 3, [])
    msg = types.Message(12, types.PeerChannel(PEER), entry.occurred_at, entry.body,
                        media=types.MessageMediaDocument(document=doc))
    channel = types.Channel(PEER, "Test", types.ChatPhoto(6, 3), entry.occurred_at, megagroup=True, forum=True)

    async def address(selected):
        assert selected == target.scope
        return types.InputChannel(PEER, 77)

    async def call(request):
        assert [item.id for item in request.id] == [12]
        return types.messages.Messages(messages=[msg], topics=[], chats=[channel], users=[])

    async def download(location, expected, dc, kind, allowed, *, offset, file_size, bounded_avatar):
        assert await allowed()
        if bounded_avatar:
            return b"\xff\xd8\xffimage"
        assert offset % rm.CHUNK_SIZE == 0
        return data[offset:offset+expected]

    catalog = SimpleNamespace(private_address=address, call=call)
    media = SimpleNamespace(directory=SimpleNamespace(account_id=READER), download_media=download)

    def post(url, *, json, **kwargs):
        try:
            r = asyncio.run(rm.serve(factory, settings, rm.AttachmentRequest.model_validate(json), catalog, media))
            return httpx.Response(r.status_code, headers=dict(r.headers), content=r.body)
        except HTTPException as exc:
            return httpx.Response(exc.status_code)

    monkeypatch.setattr(rm.Bridge, "from_env", lambda: rm.Bridge(8757, "test"))
    monkeypatch.setattr(rm.httpx, "post", post)
    return data

def test_original_client(watch_context, owner, comparison_case, monkeypatch):
    _, _, _, comparison, pair, _ = comparison_case
    assert pair["state"] == "ready"
    local, headers, factory, source, settings = watch_context
    pid = local.post(
        "/projects", headers=headers, json={"name": "Search", "question": "Speed?"}
    ).json()["id"]
    local.post(f"/projects/{pid}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source)
    entry = notice(12, body="Synthetic evidence")
    commit(factory, settings, target, None, page(entry))
    commit(factory, settings, target, cursor(factory, target), page())
    result = {
        "project_id": pid,
        "project_revision": 1,
        "project": "Search",
        "title": "Synthetic research",
        "benefit": "Lower cost",
        "check": "Time test",
        "uncertainty": "",
        "citations": [],
    }
    with factory.begin() as db:
        db.add(
            ManualFinding(
                workspace_id=target.workspace_id,
                source_id=source,
                anchor_id=12,
                body={
                    "message_ids": [12],
                    "conclusion": "Synthetic conclusion",
                    "results": [result],
                },
            )
        )
    family = local.get("/research").json()["detail"]["id"]
    data = mock_reader(monkeypatch, factory, settings, target, entry)
    media = f"/research/{family}/media?source={source}"
    manifest = local.get(media).json()
    video = manifest["items"][0]["asset"]
    store, clock, otp, _ = owner
    app = Portal(store, None, HOST, IP, clock, full=FullClient(local.app, web))
    with client(app) as protected:
        assert protected.get("/session").status_code == 404
        assert protected.get("/research").status_code == 404
        assert protected.post("/workspace", json={"method":"GET", "path":comparison}).status_code == 403
    run_browser(app, local, headers, clock, otp, {
        "family":family, "day":pair["day"], "project":pid, "media":media+"&asset="+video,
    })
    receipt = local.get(comparison).json()["receipt"]
    assert receipt["choice"] == "skipped" and receipt["project_arm"] is None
    recorded = local.get("/research?id=" + family).json()["detail"]
    assert recorded["state"] == "declined" and recorded["version"] == 1
    assert recorded["decisions"][0]["reason"] == "Synthetic decision"
    verify_closed(app, local, headers, clock, otp, manifest, data, media, family, video, source, entry)


def verify_closed(app, local, headers, clock, otp, manifest, data, media, family, video, source, entry):
    with client(app) as protected:
        clock.now += 30
        auth = unlock(protected, otp.at(clock()), **USER)
        def call(path, **options):
            return protected.post("/workspace", headers=auth, json={"method":"GET","path":path,**options})
        assert call(media).json()["items"] == manifest["items"]
        path = media + "&asset=" + video
        response = call(path, byte_range="bytes=131073-133337")
        assert response.status_code == 206 and response.content == data[131073:133338]
        assert call(media + "&asset=" + "0"*32).status_code == 404
        assert protected.get(path).status_code == 403
        assert call("/research?q=Synthetic").json()["total"] == 1
        assert call("/research?q=missing").json()["total"] == 0
        for blocked in ("/session/login","/owner","/read/inbox","/dot", "/sources/catalog",
                        "/catalog/research-media","/telegram-topic-watch","/api/ideas/../projects","/research?q=a&q=b"):
            assert call(blocked).status_code == 403
        assert call("/research").json()["detail"]["id"] == family
        assert call("/research?id=" + family).json()["detail"]["events"][0]["source_entries"][0]["body"] == entry.body
        assert call("/research/"+family+"/decision",method="POST",body={}).status_code == 403
        assert call("/session").json()["csrf_token"] == auth["x-csrf-token"]
        assert call("/research").status_code == 200
        window_session = next(iter(app.windows.values())).api_token
        with local.app.state.session_factory() as db:
            assert db.info == {}
        assert local.get("/session",headers={"Cookie":COOKIE+"="+window_session}).status_code == 401
        assert call(path).status_code==200
        assert local.post(f"/sources/{source}/revoke",headers=headers).status_code==200
        assert call(path).status_code==401
        assert call("/research").status_code==401
        assert not app.windows


def run_browser(app, local, headers, clock, otp, fixture):
    origin = "https://" + HOST
    with (
        client(app) as remote,
        subprocess.Popen(
            ["node", str(here / "full_client.cjs")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding="utf8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={
                **os.environ, "NODE_PATH": str(Path.cwd() / "web/node_modules"),
                "PORTAL_MEDIA_WORKER": str(Path(sys.modules[FullClient.__module__].__file__).parent / "web/media-worker.js"),
            },
        ) as process,
    ):

        def reply(data):
            print(json.dumps(data), file=process.stdin, flush=True)

        assets = [Path(name).name for name in app.full.assets if name.startswith("/assets/")]
        reply({**USER, "code": otp.at(clock()), **fixture, "assets": assets,
               "codes": [otp.at(clock()+30*i) for i in range(1, 6)]})
        for line in process.stdout:
            req = json.loads(line)
            url = urlsplit(req["url"])
            assert url.hostname == "127.0.0.1"
            path = url.path
            h = req["headers"]
            h["host"] = HOST
            if "origin" in h:
                h["origin"] = origin
            h[IP] = "192.0.2.7"
            remote.cookies.clear()
            if req["local"]:
                if path == "/" or path.startswith("/assets/"):
                    file = web / ("index.html" if path == "/" else path[1:])
                    kind = "text/html" if path == "/" else "text/javascript" if path.endswith(".js") else "text/css"
                    reply({"status":200,"contentType":kind,"body":file.read_text("utf8")})
                else:
                    response = local.request(req["method"], path.removeprefix("/api") + ("?" + url.query if url.query else ""),
                                             headers=headers, json=json.loads(req["body"]) if req["body"] else None)
                    access = response.headers.get("X-Second-Brain-Access-Until")
                    reply({"status":response.status_code,"body":b64encode(response.content).decode("ascii"),
                           "binary":True,"contentType":response.headers.get("content-type", "application/json"),
                           "headers":{"X-Second-Brain-Access-Until":access} if access else {}})
                continue
            if path == "/workspace":
                op = json.loads(req["body"])
                if op.get("code"):
                    clock.now += 30
                print(op["method"],op["path"].split("?")[0])
            response = remote.request(req["method"], path, headers=h, content=req["body"])
            result = {
                "status": response.status_code,
                "headers": dict(response.headers),
                "body": b64encode(response.content).decode("ascii"),
                "binary": True,
            }
            if response.status_code >= 400:
                print("Rejected",path,response.status_code)
            reply(result)
        assert process.wait(timeout=5) == 0
def test_local_boundary(decision_context, owner):
    local, headers, _engine, _ = decision_context
    idea = publish(decision_context, new_project(decision_context))
    decision = local.post("/decisions", headers=headers, json=refusal(idea)).json()
    store, clock, otp, _ = owner
    app = Portal(store,None,HOST,IP,clock,full=FullClient(local.app, web))
    with client(app) as remote:
        auth = unlock(remote,otp.at(clock()),**USER)
        def read(path):
            return remote.post("/workspace",headers=auth,json={"path":path,"method":"GET"})
        paths = ["/api/ideas/"+idea["idea_id"],"/evidence/"+idea["source_id"]+"/"+idea["revision_id"],
                 "/decisions/"+decision["id"]]
        for path in paths:
            assert read(path).status_code == 200
        assert read("/decisions?q=").json()[0]["id"] == decision["id"]
        with fixture_transaction(decision_context) as db:
            db.execute(update(Revision).values(local_only=True))
        assert read("/inbox").json() == local.get("/inbox").json()
        assert read("/decisions").json() == local.get("/decisions").json()
        assert read("/decisions?q=").json() == local.get("/decisions?q=").json()
        for path in paths:
            assert read(path).json() == local.get(path.removeprefix("/api")).json()
        clock.now += 30
        result = remote.post("/workspace",headers=auth,json={"method":"POST","path":"/decisions",
            "body":refusal(idea),"code":otp.at(clock())})
        assert result.status_code == 200 and result.json() == decision
        assert local.get("/decisions/"+decision["id"]).status_code == 200


def test_switch_and_rollback(capture_context, tmp_path):
    local, _, _, _ = capture_context
    docs = here.parents[1] / "docs/design"
    old = Path(os.environ.get("PORTAL_PREVIOUS_SOURCE", docs / "toinex-access/steps/sources/194cd2fe5e2a1216/src"))
    script = Path(os.environ.get("PORTAL_PREVIOUS_SCRIPT", docs / "web-return/acceptance/rollback.py"))
    if not old.is_dir() and not script.is_file() and not (
        os.getenv("PORTAL_PREVIOUS_SOURCE") or os.getenv("PORTAL_PREVIOUS_SCRIPT")
    ):
        # A clean checkout has the legacy read-only portal, but no private release archive.
        old = here.parent / "src"
        script = here / "portal_rollback.py"

    def previous(stage, state):
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(script), str(old), stage, str(tmp_path)],
            input=json.dumps(state), encoding="utf8", capture_output=True, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=30,
        )
        assert result.returncode == 0
        return json.loads(result.stdout)

    before = previous("old", {})
    store = Store(tmp_path/"trust.sqlite3", bytes(32), bytes(range(32)), lambda: 1800000030.0)
    host = "return.example.test"
    app = Portal(store, None, host, IP, store.clock, full=FullClient(local.app, web))
    with TestClient(app, base_url="https://"+host, headers={IP:"192.0.2.2","origin":"https://"+host}) as browser:
        browser.cookies.set("__Host-sb-web", before["cookie"], domain=host, path="/")
        assert browser.post("/workspace", json={"method":"GET","path":"/projects"},
                            headers=before["auth"]).status_code == 401
        auth = unlock(browser)
        assert browser.post("/workspace", json={"method":"GET","path":"/projects"}, headers=auth).status_code == 200
        state = {"cookie":browser.cookies.get("__Host-sb-web"), "auth":auth}
    assert previous("rollback", state) == {"status":"ok"}


def test_new_research(watch_context,owner,capture_context):
    local, headers, factory, source, settings = watch_context
    pid=local.post("/projects",headers=headers,json={"name":"Scope","question":"Test?"}).json()["id"]
    local.post(f"/projects/{pid}/confirm",headers=headers).raise_for_status()
    with factory() as db:
        target=watch_target(db,settings,source)
    entries = [notice(n, body=f"Fixture material {n}") for n in range(16,11,-1)]
    thread = str(uuid4())
    commit(factory, settings,target,None,page(*entries))
    commit(factory, settings,target,cursor(factory,target),page())
    with factory.begin() as db:
        for n in range(12,16):
            result={"project_id":pid,"project_revision":1,"project":"Scope","title":f"Note {n}",
                    "benefit":"Synthetic","check":"Check","uncertainty":"","citations":[]}
            body={"message_ids":[n],"conclusion":"Synthetic","results":[result],
                  "profiles":{"selection":"test"},"research_threads":{pid:"private-thread"}}
            if n==14:
                body["local_only"]=True
                body["research_threads"][pid]=thread
            if n==15:
                result["citations"]=[{"message_id":16,"quote":"Fixture material 16"}]
            db.add(ManualFinding(workspace_id=target.workspace_id,source_id=source,anchor_id=n,body=body))
    families={item["title"]:item["id"] for item in local.get("/research").json()["items"]}
    store,clock,otp,_=owner
    app=Portal(store,None,HOST,IP,clock,full=FullClient(local.app, web))
    with client(app) as browser:
        auth=unlock(browser,otp.at(clock()),**USER)
        def read(path):
            return browser.post("/workspace",headers=auth,json={"method":"GET","path":path})
        board=read("/research?kanban=1").json()
        assert {item["title"] for item in board["items"]}=={"Note 12","Note 13","Note 14"}
        assert board["counts"]=={pid:3}
        assert read("/research?q=Note").json()["total"]==3
        assert read("/research?q=16").json()["total"]==0
        assert "private-thread" not in read("/research?id="+families["Note 12"]).text
        assert read("/research?id="+families["Note 14"]).json()["detail"]["events"][0]["thread"]==thread
        assert read("/research?id="+families["Note 15"]).status_code==404
        clock.now+=30
        denied=browser.post("/workspace",headers=auth,json={"method":"POST","path":"/research/"+families["Note 13"]+"/decision",
            "body":{"source":str(source),"anchor":13,"edition":0,"version":0,"state":"declined","reason":"Owner test"},
            "code":otp.at(clock())})
        assert denied.status_code==200
        assert local.get("/research?id="+families["Note 13"]).json()["detail"]["version"]==1
        with factory.begin() as db:
            body=db.get(ManualFinding,(target.workspace_id,source,12)).body
            added={**body,"message_ids":[16],"results":[{**body["results"][0],"title":"New material"}]}
            db.add(ManualFinding(workspace_id=target.workspace_id,source_id=source,anchor_id=16,body=added))
        assert read("/research?q=New").json()["total"]==1
        assert read("/research?kanban=1").json()["counts"]=={pid:3}
        with factory() as db:
            message=db.get(TopicMessage,(target.workspace_id,source,16))
            marked={**message.body,"local_only":True}
        with fixture_transaction(capture_context) as db:
            db.execute(update(TopicMessage).where(TopicMessage.workspace_id==target.workspace_id,
                       TopicMessage.source_id==source,TopicMessage.message_id==16).values(body=marked))
        assert read("/research?q=New").json()["total"]==1
        assert read("/research?kanban=1").json()["counts"]=={pid:3}
        clock.now+=30
        revoked=browser.post("/workspace",headers=auth,json={"method":"POST","path":f"/sources/{source}/revoke",
                                                               "code":otp.at(clock())})
        assert revoked.status_code==200 and revoked.json()["epoch"]>0
        assert read("/research").status_code==401


def test_writes_and_replay(decision_context, owner):
    local, _, _, _ = decision_context
    _, idea = post(decision_context, FEED, "Synthetic feedback")
    store, clock, otp, _ = owner
    app = Portal(store, None, HOST, IP, clock, full=FullClient(local.app, web))
    with client(app) as browser:
        auth = unlock(browser, otp.at(clock()), **USER)

        def write(path, body, method="POST", *, reuse=False, preview=False):
            if not reuse and not preview:
                clock.now += 30
            return browser.post("/workspace", headers=auth,
                                json={"method":method, "path":path, "body":body, "code":"" if preview else otp.at(clock())})

        draft = {"name":"Fixture project", "question":"First?"}
        created = write("/projects", draft)
        assert created.status_code == 201
        pid = created.json()["id"]
        assert write("/projects", draft, reuse=True).status_code == 403
        assert write("/projects/"+pid, {**draft,"question":"Second?"},"PUT").status_code == 200
        assert write("/projects/"+pid+"/confirm", None).status_code == 201
        assert write("/projects/"+pid+"/archive", None).status_code == 200
        assert write("/projects/"+pid+"/restore", None).status_code == 200
        assert [p["question"] for p in local.get("/projects").json() if p["id"]==pid] == ["Second?"]
        feedback = {"idea_id":idea["idea_id"], "version":idea["version"], "action":"not_project"}
        preview = write("/brief/feedback/preview", feedback, preview=True)
        assert preview.status_code == 200
        command = {"id":str(uuid4()), "draft":feedback, "fingerprint":preview.json()["fingerprint"]}
        receipt = write("/brief/feedback", command)
        assert receipt.status_code == 201
        assert local.get("/brief/feedback").json()[0]["id"] == receipt.json()["id"]
        undo = {"id":str(uuid4()),"receipt_id":receipt.json()["id"]}
        assert write("/brief/feedback/undo", undo).status_code == 201
        assert local.get("/brief/feedback/"+undo["id"]).status_code == 200
        assert browser.post("/access/lock", headers=auth, json={}).status_code == 200
        assert write("/projects", draft).status_code == 401


def test_telegram_owner_routes(capture_context, owner, monkeypatch):
    local, _, _, _ = capture_context
    store, clock, otp, _ = owner
    attempt = uuid4()
    actions = []

    class TelegramFixture:
        def qr_request(self, action, payload):
            assert payload["session_digest"] == digest(next(iter(app.windows.values())).api_token)
            assert "password" not in payload
            actions.append(action)
            return QrStatus(attempt_id=attempt, state="cancelled" if action=="cancel" else "starting", reader="missing")

    monkeypatch.setattr(local.app.state, "source_directory", TelegramFixture())
    app = Portal(store,None,HOST,IP,clock, full=FullClient(local.app,web))
    with client(app) as browser:
        auth = unlock(browser,otp.at(clock()),**USER)
        def request(method, path):
            clock.now += 30
            payload={"method":method,"path":path}
            if method!="GET":
                payload["code"]=otp.at(clock())
            return browser.post("/workspace",headers=auth,json=payload)

        path="/owner/telegram/qr-login"
        assert request("POST",path).status_code==200
        assert request("GET",f"{path}/{attempt}").status_code==200
        assert request("DELETE",f"{path}/{attempt}").status_code==200
        assert actions==["start","status","cancel"]
        assert request("GET","/owner/telegram/connection").status_code==200
        catalog = browser.post("/workspace", headers=auth, json={"method":"POST","path":"/sources/catalog","body":{}})
        assert catalog.status_code==503 and catalog.json()["detail"]["code"]=="telegram_session_unavailable"
        assert request("GET","/telegram-batches").json()==[]
        assert request("POST","/catalog/research-media").status_code==403


@pytest.mark.parametrize("private_batch", ["grouping"], indirect=True)
def test_batch_browser(private_batch, owner, monkeypatch):
    local, headers, engine, config, approval, at = private_batch
    source = f"/telegram-batches/{approval.selection.source_id}"
    import_posts(engine, config, approval, telegram_posts(approval, at))
    batch = visible_batches(local, headers, source)[(101,102,106,108)]
    detail = f"{source}/{batch['batch_id']}"
    store, clock, otp, _ = owner
    app = Portal(store, None, HOST, IP, clock, full=FullClient(local.app, web))
    with client(app) as browser:
        assert browser.get(detail).status_code == 404
        auth = unlock(browser,otp.at(clock()),**USER)
        def get(path):
            return browser.post("/workspace", headers=auth, json={"path":path,"method":"GET"})
        for path in ("/telegram-batches", detail, detail+"/history", detail+"/analysis/status?version=1"):
            response = get(path)
            assert response.status_code == 200 and response.json() == local.get(path).json()
            assert "x-second-brain-access-until" in response.headers
        assert browser.post("/workspace",headers=auth,json={"method":"POST","path":source+"/operations","body":{}}).status_code==403
        original = app.full.authorized
        cutoff = datetime.fromisoformat(get(detail).headers["x-second-brain-access-until"]) + timedelta(seconds=1)
        assert cutoff < datetime.max.replace(tzinfo=UTC)
        calls = 0
        def after_expiry(window):
            nonlocal calls
            calls += 1
            if calls == 2:
                class Late(datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return cutoff
                patch.setattr("second_brain.portal.full.datetime", Late)
            return original(window)
        with monkeypatch.context() as patch:
            patch.setattr(app.full, "authorized", after_expiry)
            expired = get(detail)
            assert expired.status_code==401 and not expired.content
        assert browser.post("/access/lock",headers=auth,json={}).status_code==200
        assert get(detail).status_code==401


    clock.now+=30
    run_browser(app,local,headers,clock,otp,{"batch":batch["batch_id"],"source":str(approval.selection.source_id)})
    after=visible_batches(local,headers,source)
    assert set(after)=={(101,), (102,106,108), (103,104), (105,)}
    assert after[(101,)]["version"]==batch["version"]+1
    assert local.get(detail+"?version=1").json()["current"] is False
    with client(app) as browser:
        clock.now+=30
        auth=unlock(browser,otp.at(clock()),**USER)
        assert get(detail).json()==local.get(detail).json()
        assert local.post("/sources/"+str(approval.selection.source_id)+"/revoke",headers=headers).status_code==200
        assert get(detail).status_code==401



@pytest.mark.parametrize("private_batch", ["web"], indirect=True)
def test_batch_analysis_and_handoff(scoped_batch, owner):
    local, headers, pilot, _, source, batch = scoped_batch
    store, clock, otp, _ = owner
    app = Portal(store, None, HOST, IP, clock, full=FullClient(local.app, web))
    calls = []

    def respond(request):
        calls.append(1)
        return httpx.Response(200, content=result_bytes(pilot.approval))

    @contextmanager
    def prepare(workspace, source_id):
        assert (workspace, source_id) == (pilot.approval.selection.workspace_id, pilot.approval.selection.source_id)
        yield configured(pilot, respond), lambda: None

    local.app.state.batch_runner = WebBatchRunner(prepare)
    with client(app) as browser:
        auth = unlock(browser, otp.at(clock()), **USER)
        base = f"{source}/{batch['batch_id']}"
        version = batch["version"]
        command = {"method":"POST","path":base+"/analysis","body":{"version":version}}
        assert browser.post("/workspace",headers=auth,json=command).status_code==403
        assert not calls
        clock.now += 30
        result = browser.post("/workspace",headers=auth,json={**command,"code":otp.at(clock())})
        assert result.json()=={"state":"ready"} and len(calls)==1
        for path in (f"{base}/analysis/status?version={version}", f"{base}/analysis?version={version}"):
            result = browser.post("/workspace",headers=auth,json={"method":"GET","path":path})
            assert result.json()==local.get(path).json()
        saved = result.json()
        draft = {"version":version, "mode":"draft", "result_id":saved["id"],
                 "snapshot_id":f"{saved['project_id']}:{saved['project_revision']}"}
        prepared = browser.post("/workspace",headers=auth,json={"method":"POST","path":base+"/handoff","body":draft})
        assert prepared.status_code==200
        assert prepared.json()==local.post(base+"/handoff",headers=headers,json=draft).json()
        assert len(calls)==1
