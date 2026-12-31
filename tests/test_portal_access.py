from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime
from threading import Barrier, Event

import pyotp
import pytest
from fastapi.testclient import TestClient

from second_brain.portal.protection import (
    DAY,
    LOCK,
    Challenge,
    Code,
    Credentials,
    Limited,
    Password,
    Pin,
    Store,
)
from second_brain.portal.reader import Page
from second_brain.portal.server import ATTEMPT, COOKIE, Portal

HOST = "brain.example.test"
BASE = "https://" + HOST
IP = "x-sb-client-ip"
HEADERS = {IP: "192.0.2.1", "origin": BASE, "sec-fetch-site": "same-origin"}
USER = {"login": "example", "password": "a synthetic passphrase", "pin": "135790"}


class Clock:
    now = 1_800_000_000.0

    def __call__(self):
        return self.now


class Source:
    def read(self, section):
        return Page([{"title": section, "summary": "Synthetic record"}], 0, lambda _: nullcontext())


@pytest.fixture
def owner(tmp_path):
    clock = Clock()
    store = Store(tmp_path / "trust.sqlite3", bytes(32), bytes(range(32)), clock)
    store.initialize()
    otp = pyotp.TOTP(pyotp.random_base32())
    codes = store.enroll(
        otp.secret, Credentials(**USER, code=otp.at(clock())), clock() + 600
    )
    clock.now += 30
    return store, clock, otp, codes


def client(app):
    return TestClient(app, base_url=BASE, headers=HEADERS)


def step(browser, state, body):
    return browser.post("/access/step", headers={
        "x-window": state["window"], "x-csrf-token": state["csrf"], "x-flow": state["flow"],
    }, json=body)


def unlock(browser, code="", **data):
    state = browser.get("/access/state").json()
    if state["step"] == "password":
        response = step(browser, state, {"login": data["login"], "password": data["password"]})
        assert response.status_code == 200
        state.update(response.json())
    if state["step"] == "code":
        response = step(browser, state, {"code": code})
        assert response.status_code == 200
        state.update(response.json())
    assert state["step"] == "pin"
    response = step(browser, state, {"pin": USER["pin"]})
    assert response.status_code == 200
    value = response.json()
    return {"x-window": value["window"], "x-csrf-token": value["csrf"]}


def login(store, cookie, data, address, name):
    def advance(challenge, fields):
        return store.advance(cookie, challenge, fields, address, name, expired=lambda: False)

    state = store.challenge(cookie)
    if state.step == "password":
        state = advance(state, Password(login=data.login, password=data.password))
        if state is None:
            return None
    if state.step == "code":
        state = advance(state, Code(code=data.code))
        if state is None:
            return None
    assert isinstance(state, Challenge)
    return advance(state, Pin(pin=data.pin))


def test_first_setup_and_rotation(owner):
    store, clock, otp, codes = owner
    replacement = pyotp.TOTP(pyotp.random_base32())
    new = Credentials(**USER, code=replacement.at(clock()))
    old = Credentials(**USER, code=otp.at(clock()))
    assert len(set(codes)) == 8
    with pytest.raises(ValueError):
        store.enroll(replacement.secret, new, clock(), old)
    with pytest.raises(ValueError):
        store.enroll(replacement.secret, new, clock() + 600, old.model_copy(update={"pin": "000000"}))
    initial = login(store, "", Credentials(**USER, code=codes[0]), "a", "demo")
    assert initial
    _, token = initial
    with store.tx(write=False) as db:
        saved = repr([tuple(row) for table in ("owner", "devices", "recovery")
                      for row in db.execute(f"SELECT * FROM {table}")])
        for value in (token, otp.secret, USER["password"], USER["pin"], *codes):
            assert value not in saved
    store.enroll(replacement.secret, new, clock() + 600, old)
    assert store.mode(token) == "full"
    assert login(store, "", Credentials(**USER, code=codes[1]), "a", "demo") is None


@pytest.mark.parametrize("backup", [False, True])
def test_factor_is_atomic(owner, backup):
    store, clock, otp, codes = owner
    code = codes[0] if backup else otp.at(clock())
    barrier = Barrier(2)

    def attempt():
        state = store.advance(
            "", store.challenge(""), Password(login=USER["login"], password=USER["password"]),
            "a", "demo", expired=lambda: False,
        )
        assert isinstance(state, Challenge)
        barrier.wait()
        return store.advance("", state, Code(code=code), "a", "demo", expired=lambda: False)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sum(isinstance(result, Challenge) and result.step == "pin" for result in results) == 1


