"""Replay the tuning observations through capture, the worker and the idea API."""

from collections import Counter
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session
from test_analysis import FixtureProvider, process

from second_brain.analysis.extract import AnalysisOutput, ProposalDraft, Quote
from second_brain.analysis.provider import ProviderResult
from second_brain.capture_models import Capture, Job
from second_brain.decision_models import Proposal
from tools.check_cases import model_inputs, parse_time, read_json_lines

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
QUESTIONS = {
    "Reminders": "Can exported reminders be restored with the schedule and exceptions intact?",
    "Release notes": "Can a changelog preserve the source and meaningful revisions?",
    "Inventory": "Can a stock audit distinguish missing samples from zero stock?",
}

# Scripted model outputs keyed by observed text. The replay provider receives
# neither the case records nor the expected project and action labels.
RESPONSES = {
    "The sample export preserves weekly schedules": (
        "Reminders", "Restore the sample and compare each effective schedule.", "Skipped dates may be serialized separately.", None,
    ),
    "The exporter lists an exceptions column.": (
        "Reminders", "Inspect an importer sample with a skipped occurrence.", "The importer may ignore the column.",
        "An importer sample with an exception is needed.",
    ),
    "The release feed attaches a stable release identifier": (
        "Release notes", "Import a corrected release and resolve its original identifier.", "The reader may treat edits as new releases.", None,
    ),
    "The import example includes two time zones": (
        "Reminders", "Compare restoration around a daylight saving transition.", "The example may cover only supported time zones.", None,
    ),
    "The Markdown archive includes canonical source URLs": (
        "Release notes", "Round-trip a release and compare the recovered source.", "Links may be rendered in text only.", None,
    ),
    "A syndication feed references release": (
        "Release notes", "Obtain the original release link and check the archive mapping.", "Syndication may conceal the canonical origin.",
        "The original source URL is missing.",
    ),
    "Inventory samples have explicit missing": (
        "Inventory", "Feed missing and zero stock into the audit and compare results.", "The report may collapse both statuses.", None,
    ),
    "The updated exporter now includes recurrence exceptions": (
        "Reminders", "Restore recurring reminders with exceptions and compare the output.", "Exported exceptions may still be dropped during restore.", None,
    ),
    "The announcement says imports are automatic.": (
        "Reminders", "Check an importer sample with repeated external identifiers.", "Repeated imports may create duplicate reminders.",
        "A duplicate import example is missing.",
    ),
    "The archive marks corrections with revision IDs": (
        "Release notes", "Import a corrected release and reopen both text revisions.", "Revision IDs may be scoped to an individual source.", None,
    ),
    "The sample restore produces an explicit report": (
        "Reminders", "Restore an incomplete schedule and compare the reported gap.", "The report might omit skipped occurrences.", None,
    ),
}


class ReplayProvider(FixtureProvider):
    def analyze(self, request):
        self.calls.append(request)
        assert {item.name: item.question for item in request.projects} == QUESTIONS
        assert len(request.fragments) == 1
        text = request.fragments[0].text
        answer = next((response for lead, response in RESPONSES.items() if text.startswith(lead)), None)
        drafts = []
        if answer is not None:
            name, check, counterargument, missing = answer
            project = next(project for project in request.projects if project.name == name)
            drafts.append(ProposalDraft(
                project_id=project.id, project_revision=project.revision, title=f"Review {name}",
                benefit="Test whether the reported behavior fits the project.",
                counterargument=counterargument, check=check, uncertainty="The observation needs a local test.",
                missing_evidence=missing, evidence=[Quote(fragment=1, quote=text)],
            ))
        return ProviderResult(AnalysisOutput(proposals=drafts), "replay-fixture", 50)


def new_proposals(engine, seen):
    with Session(engine) as db:
        rows = db.execute(select(Proposal.idea_id, Proposal.id, Proposal.version)).all()
    return [row for row in rows if row.id not in seen]


