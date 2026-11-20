"""Posts made on a schedule from data at an address, for example fuel prices every morning.

A report isn't news: it is read at its time, not collected, and yesterday's post with similar numbers is no reason
to skip today's. So it has its own path to a post, and only then joins the usual moderation and publishing.
"""
import asyncio
import ipaddress
import json
import logging
import re
import socket
from datetime import date, datetime, time, timedelta
from urllib.parse import urljoin, urlsplit

import httpx
import trafilatura
from aiogram import Bot
from sqlalchemy import or_, select, update

from app.crypto import decrypt
from app.db import Session
from app.defaults import PROVIDERS, provider_of
from app.models import Item, Post, Project, Report, Source
from app.pipeline.events import add_event
from app.pipeline.parsers import FUEL_TEMPLATE, PARSERS, QUIET, ParserError, fill, placeholders
from app.pipeline.processor import notify, publish, send_for_review
from app.pipeline.rewriter import KeyInvalid, RewriteFailed, RewriteRefused, TemporaryError, compose_report
from app.pipeline.scheduling import TZ, to_local, utcnow
from app.sources import text_hash

log = logging.getLogger(__name__)

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NewsBot/1.0)"}
MAX_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
CATCH_UP = timedelta(hours=2)  # a bot that was off runs a late report, but not one from the morning in the evening
ATTEMPTS = 3
RETRY_SECONDS = 60
_tasks: set[asyncio.Task] = set()

# Default texts of earlier fuel parsers. The first asks for daily changes, which no longer exist.
OLD_FUEL_TEMPLATES = ("""<b>⛽ Ціни на пальне на Житомирщині</b>
Середні ціни по мережах АЗС станом на {date}:

• А-95+: <b>{a95_plus} грн</b> ({a95_plus_change}), мереж: {a95_plus_networks}
• А-95: <b>{a95} грн</b> ({a95_change}), мереж: {a95_networks}
• А-92: <b>{a92} грн</b> ({a92_change}), мереж: {a92_networks}
• Дизель: <b>{diesel} грн</b> ({diesel_change}), мереж: {diesel_networks}
• Газ: <b>{gas} грн</b> ({gas_change}), мереж: {gas_networks}

Найдешевший А-95: {a95_min} грн, {a95_min_net}
Найдешевший дизель: {diesel_min} грн, {diesel_min_net}""", """<b>⛽ Ціни на пальне на Житомирщині</b>
Середні ціни станом на {date} ({network_names}):

• А-95: <b>{a95} грн</b>
• А-95 преміум: <b>{a95_plus} грн</b>
• А-100: <b>{a100} грн</b>
• Дизель: <b>{diesel} грн</b>
• Преміум дизель: <b>{diesel_plus} грн</b>
• Газ: <b>{gas} грн</b>

Найдешевший А-95: {a95_min} грн, {a95_min_net}
Найдешевший дизель: {diesel_min} грн, {diesel_min_net}""", """<b>⛽ Ціни на пальне на Житомирщині</b>
Середні ціни по {networks} мережах станом на {date}. Дані: сайти {live_names} та <a href="https://24tv.ua/fuel/?city=zhytomyrska">24 Канал</a>.

• А-95: <b>{a95} грн</b>
• А-95 преміум: <b>{a95_plus} грн</b>
• А-92: <b>{a92} грн</b>
• А-100: <b>{a100} грн</b>
• Дизель: <b>{diesel} грн</b>
• Преміум дизель: <b>{diesel_plus} грн</b>
• Газ: <b>{gas} грн</b>

Найдешевший А-95: {a95_min} грн, {a95_min_net}
Найдешевший дизель: {diesel_min} грн, {diesel_min_net}
{late_note}""", """<b>⛽ Ціни на пальне на Житомирщині</b>
Середні ціни по {networks} мережах станом на {date}. Дані: <a href="https://24tv.ua/fuel/?city=zhytomyrska">24 Канал</a>.

• А-95: <b>{a95} грн</b>
• А-95 преміум: <b>{a95_plus} грн</b>
• А-92: <b>{a92} грн</b>
• Дизель: <b>{diesel} грн</b>
• Газ: <b>{gas} грн</b>

Найдешевший А-95: {a95_min} грн, {a95_min_net}
Найдешевший дизель: {diesel_min} грн, {diesel_min_net}""")

# The owner's text from the day the post got arrows. It still held blanks for links that don't exist yet,
# and would have gone straight to the channel.
OWNER_FUEL_TEXT = '<b>⛽ Ціни на пальне на Житомирщині</b>\nСередні ціни станом на {date}.\n\n• А-95: <b>{a95} грн</b>\n• А-95 преміум: <b>{a95_plus} грн</b>\n• А-92: <b>{a92} грн</b>\n• Дизель: <b>{diesel} грн</b>\n• Газ: <b>{gas} грн</b>\n\n🔗 <a href="https://24tv.ua/fuel/?city=zhytomyrska">Джерело інформації</a> \n\n📸 Бачив ДТП чи затор? <a href="ТВОЄ_ПОСИЛАННЯ_НА_БОТА">Надішли нам</a>\n🅿️ <a href="https://t.me/Berdychiv_auto">Припаркува́тись</a> | 💬 <a href="ТВОЄ_ПОСИЛАННЯ_НА_БОТА">Зв\'язок</a> | 📢 <a href="ТВОЄ_ПОСИЛАННЯ_ДЛЯ_РЕКЛАМИ">Реклама</a>'
NEW_OWNER_FUEL_TEXT = FUEL_TEMPLATE + '\n\n🅿️ <a href="https://t.me/Berdychiv_auto">Припаркува́тись</a>'