def test_priority_and_61_days(owner):
    store, clock, otp, codes = owner
    result = login(store, "", Credentials(**USER, code=codes[0]), "a", "demo")
    assert result
    trust, token = result
    start = clock()
    clock.now = start + 7 * DAY - 1
    assert store.mode(token) == "pin"
    clock.now += 1
    assert store.mode(token) == "code"
    clock.now = start + 30 * DAY - 1
    assert store.mode(token) == "code"
    clock.now += 1
    assert store.mode(token) == "full"
    clock.now = start
    for day in range(1, 62):
        clock.now = start + day * DAY
        if day in (30, 60):
            assert store.mode(token) == "code"
            assert store.authorize(trust, active=True) is None
            result = login(
                store,                 token, Credentials(pin=USER["pin"], code=otp.at(clock())), "a", "demo"
            )
            assert result
            trust, token = result
        else:
            assert store.mode(token) == "pin"
            assert store.authorize(trust, active=True) == []
    assert store.mode(token) == "pin"


def test_five_pin_failures_and_limits(owner):
    store, clock, _, codes = owner
    result = login(store, "", Credentials(**USER, code=codes[0]), "a", "demo")
    assert result
    _, token = result
    for index in range(5):
        assert login(store, token, Credentials(pin="000000"), "a", "demo") is None
        with pytest.raises(Limited) as failure:
            login(store, "", Credentials(**USER, code=codes[1]), "b", "demo")
        assert failure.value.seconds == 2**index
        clock.now += 2**index
    assert store.mode(token) == "full"


def test_scope_and_csrf(owner):
    store, clock, _, codes = owner
    app = Portal(store, Source(), HOST, IP, clock)
    with client(app) as browser:
        assert browser.get("/access/state").json()["mode"] == "full"
        auth = unlock(browser, codes[0], **USER)
        for path in ("/", "/portal.js", "/portal.css", "/access/state", "/read/inbox"):
            response = browser.get(path)
            assert response.headers["cache-control"] == "private, no-store"
            assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
            assert "access-control-allow-origin" not in response.headers
            assert response.status_code == (404 if path == "/read/inbox" else 200)
        for path in ("/session", "/owner/bootstrap", "/api", "/docs", "/openapi.json",
                     "/access/setup", "/access/unlock", "/read/../projects", "/captures", "/telegram", "/dot",
                     "/read/projects?target=private", "/read/inbox/extra", "/read/%69nbox"):
            assert browser.post(path, json={}, headers=auth).status_code in (403, 404)
        for method in ("PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"):
            assert browser.request(method, "/read/inbox", headers=auth).status_code == 404
        for bad in (
            {"host": "sibling.example.test"}, {"origin": "https://sibling.example.test"},
            {"sec-fetch-site": "same-site"}, {"x-csrf-token": "invalid"}, {IP: "unknown"},
            {"authorization": "invalid"}, {"content-type": "text/plain"},
        ):
            response = browser.post("/read/inbox", json={}, headers={**auth, **bad})
            assert response.status_code == 403
            assert not response.content
        assert browser.post("/read/inbox", json={}, headers={"x-csrf-token": auth["x-csrf-token"]}).status_code == 401
        assert browser.post("/read/inbox", json={}, headers=auth).status_code == 200
        assert browser.post("/read/inbox", json={"target": "other"}, headers=auth).status_code == 400
        assert browser.post("/read/inbox", json={"value": "a" * 5000}, headers=auth).status_code == 413
    with TestClient(app, base_url=BASE, headers={IP: "192.0.2.1", "sec-fetch-site": "same-site"}) as other:
        assert other.get("/").status_code == 200
        assert other.get("/access/state").status_code == 403
        assert other.post("/access/step", json={}, headers=auth).status_code == 403


