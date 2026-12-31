"""Independent trust database. Each attempt consumes its factors in one transaction."""

import base64
import hashlib
import hmac
import math
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from cryptography.fernet import Fernet
from pydantic import BaseModel, ConfigDict, Field

DAY = 86400
TRUST = 30 * DAY
LOCK = 300
Mode = Literal["full", "code", "pin"]
Step = Literal["password", "code", "pin"]
HASH = PasswordHasher(time_cost=3, memory_cost=32768, parallelism=1)

SCHEMA = """
CREATE TABLE owner (
    id INTEGER PRIMARY KEY CHECK (id=1), login TEXT NOT NULL, password TEXT NOT NULL,
    pin TEXT NOT NULL, secret BLOB NOT NULL, counter INTEGER NOT NULL
);
CREATE TABLE recovery (digest TEXT PRIMARY KEY);
CREATE TABLE devices (
    id TEXT PRIMARY KEY, token TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
    used REAL NOT NULL, verified REAL NOT NULL, failures INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE limits (bucket TEXT PRIMARY KEY, failures INTEGER NOT NULL, until REAL NOT NULL);
"""


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    login: str = Field(default="", max_length=96)
    password: str = Field(default="", max_length=512)
    code: str = Field(default="", max_length=32)
    pin: str = Field(max_length=6)


