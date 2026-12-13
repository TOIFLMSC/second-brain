"""Use Telethon 1.46's authenticated envelopes without its account-wide catch-up."""

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

from telethon import TelegramClient, functions, types
from telethon.sessions import StringSession

media_request_guard: ContextVar[Callable[[], Awaitable[None]] | None] = ContextVar(
    "telegram_media_request_guard", default=None,
)


class ScopedTelegramClient(TelegramClient):
    def __init__(
        self, session: StringSession, api_id: int, api_hash: str, *,
        on_envelope: Callable[[object], None] | None = None,
        on_reconnect: Callable[[], None] | None = None,
        before_rpc: Callable[[], Awaitable[None]] | None = None,
        provisioning: bool = False,
        one_shot: bool = False,
    ) -> None:
        super().__init__(
            session, api_id, api_hash, receive_updates=on_envelope is not None, catch_up=False,
            flood_sleep_threshold=0, request_retries=5 if provisioning else 0,
            connection_retries=0 if one_shot else 1, auto_reconnect=not one_shot, raise_last_call_error=True,
        )
        self.on_envelope = on_envelope
        self.on_reconnect = on_reconnect
        self.before_rpc = before_rpc

    async def _call(
        self, sender: Any, request: Any, ordered: bool = False, flood_sleep_threshold: int | None = None,
    ) -> Any:
        if self.before_rpc is not None:
            await self.before_rpc()
        # The download iterator can call again after a timeout or DC migration.
        guard = media_request_guard.get()
        if guard is not None and isinstance(request, functions.upload.GetFileRequest):
            await guard()
        return await super()._call(sender, request, ordered=ordered, flood_sleep_threshold=flood_sleep_threshold)

    async def _on_login(self, user: types.User) -> types.User:
        # Telethon normally fetches an account-wide difference here. PostgreSQL owns our state.
        self._mb_entity_cache.set_self_user(user.id, user.bot, user.access_hash)
        self._authorized = True
        if self.on_envelope is not None:
            await self(functions.updates.GetStateRequest())
        return user

    async def _update_loop(self) -> None:
        # The pinned sender enqueues authenticated TL envelopes before its MessageBox consumes them.
        while True:
            envelope = await self._updates_queue.get()
            if self.on_envelope is not None:
                self.on_envelope(envelope)
            del envelope

    async def _handle_auto_reconnect(self) -> None:
        await super()._handle_auto_reconnect()
        if self.on_reconnect is not None:
            self.on_reconnect()