def test_windows_and_restart(owner):
    store, clock, _, codes = owner
    app = Portal(store, Source(), HOST, IP, clock)
    with client(app) as browser:
        first = unlock(browser, codes[0], **USER)
        saved_cookie = browser.cookies[COOKIE]
        second = unlock(browser)
        assert first != second
        assert browser.post("/access/lock", json={}, headers=first).status_code == 200
        assert browser.post("/read/inbox", json={}, headers=first).status_code == 401
        assert browser.post("/read/inbox", json={}, headers=second).status_code == 200
        assert browser.post("/access/sleep", json={}, headers=second).status_code == 200
        assert browser.post("/read/inbox", json={}, headers=second).status_code == 401
        clock.now += LOCK - 1
        assert browser.post("/access/resume", json={}, headers=second).status_code == 200
        assert browser.post("/access/sleep", json={}, headers=second).status_code == 200
        clock.now += LOCK
        assert browser.post("/access/resume", json={}, headers=second).status_code == 401
        third = unlock(browser)
        clock.now += LOCK - 1
        assert browser.post("/access/check", json={}, headers=third).status_code == 200
        clock.now += 1
        assert browser.post("/read/inbox", json={}, headers=third).status_code == 401
    with client(Portal(store, Source(), HOST, IP, clock)) as restarted:
        restarted.cookies.set(COOKIE, saved_cookie)
        assert restarted.get("/access/state").json()["mode"] == "pin"
        assert restarted.post("/read/inbox", json={}, headers=third).status_code == 401
        restarted.cookies.clear()
        assert restarted.get("/access/state").json()["mode"] == "full"


def test_revoke_and_logout(owner):
    store, clock, _, codes = owner
    app = Portal(store, Source(), HOST, IP, clock)
    with client(app) as current, client(app) as other, client(app) as third:
        auth = unlock(current, codes[0], **USER)
        remote = unlock(other, codes[1], **USER)
        unlock(third, codes[2], **USER)
        rows = current.post("/access/devices", headers=auth, json={}).json()["devices"]
        assert len(rows) == 3
        target = other.post("/access/devices", headers=remote, json={}).json()["devices"]
        target_id = next(row["id"] for row in target if row["current"])
        assert current.post("/access/revoke", headers=auth, json={"target": target_id}).status_code == 200
        assert other.get("/access/state").json()["mode"] == "full"
        assert other.post("/read/inbox", headers=remote, json={}).status_code == 401
        assert current.post("/access/revoke", headers=auth, json={"target": "others"}).status_code == 200
        assert third.get("/access/state").json()["mode"] == "full"
        assert current.post("/access/logout", headers=auth, json={}).status_code == 200
        assert COOKIE not in current.cookies


def test_revoke_during_read_and_backend_failure(owner):
    store, clock, _, codes = owner
    started, release = Event(), Event()

    class Slow:
        def read(self, section):
            if section == "projects":
                raise RuntimeError("Private diagnostic")
            started.set()
            assert release.wait(10)
            return Page([{"title": "Private result"}], 0, lambda _: nullcontext())

    app = Portal(store, Slow(), HOST, IP, clock)
    with client(app) as current, client(app) as other:
        auth = unlock(current, codes[0], **USER)
        remote = unlock(other, codes[1], **USER)
        failed = current.post("/read/projects", headers=auth, json={})
        assert failed.status_code == 503 and not failed.content
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(other.post, "/read/inbox", headers=remote, json={})
            assert started.wait(5)
            assert current.post("/access/revoke", headers=auth, json={"target": "others"}).status_code == 200
            release.set()
            assert pending.result().status_code == 401


@pytest.mark.parametrize("loss", ["restart", "expired", "locked"])
def test_logout_without_window(owner, loss):
    store, clock, _, codes = owner
    app = Portal(store, Source(), HOST, IP, clock)
    with client(app) as browser, client(app) as other:
        auth = unlock(browser, codes[0], **USER)
        remote = unlock(other, codes[1], **USER)
        saved_cookie = browser.cookies[COOKIE]
        other_cookie = other.cookies[COOKIE]
        if loss == "locked":
            assert browser.post("/access/lock", json={}, headers=auth).status_code == 200
        if loss == "expired":
            clock.now += LOCK
        if loss == "restart":
            app = Portal(store, Source(), HOST, IP, clock)
    with client(app) as browser:
        browser.cookies.set(COOKIE, saved_cookie, domain=HOST)
        assert browser.post("/read/inbox", json={}, headers=auth).status_code == 401
        assert browser.post("/access/logout", json={}, headers=remote).status_code == 403
        assert browser.post("/access/logout", json={}, headers={**auth, "origin": "null"}).status_code == 403
        assert browser.post("/access/logout", json={"target": "others"}, headers=auth).status_code == 400
        assert store.mode(saved_cookie) == "pin"
        response = browser.post("/access/logout", json={}, headers={"x-csrf-token": auth["x-csrf-token"]})
        assert response.json() == {"loggedOut": True}
        assert "Max-Age=0" in response.headers["set-cookie"]
        assert store.mode(saved_cookie) == "full"
        assert store.mode(other_cookie) == "pin"
        browser.cookies.clear()
        assert browser.get("/access/state").json()["mode"] == "full"


