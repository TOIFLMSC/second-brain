"""Telegram media for the leased source review. No general-purpose file endpoint."""

import asyncio
import base64
from dataclasses import dataclass, field

import httpx
from sqlalchemy.orm import Session, sessionmaker
from telethon import errors

from second_brain.analysis.provider import ProviderUnavailable, SubmissionDenied
from second_brain.revoke import checked_journal
from second_brain.settings import Settings
from second_brain.telegram.bridge import Bridge, RemoteDirectory
from second_brain.telegram.catalog import CatalogError, TelegramCatalog
from second_brain.telegram.directory import DirectoryError
from second_brain.telegram.mtproto_media import MediaUnavailable, MtprotoMedia
from second_brain.telegram.research_media import Scope, resolve
from second_brain.telegram.topic_photos import PhotoRequest, check_entry

MAX_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class SourceAsset:
    message: int
    mime: str
    content: bytes = field(repr=False)
    reason: str = ""


async def read_assets(factory: sessionmaker[Session], settings: Settings, request: PhotoRequest,
                      catalog: TelegramCatalog, media: MtprotoMedia) -> dict:
    def verify() -> Scope:
        with factory() as db:
            account = media.directory.account_id
            target, entries = check_entry(db, settings, request, account, publication=True)
            _, snapshot = checked_journal(db, settings.revocations, target.workspace_id)
            return Scope(target, account, snapshot.epoch, tuple(entries))

    initial = await asyncio.to_thread(verify)

    async def allowed() -> bool:
        return initial == await asyncio.to_thread(verify)

    remaining = MAX_BYTES
    items = []
    try:
        async with asyncio.timeout(125):
            for asset in await resolve(catalog, initial, allowed, analysis=True):
                data, reason = "", ""
                file = asset.original
                if file is None:
                    reason = "Вложение недоступно, изменено или формат не поддерживается"
                elif file.size > remaining:
                    reason = "Превышен объём разбора"
                else:
                    raw = await media.download_media(file.location, file.size, file.dc, "publication", allowed)
                    remaining -= len(raw)
                    data = base64.b64encode(raw).decode("ascii")
                items.append({"message": asset.message, "mime": file.mime if file else "",
                              "content": data, "reason": reason})
    except (TimeoutError, MediaUnavailable, DirectoryError, errors.RPCError):
        raise CatalogError(503, "telegram_media_unavailable") from None
    if not await allowed():
        raise CatalogError(409, "telegram_topic_changed")
    return {"items": items}


def fetch_assets(request: PhotoRequest) -> list[SourceAsset]:
    try:
        bridge = Bridge.from_env()
        if bridge:
            status, payload = RemoteDirectory(bridge).post("/catalog/topic-assets", request.model_dump(mode="json"))
            if status in (401, 403, 409):
                raise SubmissionDenied("Publication access changed")
            if status == 200:
                result = [SourceAsset(item["message"], item["mime"],
                                      base64.b64decode(item["content"], validate=True), item["reason"])
                          for item in payload["items"]]
                ids = [item.message for item in result]
                if (len(ids) == len(set(ids)) and set(ids) <= set(request.message_ids)
                        and sum(len(a.content) for a in result) <= MAX_BYTES):
                    return result
    except (httpx.HTTPError, KeyError, OSError, TypeError, ValueError):
        pass
    raise ProviderUnavailable("Telegram media unavailable")