def _without_retired_values(text: str) -> str:
    """Takes out what the fuel parser no longer gives and leaves the rest of the owner's wording alone."""
    text = text.replace("сайти {live_names} та ", "")
    return re.sub(r"^.*\{(?:a100|diesel_plus)\w*\}.*\n?|^.*\{(?:late_note|stations)\}.*\n?", "", text, flags=re.M).rstrip()


async def refresh_fuel_text() -> None:
    """Moves an untouched default text to the current one. A text the owner has edited keeps its wording,
    and only loses the lines that would stop the post."""
    async with Session() as s:
        await s.execute(update(Report).where(Report.instruction.in_(OLD_FUEL_TEMPLATES)).values(instruction=FUEL_TEMPLATE))
        await s.execute(update(Report).where(Report.instruction == OWNER_FUEL_TEXT).values(instruction=NEW_OWNER_FUEL_TEXT))
        for report in (await s.scalars(select(Report).where(Report.parsers.contains("fuel_zhytomyr")))).all():
            report.instruction = _without_retired_values(report.instruction)
        await s.commit()


class ReportError(Exception):
    """The message is shown to the user as is."""


class ReportQuiet(ReportError):
    """Nothing worth a post today, which is good news rather than a failure."""


class ReportOutage(ReportError):
    """The site is unavailable right now: worth another try, unlike a wrong address or a missing key."""


