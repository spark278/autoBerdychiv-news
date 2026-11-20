"""Entry point: python -m app.main"""
import asyncio
import logging
from collections.abc import Awaitable, Callable
from logging.handlers import RotatingFileHandler

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, MenuButtonDefault, MenuButtonWebApp, WebAppInfo

from app.api import PanelApi
from app.bot.access import AccessMiddleware
from app.bot.handlers import router
from app.bot.reader import router as reader_router, set_profile
from app.config import DATA_DIR, settings
from app.db import init_db
from app.pipeline import media, reports
from app.pipeline.collector import collect
from app.pipeline.events import prune_events
from app.pipeline.processor import process, publish_due, release_interrupted
from app.sources.telegram import TelegramReader

log = logging.getLogger(__name__)

PUBLISH_CHECK_SECONDS = 30
PROCESS_CHECK_SECONDS = 5
READER_RETRY_SECONDS = 60
LOG_BYTES = 5 * 1024 * 1024
COMMANDS = [
    BotCommand(command="panel", description="Відкрити панель"),
    BotCommand(command="channel", description="Підключити канал, зокрема приватний"),
    BotCommand(command="key", description="Додати API-ключ у чаті"),
    BotCommand(command="cancel", description="Скасувати дію"),
]


async def repeat(seconds: int, job: Callable[..., Awaitable[None]], *args) -> None:
    """Each job has its own loop: a slow site or a stalled AI must not hold up reading the Telegram channels."""
    while True:
        try:
            await job(*args)
        except Exception:
            log.exception("%s failed", job.__name__)
        await asyncio.sleep(seconds)


async def tidy() -> None:
    await prune_events()
    media.prune()


async def publish_scheduled(bot: Bot) -> None:
    """Publishes scheduled posts on time; runs more often than fetching so times are kept to the minute."""
    await publish_due(bot)
    await reports.run_due(bot)


async def reader_bot(admin_bot: Bot) -> None:
    """The public bot lives by itself: a wrong token or a failure here must not stop the news."""
    bot = Bot(settings.reader_bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(admin_bot=admin_bot)
    dp.include_router(reader_router)
    try:
        while True:
            try:
                await set_profile(bot)
                await dp.start_polling(bot, handle_signals=False, close_bot_session=False)
            except Exception:
                log.exception("The reader bot stopped")
            await asyncio.sleep(READER_RETRY_SECONDS)
    finally:
        await bot.session.close()


async def set_panel_button(bot: Bot) -> None:
    """Telegram opens a Mini App only from a public HTTPS address, so the button exists only with WEB_URL."""
    button = MenuButtonDefault()
    if settings.web_url:
        button = MenuButtonWebApp(text="Панель", web_app=WebAppInfo(url=settings.web_url))
    try:
        await bot.set_chat_menu_button(menu_button=button)
        await bot.set_my_commands(COMMANDS)
    except TelegramAPIError as e:
        log.warning("Can't set the menu button: %s", e)


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            RotatingFileHandler(DATA_DIR / "bot.log", maxBytes=LOG_BYTES, backupCount=2, encoding="utf-8"),
        ],
    )
    await init_db()

    bot = Bot(settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    api = PanelApi(bot)
    try:
        await api.start()
    except OSError:
        log.error("Port %s is busy: the bot is already running, this copy exits", settings.api_port)
        await bot.session.close()
        return
    await release_interrupted()  # after the port check: in a second copy these posts are being sent by the first one
    await reports.refresh_fuel_text()
    tg = await TelegramReader.create()

    dp = Dispatcher(tg=tg)  # `tg` is injected into handlers that ask for it
    router.message.outer_middleware(AccessMiddleware())
    router.callback_query.outer_middleware(AccessMiddleware())
    dp.include_router(router)
    api.tg = tg

    await set_panel_button(bot)
    tasks = [asyncio.create_task(job) for job in (
        repeat(settings.telegram_interval, collect, tg, "telegram"),
        repeat(settings.fetch_interval, collect, tg, "rss"),
        repeat(PROCESS_CHECK_SECONDS, process, bot, tg),
        repeat(PUBLISH_CHECK_SECONDS, publish_scheduled, bot),
        repeat(settings.fetch_interval, tidy),
    )]
    if settings.reader_bot_token:
        tasks.append(asyncio.create_task(reader_bot(bot)))
    try:
        await dp.start_polling(bot)
    finally:
        for task in tasks:
            task.cancel()
        await api.close()
        if tg:
            await tg.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
