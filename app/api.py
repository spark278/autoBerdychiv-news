"""HTTP API and web page of the panel. Runs inside the bot process, because publishing and checking sources
need its live Telegram connections. Listens on 127.0.0.1 only; the public web panel comes through a tunnel.

Who is calling: the Telegram Mini App sends the init data signed by Telegram, so every allowed user works with
their own projects.
"""
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot
from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web
from sqlalchemy import func, or_, select, update

from app.config import settings
from app.crypto import encrypt
from app.db import Session
from app.defaults import (
    AGE_OPTIONS, DEFAULT_TEMPLATE, INTERVAL_OPTIONS, MAX_DESTINATIONS_PER_PROJECT, MAX_PROJECTS_PER_USER,
    MAX_REPORTS_PER_PROJECT, MAX_SOURCES_PER_PROJECT, MODELS, PROVIDERS, REPORT_REPEATS, WINDOW_OPTIONS, provider_of,
)
from app.models import Destination, Event, Post, Project, Report, User, project_sources
from app.pipeline import media, reports
from app.pipeline.backfill import start_rescan
from app.pipeline.events import post_event
from app.pipeline.parsers import PARSERS, placeholders
from app.pipeline.processor import claim, project_stats, requeue_no_key, rewrite_post, schedule_post, start_publish
from app.pipeline.rewriter import TemporaryError
from app.pipeline.scheduling import (
    fmt, interval_label, own_ages, parse_local_time, to_local, tomorrow_morning, utcnow, window_label,
)
from app.services import ActionError, attach_source, connect_destination, delete_project, identify_key
from app.sources import parse_telegram
from app.sources.telegram import TelegramReader

log = logging.getLogger(__name__)

EVENTS_LIMIT = 150
INIT_DATA_TTL = timedelta(hours=24)  # Telegram signs the data once, when the panel is opened
WEB_DIR = Path(__file__).parent / "web"


def _project_json(p: Project, stats: dict[str, int], ages: dict[int, int | None]) -> dict:
    provider = provider_of(p.model)
    return {
        "id": p.id,
        "name": p.name,
        "model": p.model,
        "auto_publish": p.auto_publish,
        "is_active": p.is_active,
        "template": p.template,
        "keywords": p.keywords,
        "post_interval": p.post_interval,
        "window": [p.window_start, p.window_end],
        "silent": p.silent,
        "link_preview": p.link_preview,
        "max_age_hours": p.max_age_hours,
        "keys": {name: bool(p.key_enc(name)) for name in PROVIDERS},
        "needs_key": not p.key_enc(provider),
        "sources": [
            {
                "id": src.id, "kind": src.kind, "ref": src.ref, "title": src.title or src.ref, "error": src.error,
                "max_age_hours": ages.get(src.id),
            }
            for src in p.sources
        ],
        "destinations": [{"id": d.id, "title": d.title} for d in p.destinations],
        "stats": stats,
    }


def _report_json(r: Report) -> dict:
    when = f"{r.run_date:%d.%m.%Y}" if r.repeat == "once" and r.run_date else REPORT_REPEATS[r.repeat]
    return {
        "id": r.id,
        "name": r.name,
        "url": r.url,
        "instruction": r.instruction,
        "parsers": r.parser_keys,
        "source": " + ".join(PARSERS[key].label for key in r.parser_keys if key in PARSERS) or "своя адреса",
        "repeat": r.repeat,
        "run_date": r.run_date.isoformat() if r.run_date else "",
        "time": f"{r.hour:02d}:{r.minute:02d}",
        "review": r.review,
        "is_active": r.is_active,
        "schedule": f"{when} о {r.hour:02d}:{r.minute:02d}",
    }


