"""The journal shown in the panel: every decision about a news item, including those that produce no post."""
import re
from datetime import timedelta

from sqlalchemy import delete

from app.db import Session
from app.models import Event, Post
from app.pipeline.scheduling import utcnow

KEEP_DAYS = 14
TITLE_CHARS = 200


def first_line(text: str) -> str:
    plain = re.sub(r"<[^>]+>", "", text)
    return next((line.strip() for line in plain.splitlines() if line.strip()), "")[:TITLE_CHARS]


def add_event(
    s, kind: str, reason: str, project_id: int | None = None, text: str = "", source: str = "", url: str = "",
) -> None:
    s.add(Event(
        kind=kind, reason=reason[:512], project_id=project_id, title=first_line(text), source=source[:256], url=url,
    ))


def post_event(s, post: Post, kind: str, reason: str) -> None:
    source = post.item.source
    add_event(s, kind, reason, post.project_id, post.item.text, source.title or source.ref, post.item.url)


async def prune_events() -> None:
    async with Session() as s:
        await s.execute(delete(Event).where(Event.created_at < utcnow() - timedelta(days=KEEP_DAYS)))
        await s.commit()
