"""Project research is a projection of visible source editions, never a second copy of the archive."""
import hashlib
import json
from datetime import UTC
from itertools import batched
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from second_brain.analysis.redaction import redacted
from second_brain.project_materials import shareable
from second_brain.project_research import stems
from second_brain.revocation_journal import JournalConfig, JournalSnapshot
from second_brain.telegram.catalog import PrivateHistoryMessage
from second_brain.telegram.topic_blocks import visible_items
from second_brain.telegram.topic_watch import WatchTarget
from second_brain.telegram.topic_watch_models import (
    DotReview,
    ManualFinding,
    ResearchDecision,
    ResearchPreference,
    ResearchStep,
    ResearchTurn,
    TopicFinding,
    TopicMessage,
    TopicRecheck,
)

Profile = Literal["astra-medium", "sol-medium", "astra-high", "sol-high"]


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    selection: Profile = "astra-medium"
    investigation: Profile = "sol-high"
    second_opinion: bool = False
    batch_size: int = Field(default=10, ge=1, le=20)
    call_budget: int = Field(default=0, ge=0, le=300)
    token_budget: int = Field(default=0, ge=0, le=100_000_000)


def preferences(db: Session, workspace: UUID) -> tuple[int, Preferences]:
    row = db.scalar(select(ResearchPreference).where(
        ResearchPreference.workspace_id == workspace,
    ).order_by(ResearchPreference.version.desc()).limit(1))
    return (row.version, Preferences.model_validate(row.body)) if row else (0, Preferences())


def fingerprint(data: object) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str, ensure_ascii=False).encode()).hexdigest()


def proposal_text(title: str, benefit: str, check: str) -> str:
    return memory_text(" ".join((title, benefit.split(" Основания — ")[0], check)))[:1500]


def memory_text(value: str) -> str:
    return redacted(value) if shareable(value) else ""


def equivalent(candidate: str, old: str) -> bool:
    if candidate.casefold() == old.casefold():
        return True
    words, known = stems(candidate), stems(old)
    return len(words & known) >= 5 and len(words & known) >= 0.72 * len(words | known)


def identity(result: dict) -> tuple[str, ...]:
    # Preserve negation, quantities and direction. Fuzzy overlap is unsafe for inheriting an owner's choice.
    return tuple(" ".join(part.casefold().split()) for part in (
        result["title"], result["benefit"].split(" Основания — ")[0], result["check"],
    ))


def trial_binding(group: dict, event: dict, epoch: int) -> str:
    return fingerprint(["supplement-v1", group["id"], epoch, event["anchor"], event["edition"],
                        event["revision"], event["result"], event["source_entries"]])


def add_supplement(db: Session, target: WatchTarget, group: dict, epoch: int) -> None:
    """A separate replay can illustrate an immutable decision, never replace its terms."""
    event = next(e for e in reversed(group["events"]) if not e["repeat"])
    if (not event["result"] or event.get("brief") or event["revision"] != event["current_revision"]
            or group["state"] == "superseded"):
        return
    step = db.scalar(select(ResearchStep).join(ResearchTurn).where(
        ResearchTurn.workspace_id == target.workspace_id, ResearchTurn.source_id == target.source_id,
        ResearchTurn.generation == target.generation, ResearchTurn.anchor_id == event["anchor"],
        ResearchTurn.project_id == UUID(group["project_id"]), ResearchTurn.edition < 0,
        ResearchStep.slot == "trial:" + group["id"], ResearchStep.fingerprint == trial_binding(group, event, epoch),
    ).order_by(ResearchTurn.budget_day.desc(), ResearchTurn.attempt.desc()).limit(1))
    if step:
        event["supplement"] = step.body["trial"]


def records(body: dict):
    if "ideas" in body:
        for idea in body["ideas"]:
            yield idea["project_id"], idea["idea_id"], idea["info"], idea["result"]
        return
    results = {item["project_id"]: item for item in body["results"]}
    details = body.get("investigations", {})
    for pid in sorted(results.keys() | details.keys()):
        yield pid, "", details.get(pid, {}), results.get(pid)


