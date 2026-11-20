"""Photos and videos of a news item. Only items that became posts are downloaded, into data/media/<item id>/."""
import json
import logging
import mimetypes
import shutil
import time
from pathlib import Path

import httpx

from app.config import DATA_DIR
from app.models import Item
from app.sources.telegram import TelegramReader

log = logging.getLogger(__name__)

MEDIA_DIR = DATA_DIR / "media"
MAX_PHOTO_BYTES = 10 * 1024 * 1024  # Telegram's limit for a photo
MAX_VIDEO_BYTES = 50 * 1024 * 1024  # Telegram's limit for a file sent by a bot
MIN_BYTES = 2048  # smaller images are tracking pixels and icons
KEEP_DAYS = 14
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NewsBot/1.0)"}
VIDEO_KINDS = {"video/mp4", "video/quicktime"}
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v"}


def files(item_id: int) -> list[Path]:
    folder = MEDIA_DIR / str(item_id)
    return sorted(folder.iterdir(), key=lambda p: int(p.stem)) if folder.is_dir() else []


def is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_SUFFIXES


async def _download_url(client: httpx.AsyncClient, url: str, target: Path) -> bool:
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        kind = response.headers.get("content-type", "").split(";")[0].strip()
        if kind in VIDEO_KINDS:
            limit = MAX_VIDEO_BYTES
        elif kind.startswith("image/") and kind != "image/svg+xml":
            limit = MAX_PHOTO_BYTES
        else:
            return False
        data = bytearray()
        async for chunk in response.aiter_bytes():
            data += chunk
            if len(data) > limit:
                return False
    if len(data) < MIN_BYTES:
        return False
    target.with_suffix(mimetypes.guess_extension(kind) or ".jpg").write_bytes(data)
    return True


async def fetch(item: Item, tg: TelegramReader | None) -> int:
    """Downloads the item's media. Returns how many files could not be fetched: the post goes on without them."""
    refs = json.loads(item.media or "[]")
    if not refs or files(item.id):
        return 0
    folder = MEDIA_DIR / str(item.id)
    folder.mkdir(parents=True, exist_ok=True)

    failed = 0
    if item.source.kind == "telegram":
        if tg is None:
            return len(refs)
        try:
            saved = await tg.download_media(item.source.ref, [int(ref) for ref in refs], folder, MAX_VIDEO_BYTES)
        except Exception as e:  # media is an extra, the news must go on
            log.warning("Can't download media of item %s: %s", item.id, e)
            saved = 0
        failed = len(refs) - saved
    else:
        async with httpx.AsyncClient(headers=HEADERS, timeout=20, follow_redirects=True) as client:
            for index, url in enumerate(refs):
                try:
                    if not await _download_url(client, url, folder / str(index)):
                        failed += 1
                except httpx.HTTPError as e:
                    log.warning("Can't download %s: %s", url, e)
                    failed += 1
    return failed


def prune() -> None:
    if not MEDIA_DIR.is_dir():
        return
    border = time.time() - KEEP_DAYS * 86400
    for folder in MEDIA_DIR.iterdir():
        if folder.stat().st_mtime < border:
            shutil.rmtree(folder, ignore_errors=True)
