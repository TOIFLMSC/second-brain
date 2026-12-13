from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from test_brief import associate, overview, publish
from test_reader import FEED, apply, event, register

from second_brain import brief


def prepare(context, card, action, **fields):
    client, headers, _, _ = context
    draft = {"idea_id": card["idea_id"], "version": card["version"], "action": action, **fields}
    preview = client.post("/brief/feedback/preview", headers=headers, json=draft)
    assert preview.status_code == 200, preview.text
    return {"id": str(uuid4()), "draft": draft, "fingerprint": preview.json()["fingerprint"]}


def save(context, command, status=201):
    result = context[0].post("/brief/feedback", headers=context[1], json=command)
    assert result.status_code == status, result.text
    return result.json()


def restore(context, receipt_id):
    client, headers, _, _ = context
    command = {"id": str(uuid4()), "receipt_id": receipt_id}
    result = client.post("/brief/feedback/undo", headers=headers, json=command)
    assert result.status_code == 201, result.text
    replay = client.post("/brief/feedback/undo", headers=headers, json=command)
    assert replay.status_code == 200 and replay.json() == result.json()
    return result.json()


def post(context, peer, title, *, project=None):
    source = register(context, peer)
    assert apply(context, source, peer, (event(peer, text=title),)).accepted == 1
    item = publish(context, source, project=project, title=title)
    return source, item


def selected(context, card, **params):
    return overview(context, idea_id=card["idea_id"], version=card["version"], **params)["selected_card"]


def test_hidden_card_remains_addressable_and_other_project_can_rank(decision_context):
    client, headers, _, _ = decision_context
    source, first = post(decision_context, FEED, "First synthetic project")
    other = publish(decision_context, source, title="Second synthetic project")
    initial = overview(decision_context)
    [top] = initial["cards"]
    alternate = first if top["idea_id"] == other["idea_id"] else other
    assert selected(decision_context, alternate)["idea_id"] == alternate["idea_id"]
    command = prepare(decision_context, top, "not_project")
    receipt = save(decision_context, command)
    assert save(decision_context, command, 200) == receipt
    [current] = overview(decision_context)["cards"]
    assert current["idea_id"] == alternate["idea_id"] and current["event_id"] == top["event_id"]
    assert selected(decision_context, top, selected_as_of=initial["as_of"])["title"] == top["title"]
    assert client.get(f"/brief/feedback/{receipt['id']}").json() == receipt
    assert client.get("/brief/feedback").json()[0]["title"] == top["title"]
    assert client.post(f"/sources/{source[1]}/revoke", headers=headers).status_code == 200
    assert selected(decision_context, top) is None
    history = client.get("/brief/feedback").json()
    assert history[0]["title"] is None and history[0]["project_name"] is None
    assert save(decision_context, command, 200) == receipt
    undo = restore(decision_context, receipt["id"])
    assert undo["undo_id"] == receipt["id"]


def test_undo_old_action_keeps_later_action_and_invalidates_cursor(decision_context):
    _, first = post(decision_context, FEED, "First synthetic event")
    peer = replace(FEED, id=421, username="fixture_feedback_other")
    _, second = post(decision_context, peer, "Second synthetic event")
    page = overview(decision_context, limit=1)
    assert page["next_cursor"]
    initially_known = save(decision_context, prepare(decision_context, first, "known"))
    later_rejection = save(decision_context, prepare(decision_context, first, "not_project"))
    restore(decision_context, initially_known["id"])
    assert [card["idea_id"] for card in overview(decision_context)["cards"]] == [second["idea_id"]]
    stale = decision_context[0].get("/brief", params={"day": page["day"], "timezone": "UTC", "cursor": page["next_cursor"]})
    assert stale.status_code == 409
    restore(decision_context, later_rejection["id"])
    assert {card["idea_id"] for card in overview(decision_context)["cards"]} == {first["idea_id"], second["idea_id"]}


def test_new_independent_check_requires_confirmation_and_can_open_at_later_date(decision_context, monkeypatch):
    _, first = post(decision_context, FEED, "Synthetic primary assertion")
    peer = replace(FEED, id=421, username="fixture_feedback_confirmation")
    _, check = post(decision_context, peer, "Independent synthetic check")
    onward = datetime.now(UTC).date() + timedelta(days=1)
    command = prepare(decision_context, first, "later", not_before=onward.isoformat(), timezone="UTC")
    associate(decision_context, first, check, "supports")
    save(decision_context, command, 409)
    associate(decision_context, first, check, "detached")
    save(decision_context, prepare(decision_context, first, "later", not_before=onward.isoformat(), timezone="UTC"))
    associate(decision_context, first, check, "supports")
    assert overview(decision_context, project_id=first["project_id"])["cards"] == []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return brief.day_bounds(onward, "UTC")[0].astimezone(tz)

    monkeypatch.setattr(brief, "datetime", Clock)
    [returned] = overview(decision_context, day=onward.isoformat(), project_id=first["project_id"])["cards"]
    assert returned["idea_id"] == first["idea_id"] and returned["independent_confirmations"] == 1
    assert returned["priority_reasons"][0] == "Появилось новое основание после отсрочки"
    exact = selected(decision_context, returned, day=onward.isoformat(), project_id=first["project_id"])
    assert exact["priority_reasons"] == returned["priority_reasons"]
    [proof] = [row for row in exact["evidence"] if row["returned_after_feedback"]]
    assert proof["revision_id"] == check["revision_id"] and proof["excerpt"] == "Independent synthetic check"


def test_republication_with_a_different_caption_does_not_wake_a_finding(decision_context):
    _, first = post(decision_context, FEED, "First synthetic finding")
    save(decision_context, prepare(decision_context, first, "later"))
    peer = replace(FEED, id=421, username="fixture_republication")
    _, copy = post(decision_context, peer, "A different caption for the finding", project=first["project_id"])
    associate(decision_context, first, copy, "republish")
    assert overview(decision_context)["cards"] == []


def test_feed_preference_only_reorders_slots_in_the_selected_project(decision_context):
    _, earlier = post(decision_context, FEED, "Earlier finding in project")
    different = replace(FEED, id=421, username="fixture_different_project")
    _, outside = post(decision_context, different, "Finding in another project")
    preferred = replace(FEED, id=422, username="fixture_adjusted_feed")
    _, later = post(decision_context, preferred, "Later finding in project", project=earlier["project_id"])
    before = overview(decision_context)["cards"]
    assert [card["idea_id"] for card in before] == [later["idea_id"], outside["idea_id"], earlier["idea_id"]]
    draft = {"idea_id": later["idea_id"], "version": later["version"], "action": "feed", "timezone": "UTC"}
    response = decision_context[0].post("/brief/feedback/preview", headers=decision_context[1], json=draft)
    assert response.status_code == 200 and response.json()["affected_title"] == "Later finding in project"
    assert response.json()["unaffected_title"] is None
    receipt = save(decision_context, {"id": str(uuid4()), "draft": draft, "fingerprint": response.json()["fingerprint"]})
    after = overview(decision_context)["cards"]
    assert [card["idea_id"] for card in after] == [earlier["idea_id"], outside["idea_id"], later["idea_id"]]
    page = overview(decision_context, limit=1)
    paged = page["cards"]
    while page["next_cursor"]:
        page = overview(decision_context, limit=1, cursor=page["next_cursor"])
        paged.extend(page["cards"])
    assert paged == after
    restore(decision_context, receipt["id"])
    assert overview(decision_context)["cards"] == before