def library(db: Session, target: WatchTarget, snapshot: JournalSnapshot,
            confirmed: set[tuple[str, int]], *, detail_id: str | None = None,
            archived: set[str] | None = None) -> list[dict]:
    workspace, source = target.workspace_id, target.source_id
    editions = [(f.anchor_id, 0, f.body) for f in db.scalars(select(TopicFinding).where(
        TopicFinding.workspace_id == workspace, TopicFinding.source_id == source))]
    editions.extend((r.anchor_id, r.edition, r.body) for r in db.scalars(select(TopicRecheck).where(
        TopicRecheck.workspace_id == workspace, TopicRecheck.source_id == source)))
    # A manual result precedes any future queue edition. Never renumber an existing decision.
    manual = list(db.scalars(select(ManualFinding).where(
        ManualFinding.workspace_id == workspace, ManualFinding.source_id == source)))
    # A saved, one-off opportunity has no effect on the source cursor.
    seeds = db.execute(select(ResearchTurn.anchor_id, ResearchStep.body).join(ResearchStep).where(
        ResearchTurn.workspace_id == workspace, ResearchTurn.source_id == source,
        ResearchTurn.generation == target.generation, ResearchTurn.edition < 0, ResearchStep.slot.in_(("memory-seed", "benchmark-complete")),
    )).all()
    anchors = {m.anchor_id for m in manual}
    queued = {a for a, _, _ in editions}
    # Keep each explicit repeat at its own immutable edition. A fresh comparison of an
    # earlier post must not be masked by a previously archived benchmark.
    repeats: dict[tuple[int, int], dict] = {}
    for seed_anchor, seed in sorted(seeds, key=lambda pair: (pair[0], pair[1].get("benchmark_revision", 0))):
        if seed.get("epoch") != snapshot.epoch or not seed.get("saved"):
            continue
        if (revision := seed.get("benchmark_revision", 0)) > 0:
            repeat_key = (seed_anchor, revision)
            if repeat_key in repeats:
                raise ValueError("Duplicate benchmark edition")
            repeats[repeat_key] = seed
        elif seed_anchor not in anchors and seed_anchor not in queued:
            manual.append(ManualFinding(workspace_id=workspace, source_id=source, anchor_id=seed_anchor, body=seed))
            anchors.add(seed_anchor)
    editions = [(a, n + int(a in anchors), body) for a, n, body in editions]
    editions.extend((m.anchor_id, 0, m.body) for m in manual)
    # Re-open a screened idea only after a fresh investigation and a second independent verdict.
    refreshed = {step.fingerprint: step.body for step in db.scalars(select(ResearchStep).join(ResearchTurn).where(
        ResearchTurn.workspace_id == workspace, ResearchTurn.source_id == source,
        ResearchTurn.generation == target.generation, ResearchTurn.edition == -70, ResearchStep.slot == "revisit"))}
    latest = {a: e for a, e, _ in sorted(editions, key=lambda record: record[1])}
    editions.extend((a, e, body) for (a, e), body in repeats.items())
    benchmark_ids: set[str] = set()
    ids = {key for _, _, body in editions for key in body["message_ids"]}
    messages: dict[int, PrivateHistoryMessage] = {}
    for chunk in batched(sorted(ids), 1000):
        rows = db.scalars(select(TopicMessage).where(
            TopicMessage.workspace_id == workspace, TopicMessage.source_id == source,
            TopicMessage.message_id.in_(chunk)).order_by(TopicMessage.message_id))
        visible = visible_items([PrivateHistoryMessage.model_validate(row.body) for row in rows], target, snapshot)
        messages.update((m.id, m) for m in visible)
    active = dict(confirmed)
    groups: dict[str, dict] = {}
    matching: dict[tuple[str, tuple[str, ...]], str] = {}
    series: dict[tuple[int, str, str], str] = {}
    visible_editions = set()
    # Assign an identity in processing order, then display the timeline in source order.
    # Otherwise an older item arriving later may replace the ID of a manual investigation.
    def arrival(row: tuple[int, int, dict]) -> tuple[int, int, int]:
        anchor, edition, body = row
        if anchor in anchors and edition == 0:
            return (body.get("after_cursor", 0), 1, anchor)
        return (anchor, 0, edition)

    for anchor, edition, body in sorted(editions, key=arrival):
        if not set(body["message_ids"]).issubset(messages) or anchor not in messages:
            continue
        visible_editions.add((anchor, edition))
        for pid, idea_id, info, result in records(body):
            suffix = f"/{idea_id}" if idea_id else ""
            if refreshed and info.get("relevance") and info["relevance"]["level"] != "review":
                binding = refresh_key(source, target.generation, snapshot.epoch, anchor, edition, pid, info)
                if update := refreshed.get(binding):
                    info, result = update["info"], update["result"]
            project = result or info
            revision = project["project_revision"]
            if pid not in active or revision > active[pid]:
                continue
            family = str(uuid5(source, f"{target.generation}/{pid}/{revision}/{anchor}/{edition}{suffix}"))
            if body.get("benchmark_revision") and not info.get("repeat"):
                family = str(uuid5(source, f"{target.generation}/benchmark/{pid}/{revision}/{anchor}/{edition}{suffix}"))
                benchmark_ids.add(family)
            elif (anchor, pid, idea_id) in series:
                family = series[(anchor, pid, idea_id)]
            elif result:
                family = matching.get((pid, identity(result)), family)
            elif info.get("repeat"):
                family = info["repeat"]
                if family not in groups or groups[family]["project_id"] != pid:
                    continue
            if family not in benchmark_ids:
                series[(anchor, pid, idea_id)] = family
                if result:
                    matching[(pid, identity(result))] = family
            entry = groups.setdefault(family, {
                "id": family, "source": str(source), "project_id": pid, "project": project["project"],
                "title": project["title"], "events": [], "decisions": [], "version": 0,
                "state": "open",
            })
            item = messages[anchor]
            entry_ids = body.get("entry_ids", [anchor])
            attachment = {}
            if family == detail_id:
                permitted = set(body["message_ids"])
                attachment = {
                    **({"publication": body["publication"]} if "publication" in body else {}),
                    "brief": info.get("brief") if result else None,
                    "priority": info.get("priority"),
                    "source_entries": [
                        {"message_id": m.id, "body": m.body, "origin": m.origin,
                         "occurred_at": m.occurred_at.isoformat(), "forwarded": m.forwarded,
                         "reply_to": m.reply_to, "reply_origin": m.reply_origin,
                         **({"marks": [mark.model_dump() for mark in m.marks]} if m.marks else {}),
                         "has_photo": bool(m.photo_id),
                         "transcript": (body.get("transcripts") or {}).get(str(m.id))}
                        for mid in entry_ids if mid in permitted and (m := messages.get(mid))
                    ],
                }
            entry["events"].append({
                **({"_messages": body["message_ids"]}
                   if db.info.get("remote_owner") else {}),
                **attachment,
                **({"idea_id": idea_id, "prospective": bool(info.get("prospective"))} if idea_id else {}),
                **({"practice": info["practice"]} if family == detail_id and info.get("practice") else {}),
                **({"observed_at": info["observed_at"]} if info.get("observed_at") else {}),
                **({"experiment": info["experiment"]} if info.get("experiment") else {}),
                **({"relevance": info["relevance"]} if info.get("relevance") else {}),
                "anchor": anchor, "edition": edition, "date": item.occurred_at.isoformat(),
                "origin": item.origin, "entry_ids": entry_ids,
                "verdict": info.get("verdict"), "revision": revision, "current_revision": active[pid],
                "conclusion": info.get("conclusion", body["conclusion"]),
                "thread": body.get("research_threads", {}).get(pid),
                "kind": info.get("kind", "direct"), "archive": info.get("archive"),
                "opinion": info.get("opinion"), "repeat": bool(info.get("repeat")),
                "profiles": body.get("profiles"), "hypothesis": info.get("title"),
                "result": result, "work": info.get("work"), "scenario_reviews": info.get("scenario_reviews", []),
                "citations": [{**q, "origin": messages[q["message_id"]].origin}
                              for q in (result or {}).get("citations", []) if q["message_id"] in messages]
                             if result else [{"message_id": key, "origin": messages[key].origin,
                                              "quote": messages[key].body[:600]}
                                             for key in entry_ids if key in messages and messages[key].body],
            })
    for key, entry in list(groups.items()):
        entry["events"].sort(key=lambda event: (event["anchor"], event["edition"]))
        if archived:
            # Preserve stable family IDs, but resolve the title, choices and state only
            # from surviving actions. A recheck can predate another archived anchor.
            remaining = []
            keep = False
            for event in entry["events"]:
                if not event["repeat"]:
                    keep = card_key(entry, event) not in archived
                if keep:
                    remaining.append(event)
            if not remaining:
                del groups[key]
                continue
            entry["events"] = remaining
        effective = next(e for e in reversed(entry["events"]) if not e["repeat"])
        entry["kind"] = effective["kind"]
        rating = effective.get("relevance", {})
        entry["title"] = (rating.get("title") or (effective["result"] or {}).get("title")
                          or effective["hypothesis"])
        if effective["verdict"] == "uncertain":
            entry["state"] = "uncertain"
    for d in db.scalars(select(ResearchDecision).where(
        ResearchDecision.workspace_id == workspace, ResearchDecision.source_id == source,
    ).order_by(ResearchDecision.version)):
        group = groups.get(str(d.family))
        if not group:
            continue
        group["version"] = d.version
        if any((e["anchor"], e["edition"]) == (d.anchor_id, d.edition) for e in group["events"]):
            group["state"] = d.body["state"]
            group["decisions"].append({**d.body, "date": d.decided_at.isoformat(),
                                       "anchor": d.anchor_id, "edition": d.edition})
    for entry in groups.values():
        current = entry["events"][-1]
        effective = next(e for e in reversed(entry["events"]) if not e["repeat"])
        if entry["decisions"] and effective["result"]:
            # Keep an old choice in history, but require a new one if a recheck replaces the proposed action.
            decision = entry["decisions"][-1]
            prior = next(e for e in reversed(entry["events"]) if not e["repeat"]
                         and (e["anchor"], e["edition"]) <= (decision["anchor"], decision["edition"]))
            if prior["result"] and identity(effective["result"]) != identity(prior["result"]):
                entry["state"] = "uncertain" if effective["verdict"] == "uncertain" else "open"
        if entry["id"] not in benchmark_ids and latest[current["anchor"]] != current["edition"]:
            entry["state"] = "superseded"
            # An omitted candidate is not a denial or a revocation of the old task.
            entry["visible_recheck"] = (current["anchor"], latest[current["anchor"]]) in visible_editions
        elif not effective["result"]:
            entry["state"] = effective["verdict"] or "uncertain"
        rating = effective.get("relevance")
        if rating:
            owner_choice = current_choice(entry)
            if not owner_choice and rating["level"] != "review":
                if (effective.get("prospective") and effective["result"] and rating["level"] == "investigate"
                        and entry["state"] != "superseded"):
                    entry["state"] = "prospective"
                    continue
                entry["internal"] = True
                if entry["state"] == "superseded":
                    continue
                entry["state"] = {"memory": "deferred", "investigate": "uncertain"}.get(
                    rating["level"], "inapplicable")
    signals = db.scalars(select(ResearchStep).join(ResearchTurn).where(
        ResearchTurn.workspace_id == workspace, ResearchTurn.source_id == source,
        ResearchTurn.generation == target.generation, ResearchTurn.edition < 0,
        ResearchStep.slot == "return", ResearchStep.body["matched"].as_boolean().is_(True)))
    for signal in signals:
        group = groups.get(signal.body["family"])
        if (group and group["state"] in ("deferred", "uncertain", "prospective")
                and not group["events"][-1].get("prospective")
                and signal.fingerprint == return_key(group, snapshot.epoch)):
            group.pop("internal", None)
            group["state"] = "open"
            group["return_reason"] = signal.body["reason"]
    if detail_id and detail_id in groups:
        add_supplement(db, target, groups[detail_id], snapshot.epoch)
    return sorted(groups.values(), key=lambda g: g["events"][-1]["anchor"], reverse=True)


