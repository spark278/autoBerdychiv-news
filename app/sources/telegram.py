import logging
from collections import defaultdict
from pathlib import Path

from telethon import TelegramClient

from app.config import settings
from app.sources import RawItem

log = logging.getLogger(__name__)

MAX_PER_FETCH = 50


class TelegramReader:
    """Reads public channels through a service user account (bots can't read channels they don't admin)."""

    def __init__(self, client: TelegramClient):
        self.client = client

    @classmethod
    async def create(cls) -> "TelegramReader | None":
        if not (settings.tg_api_id and settings.tg_api_hash):
            log.warning("TG_API_ID/TG_API_HASH not set: Telegram sources are disabled")
            return None
        client = TelegramClient(settings.tg_session_path, settings.tg_api_id, settings.tg_api_hash)
        await client.connect()
        if not await client.is_user_authorized():
            log.warning("Service account is not logged in, run `python -m app.login`: Telegram sources are disabled")
            await client.disconnect()
            return None
        return cls(client)

    async def resolve(self, username: str) -> str:
        """Check that a public channel exists; returns its title."""
        entity = await self.client.get_entity(username)
        return getattr(entity, "title", None) or username

    async def fetch(self, username: str, cursor: str | None) -> tuple[list[RawItem], str]:
        # get_input_entity uses the session cache, so we don't hit the strict ResolveUsername limit every cycle.
        entity = await self.client.get_input_entity(username)
        last_id = int(cursor) if cursor else 0
        # On the first fetch min_id=0 gives the latest posts; the collector drops those that are too old.
        messages = await self.client.get_messages(entity, limit=MAX_PER_FETCH, min_id=last_id)

        # An album is several messages sharing grouped_id, and only one of them carries the text.
        albums = defaultdict(list)
        for m in messages:
            if m.grouped_id and (m.photo or m.video):
                albums[m.grouped_id].append(m.id)

        items = [
            RawItem(
                external_id=str(m.id), url=f"https://t.me/{username}/{m.id}", text=m.message,
                published_at=m.date.replace(tzinfo=None),
                media=(
                    [str(i) for i in sorted(albums[m.grouped_id])] if m.grouped_id
                    else [str(m.id)] if m.photo or m.video else []
                ),
            )
            for m in reversed(messages)
            if m.message
        ]
        newest = max((m.id for m in messages), default=last_id)
        return items, str(newest)

    async def recent(self, username: str, limit: int) -> list[str]:
        """Latest post texts of a public channel."""
        messages = await self.client.get_messages(username, limit=limit)
        return [m.message for m in messages if m.message]

    async def download_media(self, username: str, message_ids: list[int], folder: Path, max_bytes: int) -> int:
        """Saves photos and videos of these messages as 0.jpg, 1.mp4... Returns how many were saved.
        A larger file than `max_bytes` is left out before spending time on it."""
        messages = await self.client.get_messages(username, ids=message_ids)
        saved = 0
        for m in messages:
            if not m or not (m.photo or m.video) or (m.video and m.file.size > max_bytes):
                continue
            if await self.client.download_media(m, file=str(folder / str(saved))):
                saved += 1
        return saved

    async def close(self) -> None:
        await self.client.disconnect()
