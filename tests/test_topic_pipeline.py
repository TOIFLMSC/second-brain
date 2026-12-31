from datetime import UTC, datetime, timedelta

from second_brain.telegram.catalog import PrivateHistoryMessage
from second_brain.telegram.topic_blocks import entry_prefix


def item(n, second, *, album=None, reply=None, forward=True):
    return PrivateHistoryMessage(
        id=n, occurred_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=second),
        origin=f"https://t.me/c/99/1/{n}", body="example message",
        forwarded=forward, reply_to=reply, reply_origin=None, grouped_id=album,
    )


def test_group_only_contiguous_forwards_and_albums():
    group = [item(1, 0), item(5, 2, album=77), item(7, 6, album=77)]
    for end in [item(8, 9), item(8, 7, reply=1), item(8, 7, forward=False)]:
        assert entry_prefix([*group, end, item(10, 7, album=77)]) == group
    assert entry_prefix([item(1, 1), item(2, 1)]) == [item(1, 1), item(2, 1)]
    assert entry_prefix([item(1, 3), item(2, 0)]) == [item(1, 3)]


def test_media_identity_including_legacy_edit():
    from second_brain.telegram.topic_photos import matches_snapshot

    legacy = item(4, 0)
    live = legacy.model_copy(update={"photo_id": 41})
    assert matches_snapshot(legacy, live, False)
    assert not matches_snapshot(legacy, live, True)
    assert not matches_snapshot(live, live.model_copy(update={"photo_id": 42}), False)
    assert matches_snapshot(live, live, True)


def test_ocr_rejects_missing_or_reordered_photos():
    from types import SimpleNamespace

    import pytest

    from second_brain.analysis.extract import AnalysisInvalid
    from second_brain.telegram.topic_photos import Transcript, Transcripts, recognize

    def wrong(*args, **kwargs):
        return Transcripts(items=[Transcript(message_id=2, text="A"), Transcript(message_id=1, text="B")])

    host = SimpleNamespace(provider=SimpleNamespace(structured=wrong), permit=None)
    with pytest.raises(AnalysisInvalid):
        recognize(host, {1: "a", 2: "b"})


def test_plan_can_use_docs_but_never_an_owner_request():
    from second_brain.telegram.local_research import Report, output_schema

    data = {"catalog": [{"project": 1}], "post": {1: "Example post"}, "evidence": [
        {"project": 1, "ref": 1, "kind": "request"},
        {"project": 1, "ref": 2, "kind": "spec"},
        {"project": 1, "ref": 3, "kind": "test"},
        {"project": None, "ref": 4, "kind": "global"},
    ]}
    defs = output_schema(Report, data)["$defs"]
    assert defs["Plan"]["properties"]["primary"]["enum"] == [2, 3]
    assert defs["Application"]["properties"]["primary"]["enum"] == [3]
    data["evidence"] = data["evidence"][:1]
    assert output_schema(Report, data)["properties"]["applications"]["maxItems"] == 0
