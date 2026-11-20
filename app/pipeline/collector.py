import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db import Session
from app.defaults import AGE_OPTIONS, MIN_ITEM_LENGTH, provider_of
from app.models import Item, Post, Project, Source, project_sources
from app.pipeline.events import add_event
from app.pipeline.scheduling import is_stale, source_ages, utcnow
from app.sources import RawItem, matches_keywords, rss, text_hash
from app.sources.telegram import TelegramReader

log = logging.getLogger(__name__)


async def collect(tg: TelegramReader | None, kind: str) -> None:
    """Fetch every source of this kind that at least one active project follows, then fan new items out to them."""
    async with Session() as s:
        sources = (await s.scalars(
            select(Source).join(project_sources).join(Project).where(Project.is_active, Source.kind == kind).distinct()
        )).all()

    for source in sources:
        await collect_source(source, tg)


async def collect_source(source: Source, tg: TelegramReader | None) -> None:
    try:
        items, cursor = await _fetch(source, tg)
    except Exception as e:  # one broken source must not stop the others
        log.warning("Source %s %s failed: %s", source.kind, source.ref, e)
        async with Session() as s:
            stored = await s.get(Source, source.id)
            if stored.error != str(e)[:300]:  # a broken source fails every cycle, one line is enough
                add_event(s, "error", f"Джерело не читається: {e}", source=source.title or source.ref)
            stored.error = str(e)[:300]
            await s.commit()
        return
    await _store(source.id, items, cursor)


async def _fetch(source: Source, tg: TelegramReader | None) -> tuple[list[RawItem], str]:
    if source.kind == "telegram":
        if tg is None:
            raise RuntimeError("читач Telegram-каналів не налаштований")
        return await tg.fetch(source.ref, source.cursor)

    async with Session() as s:
        known = set((await s.scalars(
            select(Item.external_id).where(Item.source_id == source.id).order_by(Item.id.desc()).limit(500)
        )).all())
    since = utcnow() - timedelta(hours=max(AGE_OPTIONS))  # projects may differ, the exact limit is applied in _store
    return await rss.fetch(source.ref, known, first=source.cursor is None, since=since), "ok"


async def _store(source_id: int, items: list[RawItem], cursor: str) -> None:
    async with Session() as s:
        source = await s.get(Source, source_id)
        source.cursor = cursor
        source.error = None
        source.last_fetched_at = datetime.now(timezone.utc)
        projects = (await s.scalars(
            select(Project).join(project_sources)
            .where(project_sources.c.source_id == source_id, Project.is_active)
        )).all()
        max_ages = {project.id: (await source_ages(s, project))[source_id] for project in projects}

        for raw in items:
            digest = text_hash(raw.text)
            item = Item(
                source_id=source_id, external_id=raw.external_id, url=raw.url, text=raw.text, text_hash=digest,
                published_at=raw.published_at, media=json.dumps(raw.media),
            )
            try:
                async with s.begin_nested():
                    s.add(item)
            except IntegrityError:
                continue  # already stored
            if not raw.text:
                continue  # back catalogue, stored only so it counts as seen

            label = source.title or source.ref
            for project in projects:
                reason = await _reject_reason(s, project, raw, digest, max_ages[project.id])
                if reason:
                    add_event(s, "skip", reason, project.id, raw.text, label, raw.url)
                    continue
                has_key = project.key_enc(provider_of(project.model)) is not None
                s.add(Post(project_id=project.id, item_id=item.id, status="new" if has_key else "no_key"))
                add_event(s, "take", "взято в роботу" if has_key else "чекає на API-ключ",
                          project.id, raw.text, label, raw.url)
        await s.commit()


async def _reject_reason(s, project: Project, raw: RawItem, digest: str, max_age: int) -> str | None:
    if len(raw.text) < MIN_ITEM_LENGTH:
        return "надто короткий текст"
    if is_stale(raw.published_at, max_age):
        return f"застаріло: старше {max_age} год"
    if not matches_keywords(project.keywords, raw.text):
        return "не пройшло фільтр слів"
    # The same news reposted by another source this project follows.
    duplicate = await s.scalar(
        select(Post.id).join(Item).where(Post.project_id == project.id, Item.text_hash == digest).limit(1)
    )
    return "такий самий текст уже був" if duplicate else None
