from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import update
from test_brief import associate, overview, publish
from test_inbox import fixture_admin
from test_reader import COLLECTION, FEED, apply, event, register

from second_brain.capture_models import Grant
from second_brain.telegram.normalize import EventKind, MessageKey, Role


def key(item):
    return {"source_id": item["source_id"], "revision_id": item["revision_id"]}


def preview(context, event_id, member):
    client, headers, _, _ = context
    result = client.post("/brief/grouping/preview", headers=headers, json={"event_id": event_id, "member": key(member)})
    assert result.status_code == 200, result.text
    return result.json()


def command(event_id, member, result):
    return {"id": str(uuid4()), "draft": {"event_id": event_id, "member": key(member)}, "fingerprint": result["fingerprint"]}


def test_preview_preserves_manual_evidence_on_the_original_event(decision_context):
    client, headers, _, _ = decision_context
    peers = (FEED, replace(FEED, id=416, username="fixture_split"), replace(FEED, id=417, username="fixture_independent"))
    proposals = []
    for peer, title in zip(peers, ("First synthetic release", "Separate synthetic release", "Independent synthetic objection")):
        source = register(decision_context, peer)
        assert apply(decision_context, source, peer, (event(peer, text=title),)).accepted == 1
        proposals.append(publish(decision_context, source, title=title))
    main, misplaced, objection = proposals
    associate(decision_context, main, misplaced, "republish")
    associate(decision_context, main, objection, "challenges")
    initial = overview(decision_context)
    [original] = initial["cards"]
    group = client.get(f"/brief/grouping/{original['event_id']}")
    assert group.status_code == 200 and group.headers["cache-control"] == "no-store"
    assert len(group.json()["materials"]) == group.json()["publication_count"] == original["publication_count"] == 3
    result = preview(decision_context, original["event_id"], misplaced)
    assert result["remaining"]["event_id"] == original["event_id"]
    assert {row["role"] for row in result["remaining"]["materials"]} == {"primary", "challenges"}
    [detached] = result["separated"]["materials"]
    assert key(detached) == key(misplaced) and detached["role"] == "primary" and not detached["can_detach"]
    assert result["separated"]["has_proposal"]
    assert preview(decision_context, original["event_id"], misplaced)["fingerprint"] == result["fingerprint"]
    assert overview(decision_context)["cards"] == [original]
    request = command(original["event_id"], misplaced, result)
    applied = client.post("/brief/grouping", headers=headers, json=request)
    assert applied.status_code == 201, applied.text
    receipt = applied.json()
    [first, second] = overview(decision_context)["cards"]
    assert {first["event_id"], second["event_id"]} == {original["event_id"], receipt["separated_event_id"]}
    historical = overview(decision_context, idea_id=misplaced["idea_id"], version=misplaced["version"],
                          selected_as_of=initial["as_of"])["selected_card"]
    assert historical["idea_id"] == misplaced["idea_id"] and historical["event_id"] == original["event_id"]
    undo_request = {"id": str(uuid4()), "receipt_id": receipt["id"]}
    undo = client.post("/brief/grouping/undo", headers=headers, json=undo_request)
    assert undo.status_code == 201 and undo.json()["undo_id"] == receipt["id"]
    repeat_undo = client.post("/brief/grouping/undo", headers=headers, json=undo_request)
    assert repeat_undo.status_code == 200 and repeat_undo.json() == undo.json()
    repeat_confirm = client.post("/brief/grouping", headers=headers, json=request)
    assert repeat_confirm.status_code == 200 and repeat_confirm.json() == {**receipt, "undone": True}
    assert client.get(f"/brief/grouping/receipts/{receipt['id']}").json() == repeat_confirm.json()
    assert client.get("/brief/grouping/receipts/history").json() == [undo.json(), repeat_confirm.json()]
    assert overview(decision_context)["cards"] == [original]