def _report_fields(body: dict) -> dict:
    """Validates what the form sent. The whole form comes every time, so nothing is left half set."""
    name = str(body.get("name", "")).strip()[:64]
    url = str(body.get("url", "")).strip()
    instruction = str(body.get("instruction", "")).strip()
    parsers = list(dict.fromkeys(body.get("parsers") or []))
    repeat = body.get("repeat")
    if body.get("use_parsers") and not parsers:  # first: the form fills the name from the chosen parsers
        raise ApiError("Вибери хоча б один парсер")
    if not name:
        raise ApiError("Вкажи назву розсилки")
    if not instruction or len(instruction) > 2000:
        raise ApiError("Напиши текст поста (до 2000 символів)" if parsers else "Опиши, яким має бути пост (до 2000 символів)")
    if parsers:
        if not all(isinstance(key, str) and key in PARSERS for key in parsers):
            raise ApiError("Такого парсера немає")
        known = {field for key in parsers for field in PARSERS[key].fields}
        if unknown := placeholders(instruction) - known:
            raise ApiError("Вибрані парсери не знають: " + ", ".join(f"{{{field}}}" for field in sorted(unknown)))
        url = PARSERS[parsers[0]].url
    elif not url.startswith(("http://", "https://")) or len(url) > 1024:
        raise ApiError("Адреса має починатися з http:// або https://")
    if repeat not in REPORT_REPEATS:
        raise ApiError("Вибери, коли надсилати")
    moment = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", str(body.get("time", "")))
    if not moment:
        raise ApiError("Вкажи час, наприклад 09:00")
    hour, minute = int(moment[1]), int(moment[2])
    run_date = None
    if repeat == "once":
        try:
            run_date = date.fromisoformat(str(body.get("run_date", "")))
        except ValueError:
            raise ApiError("Вибери дату") from None
        if run_date < to_local(utcnow()).date():
            raise ApiError("Ця дата вже минула")
    return {
        "name": name, "url": url, "instruction": instruction, "parsers": ",".join(parsers) or None,
        "repeat": repeat, "run_date": run_date,
        "hour": hour, "minute": minute, "review": bool(body.get("review", True)),
    }