def test_expiry_before_delivery(owner):
    store, clock, _, codes = owner

    class Expired:
        def read(self, section):
            return Page([{"title": "Private result"}], 0, lambda _: nullcontext(), datetime.now(UTC))

    with client(Portal(store, Expired(), HOST, IP, clock)) as browser:
        auth = unlock(browser, codes[0], **USER)
        response = browser.post("/read/inbox", headers=auth, json={})
        assert response.status_code == 503 and not response.content


def test_cancelled_reads_keep_slots_until_workers_finish(owner):
    store, clock, _, codes = owner
    started = Barrier(5)
    finish = Event()

    class Slow:
        def read(self, section):
            started.wait(timeout=8)
            assert finish.wait(8)
            return Page([], 0, lambda _: nullcontext())

    app = Portal(store, Slow(), HOST, IP, clock)
    with client(app) as browser, ThreadPoolExecutor(4) as pool:
        auth = unlock(browser, codes[0], **USER)
        pending = [pool.submit(browser.post, "/read/inbox", headers=auth, json={}) for _ in range(4)]
        try:
            started.wait(timeout=8)
            assert browser.post("/access/lock", headers=auth, json={}).status_code == 200
            assert all(f.result(timeout=3).status_code == 401 for f in pending)
            fresh = unlock(browser)
            assert browser.post("/read/inbox", headers=fresh, json={}).status_code == 503
        finally:
            finish.set()


def password_step(browser, state):
    response = step(browser, state, {"login": USER["login"], "password": USER["password"]})
    assert response.status_code == 200 and "set-cookie" not in response.headers
    assert response.json()["step"] == "code"
    return {**state, **response.json()}


def test_staged_login_and_replay(owner):
    store, clock, otp, _ = owner
    with client(Portal(store, Source(), HOST, IP, clock)) as browser:
        first = browser.get("/access/state").json()
        second = browser.get("/access/state").json()
        assert first["step"] == "password"
        assert step(browser, first, USER).status_code == 400
        assert step(browser, first, {"step": "pin", "pin": USER["pin"]}).status_code == 400
        assert step(browser, first, {"pin": USER["pin"]}).status_code == 400
        assert step(browser, first, {"code": otp.at(clock())}).status_code == 400
        assert step(browser, {**first, "window": second["window"]}, USER).status_code == 403
        assert step(browser, {**first, "csrf": second["csrf"]}, USER).status_code == 403
        assert step(browser, first, {"login": USER["login"], "password": "wrong"}).status_code == 401
        clock.now += 1
        code_step = password_step(browser, first)
        assert step(browser, first, {"pin": USER["pin"]}).status_code == 409
        assert step(browser, code_step, {"pin": USER["pin"]}).status_code == 400
        assert step(browser, code_step, {"code": "bad"}).status_code == 400
        code = otp.at(clock())
        response = step(browser, code_step, {"code": code})
        assert response.status_code == 200 and "set-cookie" not in response.headers
        pin_step = {**code_step, **response.json()}
        assert pin_step["step"] == "pin"
        assert step(browser, code_step, {"code": code}).status_code == 409
        assert step(browser, pin_step, {"code": code, "pin": USER["pin"]}).status_code == 400
        assert COOKIE not in browser.cookies
        assert browser.post("/read/inbox", headers={
            "x-window": pin_step["window"], "x-csrf-token": pin_step["csrf"]
        }, json={}).status_code == 401
        assert step(browser, pin_step, {"pin": "000000"}).status_code == 401
        assert step(browser, pin_step, {"pin": USER["pin"]}).status_code == 429
        clock.now += 90
        response = step(browser, pin_step, {"pin": USER["pin"]})
        assert response.status_code == 200 and COOKIE in browser.cookies
        assert response.json()["window"] != pin_step["window"]
        assert step(browser, pin_step, {"pin": USER["pin"]}).status_code == 403
        assert browser.get("/access/state").json()["step"] == "pin"


@pytest.mark.parametrize("elapsed, expected", [(299, 200), (300, 409)])
def test_flow_deadline(owner, elapsed, expected):
    store, clock, _, codes = owner
    with client(Portal(store, Source(), HOST, IP, clock)) as browser:
        state = password_step(browser, browser.get("/access/state").json())
        state.update(step(browser, state, {"code": codes[0]}).json())
        clock.now += elapsed
        assert step(browser, state, {"pin": USER["pin"]}).status_code == expected
        assert (COOKIE in browser.cookies) == (expected == 200)