async def _check_address(url: str) -> None:
    """The address comes from a user and the bot sits next to its own panel, so only the public internet is allowed."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ReportError("адреса має починатися з http:// або https://")
    try:
        found = await asyncio.get_running_loop().getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)
    except OSError as e:
        raise ReportError("сайт не знайдено") from e
    if not all(ipaddress.ip_address(info[4][0].split("%")[0]).is_global for info in found):
        raise ReportError("ця адреса не є публічною")


async def _read(url: str) -> tuple[bytes, str]:
    """Redirects are followed by hand: each one could lead to an internal address."""
    async with httpx.AsyncClient(headers=HEADERS, timeout=20) as client:
        for _ in range(MAX_REDIRECTS + 1):
            await _check_address(url)
            async with client.stream("GET", url) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["location"])
                    continue
                if response.status_code in (401, 403, 429):
                    raise ReportError("сайт не дозволяє автоматичний доступ або потрібен ключ API")
                if response.status_code >= 500:
                    raise ReportOutage(f"сайт відповів помилкою {response.status_code}")
                if response.status_code >= 400:
                    raise ReportError(f"сайт відповів помилкою {response.status_code}")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise ReportError("відповідь завелика")
                return bytes(body), response.headers.get("content-type", "")
    raise ReportError("забагато переадресацій")


def _to_text(body: bytes, content_type: str, url: str) -> str:
    text = body.decode("utf-8", errors="replace")
    try:
        return json.dumps(json.loads(text), ensure_ascii=False, indent=1)
    except ValueError:
        pass
    if "html" in content_type or text.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        return trafilatura.extract(text, url=url, include_tables=True) or ""
    return text


async def read_page(url: str) -> tuple[bytes, str]:
    try:
        return await _read(url)
    except httpx.HTTPError as e:
        raise ReportOutage("сайт недоступний") from e


async def fetch_data(url: str) -> str:
    body, content_type = await read_page(url)
    text = await asyncio.to_thread(_to_text, body, content_type, url)
    if not text.strip():
        raise ReportError("на сторінці не знайдено тексту")
    return text


def is_due(report: Report, now: datetime) -> bool:
    """`now` is local time."""
    today = now.date()
    if not report.is_active or report.last_run_on == today:
        return False
    if report.repeat == "once" and report.run_date != today:
        return False
    if (report.repeat == "weekdays" and today.weekday() > 4) or (report.repeat == "weekends" and today.weekday() < 5):
        return False
    start = datetime.combine(today, time(report.hour, report.minute), TZ)
    return timedelta(0) <= now - start <= CATCH_UP


async def claim_run(report_id: int, today: date) -> bool:
    """Atomic: a report goes out once a day however the checks overlap."""
    async with Session() as s:
        result = await s.execute(
            update(Report)
            .where(Report.id == report_id, or_(Report.last_run_on.is_(None), Report.last_run_on != today))
            .values(last_run_on=today)
        )
        await s.commit()
    return result.rowcount == 1


async def run_due(bot: Bot) -> None:
    now = to_local(utcnow())
    async with Session() as s:
        reports = (await s.scalars(select(Report).where(Report.is_active))).all()
    for report in reports:
        if is_due(report, now) and await claim_run(report.id, now.date()):
            start_delivery(bot, report.id)


def start_delivery(bot: Bot, report_id: int, attempts: int = ATTEMPTS) -> None:
    """Runs in the background: reading the data and the AI take a while, and may be retried."""
    task = asyncio.create_task(deliver(bot, report_id, attempts))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _read_text(url: str) -> str:
    body, _ = await read_page(url)
    return body.decode("utf-8", errors="replace")


async def _parser_values(key: str) -> dict[str, str]:
    parser = PARSERS.get(key)
    if parser is None:
        raise ReportError("такого парсера більше немає")
    try:
        return await parser.collect(_read_text)
    except ParserError as e:
        raise ReportError(f"{parser.label}: {e}") from e


async def _from_parsers(report: Report) -> str:
    """All or nothing: a post with half of its numbers missing would look finished but say less than promised."""
    values = {}
    for part in await asyncio.gather(*(_parser_values(key) for key in report.parser_keys)):
        values |= part
    quiet = values.pop(QUIET, "")
    if quiet and len(report.parser_keys) == 1:
        raise ReportQuiet("сьогодні ризиків немає, тому пост не виходить")
    if unknown := placeholders(report.instruction) - values.keys():
        raise ReportError("немає значень для " + ", ".join(f"{{{name}}}" for name in sorted(unknown)))
    return fill(report.instruction, values)


async def compose(report: Report, project: Project) -> str:
    if report.parser_keys:
        return await _from_parsers(report)
    provider = provider_of(project.model)
    key_enc = project.key_enc(provider)
    if not key_enc:
        raise ReportError(f"немає ключа {PROVIDERS[provider]}")
    try:
        return await compose_report(
            decrypt(key_enc), project.model, project.template, report.instruction,
            await fetch_data(report.url), report.url,
        )
    except KeyInvalid as e:
        raise ReportError(f"ключ {PROVIDERS[provider]} не працює") from e
    except RewriteRefused as e:
        raise ReportError("модель відмовилась писати цей пост") from e
    except RewriteFailed as e:
        raise ReportError(str(e)) from e


async def _store(report: Report, text: str) -> int:
    """A post needs a news item behind it. Such a source is linked to no project, so the collector never reads it."""
    now = utcnow()
    ref = f"report:{report.id}"
    async with Session() as s:
        source = await s.scalar(select(Source).where(Source.kind == "report", Source.ref == ref))
        if source is None:
            source = Source(kind="report", ref=ref, title=report.name[:256], cursor="report")
            s.add(source)
            await s.flush()
        item = Item(
            source_id=source.id, external_id=now.isoformat(), url=report.url, text=text, text_hash=text_hash(text),
            published_at=now, media="[]",
        )
        s.add(item)
        await s.flush()
        post = Post(project_id=report.project_id, item_id=item.id, text=text,
                    status="pending" if report.review else "publishing")
        s.add(post)
        add_event(s, "ready", "розсилка: чекає на модерацію" if report.review else "розсилка: готово",
                  report.project_id, text, report.name, report.url)
        await s.commit()
        return post.id


async def _fail(bot: Bot, report: Report, owner_id: int, reason: str) -> None:
    async with Session() as s:
        add_event(s, "error", f"Розсилка «{report.name}» не вийшла: {reason}", report.project_id, source=report.name)
        await s.commit()
    await notify(bot, owner_id, f"⚠️ Розсилка «{report.name}» не вийшла: {reason}")


async def deliver(bot: Bot, report_id: int, attempts: int = ATTEMPTS) -> None:
    async with Session() as s:
        report = await s.get(Report, report_id)
        project = await s.get(Project, report.project_id) if report else None
    if report is None or project is None:  # deleted in the meantime
        return
    for attempt in range(attempts):
        try:
            text = await compose(report, project)
            break
        except (ReportOutage, TemporaryError) as e:
            if attempt == attempts - 1:
                reason = str(e) if isinstance(e, ReportError) else "ШІ тимчасово недоступний або вичерпано ліміт"
                await _fail(bot, report, project.owner_id, reason)
                return
            await asyncio.sleep(RETRY_SECONDS)
        except ReportQuiet as e:
            async with Session() as s:
                add_event(s, "skip", f"Розсилка «{report.name}»: {e}", report.project_id, source=report.name)
                await s.commit()
            return
        except ReportError as e:
            await _fail(bot, report, project.owner_id, str(e))
            return
        except Exception:  # nobody awaits this task, the owner must still hear about it
            log.exception("Report %s failed", report_id)
            await _fail(bot, report, project.owner_id, "внутрішня помилка бота, деталі в його логах")
            return

    post_id = await _store(report, text)
    if report.review:
        await send_for_review(bot, post_id)
    else:
        await publish(bot, post_id)
    if report.repeat == "once":
        async with Session() as s:
            await s.execute(update(Report).where(Report.id == report_id).values(is_active=False))
            await s.commit()
