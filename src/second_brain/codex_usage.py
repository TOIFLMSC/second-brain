"""Telemetry from verified single-turn Codex sessions. No prompt or response text is stored."""
from collections.abc import Callable
from datetime import UTC, datetime
from math import isfinite
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from second_brain.telegram.topic_watch_models import ResearchTurn

UsageRecorder = Callable[[str, dict], None]
TOKEN_FIELDS = {
    "totalTokens": "total", "inputTokens": "input", "cachedInputTokens": "cached",
    "outputTokens": "output", "reasoningOutputTokens": "reasoning",
    "cacheWriteInputTokens": "cache_write",
}


def now() -> str:
    return datetime.now(UTC).isoformat()


def tokens(payload: dict) -> dict | None:
    value = payload.get("tokenUsage")
    total = value.get("total") if isinstance(value, dict) else None
    if not isinstance(total, dict):
        return None
    result: dict[str, Any] = {k: total.get(field) for field, k in TOKEN_FIELDS.items()}
    if any(type(result[k]) is not int or result[k] < 0 for k in ("total", "input", "cached", "output")):
        return None
    if result["cached"] > result["input"]:
        return None
    return {k: v for k, v in result.items() if type(v) is int and v >= 0
            and (k != "reasoning" or v <= result["output"])}


def limits(response: dict, account: str | None) -> dict:
    buckets = response.get("rateLimitsByLimitId")
    if not isinstance(buckets, dict) or not buckets:
        legacy = response.get("rateLimits")
        buckets = {legacy.get("limitId") or "codex": legacy} if isinstance(legacy, dict) else {}
    windows = []
    for key, bucket in sorted(buckets.items()):
        if not isinstance(bucket, dict) or not isinstance(key, str):
            continue
        for name in ("primary", "secondary"):
            value = bucket.get(name)
            if not isinstance(value, dict):
                continue
            percent, duration, reset = (value.get(k) for k in ("usedPercent", "windowDurationMins", "resetsAt"))
            if percent is None or duration is None or reset is None:
                continue
            if (type(percent) not in (int, float) or not isfinite(percent) or not 0 <= percent <= 100
                    or type(duration) is not int or duration <= 0 or type(reset) is not int or reset <= 0):
                continue
            windows.append({"bucket": key, "window": name, "used": percent, "minutes": duration, "reset": reset})
    return {"at": now(), "account": account, "windows": windows,
            "allowed": response.get("ordinaryUsageAllowed") if type(response.get("ordinaryUsageAllowed")) is bool else None}


def recorder(factory: sessionmaker[Session]) -> UsageRecorder:
    def save(thread: str, receipt: dict) -> None:
        with factory.begin() as db:
            row = db.get(ResearchTurn, UUID(thread))
            if row is not None:
                row.usage = receipt
    return save


def budget_reached(db: Session, workspace: UUID, source: UUID, generation: int,
                   anchor: int, edition: int, call_cap: int, token_cap: int,
                   run_id: str | None = None) -> bool:
    if not call_cap and not token_cap:
        return False
    query = select(ResearchTurn).where(
        ResearchTurn.workspace_id == workspace, ResearchTurn.source_id == source,
        ResearchTurn.generation == generation, ResearchTurn.anchor_id == anchor, ResearchTurn.edition == edition,
    )
    if run_id is not None:
        query = query.where(ResearchTurn.usage["run_id"].as_string() == run_id)
    rows = list(db.scalars(query))
    measured = sum((r.usage or {}).get("tokens", {}).get("total", 0) for r in rows
                   if isinstance((r.usage or {}).get("tokens"), dict))
    return bool((call_cap and len(rows) >= call_cap) or (token_cap and measured >= token_cap))


def summarize(rows: list[ResearchTurn]) -> dict[str, Any]:
    receipts = [r.usage for r in rows if r.usage]
    measured = [a for a in receipts if a.get("tokens") is not None]
    complete = sum(a.get("status") == "completed" for a in measured)
    totals = {k: sum(a["tokens"][k] for a in measured) if measured and all(k in a["tokens"] for a in measured)
              else None for k in TOKEN_FIELDS.values()}
    stages: dict[tuple[str, str, str], dict] = {}
    for a in receipts:
        key = a.get("stage", "other"), a.get("model", ""), a.get("effort", "")
        group = stages.setdefault(key, {"stage": key[0], "model": key[1], "effort": key[2], "calls": 0,
                                       "measured": 0, "tokens": None})
        group["calls"] += 1
        if a.get("tokens") is not None:
            group["measured"] += 1
            group["tokens"] = (group["tokens"] or 0) + a["tokens"]["total"]
    first = min(receipts, key=lambda a: a.get("started", "")) if receipts else {}
    last = max(receipts, key=lambda a: a.get("ended") or a.get("started", "")) if receipts else {}
    before, after = first.get("before"), last.get("after")
    changes = []
    if before and after and before.get("account") and before["account"] == after.get("account"):
        end = {(w["bucket"], w["window"]): w for w in after["windows"]}
        for w in before["windows"]:
            other = end.get((w["bucket"], w["window"]))
            if other:
                same = (w["reset"], w["minutes"]) == (other["reset"], other["minutes"])
                changes.append({**w, "after": other["used"], "after_reset": other["reset"],
                                "delta": round(other["used"] - w["used"], 3) if same and other["used"] >= w["used"] else None})
    return {"calls": len(rows), "measured": len(measured), "completed": complete,
            "totals": totals, "stages": list(stages.values()), "limits": changes,
            "started": first.get("started"), "ended": last.get("ended"),
            "before_at": before.get("at") if before else None, "after_at": after.get("at") if after else None,
            "before_windows": before.get("windows", []) if before else [],
            "after_windows": after.get("windows", []) if after else []}