def test_tuning_dataset_replays_all_twenty_cases(capture_context, subtests):
    client, headers, engine, envelope = capture_context
    labels = {}
    for name, question in QUESTIONS.items():
        project = client.post("/projects", headers=headers, json={"name": name, "question": question})
        assert project.status_code == 201
        project_id = project.json()["id"]
        response = client.post(f"/projects/{project_id}/confirm", headers=headers)
        assert response.status_code == 201
        labels[project_id] = {"Reminders": "demo-reminders", "Release notes": "demo-releases",
                              "Inventory": "demo-inventory"}[name]

    all_rows = read_json_lines(FIXTURES / "demo.jsonl")
    catalogue = {item["id"]: item for item in read_json_lines(FIXTURES / "evidence.jsonl")}
    tuning = sorted((row for row in all_rows if row["split"] == "tune"), key=lambda row: row["observed_at"])
    cutoff = parse_time(tuning[-1]["observed_at"])
    admitted = {item["case_id"]: item for item in model_inputs(all_rows, catalogue, "tune", cutoff)}
    provider = ReplayProvider()
    seen = set()
    observed = Counter()
    inventory = []
    previous_decision = None

    for order, case in enumerate(tuning, 1):
        case_id = case["case_id"]
        with subtests.test(case_id=case_id):
            exported = admitted.get(case_id)
            source = catalogue.get(case["evidence_ref"], {})
            text = catalogue[exported["evidence_ref"]]["observation"] if exported else None
            reference = "reference" in case["allowed_actions"] and exported is None
            origin = source.get("url", f"https://example.invalid/evidence/{case['event_id']}")
            before_calls = len(provider.calls)
            captured = client.post("/captures", headers=headers, json={
                **envelope, "external_key": case["event_id"], "delivery_key": case_id, "source_order": order,
                "occurred_at": case["observed_at"], "origin": origin,
                "policy_ref": envelope["policy_ref"] if case["allowed_actions"] else str(uuid4()),
                "operation": "reference" if reference else "analyze", "note": text,
            })
            if not case["allowed_actions"]:
                assert captured.status_code == 403 and captured.json()["capture_id"] is None
                assert not process(capture_context, provider)
                action = "blocked"
            elif reference:
                assert captured.status_code == 201
                assert not process(capture_context, provider)
                action = "link"
            else:
                assert captured.status_code == 201
                assert process(capture_context, provider)
                assert len(provider.calls) == before_calls + 1
                assert provider.calls[-1].source_text() == text
                action = "ignore"

            publications = new_proposals(engine, seen)
            assert len(publications) <= 1
            if publications:
                publication, = publications
                seen.add(publication.id)
                view = client.get(f"/ideas/{publication.idea_id}?version={publication.version}").json()
                assert exported is not None
                assert labels[view["project_id"]] == case["project_id"]
                fragment, = view["fragments"]
                assert text[fragment["start"]:fragment["end"]] == fragment["quote"]
                assert view["next_step"] and view["counterargument"]
                if labels[view["project_id"]] == "demo-inventory":
                    inventory.append(case_id)
                if view["missing_evidence"]:
                    action = "clarify"
                elif view["revisit"] is not None:
                    assert view["revisit"]["state"] == "condition_observed"
                    assert view["revisit"]["previous_decision_id"] == previous_decision
                    action = "revisit"
                else:
                    action = "verify"
                if case_id == "case-01":
                    decision = client.post("/decisions", headers=headers, json={
                        "proposal_id": view["proposal_id"], "expected_version": view["version"],
                        "action_key": str(uuid4()), "reason": "Wait for an example of recurrence exceptions.",
                        "return_condition": "The updated exporter now includes recurrence exceptions omitted in the first version.",
                    })
                    assert decision.status_code == 201, decision.text
                    previous_decision = decision.json()["id"]

            assert action == case["expected_action"]
            if exported is None:
                assert not publications and len(provider.calls) == before_calls
            observed[action] += 1

    with Session(engine) as db:
        assert len(db.scalars(select(Capture.id)).all()) == 18
        assert len(db.scalars(select(Job.id)).all()) == len(provider.calls) == 16
    assert sum(len(call.projects) for call in provider.calls) == 48
    assert inventory == ["case-12"]
    assert observed == {"verify": 7, "revisit": 1, "clarify": 3, "ignore": 5, "blocked": 2, "link": 2}