def test_revoke_mid_flow_and_consumed_backup(owner):
    store, clock, _, codes = owner
    with client(Portal(store, Source(), HOST, IP, clock)) as browser:
        state = password_step(browser, browser.get("/access/state").json())
        state.update(step(browser, state, {"code": codes[0]}).json())
        store.revoke_all()
        assert step(browser, state, {"pin": USER["pin"]}).status_code == 409
        state = password_step(browser, browser.get("/access/state").json())
        assert step(browser, state, {"code": codes[0]}).status_code == 401
        clock.now += 1
        assert step(browser, state, {"code": codes[1]}).status_code == 200


def test_trusted_step_and_revocation(owner):
    store, clock, _, codes = owner
    with client(Portal(store, Source(), HOST, IP, clock)) as browser:
        unlock(browser, codes[0], **USER)
        clock.now += 7 * DAY
        state = browser.get("/access/state").json()
        assert state["step"] == "code"
        assert step(browser, state, {"pin": USER["pin"]}).status_code == 400
        state.update(step(browser, state, {"code": codes[1]}).json())
        store.logout(browser.cookies[COOKIE])
        assert step(browser, state, {"pin": USER["pin"]}).status_code == 409
        assert browser.get("/access/state").json()["step"] == "password"


def test_flow_capacity_and_expiry(owner):
    store, clock, _, _ = owner
    with client(Portal(store, Source(), HOST, IP, clock)) as browser:
        confirmed = password_step(browser, browser.get("/access/state").json())
        old = browser.get("/access/state").json()
        for _ in range(64):
            assert browser.get("/access/state").status_code == 200
        assert step(browser, old, USER).status_code == 409
        assert step(browser, confirmed, {"pin": USER["pin"]}).status_code == 400
        clock.now += LOCK
        assert step(browser, confirmed, {"pin": USER["pin"]}).status_code == 409
        assert browser.get("/access/state").status_code == 200


def test_concurrent_final_step(owner):
    store, clock, _, codes = owner
    with client(Portal(store, Source(), HOST, IP, clock)) as browser:
        state = password_step(browser, browser.get("/access/state").json())
        state.update(step(browser, state, {"code": codes[0]}).json())
        barrier = Barrier(2)

        def submit(_):
            barrier.wait()
            return step(browser, state, {"pin": USER["pin"]}).status_code

        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(submit, range(2)))
        assert outcomes.count(200) == 1
        assert set(outcomes) <= {200, 403, 409, 429}
        with store.tx(write=False) as db:
            assert db.execute("SELECT count(*) FROM devices").fetchone()[0] == 1


def test_browser_binding_and_parallel_tabs(owner):
    store, clock, _, codes = owner
    app = Portal(store, Source(), HOST, IP, clock)
    with client(app) as browser, client(app) as other:
        response = browser.get("/access/state")
        first = response.json()
        attempt = browser.cookies[ATTEMPT]
        assert COOKIE not in browser.cookies
        for attribute in ("HttpOnly", "Secure", "SameSite=strict", "Path=/", "Max-Age=300"):
            assert attribute in response.headers["set-cookie"]
        assert "Domain" not in response.headers["set-cookie"]
        assert step(other, first, USER).status_code == 403
        other.get("/access/state")
        assert step(other, first, USER).status_code == 403
        second = browser.get("/access/state").json()
        assert browser.cookies[ATTEMPT] == attempt
        first = password_step(browser, first)
        second = password_step(browser, second)
        assert step(browser, first, {"code": codes[0]}).status_code == 200
        assert step(browser, second, {"code": codes[1]}).status_code == 200


def test_attempt_limit_and_no_session(owner):
    store, clock, _, codes = owner
    with client(Portal(store, Source(), HOST, IP, clock)) as browser:
        state = password_step(browser, browser.get("/access/state").json())
        state.update(step(browser, state, {"code": codes[0]}).json())
        for index in range(5):
            result = step(browser, state, {"pin": "000000"})
            assert result.status_code == (409 if index == 4 else 401)
            clock.now += 2**index
        assert step(browser, state, {"pin": USER["pin"]}).status_code == 409
        assert COOKIE not in browser.cookies
        with store.tx(write=False) as db:
            assert db.execute("SELECT count(*) FROM devices").fetchone()[0] == 0
