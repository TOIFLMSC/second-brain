import asyncio
from datetime import UTC, datetime

import pytest
from telethon import errors, functions, types, utils

from second_brain.telegram import catalog as catalog_module
from second_brain.telegram.catalog import CatalogError, CatalogRequest, TelegramCatalog
from second_brain.telegram.mtproto_directory import MtprotoDirectory

STAMP = datetime(2026, 1, 1, tzinfo=UTC)
FORBIDDEN = types.ChannelForbidden(20, 120, "Unavailable", broadcast=True)


def channel(peer_id, *, access_hash=100):
    return types.Channel(
        peer_id, "Fixture", types.ChatPhotoEmpty(), STAMP,
        username=f"fixture_{peer_id}", broadcast=True, access_hash=access_hash,
    )


def dialogs(*entities, more=True):
    rows, messages, chats, users = [], [], [], []
    for entity in entities:
        if isinstance(entity, (types.User, types.UserEmpty)):
            peer = types.PeerUser(entity.id)
            users.append(entity)
        else:
            peer = types.PeerChannel(entity.id)
            chats.append(entity)
        rows.append(types.Dialog(peer, entity.id, 0, 0, 0, 0, 0, 0, types.PeerNotifySettings()))
        messages.append(types.Message(entity.id, peer, STAMP, "Synthetic"))
    if more:
        return types.messages.DialogsSlice(len(rows) + 1, rows, messages, chats, users)
    return types.messages.Dialogs(rows, messages, chats, users)


def test_forbidden_tail_uses_previous_dialog_and_keeps_following_sources(monkeypatch):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 3)
    assert not hasattr(FORBIDDEN, "username")
    assert isinstance(utils.get_input_peer(FORBIDDEN), types.InputPeerChannel)
    first = channel(10)
    calls = []

    async def rpc(request):
        assert isinstance(request, functions.messages.GetDialogsRequest)
        calls.append(request)
        if isinstance(request.offset_peer, types.InputPeerEmpty):
            assert not request.exclude_pinned
            return dialogs(first, types.UserEmpty(11), FORBIDDEN)
        if request.offset_peer == utils.get_input_peer(FORBIDDEN):
            raise errors.ChannelPrivateError(request)
        assert request.exclude_pinned
        assert (request.offset_peer, request.offset_id, request.offset_date) == (
            utils.get_input_peer(first), first.id, STAMP,
        )
        return dialogs(first, FORBIDDEN, channel(30))

    async def exercise():
        catalog = TelegramCatalog(MtprotoDirectory(rpc, 1))
        page = await catalog.page(CatalogRequest())
        assert [item.peer_id for item in page.items] == ["10"]
        assert page.next_cursor
        assert ("channel", "20") not in catalog.channels
        following = await catalog.page(CatalogRequest(cursor=page.next_cursor))
        assert [item.peer_id for item in following.items] == ["30"]
        assert len(calls) == 2

    asyncio.run(exercise())


def test_overlap_excludes_delivered_channels_even_without_top_message(monkeypatch):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 4)
    first, missing = channel(10), channel(11)
    initial = dialogs(first, missing, channel(12, access_hash=None), FORBIDDEN)
    initial.messages.pop(1)

    async def rpc(request):
        if isinstance(request.offset_peer, types.InputPeerEmpty):
            return initial
        assert request.offset_peer == utils.get_input_peer(first)
        return dialogs(first, missing, FORBIDDEN, channel(30), more=False)

    async def exercise():
        catalog = TelegramCatalog(MtprotoDirectory(rpc, 1))
        page = await catalog.page(CatalogRequest())
        assert [item.peer_id for item in page.items] == ["10", "11"]
        following = await catalog.page(CatalogRequest(cursor=page.next_cursor))
        assert [item.peer_id for item in following.items] == ["30"]
        assert following.next_cursor is None

    asyncio.run(exercise())


@pytest.mark.parametrize("missing", ["min", "username"])
def test_newly_eligible_channel_in_overlap_is_returned(monkeypatch, missing):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 3)
    first, unavailable = channel(10), channel(11)
    if missing == "min":
        unavailable.min = True
    else:
        unavailable.username = None
    initial = dialogs(first, unavailable, FORBIDDEN)
    initial.messages.pop(1)

    async def rpc(request):
        if isinstance(request.offset_peer, types.InputPeerEmpty):
            return initial
        assert request.offset_peer == utils.get_input_peer(first)
        return dialogs(first, channel(11), FORBIDDEN, more=False)

    async def exercise():
        catalog = TelegramCatalog(MtprotoDirectory(rpc, 1))
        page = await catalog.page(CatalogRequest())
        assert [item.peer_id for item in page.items] == ["10"]
        following = await catalog.page(CatalogRequest(cursor=page.next_cursor))
        assert [item.peer_id for item in following.items] == ["11"]
        assert following.next_cursor is None

    asyncio.run(exercise())