def refresh_key(source: UUID, generation: int, epoch: int, anchor: int, edition: int, pid: str, info: dict) -> str:
    return fingerprint([source, generation, epoch, anchor, edition, pid, info["project_revision"], info["relevance"],
                        *([info["idea_id"]] if info.get("idea_id") else [])])


def current_choice(group: dict) -> dict | None:
    event = next(e for e in reversed(group["events"]) if not e["repeat"])
    if not event["result"]:
        return None
    key = identity(event["result"])
    related = set()
    matches = False
    for row in group["events"]:
        if not row["repeat"]:
            matches = bool(row["result"] and identity(row["result"]) == key)
        if matches:
            related.add((row["anchor"], row["edition"]))
    return next((d for d in reversed(group["decisions"]) if (d["anchor"], d["edition"]) in related), None)


def snapshot_path(config: JournalConfig, workspace: UUID) -> Path:
    return config.path.with_name(f"research-archive-{workspace}.json")


def archived_events(config: JournalConfig | None, workspace: UUID) -> set[str]:
    if config is None:
        return set()
    try:
        data = json.loads(snapshot_path(config, workspace).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    if data["workspace"] != str(workspace) or data["version"] != 1 or not isinstance(data["events"], list):
        raise ValueError("Invalid research archive")
    return set(data["events"])


def card_key(group: dict, event: dict) -> str:
    # Repeats and unrelated setting changes never resurrect a cleared decision.
    return fingerprint([group["source"], group["project_id"], event["anchor"], event["edition"],
                        event["revision"], event["result"], event.get("relevance"),
                        *([event["idea_id"]] if event.get("idea_id") else [])])


def owner_view(groups: list[dict]) -> list[dict]:
    visible = []
    for group in groups:
        if group.get("internal"):
            continue
        effective = next(e for e in reversed(group["events"]) if not e["repeat"])
        chosen = {(d["anchor"], d["edition"]) for d in group["decisions"]}
        events = []
        show = False
        for event in group["events"]:
            if not event["repeat"]:
                show = (event is effective or (event["anchor"], event["edition"]) in chosen
                        or event.get("relevance", {}).get("level", "review") == "review")
            if show:
                events.append(event)
        visible.append({**group, "events": events})
    return visible


def return_key(group: dict, epoch: int) -> str:
    event = next(e for e in reversed(group["events"]) if not e["repeat"])
    return fingerprint([epoch, group["id"], group["version"], event["anchor"], event["edition"],
                        event["revision"], event["current_revision"], event["result"], event.get("relevance")])


def dot_receipt(row: DotReview) -> dict:
    return {**row.body, "revision": row.revision, "reviewed_at": row.reviewed_at.astimezone(UTC).isoformat(),
            "reviewer": "dot"}


def dot_revision(group: dict, epoch: int) -> str:
    return fingerprint([return_key(group, epoch), group["state"], group.get("return_reason")])


def scenarios(group: dict) -> list[dict]:
    """Rebuild distinct checks from visible editions. Only exact actions inherit owner choices."""
    actions: dict[str, dict] = {}
    at: dict[tuple[int, int], str] = {}
    current = None
    for event in group["events"]:
        if not event["repeat"]:
            result = event["result"]
            if not result:
                current = None
                continue
            current = fingerprint([group["project_id"], identity(result)])
            prior = actions.get(current, {})
            actions[current] = {
                **prior,
                "key": current, "anchors": sorted(set(prior.get("anchors", [])) | {event["anchor"]}),
                "title": memory_text(result["title"]), "check": memory_text(result["check"]),
                "action": memory_text(result["benefit"].split(" Основания — ")[0])[:1500],
                "state": "open", "prior_revision": event["revision"] != event["current_revision"],
            }
            rating = event.get("relevance")
            if rating and rating["level"] != "review":
                status = "prospective" if event.get("prospective") else "deferred"
                actions[current].update(state=status if rating["level"] != "dismiss" else "inapplicable",
                                        reason=memory_text(rating["reason"]),
                                        return_condition=memory_text(rating["trigger"]))
        if current:
            at[event["anchor"], event["edition"]] = current
            if event["repeat"] and event["anchor"] not in actions[current]["anchors"]:
                actions[current]["anchors"].append(event["anchor"])
    for decision in group["decisions"]:
        key = at.get((decision["anchor"], decision["edition"]))
        if key:
            actions[key].update(owner_decided=True, state=decision["state"], reason=memory_text(decision.get("reason", "")),
                                return_condition=memory_text(decision.get("return_condition", "")))
    return list(actions.values())


def scenario_focus(entries: list[dict], anchor: int | None, query: str) -> list[dict]:
    """Prioritize unresolved checks from this source, then related checks from the same project."""
    terms = stems(query)
    scored = []
    for entry in entries:
        for item in entry.get("scenarios", []):
            if item["state"] not in {"open", "uncertain", "prospective"} or not item["title"] or not item["check"]:
                continue
            same = anchor is not None and anchor in item["anchors"]
            overlap = len(terms & stems(item["title"] + " " + item["check"] + " " + item.get("action", "")))
            if same or overlap >= 2:
                scored.append(((same, not item.get("last_review"), overlap, not item["prior_revision"]),
                               {**item, "same_source": same}))
    return [item for _, item in sorted(scored, key=lambda pair: pair[0], reverse=True)[:3]]


def relevant_memory(entries: list[dict], query: str) -> list[dict]:
    """Surface matching project work beyond the most recent decisions without losing their IDs."""
    terms = stems(query)
    if not terms:
        return entries

    def relevance(item: dict) -> tuple[int, int, str]:
        work = item.get("work") or {}
        outcome = work.get("completed_research") or {}
        words = stems(" ".join([work.get("subject", ""), work.get("difference") or "", item.get("proposal", ""),
                                outcome.get("subject", ""), outcome.get("decision", ""),
                                *(s["title"] + " " + s["check"] for s in item.get("scenarios", []))]))
        overlap = len(terms & words)
        return (int(not item.get("prior_revision")), overlap, work.get("observed_at", "")) if overlap else (0, 0, "")

    # Preserve the most recent owner decisions. Resolve repeat numbers against this same order.
    return entries[:2] + sorted(entries[2:], key=relevance, reverse=True)


def recall(groups: list[dict]) -> dict[UUID, list[dict]]:
    memory: dict[UUID, list[dict]] = {}
    visible = [g for g in groups if g["state"] != "superseded" or g.get("visible_recheck")]
    reviews: dict[tuple, dict] = {}
    for group in visible:
        for row in group["events"]:
            for review in row.get("scenario_reviews", []):
                scope = (group.get("source"), group["project_id"], review["key"])
                observed = (row.get("work") or {}).get("observed_at") or ""
                if observed >= reviews.get(scope, {}).get("observed_at", ""):
                    reviews[scope] = {"status": review["status"], "finding": memory_text(review["finding"])[:500],
                                      "observed_at": observed}
    for group in visible:
        event = next(e for e in reversed(group["events"]) if not e["repeat"])
        r = event["result"]
        checks = scenarios(group)
        if group["state"] == "superseded" and not checks:
            continue
        for check in checks:
            latest = reviews.get((group.get("source"), group["project_id"], check["key"]))
            if latest:
                check["last_review"] = latest
        action = fingerprint([group["project_id"], identity(r)]) if r else None
        rating = event.get("relevance", {})
        decision = next((s for s in checks if s["key"] == action), {
            "reason": rating.get("reason", ""), "return_condition": rating.get("trigger", "")})
        memory.setdefault(UUID(group["project_id"]), []).append({
            "id": group["id"], "state": group["state"],
            "owner_decided": bool(decision.get("owner_decided")),
            "proposal": (proposal_text(r["title"], r["benefit"], r["check"]) if r else
                         memory_text(group["title"] + " " + event["conclusion"])[:1500]),
            "prior_revision": event["revision"] != event["current_revision"],
            "verdict": event["verdict"], "work": event.get("work"),
            "scenarios": checks,
            "reason": memory_text(decision.get("reason", "")),
            "return_condition": memory_text(decision.get("return_condition", "")),
        })
    return memory
