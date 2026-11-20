"""Publishing time helpers. Stored datetimes are naive UTC; users see and type local time (settings.timezone)."""
import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.config import settings
from app.models import Post, Project, project_sources

TZ = ZoneInfo(settings.timezone)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_local(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc).astimezone(TZ)


def from_local(day: date, at: time) -> datetime:
    return datetime.combine(day, at, TZ).astimezone(timezone.utc).replace(tzinfo=None)


def fmt(dt: datetime) -> str:
    local = to_local(dt)
    today = to_local(utcnow()).date()
    if local.date() == today:
        return f"сьогодні о {local:%H:%M}"
    if local.date() == today + timedelta(days=1):
        return f"завтра о {local:%H:%M}"
    return f"{local:%d.%m о %H:%M}"


def window_label(start: int, end: int) -> str:
    return "цілодобово" if (start, end) == (0, 24) else f"{start:02d}:00–{end:02d}:00"


def interval_label(minutes: int) -> str:
    if not minutes:
        return "без обмежень"
    return f"{minutes // 60} год" if minutes % 60 == 0 else f"{minutes} хв"


def fit_window(when: datetime, project: Project) -> datetime:
    """Move a moment that falls outside the posting window to the start of the next window."""
    start, end = project.window_start, project.window_end
    if (start, end) == (0, 24):
        return when
    local = to_local(when)
    if start <= local.hour < end:
        return when
    day = local.date() if local.hour < start else local.date() + timedelta(days=1)
    return from_local(day, time(start))


def is_stale(published_at: datetime | None, max_age_hours: int) -> bool:
    """A news item with an unknown date is not stale: the AI judges it by its content."""
    return published_at is not None and published_at < utcnow() - timedelta(hours=max_age_hours)


async def own_ages(s, project_id: int) -> dict[int, int | None]:
    """The age limits set for single sources of a project, by source id. None: no limit of its own."""
    rows = await s.execute(
        select(project_sources.c.source_id, project_sources.c.max_age_hours)
        .where(project_sources.c.project_id == project_id)
    )
    return dict(rows.all())


async def source_ages(s, project: Project) -> dict[int, int]:
    """How many hours the news of each source of a project stays current."""
    return {source_id: hours or project.max_age_hours for source_id, hours in (await own_ages(s, project.id)).items()}


async def next_slot(s, project: Project) -> datetime:
    """Earliest moment that keeps the project's interval after the last published/queued post."""
    last_published = await s.scalar(select(func.max(Post.published_at)).where(Post.project_id == project.id))
    last_queued = await s.scalar(
        select(func.max(Post.publish_at))
        .where(Post.project_id == project.id, Post.status.in_(("scheduled", "publishing")))
    )
    slot = utcnow()
    last = max(filter(None, [last_published, last_queued]), default=None)
    if last and project.post_interval:
        slot = max(slot, last + timedelta(minutes=project.post_interval))
    return fit_window(slot, project)


def tomorrow_morning(project: Project) -> datetime:
    hour = 9 if (project.window_start, project.window_end) == (0, 24) else project.window_start
    return from_local(to_local(utcnow()).date() + timedelta(days=1), time(hour))


_TIME_RE = re.compile(r"^(?:(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?\s+)?(\d{1,2})[:.](\d{2})$")


def parse_local_time(value: str) -> datetime | None:
    """'18:30' (today, or tomorrow if already past), '31.10 18:30', '31.10.2026 18:30' -> naive UTC."""
    m = _TIME_RE.match(value.strip())
    if not m:
        return None
    day_s, month_s, year_s, hour_s, minute_s = m.groups()
    now_local = to_local(utcnow())
    try:
        at = time(int(hour_s), int(minute_s))
        if day_s:
            day = date(int(year_s) if year_s else now_local.year, int(month_s), int(day_s))
        else:
            day = now_local.date()
    except ValueError:
        return None
    when = from_local(day, at)
    if when <= utcnow():
        if day_s:
            return None  # an explicit date in the past
        when = from_local(day + timedelta(days=1), at)
    return when