def test_overlap_survives_another_page_without_top_message(monkeypatch):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 3)
    first, missing, second = channel(10), channel(11), channel(12)
    initial = dialogs(first, missing, FORBIDDEN)
    initial.messages.pop(1)
    repeated = dialogs(second, missing, FORBIDDEN)
    repeated.messages.pop(1)

    async def rpc(request):
        if isinstance(request.offset_peer, types.InputPeerEmpty):
            return initial
        if request.offset_peer == utils.get_input_peer(first):
            return repeated
        assert request.offset_peer == utils.get_input_peer(second)
        return dialogs(missing, channel(30), more=False)

    async def exercise():
        catalog = TelegramCatalog(MtprotoDirectory(rpc, 1))
        page = await catalog.page(CatalogRequest())
        assert [item.peer_id for item in page.items] == ["10", "11"]
        page = await catalog.page(CatalogRequest(cursor=page.next_cursor))
        assert [item.peer_id for item in page.items] == ["12"]
        page = await catalog.page(CatalogRequest(cursor=page.next_cursor))
        assert [item.peer_id for item in page.items] == ["30"]
        assert page.next_cursor is None

    asyncio.run(exercise())


@pytest.mark.parametrize("all_pinned", [False, True])
@pytest.mark.parametrize("repeat", [None, "slice", "final"])
def test_pinned_page_advances_once_with_empty_offset(monkeypatch, all_pinned, repeat):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 2)
    first = channel(10)
    tail = channel(11) if all_pinned else FORBIDDEN
    initial = dialogs(first, tail)
    initial.dialogs[0].pinned = True
    initial.dialogs[1].pinned = all_pinned
    calls = []

    async def rpc(request):
        calls.append(request)
        assert isinstance(request.offset_peer, types.InputPeerEmpty)
        assert request.offset_id == 0 and request.offset_date is None
        if len(calls) == 1:
            assert not request.exclude_pinned
            return initial
        assert request.exclude_pinned
        if repeat == "slice":
            return initial
        if repeat == "final":
            return types.messages.Dialogs(initial.dialogs, initial.messages, initial.chats, initial.users)
        return dialogs(first, channel(30), more=False)

    async def exercise():
        catalog = TelegramCatalog(MtprotoDirectory(rpc, 1))
        page = await catalog.page(CatalogRequest())
        assert [item.peer_id for item in page.items] == (["10", "11"] if all_pinned else ["10"])
        assert page.next_cursor
        request = CatalogRequest(cursor=page.next_cursor)
        if repeat:
            with pytest.raises(CatalogError, match="telegram_catalog_unavailable") as failure:
                await catalog.page(request)
            assert failure.value.status == 503
            assert list(catalog.cursors) == [page.next_cursor]
        else:
            following = await catalog.page(request)
            assert [item.peer_id for item in following.items] == ["30"]
            assert following.next_cursor is None
        assert len(calls) == 2

    asyncio.run(exercise())


@pytest.mark.parametrize("all_pinned", [False, True])
def test_pinned_fallback_cannot_restart_after_regular_offset(monkeypatch, all_pinned):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 2)
    first = channel(10)
    later = dialogs(channel(11), FORBIDDEN)
    later.dialogs[0].pinned = True
    later.dialogs[1].pinned = all_pinned

    async def rpc(request):
        if not request.exclude_pinned:
            return dialogs(FORBIDDEN, first)
        assert request.offset_peer == utils.get_input_peer(first)
        return later

    async def exercise():
        catalog = TelegramCatalog(MtprotoDirectory(rpc, 1))
        page = await catalog.page(CatalogRequest())
        with pytest.raises(CatalogError, match="telegram_catalog_unavailable") as failure:
            await catalog.page(CatalogRequest(cursor=page.next_cursor))
        assert failure.value.status == 503
        assert list(catalog.cursors) == [page.next_cursor]

    asyncio.run(exercise())


@pytest.mark.parametrize("repeat", [False, True])
def test_no_safe_progress_fails_without_new_cursor(monkeypatch, repeat):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 2)
    page = dialogs(channel(10) if repeat else types.UserEmpty(1), FORBIDDEN)
    calls = []

    async def rpc(request):
        calls.append(request)
        return page

    async def exercise():
        catalog = TelegramCatalog(MtprotoDirectory(rpc, 1))
        cursor = None
        if repeat:
            first = await catalog.page(CatalogRequest())
            cursor = first.next_cursor
            assert cursor
        with pytest.raises(CatalogError, match="telegram_catalog_unavailable") as failure:
            await catalog.page(CatalogRequest(cursor=cursor))
        assert failure.value.status == 503
        assert len(calls) == 1 + repeat
        assert list(catalog.cursors) == ([cursor] if repeat else [])

    asyncio.run(exercise())


def test_repeated_anchor_is_rejected_even_when_overlap_changes(monkeypatch):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 3)
    anchor, tail = channel(10), channel(11)

    async def rpc(request):
        result = dialogs(anchor, tail, FORBIDDEN)
        result.messages.pop(1)
        if request.exclude_pinned:
            assert request.offset_peer == utils.get_input_peer(anchor)
            result.dialogs.pop(1)
            result.dialogs.append(dialogs(types.UserEmpty(13)).dialogs[0])
        return result

    async def exercise():
        catalog = TelegramCatalog(MtprotoDirectory(rpc, 1))
        initial = await catalog.page(CatalogRequest())
        assert [item.peer_id for item in initial.items] == ["10", "11"]
        with pytest.raises(CatalogError, match="telegram_catalog_unavailable"):
            await catalog.page(CatalogRequest(cursor=initial.next_cursor))
        assert list(catalog.cursors) == [initial.next_cursor]

    asyncio.run(exercise())