def _post_json(post: Post) -> dict:
    return {
        "id": post.id,
        "project": post.project.name,
        "project_id": post.project_id,
        "text": post.text,
        "url": post.item.url,
        "reader": post.item.author,
        "error": post.error,
        "when": fmt(post.publish_at) if post.publish_at else None,
        "published": fmt(post.item.published_at) if post.item.published_at else None,
        "only_in": ", ".join(d.title for d in post.targets) if post.destination_id else None,
        "media": ["video" if media.is_video(path) else "photo" for path in media.files(post.item_id)],
    }


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class PanelApi:
    def __init__(self, bot: Bot):
        self.bot = bot
        self.tg: TelegramReader | None = None
        self.runner: web.AppRunner | None = None

    async def start(self) -> None:
        """The port can be taken only once, so this also stops a second copy of the bot from starting."""
        async with Session() as s:
            owner_id = min(settings.admins)
            if await s.get(User, owner_id) is None:
                s.add(User(id=owner_id, is_allowed=True))
                await s.commit()

        app = web.Application(middlewares=[self._guard])
        p = "/api/projects/{id:\\d+}"
        post = "/api/posts/{id:\\d+}"
        app.add_routes([
            web.get("/", self.index),
            web.static("/static", WEB_DIR),
            web.get("/api/status", self.status),
            web.get("/api/projects", self.projects),
            web.post("/api/projects", self.project_create),
            web.get(p, self.project_get),
            web.patch(p, self.project_update),
            web.delete(p, self.project_delete),
            web.post(p + "/sources", self.source_add),
            web.patch(p + "/sources/{item:\\d+}", self.source_update),
            web.delete(p + "/sources/{item:\\d+}", self.source_delete),
            web.post(p + "/destinations", self.destination_add),
            web.delete(p + "/destinations/{item:\\d+}", self.destination_delete),
            web.post(p + "/destinations/{item:\\d+}/rescan", self.destination_rescan),
            web.get(p + "/reports", self.report_list),
            web.post(p + "/reports", self.report_add),
            web.put(p + "/reports/{item:\\d+}", self.report_update),
            web.patch(p + "/reports/{item:\\d+}", self.report_toggle),
            web.delete(p + "/reports/{item:\\d+}", self.report_delete),
            web.post(p + "/reports/{item:\\d+}/preview", self.report_preview),
            web.post(p + "/reports/{item:\\d+}/run", self.report_run),
            web.post(p + "/keys", self.key_add),
            web.delete(p + "/keys/{provider}", self.key_delete),
            web.get("/api/events", self.events),
            web.get("/api/posts", self.posts),
            web.get(post + "/media/{n:\\d+}", self.post_media),
            web.patch(post, self.post_edit),
            web.post(post + "/publish", self.post_publish),
            web.post(post + "/skip", self.post_skip),
            web.post(post + "/regenerate", self.post_regenerate),
            web.post(post + "/schedule", self.post_schedule),
            web.post(post + "/unschedule", self.post_unschedule),
        ])
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", settings.api_port).start()
        log.info("Panel API listens on 127.0.0.1:%s", settings.api_port)

    async def close(self) -> None:
        if self.runner:
            await self.runner.cleanup()

    @web.middleware
    async def _guard(self, request: web.Request, handler) -> web.StreamResponse:
        if not request.path.startswith("/api/"):
            return await handler(request)  # the page itself holds no data
        try:
            user_id = await self._authorize(request)
            if user_id is None:
                return web.json_response({"error": "Немає доступу"}, status=401)
            request["user_id"] = user_id
            return await handler(request)
        except ApiError as e:
            return web.json_response({"error": str(e)}, status=e.status)
        except ActionError as e:
            return web.json_response({"error": str(e)}, status=400)
        except web.HTTPException:
            raise
        except Exception:
            log.exception("Panel request failed: %s %s", request.method, request.path)
            return web.json_response({"error": "Внутрішня помилка бота, деталі в його логах"}, status=500)

    async def _authorize(self, request: web.Request) -> int | None:
        try:
            data = safe_parse_webapp_init_data(settings.bot_token, request.headers.get("X-Telegram-Init-Data", ""))
        except ValueError:
            return None
        if data.user is None:
            return None
        if datetime.now(timezone.utc) - data.auth_date > INIT_DATA_TTL:
            raise ApiError("Панель відкрита надто давно. Закрий її й відкрий знову.", 401)
        async with Session() as s:
            user = await s.get(User, data.user.id)
        allowed = data.user.id in settings.admins or (user is not None and user.is_allowed)
        return data.user.id if allowed else None

    async def index(self, request: web.Request) -> web.Response:
        """The version follows the files: the tunnel caches them for hours, and a change must reach the panel at once."""
        version = max(int(path.stat().st_mtime) for path in WEB_DIR.iterdir() if path.is_file())
        page = (WEB_DIR / "index.html").read_text(encoding="utf-8").replace("__VERSION__", str(version))
        return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "no-cache"})

    # ---------- helpers ----------

    @staticmethod
    async def _body(request: web.Request) -> dict:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            raise ApiError("Некоректний запит") from None
        if not isinstance(body, dict):
            raise ApiError("Некоректний запит")
        return body

    async def _project(self, s, request: web.Request) -> Project:
        project = await s.get(Project, int(request.match_info["id"]))
        if project is None or project.owner_id != request["user_id"]:
            raise ApiError("Проєкт не знайдено", 404)
        return project

    async def _post(self, s, request: web.Request, status: str | None = "pending") -> Post:
        post = await s.get(Post, int(request.match_info["id"]))
        if post is None or post.project.owner_id != request["user_id"]:
            raise ApiError("Пост не знайдено", 404)
        if status and post.status != status:
            raise ApiError("Цей пост уже оброблено", 409)
        return post

    async def _project_response(self, project_id: int) -> web.Response:
        async with Session() as s:
            project = await s.get(Project, project_id)
            ages = await own_ages(s, project_id)
        return web.json_response(_project_json(project, await project_stats(project_id), ages))

    # ---------- status ----------

    async def status(self, request: web.Request) -> web.Response:
        me = await self.bot.me()
        async with Session() as s:
            rows = (await s.execute(
                select(Post.status, func.count()).join(Project)
                .where(Project.owner_id == request["user_id"]).group_by(Post.status)
            )).all()
        return web.json_response({
            "bot": me.username,
            "admin": request["user_id"] in settings.admins,
            "telegram_reader": self.tg is not None,
            "timezone": settings.timezone,
            "stats": dict(rows),
            "models": [{"id": k, "label": v[1]} for k, v in MODELS.items()],
            "intervals": [{"value": v, "label": interval_label(v)} for v in INTERVAL_OPTIONS],
            "windows": [{"value": list(v), "label": window_label(*v)} for v in WINDOW_OPTIONS],
            "ages": [{"value": v, "label": f"{v} год"} for v in AGE_OPTIONS],
            "providers": PROVIDERS,
            "default_template": DEFAULT_TEMPLATE,
            "report_repeats": [{"value": k, "label": v.capitalize()} for k, v in REPORT_REPEATS.items()],
            "parsers": [
                {
                    "value": key, "label": parser.label, "description": parser.description, "template": parser.template,
                    "fields": [{"name": name, "label": label} for name, label in parser.fields.items()],
                }
                for key, parser in PARSERS.items()
            ],
            "limits": {
                "sources": MAX_SOURCES_PER_PROJECT, "destinations": MAX_DESTINATIONS_PER_PROJECT,
                "reports": MAX_REPORTS_PER_PROJECT,
            },
        })

    # ---------- projects ----------

    async def projects(self, request: web.Request) -> web.Response:
        async with Session() as s:
            projects = (await s.scalars(
                select(Project).where(Project.owner_id == request["user_id"]).order_by(Project.id)
            )).all()
            ages = {p.id: await own_ages(s, p.id) for p in projects}
        return web.json_response([_project_json(p, await project_stats(p.id), ages[p.id]) for p in projects])

    async def project_create(self, request: web.Request) -> web.Response:
        name = str((await self._body(request)).get("name", "")).strip()[:64]
        if not name:
            raise ApiError("Вкажи назву проєкту")
        async with Session() as s:
            owner_id = request["user_id"]
            count = await s.scalar(select(func.count()).select_from(Project).where(Project.owner_id == owner_id))
            if count >= MAX_PROJECTS_PER_USER:
                raise ApiError(f"Максимум {MAX_PROJECTS_PER_USER} проєктів")
            project = Project(owner_id=owner_id, name=name)
            s.add(project)
            await s.commit()
        return await self._project_response(project.id)

    async def project_get(self, request: web.Request) -> web.Response:
        async with Session() as s:
            project = await self._project(s, request)
        return await self._project_response(project.id)

    async def project_update(self, request: web.Request) -> web.Response:
        body = await self._body(request)
        async with Session() as s:
            p = await self._project(s, request)
            if "name" in body:
                p.name = str(body["name"]).strip()[:64] or p.name
            if "template" in body:
                p.template = str(body["template"]).strip()[:4000] or DEFAULT_TEMPLATE
            if "keywords" in body:
                p.keywords = str(body["keywords"]).strip()[:2000]
            if "model" in body:
                if body["model"] not in MODELS:
                    raise ApiError("Невідома модель")
                p.model = body["model"]
            if "post_interval" in body:
                if body["post_interval"] not in INTERVAL_OPTIONS:
                    raise ApiError("Такого інтервалу немає")
                p.post_interval = body["post_interval"]
            if "max_age_hours" in body:
                if body["max_age_hours"] not in AGE_OPTIONS:
                    raise ApiError("Такого значення актуальності немає")
                p.max_age_hours = body["max_age_hours"]
            if "window" in body:
                if not isinstance(body["window"], list) or tuple(body["window"]) not in WINDOW_OPTIONS:
                    raise ApiError("Такого вікна публікацій немає")
                p.window_start, p.window_end = body["window"]
            for field in ("auto_publish", "is_active", "silent", "link_preview"):
                if field in body:
                    setattr(p, field, bool(body[field]))
            project_id = p.id
            await s.commit()
        if "model" in body:
            await requeue_no_key(project_id)  # the new model's provider may already have a key
        return await self._project_response(project_id)

    async def project_delete(self, request: web.Request) -> web.Response:
        async with Session() as s:
            await delete_project(s, await self._project(s, request))
        return web.json_response({})

    # ---------- sources, destinations, keys ----------

    async def source_add(self, request: web.Request) -> web.Response:
        lines = [str(ln).strip() for ln in (await self._body(request)).get("lines", []) if str(ln).strip()]
        if not lines:
            raise ApiError("Додай хоча б одне джерело")
        async with Session() as s:
            p = await self._project(s, request)
            report = []
            for line in lines:
                status, label = await attach_source(s, p, line, self.tg)
                report.append({"status": status, "label": label})
            await s.commit()
        return web.json_response({"report": report, "telegram_reader": self.tg is not None})

    async def source_update(self, request: web.Request) -> web.Response:
        hours = (await self._body(request)).get("max_age_hours")
        if hours is not None and hours not in AGE_OPTIONS:
            raise ApiError("Такого значення актуальності немає")
        async with Session() as s:
            project_id = (await self._project(s, request)).id
            result = await s.execute(
                update(project_sources)
                .where(
                    project_sources.c.project_id == project_id,
                    project_sources.c.source_id == int(request.match_info["item"]),
                )
                .values(max_age_hours=hours)
            )
            if result.rowcount != 1:
                raise ApiError("Джерело не знайдено", 404)
            await s.commit()
        return await self._project_response(project_id)

    async def source_delete(self, request: web.Request) -> web.Response:
        source_id = int(request.match_info["item"])
        async with Session() as s:
            p = await self._project(s, request)
            p.sources = [src for src in p.sources if src.id != source_id]
            project_id = p.id
            await s.commit()
        return await self._project_response(project_id)

    async def destination_add(self, request: web.Request) -> web.Response:
        username = parse_telegram(str((await self._body(request)).get("chat", "")))
        if username is None:
            raise ApiError("Вкажи @username каналу або посилання t.me/...")
        async with Session() as s:
            await self._project(s, request)
        chat = await connect_destination(self.bot, f"@{username}", request["user_id"])
        async with Session() as s:
            p = await self._project(s, request)
            if any(d.chat_id == chat.id for d in p.destinations):
                raise ApiError("Цей канал вже підключено")
            if len(p.destinations) >= MAX_DESTINATIONS_PER_PROJECT:
                raise ApiError(f"Максимум {MAX_DESTINATIONS_PER_PROJECT} каналів на проєкт")
            destination = Destination(chat_id=chat.id, title=chat.title or str(chat.id))
            p.destinations.append(destination)
            project_id = p.id
            await s.commit()
        start_rescan(project_id, destination.id, self.tg)
        return await self._project_response(project_id)

    async def destination_rescan(self, request: web.Request) -> web.Response:
        destination_id = int(request.match_info["item"])
        async with Session() as s:
            p = await self._project(s, request)
            if not any(d.id == destination_id for d in p.destinations):
                raise ApiError("Канал не знайдено", 404)
            project_id = p.id
        start_rescan(project_id, destination_id, self.tg)
        return web.json_response({})

    async def destination_delete(self, request: web.Request) -> web.Response:
        destination_id = int(request.match_info["item"])
        async with Session() as s:
            p = await self._project(s, request)
            p.destinations = [d for d in p.destinations if d.id != destination_id]
            project_id = p.id
            await s.commit()
        return await self._project_response(project_id)

    # ---------- reports ----------

    async def _report(self, s, request: web.Request) -> Report:
        project = await self._project(s, request)
        report = await s.get(Report, int(request.match_info["item"]))
        if report is None or report.project_id != project.id:
            raise ApiError("Розсилку не знайдено", 404)
        return report

    async def report_list(self, request: web.Request) -> web.Response:
        async with Session() as s:
            project = await self._project(s, request)
            rows = (await s.scalars(select(Report).where(Report.project_id == project.id).order_by(Report.id))).all()
        return web.json_response([_report_json(r) for r in rows])

    async def report_add(self, request: web.Request) -> web.Response:
        fields = _report_fields(await self._body(request))
        async with Session() as s:
            project = await self._project(s, request)
            count = await s.scalar(select(func.count()).select_from(Report).where(Report.project_id == project.id))
            if count >= MAX_REPORTS_PER_PROJECT:
                raise ApiError(f"Максимум {MAX_REPORTS_PER_PROJECT} розсилок на проєкт")
            report = Report(project_id=project.id, **fields)
            s.add(report)
            await s.commit()
            return web.json_response(_report_json(report))

    async def report_update(self, request: web.Request) -> web.Response:
        fields = _report_fields(await self._body(request))
        async with Session() as s:
            report = await self._report(s, request)
            for name, value in fields.items():
                setattr(report, name, value)
            report.is_active = True  # a saved date or time should work, whatever happened to the old one
            report.last_run_on = None  # a time moved to later today must still go out
            await s.commit()
            return web.json_response(_report_json(report))

    async def report_toggle(self, request: web.Request) -> web.Response:
        active = bool((await self._body(request)).get("is_active"))
        async with Session() as s:
            report = await self._report(s, request)
            report.is_active = active
            await s.commit()
            return web.json_response(_report_json(report))

    async def report_delete(self, request: web.Request) -> web.Response:
        async with Session() as s:
            await s.delete(await self._report(s, request))
            await s.commit()
        return web.json_response({})

    async def report_preview(self, request: web.Request) -> web.Response:
        """Nothing is saved or sent: this answers what the post would look like right now."""
        async with Session() as s:
            report = await self._report(s, request)
            project = await s.get(Project, report.project_id)
        try:
            return web.json_response({"text": await reports.compose(report, project)})
        except reports.ReportQuiet as e:
            raise ApiError(f"Сьогодні {e}".replace("Сьогодні сьогодні", "Сьогодні")) from e
        except reports.ReportError as e:
            raise ApiError(f"Не вийшло: {e}") from e
        except TemporaryError as e:
            raise ApiError("ШІ тимчасово недоступний або вичерпано ліміт, спробуй пізніше") from e

    async def report_run(self, request: web.Request) -> web.Response:
        async with Session() as s:
            report = await self._report(s, request)
        reports.start_delivery(self.bot, report.id, attempts=1)
        return web.json_response({})

    async def key_add(self, request: web.Request) -> web.Response:
        key = str((await self._body(request)).get("key", "")).strip()
        async with Session() as s:
            await self._project(s, request)
        provider, valid = await identify_key(key) if key else (None, None)
        if provider is None or valid is False:
            raise ApiError("Цей ключ не приймає ні Google, ні Anthropic. Перевір його.")
        async with Session() as s:
            p = await self._project(s, request)
            p.set_key_enc(provider, encrypt(key))
            project_id = p.id
            await s.commit()
        await requeue_no_key(project_id)
        return await self._project_response(project_id)

    async def key_delete(self, request: web.Request) -> web.Response:
        provider = request.match_info["provider"]
        if provider not in PROVIDERS:
            raise ApiError("Невідомий провайдер")
        async with Session() as s:
            p = await self._project(s, request)
            p.set_key_enc(provider, None)
            project_id = p.id
            await s.commit()
        return await self._project_response(project_id)

    # ---------- posts ----------

    async def posts(self, request: web.Request) -> web.Response:
        status = request.query.get("status", "pending")
        order = Post.publish_at if status == "scheduled" else Post.id
        async with Session() as s:
            posts = (await s.scalars(
                select(Post).join(Project)
                .where(Project.owner_id == request["user_id"], Post.status == status).order_by(order)
            )).all()
        return web.json_response([_post_json(post) for post in posts])

    async def post_media(self, request: web.Request) -> web.StreamResponse:
        async with Session() as s:
            post = await self._post(s, request, status=None)
        files = media.files(post.item_id)
        index = int(request.match_info["n"])
        if index >= len(files):
            raise ApiError("Файл не знайдено", 404)
        return web.FileResponse(files[index])

    async def post_edit(self, request: web.Request) -> web.Response:
        text = str((await self._body(request)).get("text", "")).strip()
        if not text:
            raise ApiError("Текст поста порожній")
        async with Session() as s:
            post = await self._post(s, request)
            post.text = text
            await s.commit()
        return web.json_response({})

    async def post_publish(self, request: web.Request) -> web.Response:
        async with Session() as s:
            post = await self._post(s, request)
        if not await claim(post.id, "pending"):
            raise ApiError("Цей пост уже оброблено", 409)
        start_publish(self.bot, post.id)
        return web.json_response({})

    async def post_skip(self, request: web.Request) -> web.Response:
        async with Session() as s:
            post = await self._post(s, request)
            post.status = "skipped"
            post_event(s, post, "skip", "пропущено вручну")
            await s.commit()
        return web.json_response({})

    async def post_regenerate(self, request: web.Request) -> web.Response:
        async with Session() as s:
            post = await self._post(s, request)
        if not await claim(post.id, "pending", "rewriting"):
            raise ApiError("Цей пост уже оброблено", 409)
        try:
            await rewrite_post(self.bot, post.id, self.tg)
        finally:
            async with Session() as s:
                post = await s.get(Post, post.id)
                if post.status in ("rewriting", "error"):  # the old text is still good, the post stays in moderation
                    post.status = "pending"
                await s.commit()
        return web.json_response({"status": post.status, "error": post.error})

    async def post_schedule(self, request: web.Request) -> web.Response:
        body = await self._body(request)
        async with Session() as s:
            post = await self._post(s, request)
        preset = body.get("preset")
        if preset == "queue":
            when = None  # next free slot by the project's schedule
        elif preset == "h1":
            when = utcnow() + timedelta(hours=1)
        elif preset == "h3":
            when = utcnow() + timedelta(hours=3)
        elif preset == "tomorrow":
            when = tomorrow_morning(post.project)
        else:
            when = parse_local_time(str(body.get("time", "")))
            if when is None:
                raise ApiError("Не зрозумів час. Приклад: 18:30 або 31.10 09:00")
        when = await schedule_post(post.id, when)
        return web.json_response({"when": fmt(when)})

    async def post_unschedule(self, request: web.Request) -> web.Response:
        async with Session() as s:
            post = await self._post(s, request, status="scheduled")
            post.status = "skipped"
            post_event(s, post, "skip", "прибрано з черги вручну")
            await s.commit()
        return web.json_response({})

    async def events(self, request: web.Request) -> web.Response:
        async with Session() as s:
            projects = dict((await s.execute(
                select(Project.id, Project.name).where(Project.owner_id == request["user_id"])
            )).all())
            visible = Event.project_id.in_(projects)
            if request["user_id"] in settings.admins:  # shared sources' problems are the admin's to solve
                visible = or_(visible, Event.project_id.is_(None))
            query = select(Event).where(visible)
            if kind := request.query.get("kind"):
                query = query.where(Event.kind == kind)
            if (project := request.query.get("project", "")).isdigit():
                query = query.where(Event.project_id == int(project))
            rows = (await s.scalars(query.order_by(Event.id.desc()).limit(EVENTS_LIMIT))).all()
        return web.json_response([
            {
                "id": e.id,
                "kind": e.kind,
                "reason": e.reason,
                "title": e.title,
                "source": e.source,
                "url": e.url,
                "project": projects.get(e.project_id, ""),
                "when": fmt(e.created_at),
            }
            for e in rows
        ])