def test_preview_separates_reference_only_forward_with_its_reply_chain(decision_context):
    client, headers, _, _ = decision_context
    primary = register(decision_context, FEED)
    forward = register(decision_context, COLLECTION, Role.COLLECTION, topic_id=4)
    other_peer = replace(COLLECTION, id=429, username="fixture_alternate_shelf")
    companion = register(decision_context, other_peer, Role.COLLECTION, topic_id=4)
    assert apply(decision_context, primary, FEED, (event(),)).accepted == 1
    address = MessageKey(FEED.id, 101)
    updates = (
        event(COLLECTION, message=201, topic_id=4, forwarded=True, original=address, text="Hidden forward text"),
        event(COLLECTION, message=202, position=13, topic_id=4, kind=EventKind.REPLY, reply_to=201, text="Direct reply"),
        event(COLLECTION, message=203, position=14, topic_id=4, kind=EventKind.REPLY, reply_to=202, text="Reply to reply"),
    )
    assert apply(decision_context, forward, COLLECTION, updates).accepted == 3
    assert apply(decision_context, companion, other_peer, (event(other_peer, message=211, topic_id=4,
                                                                forwarded=True, original=address),)).accepted == 1
    main = publish(decision_context, primary)
    [original] = overview(decision_context)["cards"]
    group = client.get(f"/brief/grouping/{original['event_id']}").json()
    [member] = [row for row in group["materials"] if row["source_id"] == str(forward[1]) and row["role"] == "selection"]
    assert member["can_detach"] and member["cause"] == "forward" and member["target"] == key(main)
    assert member["excerpt"] is None and member["title"] is None
    result = preview(decision_context, original["event_id"], member)
    assert result["remaining"]["selection_count"] == 1 and result["remaining"]["comment_count"] == 0
    assert result["separated"]["selection_count"] == 1 and result["separated"]["comment_count"] == 2
    assert not result["separated"]["has_proposal"]
    separated = result["separated"]["materials"]
    [direct] = [row for row in separated if row["role"] == "comment" and row["target"] == key(member)]
    [nested] = [row for row in separated if row["role"] == "comment" and row["target"] == key(direct)]
    assert direct["target"] == key(member) and nested["target"] == key(direct)
    request = command(original["event_id"], member, result)
    admin = fixture_admin(decision_context)
    try:
        with admin.begin() as conn:
            conn.execute(update(Grant).where(Grant.id == primary[2]).values(mode="reference"))
        assert client.post("/brief/grouping", headers=headers, json=request).status_code == 409
        with admin.begin() as conn:
            conn.execute(update(Grant).where(Grant.id == primary[2]).values(mode="analyze"))
    finally:
        admin.dispose()
    applied = client.post("/brief/grouping", headers=headers, json=request)
    assert applied.status_code == 201, applied.text
    receipt = applied.json()
    detached = client.get(f"/brief/grouping/{receipt['separated_event_id']}")
    assert detached.status_code == 200 and detached.json() == result["separated"]
    assert client.post(f"/sources/{primary[1]}/revoke", headers=headers).status_code == 200
    same_event = client.get(f"/brief/grouping/{receipt['separated_event_id']}")
    assert same_event.status_code == 200 and same_event.json()["comment_count"] == 2
    assert client.post(f"/sources/{forward[1]}/revoke", headers=headers).status_code == 200
    stale = client.post("/brief/grouping/preview", headers=headers, json={"event_id": original["event_id"], "member": key(member)})
    assert stale.status_code == 404 and "Hidden forward text" not in stale.text
    assert client.get(f"/brief/grouping/{receipt['separated_event_id']}").status_code == 404
    repeat = client.post("/brief/grouping", headers=headers, json=request)
    assert repeat.status_code == 200 and repeat.json() == receipt
    assert client.post("/brief/grouping/undo", headers=headers, json={"id": str(uuid4()), "receipt_id": receipt["id"]}).status_code == 409


def test_preview_preserves_the_scope_of_a_reply_to_an_overlapping_collection(decision_context):
    primary = register(decision_context, FEED)
    overall = register(decision_context, COLLECTION, Role.COLLECTION)
    topic = register(decision_context, COLLECTION, Role.COLLECTION, topic_id=4)
    assert apply(decision_context, primary, FEED, (event(),)).accepted == 1
    updates = (
        event(COLLECTION, message=201, topic_id=4, forwarded=True, original=MessageKey(FEED.id, 101)),
        event(COLLECTION, message=202, position=13, topic_id=4, kind=EventKind.REPLY, reply_to=201, text="Scoped reply"),
    )
    for source in (overall, topic):
        assert apply(decision_context, source, COLLECTION, updates).accepted == 2
    publish(decision_context, primary)
    [original] = overview(decision_context)["cards"]
    group = decision_context[0].get(f"/brief/grouping/{original['event_id']}").json()
    for source, other in ((overall, topic), (topic, overall)):
        [member] = [row for row in group["materials"] if row["source_id"] == str(source[1]) and row["role"] == "selection"]
        split = preview(decision_context, original["event_id"], member)
        [moved] = [row for row in split["separated"]["materials"] if row["role"] == "comment"]
        [kept] = [row for row in split["remaining"]["materials"] if row["role"] == "comment"]
        assert moved["source_id"] == str(source[1]) and moved["target"] == key(member)
        assert kept["source_id"] == str(other[1]) and kept["target"]["source_id"] == str(other[1])


@pytest.mark.parametrize("retarget_primary", [False, True])
def test_new_explicit_link_can_use_detached_publication_and_blocks_incompatible_undo(decision_context, retarget_primary):
    client, headers, _, _ = decision_context
    proposals = []
    for index in range(3):
        peer = replace(FEED, id=440 + index, username=f"fixture_regroup_{index}")
        source = register(decision_context, peer)
        assert apply(decision_context, source, peer, (event(peer, text=f"Synthetic release {index}"),)).accepted == 1
        proposals.append(publish(decision_context, source))
    anchor, member, new_member = proposals
    associate(decision_context, anchor, member, "republish")
    original = next(row for row in overview(decision_context)["cards"] if row["publication_count"] == 2)
    draft = preview(decision_context, original["event_id"], member)
    saved = client.post("/brief/grouping", headers=headers, json=command(original["event_id"], member, draft))
    assert saved.status_code == 201, saved.text
    receipt = saved.json()
    if retarget_primary:
        associate(decision_context, new_member, anchor, "republish")
    else:
        associate(decision_context, member, new_member, "republish")
    current = client.get(f"/brief/grouping/{receipt['separated_event_id']}").json()
    assert current["publication_count"] == (1 if retarget_primary else 2)
    undo = client.post("/brief/grouping/undo", headers=headers, json={"id": str(uuid4()), "receipt_id": receipt["id"]})
    assert undo.status_code == 409
    assert client.get(f"/brief/grouping/{receipt['separated_event_id']}").json() == current