def test_personal_offsets_keep_three_request_limit(monkeypatch):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 2)
    personal = types.User(1, is_self=True)
    offsets = []

    async def rpc(request):
        offsets.append(request.offset_peer)
        if len(offsets) == 1:
            return dialogs(personal, FORBIDDEN)
        if len(offsets) <= 3:
            return dialogs(types.User(len(offsets), access_hash=100), FORBIDDEN)
        return dialogs(channel(30), more=False)

    async def exercise():
        catalog = TelegramCatalog(MtprotoDirectory(rpc, personal.id))
        page = await catalog.page(CatalogRequest(query="fixture"))
        assert page.items == [] and page.next_cursor
        assert offsets == [types.InputPeerEmpty(), types.InputPeerSelf(), types.InputPeerUser(2, 100)]
        following = await catalog.page(CatalogRequest(query="fixture", cursor=page.next_cursor))
        assert offsets[-1] == types.InputPeerUser(3, 100)
        assert [item.peer_id for item in following.items] == ["30"]
        assert following.next_cursor is None

    asyncio.run(exercise())


@pytest.mark.parametrize("forbidden_first", [False, True])
def test_conflicting_channel_cannot_be_listed_or_anchor_page(monkeypatch, forbidden_first):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 2)
    first = channel(10)
    initial = dialogs(first, FORBIDDEN)
    initial.chats.insert(2 if forbidden_first else 1, channel(20))

    async def rpc(request):
        if not request.exclude_pinned:
            return initial
        assert request.offset_peer == utils.get_input_peer(first)
        return dialogs(channel(30), more=False)

    async def exercise():
        catalog = TelegramCatalog(MtprotoDirectory(rpc, 1))
        page = await catalog.page(CatalogRequest())
        assert [item.peer_id for item in page.items] == ["10"]
        assert ("channel", "20") not in catalog.channels
        assert page.next_cursor
        following = await catalog.page(CatalogRequest(cursor=page.next_cursor))
        assert [item.peer_id for item in following.items] == ["30"]
        assert following.next_cursor is None

    asyncio.run(exercise())


@pytest.mark.parametrize("loss", ["private_error", "forbidden", "forbidden_first", "forbidden_last"])
def test_direct_access_loss_rejects_previously_visible_channel(loss):
    async def rpc(request):
        if isinstance(request, functions.messages.GetDialogsRequest):
            return dialogs(channel(20), channel(30), more=False)
        assert isinstance(request, functions.channels.GetChannelsRequest)
        if request.id[0].channel_id == FORBIDDEN.id:
            if loss == "private_error":
                raise errors.ChannelPrivateError(request)
            if loss == "forbidden_first":
                return types.messages.Chats([FORBIDDEN, channel(20)])
            if loss == "forbidden_last":
                return types.messages.Chats([channel(20), FORBIDDEN])
            return types.messages.Chats([FORBIDDEN])
        return types.messages.Chats([FORBIDDEN, channel(30)])

    async def exercise():
        catalog = TelegramCatalog(MtprotoDirectory(rpc, 1))
        page = await catalog.page(CatalogRequest())
        with pytest.raises(CatalogError, match="telegram_catalog_source_unavailable") as failure:
            await catalog.refresh_peer(page.items[0])
        assert failure.value.status == 404
        item, _ = await catalog.refresh_peer(page.items[1])
        assert item.peer_id == "30"

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("error", "expected", "status"),
    [
        (errors.AuthKeyUnregisteredError, "telegram_session_unavailable", 503),
        (errors.FloodWaitError, "telegram_rate_limited", 429),
        (errors.ChannelPrivateError, "telegram_catalog_source_unavailable", 404),
    ],
)
def test_continuation_propagates_rpc_error_without_retry(monkeypatch, error, expected, status):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 2)
    calls = []

    async def rpc(request):
        calls.append(request)
        if len(calls) == 1:
            return dialogs(FORBIDDEN, channel(10))
        if error is errors.FloodWaitError:
            raise error(request, capture=30)
        raise error(request)

    async def exercise():
        catalog = TelegramCatalog(MtprotoDirectory(rpc, 1))
        first = await catalog.page(CatalogRequest())
        with pytest.raises(CatalogError, match=expected) as failure:
            await catalog.page(CatalogRequest(cursor=first.next_cursor))
        assert failure.value.status == status
        assert len(calls) == 2
        assert list(catalog.cursors) == [first.next_cursor]

    asyncio.run(exercise())


def test_catalog_does_not_swallow_cancellation():
    async def rpc(request):
        raise asyncio.CancelledError()

    catalog = TelegramCatalog(MtprotoDirectory(rpc, 1))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(catalog.page(CatalogRequest()))
    assert not catalog.cursors
