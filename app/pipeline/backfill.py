"""Fills a channel with current news it hasn't got yet.

Normally a news item is handled once, so a channel added later would never receive what the bot has already seen.
Here the sources are read again and such items get a post addressed to that one channel only.
"""
import asyncio
import json
import logging
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func, select

from app.db import Session
from app.defaults import MIN_ITEM_LENGTH, provider_of
from app.models import Item, Post, Project, Source
from app.pipeline.collector import collect_source
from app.pipeline.events import add_event
from app.pipeline.rewriter import SKIP_REASONS
from app.pipeline.scheduling import is_stale, source_ages, utcnow
from app.sources import RawItem, matches_keywords, rss, text_hash
from app.sources.telegram import TelegramReader

log = logging.getLogger(__name__)

MAX_POSTS = 30  # keeps a new channel from eating the AI quota; the newest news goes first
_tasks: set[asyncio.Task] = set()


def start_rescan(project_id: int, destination_id: int, tg: TelegramReader | None) -> None:
    """Runs in the background: reading sources takes a while. The result goes to the journal."""
    task = asyncio.create_task(rescan(project_id, destination_id, tg))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def rescan(project_id: int, destination_id: int, tg: TelegramReader | None) -> None:
    async with Session() as s:
        project = await s.get(Project, project_id)
        destination = next((d for d in project.destinations if d.id == destination_id), None) if project else None
        if destination is None:
            return
        destination.connected_at = destination.connected_at or utcnow()
        max_ages = await source_ages(s, project)
        await s.commit()

    read = 0
    for source in project.sources:
        await collect_source(source, tg)  # regular news first, so they reach every channel and every project
        try:
            raw = await _read_again(source, tg, utcnow() - timedelta(hours=max_ages[source.id]))
        except Exception as e:  # the regular cycle reports broken sources, this only has to go on
            log.warning("Rescan of %s %s failed: %s", source.kind, source.ref, e)
            continue
        await _remember(source.id, raw)
        read += 1

    count = await _queue(project_id, destination_id, destination.connected_at, max_ages)
    async with Session() as s:
        add_event(s, "take", f"Канал «{destination.title}»: прочитано джерел {read} з {len(project.sources)}, "
                             f"передано на перевірку ШІ новин: {count}", project_id)
        await s.commit()


async def _read_again(source: Source, tg: TelegramReader | None, since: datetime) -> list[RawItem]:
    if source.kind == "telegram":
        if tg is None:
            raise RuntimeError("читач Telegram-каналів не налаштований")
        items, _ = await tg.fetch(source.ref, None)
        return items
    return await rss.fetch(source.ref, set(), first=False, since=since)


async def _remember(source_id: int, raw_items: list[RawItem]) -> None:
    """Saves what the bot skipped earlier: entries it stored without text, or never read at all."""
    raw_items = [raw for raw in raw_items if raw.text]
    async with Session() as s:
        known = {item.external_id: item for item in (await s.scalars(
            select(Item).where(Item.source_id == source_id, Item.external_id.in_([r.external_id for r in raw_items]))
        )).all()}
        for raw in raw_items:
            item = known.get(raw.external_id)
            if item is None:
                s.add(Item(
                    source_id=source_id, external_id=raw.external_id, url=raw.url, text=raw.text,
                    text_hash=text_hash(raw.text), published_at=raw.published_at, media=json.dumps(raw.media),
                ))
                continue
            if not item.text:
                item.text, item.text_hash = raw.text, text_hash(raw.text)
            item.published_at = item.published_at or raw.published_at
            if not json.loads(item.media or "[]"):  # stored before pictures were kept
                item.media = json.dumps(raw.media)
        await s.commit()


def _may_repeat(post: Post, connected_at: datetime) -> bool:
    """Handled before the channel was connected: published elsewhere, or dropped only because another channel
    had it. Later posts already went to this channel too, and every other decision stays in force."""
    if (post.published_at or post.created_at) >= connected_at:
        return False
    return post.status == "published" or (post.status == "skipped" and post.error == SKIP_REASONS["SKIP_DUPLICATE"])


async def _queue(project_id: int, destination_id: int, connected_at: datetime, max_ages: dict[int, int]) -> int:
    since = utcnow() - timedelta(hours=max(max_ages.values(), default=0))
    async with Session() as s:
        project = await s.get(Project, project_id)
        posts = defaultdict(list)
        for post in (await s.scalars(select(Post).where(Post.project_id == project_id))).all():
            posts[post.item_id].append(post)
        items = (await s.scalars(
            select(Item)
            .where(
                Item.source_id.in_([src.id for src in project.sources]),
                func.coalesce(Item.published_at, Item.created_at) >= since,
            )
            .order_by(func.coalesce(Item.published_at, Item.created_at).desc())
        )).all()

        has_key = project.key_enc(provider_of(project.model)) is not None
        seen, count = set(), 0
        for item in items:
            if count == MAX_POSTS:
                break
            if len(item.text) < MIN_ITEM_LENGTH or item.text_hash in seen:
                continue
            if is_stale(item.published_at or item.created_at, max_ages[item.source_id]):
                continue
            if not matches_keywords(project.keywords, item.text):
                continue
            existing = posts[item.id]
            if any(p.destination_id == destination_id for p in existing):
                continue
            if not all(_may_repeat(p, connected_at) for p in existing if p.destination_id == 0):
                continue
            seen.add(item.text_hash)
            s.add(Post(
                project_id=project_id, item_id=item.id, destination_id=destination_id,
                status="new" if has_key else "no_key",
            ))
            add_event(s, "take", "взято для нового каналу", project_id, item.text,
                      item.source.title or item.source.ref, item.url)
            count += 1
        await s.commit()
    return count
