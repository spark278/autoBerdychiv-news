"""Actions shared by the Telegram chat and the panel."""
from aiogram import Bot
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ChatFullInfo
from sqlalchemy import delete, select

from app.defaults import MAX_SOURCES_PER_PROJECT, PROVIDERS
from app.models import Event, Post, Project, Report, Source
from app.pipeline.rewriter import check_key, detect_provider
from app.sources import parse_telegram, rss
from app.sources.telegram import TelegramReader


class ActionError(Exception):
    """The message is shown to the user as is."""


async def attach_source(s, project: Project, line: str, tg: TelegramReader | None) -> tuple[str, str]:
    """Add a source from a line of user input. Returns (ok | exists | limit | error, plain text description)."""
    if len(project.sources) >= MAX_SOURCES_PER_PROJECT:
        return "limit", f"{line} — досягнуто ліміт {MAX_SOURCES_PER_PROJECT} джерел"
    try:
        if username := parse_telegram(line):
            kind, ref = "telegram", username
            title = await tg.resolve(username) if tg else username
        elif line.startswith(("http://", "https://")) or "." in line:
            kind = "rss"
            ref, title = await rss.resolve_feed(line)
        else:
            raise ValueError("не схоже ні на канал, ні на посилання")
    except Exception as e:
        return "error", f"{line} — {str(e) or 'не знайдено'}"

    source = await s.scalar(select(Source).where(Source.kind == kind, Source.ref == ref))
    if source is None:
        source = Source(kind=kind, ref=ref, title=title[:256])
        s.add(source)
    if any(existing.ref == ref and existing.kind == kind for existing in project.sources):
        return "exists", f"{title} — вже є"
    project.sources.append(source)
    return "ok", title


async def identify_key(key: str) -> tuple[str | None, bool | None]:
    """Find whose API key this is. Returns (provider, check_key result); (None, None) if nobody accepts it."""
    provider = detect_provider(key)
    valid = await check_key(provider, key) if provider else None
    if provider is None:  # unknown format: try both providers
        for candidate in PROVIDERS:
            if await check_key(candidate, key):
                return candidate, True
    return provider, valid


async def connect_destination(bot: Bot, target: int | str, user_id: int) -> ChatFullInfo:
    """Check that both the bot and the user are admins of a chat before it can be used for publishing."""
    try:
        chat = await bot.get_chat(target)
        me = await bot.me()
        bot_member = await bot.get_chat_member(chat.id, me.id)
        user_member = await bot.get_chat_member(chat.id, user_id)
    except TelegramAPIError as e:
        raise ActionError("❌ Не бачу цей чат. Переконайся, що бот доданий туди адміністратором.") from e

    if bot_member.status != ChatMemberStatus.ADMINISTRATOR or getattr(bot_member, "can_post_messages", True) is False:
        raise ActionError("❌ Бот не має права публікувати в цьому чаті. Зроби його адміністратором.")
    if user_member.status not in (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR):
        raise ActionError("❌ Ти не адміністратор цього чату, тому не можеш підключити його.")
    return chat


async def delete_project(s, project: Project) -> None:
    await s.execute(delete(Post).where(Post.project_id == project.id))
    await s.execute(delete(Event).where(Event.project_id == project.id))
    await s.execute(delete(Report).where(Report.project_id == project.id))
    project.sources.clear()
    await s.delete(project)
    await s.commit()
