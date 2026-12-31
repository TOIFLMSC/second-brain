"""ML Hub admission for local models. No dependencies outside the standard library."""

import contextlib
import http.client
import importlib
import json
import os
import secrets
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any


class Deferred(RuntimeError):
    """Retry from the original project queue without changing input ownership."""


def configured(project: str) -> Path | None:
    if os.name != "nt":
        return None
    marker = Path.home() / ".ml-hub" / (project + ".json")
    if not marker.is_file():
        return None
    settings = json.loads(marker.read_text("utf8"))
    if not Path(__file__).resolve().is_relative_to(Path(settings["workspace"])):
        return None
    return Path(settings["home"])


def request(home: Path, project: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
    conn = http.client.HTTPConnection("127.0.0.1", 18767, timeout=1.5)
    try:
        key = (home / "keys" / (project + ".project")).read_text("ascii").strip()
        conn.request(
            "POST",
            "/v1/" + path,
            json.dumps(body),
            {"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        )
        r = conn.getresponse()
        data: dict[str, Any] = json.loads(r.read())
        if r.status == 422 and path == "claim" and "wait_ms" in body:
            body.pop("wait_ms")
            return request(home, project, path, body)
        if r.status != 200:
            raise Deferred("ML Hub denied admission")
        return data
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise Deferred("ML Hub unavailable") from e
    finally:
        conn.close()


class Measurements(dict[str, Any]):
    threads: int | None = None
    attempt: str = ""
    probe: Any = None


@contextlib.contextmanager
def cpu_scope(threads: int | None) -> Iterator[None]:
    """Only for one-job child processes. Never change shared server pools."""
    if threads is None:
        yield
        return
    names = (
        "MLHUB_CPU_THREADS",
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "RAYON_NUM_THREADS",
    )
    old = {key: os.environ.get(key) for key in names}
    try:
        for key in names:
            os.environ[key] = str(threads)
        with contextlib.ExitStack() as stack:
            try:
                threadpool_limits = importlib.import_module("threadpoolctl").threadpool_limits
            except ImportError:
                pass
            else:
                stack.enter_context(threadpool_limits(limits=threads))
            yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def receipt(home: Path, project: str, wait_id: str, phase: str) -> None:
    folder = home / "reconcile"
    folder.mkdir(exist_ok=True)
    (folder / f"{project}.{wait_id}.{phase}").touch()


@contextlib.contextmanager
def gate(
    profile: str,
    operation: str = "inference",
    *,
    wait: bool = True,
    until_exit: bool = False,
    version: str = "current",
    count: int = 1,
    adaptive_cpu: bool = False,
) -> Iterator[Measurements]:
    project = profile.split(".")[0]
    try:
        home = configured(project)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise Deferred("Invalid ML Hub registration") from exc
    if home is None:
        raise Deferred("Local model needs an ML Hub registration for this workspace")
    metrics = Measurements()
    snapshot = os.environ.get("MLHUB_SNAPSHOT")
    if snapshot and operation == "train":
        wait = False
        version = snapshot
    wait_id = secrets.token_hex(12)
    body = {
        "profile": profile,
        "operation": operation,
        "version": version,
        "unit_count": count,
        "wait_id": wait_id,
        "pid": os.getpid(),
        "exit_required": until_exit,
        "queue": wait,
        "wait_ms": 650 if wait else 0,
    }
    if adaptive_cpu or until_exit:
        body["adaptive_cpu"] = True
    while True:
        try:
            admission = request(home, project, "claim", body)
        except Deferred:
            receipt(home, project, wait_id, "failed")
            raise
        if "attempt_id" in admission:
            break
        if not wait:
            raise Deferred("ML Hub paused")
        time.sleep(0.03 if "wait_ms" in body else 3)
    endpoint = "attempts/" + admission["attempt_id"] + "/report"
    done = threading.Event()

    def heartbeat() -> None:
        while not done.wait(4):
            with contextlib.suppress(Deferred):
                request(home, project, endpoint, {"phase": "heartbeat"})

    worker = threading.Thread(target=heartbeat, daemon=True)
    worker.start()
    phase = "failed"
    metrics.attempt = admission["attempt_id"]

    def probe() -> dict[str, Any]:
        return request(home, project, endpoint, {"phase": "heartbeat", "metrics": dict(metrics)})

    metrics.probe = probe
    try:
        if request(home, project, endpoint, {"phase": "heartbeat"})["stop"]:
            raise Deferred("Admission withdrawn")
        metrics.threads = (admission.get("grant") or {}).get("threads")
        with cpu_scope(metrics.threads if until_exit else None):
            yield metrics
        phase = "finished"
    finally:
        done.set()
        worker.join(2)
        for delay in (0, 0.3, 1):
            try:
                if delay:
                    time.sleep(delay)
                request(home, project, endpoint, {"phase": phase, "metrics": metrics})
                break
            except Deferred:
                continue

        else:
            receipt(home, project, wait_id, phase)