class Password(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    login: str = Field(min_length=1, max_length=96)
    password: str = Field(min_length=1, max_length=512)


class Code(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code: str = Field(pattern=r"^(?:[0-9]{6}|[0-9a-f]{24})$")


class Pin(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    pin: str = Field(pattern=r"^[0-9]{6}$")


@dataclass(frozen=True)
class Challenge:
    mode: Mode
    step: Step
    owner_digest: str
    generation: int
    device: str | None
    verified: float | None
    factor_at: float | None = None


class Stale(Exception):
    pass


class Limited(Exception):
    def __init__(self, seconds: int):
        self.seconds = seconds


@dataclass(frozen=True)
class Trust:
    device: str
    token_digest: str
    verified: float


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def required(device: sqlite3.Row | None, now: float) -> Mode:
    if device is None or now < device["used"] or now - device["used"] >= TRUST:
        return "full"
    if now - device["used"] >= 7 * DAY or now - device["verified"] >= TRUST:
        return "code"
    return "pin"


def matches(encoded: str, value: str | bytes) -> bool:
    try:
        return HASH.verify(encoded, value)
    except VerifyMismatchError:
        return False


def counter(secret: str, code: str, now: float) -> int:
    if re.fullmatch("[0-9]{6}", code):
        try:
            return pyotp.TOTP(secret).verify_and_get_timecode(code, for_time=now, valid_window=1)
        except pyotp.exceptions.OTPVerificationError:
            pass
    return -1


class Store:
    def __init__(
        self, path: Path, key: bytes, pepper: bytes, clock: Callable[[], float] = time.time
    ):
        if len(key) != 32 or len(pepper) != 32 or hmac.compare_digest(key, pepper):
            raise ValueError("Two independent 32-byte keys required")
        self.seal = Fernet(base64.urlsafe_b64encode(key))
        self.pepper = pepper
        self.path = path.resolve()
        self.clock = clock

    def initialize(self) -> None:
        # Exclusive creation is reserved for local enrollment.
        with self.path.open("xb"):
            pass
        with self.tx() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def tx(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        uri = self.path.as_uri() + ("?mode=rw" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def pin(self, value: str) -> bytes:
        return hmac.digest(self.pepper, b"pin:" + value.encode(), "sha256")

    def csrf(self, token: str, nonce: str) -> str:
        data = f"csrf:{token}:{nonce}".encode()
        return nonce + "." + hmac.digest(self.pepper, data, "sha256").hex()

    def configured(self) -> bool:
        with self.tx(write=False) as db:
            row = db.execute("SELECT secret FROM owner").fetchone()
            if row is None:
                return False
            self.seal.decrypt(row["secret"])
            return True

    def _factor(self, db: sqlite3.Connection, owner: sqlite3.Row, code: str, now: float) -> bool:
        code = code.strip()
        if re.fullmatch("[0-9a-f]{24}", code):
            return bool(db.execute("DELETE FROM recovery WHERE digest=?", (digest(code),)).rowcount)
        count = counter(self.seal.decrypt(owner["secret"]).decode(), code, now)
        return bool(
            db.execute("UPDATE owner SET counter=? WHERE counter<?", (count, count)).rowcount
        )

    def enroll(
        self, secret: str, data: Credentials, expires: float, old: Credentials | None = None
    ) -> list[str]:
        login = data.login.strip()
        if not login or len(data.password) < 14 or not re.fullmatch("[0-9]{6}", data.pin):
            raise ValueError("Invalid enrollment")
        with self.tx() as db:
            now = self.clock()
            count = counter(secret, data.code, now)
            if now >= expires or count < 0:
                raise ValueError("Invalid enrollment")
            previous = db.execute("SELECT * FROM owner").fetchone()
            if previous and not (
                old
                and hmac.compare_digest(previous["login"].encode(), old.login.strip().encode())
                and matches(previous["password"], old.password)
                and matches(previous["pin"], self.pin(old.pin))
                and self._factor(db, previous, old.code, now)
            ):
                raise ValueError("Invalid enrollment")
            codes = [secrets.token_hex(12) for _ in range(8)]
            db.execute("DELETE FROM devices")
            db.execute("DELETE FROM recovery")
            db.execute("DELETE FROM limits")
            db.execute(
                "INSERT OR REPLACE INTO owner VALUES (1,?,?,?,?,?)",
                (
                    login, HASH.hash(data.password), HASH.hash(self.pin(data.pin)),
                    self.seal.encrypt(secret.encode()), count,
                ),
            )
            db.executemany("INSERT INTO recovery VALUES (?)", [(digest(c),) for c in codes])
            if self.clock() >= expires:
                raise ValueError("Enrollment expired")
            return codes

    def _device(self, db: sqlite3.Connection, token: str) -> sqlite3.Row | None:
        return db.execute("SELECT * FROM devices WHERE token=?", (digest(token),)).fetchone()

    def mode(self, token: str) -> Mode:
        with self.tx(write=False) as db:
            return required(self._device(db, token), self.clock())

    def _penalty(self, db: sqlite3.Connection, buckets: list[str], now: float) -> None:
        db.execute("DELETE FROM limits WHERE until<?", (now - 3600,))
        db.executemany(
            """INSERT INTO limits VALUES (?,1,?)
            ON CONFLICT(bucket) DO UPDATE SET failures=failures+1,
            until=?+min(300,1<<min(failures,9))""",
            [(bucket, now + 1, now) for bucket in buckets],
        )

    def _challenge(self, db: sqlite3.Connection, token: str, now: float) -> Challenge:
        device = self._device(db, token)
        mode = required(device, now)
        owner = db.execute("SELECT password FROM owner").fetchone()
        return Challenge(
            mode, "password" if mode == "full" else mode,
            digest(owner["password"]) if owner else "",
            db.execute("PRAGMA user_version").fetchone()[0],
            device["id"] if device else None, device["verified"] if device else None,
        )

    def challenge(self, token: str) -> Challenge:
        with self.tx(write=False) as db:
            return self._challenge(db, token, self.clock())

    def advance(
        self, token: str, challenge: Challenge, data: Password | Code | Pin,
        address: str, name: str, *, expired: Callable[[], bool],
    ) -> Challenge | tuple[Trust, str] | None:
        with self.tx() as db:
            now = self.clock()
            current = self._challenge(db, token, now)
            if (
                current.mode != challenge.mode or current.device != challenge.device
                or current.verified != challenge.verified
                or current.generation != challenge.generation
                or current.owner_digest != challenge.owner_digest
            ):
                raise Stale
            owner = db.execute("SELECT * FROM owner").fetchone()
            buckets = ["owner", "source:" + digest(address)]
            if current.device:
                buckets.append("device:" + current.device)
            for bucket in buckets:
                limit = db.execute("SELECT until FROM limits WHERE bucket=?", (bucket,)).fetchone()
                if limit and limit["until"] > now:
                    raise Limited(math.ceil(limit["until"] - now))
            if challenge.step == "password" and isinstance(data, Password):
                valid = bool(owner and matches(owner["password"], data.password)
                             and hmac.compare_digest(owner["login"].encode(),
                                                     data.login.strip().encode()))
            elif challenge.step == "code" and isinstance(data, Code):
                valid = bool(owner and self._factor(db, owner, data.code, now))
            elif challenge.step == "pin" and isinstance(data, Pin):
                valid = bool(owner and matches(owner["pin"], self.pin(data.pin)))
            else:
                raise Stale
            if expired() or required(self._device(db, token), self.clock()) != current.mode:
                raise Stale
            if not valid:
                self._penalty(db, buckets, now)
                if current.device and isinstance(data, Pin):
                    db.execute("UPDATE devices SET failures=failures+1 WHERE id=?", (current.device,))
                    db.execute("DELETE FROM devices WHERE failures>=5")
                return None
            if isinstance(data, Password):
                return replace(challenge, step="code")
            if isinstance(data, Code):
                return replace(challenge, step="pin", factor_at=now)
            if challenge.mode != "pin" and challenge.factor_at is None:
                raise Stale
            verified = challenge.factor_at if challenge.mode != "pin" else current.verified
            if verified is None:
                raise Stale
            db.executemany("DELETE FROM limits WHERE bucket=?", [(b,) for b in buckets])
            if current.mode == "full":
                db.execute("DELETE FROM devices WHERE used<=? OR used>?", (now - TRUST, now))
                new_cookie = secrets.token_urlsafe(32)
                device_id = secrets.token_hex(12)
                db.execute(
                    "INSERT INTO devices VALUES (?,?,?,?,?,0)",
                    (device_id, digest(new_cookie), name, now, verified),
                )
            else:
                new_cookie = token
                assert current.device is not None
                device_id = current.device
                db.execute(
                    "UPDATE devices SET used=?,verified=?,failures=0 WHERE id=?",
                    (now, verified, device_id),
                )
            if expired():
                raise Stale
            return Trust(device_id, digest(new_cookie), verified), new_cookie

    def confirm_action(self, trust: Trust, address: str, code: str) -> bool:
        """Consume a new authenticator code without renewing the device or accepting recovery codes."""
        with self.tx() as db:
            now = self.clock()
            device = db.execute("SELECT * FROM devices WHERE token=?", (trust.token_digest,)).fetchone()
            if (
                not device or device["id"] != trust.device or device["verified"] != trust.verified
                or required(device, now) != "pin"
            ):
                return False
            buckets = ["owner", "source:" + digest(address), "device:" + trust.device]
            for bucket in buckets:
                limit = db.execute("SELECT until FROM limits WHERE bucket=?", (bucket,)).fetchone()
                if limit and limit["until"] > now:
                    raise Limited(math.ceil(limit["until"] - now))
            owner = db.execute("SELECT * FROM owner").fetchone()
            if owner and re.fullmatch("[0-9]{6}", code) and self._factor(db, owner, code, now):
                return True
            self._penalty(db, buckets, now)
            return False

    def authorize(
        self, trust: Trust, *, active: bool = False, revoke: str = "", listing: bool = False
    ) -> list[dict] | None:
        with self.tx(write=active or bool(revoke)) as db:
            now = self.clock()
            row = db.execute(
                "SELECT * FROM devices WHERE token=?", (trust.token_digest,)
            ).fetchone()
            if (
                row is None or row["id"] != trust.device or row["verified"] != trust.verified
                or required(row, now) != "pin"
            ):
                return None
            if active:
                db.execute("UPDATE devices SET used=? WHERE id=?", (now, trust.device))
            if revoke == "others":
                db.execute("DELETE FROM devices WHERE id<>?", (trust.device,))
            elif revoke:
                db.execute("DELETE FROM devices WHERE id=?", (revoke,))
            if not listing:
                return []
            return [
                dict(d, current=d["id"] == trust.device)
                for d in db.execute(
                    "SELECT id,name,used FROM devices WHERE used>? ORDER BY used DESC,id",
                    (now - TRUST,),
                )
            ]

    def logout(self, cookie_value: str) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM devices WHERE token=?", (digest(cookie_value),))

    def revoke_all(self) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM devices")
            # Also invalidate in-flight first logins with no device row.
            generation = db.execute("PRAGMA user_version").fetchone()[0]
            db.execute(f"PRAGMA user_version = {(generation + 1) % 2**31}")
