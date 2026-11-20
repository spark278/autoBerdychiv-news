import asyncio
import html
import logging
import re
from datetime import datetime
from pathlib import Path
from time import monotonic

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNetworkError
from aiogram.types import FSInputFile, InputMediaPhoto, InputMediaVideo, LinkPreviewOptions, Message
from sqlalchemy import func, select, update

from app.bot.keyboards import review_kb
from app.crypto import decrypt
from app.db import Session
from app.defaults import PROVIDERS, provider_of
from app.models import Post
from app.pipeline import media
from app.pipeline.events import post_event
from app.pipeline.rewriter import (
    KeyInvalid, RewriteFailed, RewriteRefused, RewriteSkipped, TemporaryError, rewrite,
)
from app.pipeline.scheduling import fmt, is_stale, next_slot, source_ages, utcnow
from app.sources.telegram import TelegramReader

log = logging.getLogger(__name__)

TELEGRAM_LIMIT = 4096
CAPTION_LIMIT = 1024
MAX_ALBUM = 10
UPLOAD_TIMEOUT = 300  # a 50 MB video on a home connection takes minutes
KNOWN_POSTS = 30  # how many latest posts a new one is compared with
CHANNEL_CACHE_SECONDS = 300
AI_PAUSE_SECONDS = 120  # the queue is checked every few seconds, and asking again would only burn a free limit
TEMPORARY_ERROR = "ШІ тимчасово недоступний або вичерпано ліміт, повторю пізніше"
INTERRUPTED_ERROR = "публікацію перервано, перевір канал, перш ніж публікувати знову"
OWN_LINK = re.compile(r'href="(https?://t\.me/[^"]+)"')
_ai_paused_until = 0.0
_channel_cache: dict[int, tuple[float, list[str]]] = {}
_tasks: set[asyncio.Task] = set()


async def send_html(bot: Bot, chat_id: int, text: str, **kwargs) -> Message:
    """Send as HTML; if the model produced broken markup, fall back to plain text instead of losing the post."""
    text = text[:TELEGRAM_LIMIT]
    try:
        return await bot.send_message(chat_id, text, **kwargs)
    except TelegramBadRequest as e:
        if "parse entities" not in str(e):
            raise
        plain = html.unescape(re.sub(r"<[^>]+>", "", text))
        return await bot.send_message(chat_id, plain, parse_mode=None, **kwargs)


def _plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _preview(post: Post) -> LinkPreviewOptions:
    """Telegram makes the card from the first link. A report opens with its data sources, so its card comes from
    the first t.me link instead, and the sources stay ordinary links in the text."""
    own = OWN_LINK.search(post.text) if post.item.source.kind == "report" else None
    return LinkPreviewOptions(is_disabled=not post.project.link_preview, url=html.unescape(own[1]) if own else None)


async def _send_media(
    bot: Bot, chat_id: int, files: list[Path], caption: str | None, silent: bool, **parse,
) -> None:
    if len(files) == 1:
        path = files[0]
        if media.is_video(path):
            await bot.send_video(
                chat_id, FSInputFile(path), caption=caption, disable_notification=silent, supports_streaming=True,
                request_timeout=UPLOAD_TIMEOUT, **parse,
            )
        else:
            await bot.send_photo(
                chat_id, FSInputFile(path), caption=caption, disable_notification=silent,
                request_timeout=UPLOAD_TIMEOUT, **parse,
            )
        return
    album = []
    for index, path in enumerate(files[:MAX_ALBUM]):
        kind = InputMediaVideo if media.is_video(path) else InputMediaPhoto
        album.append(kind(media=FSInputFile(path), caption=caption if index == 0 else None, **parse))
    await bot.send_media_group(chat_id, album, disable_notification=silent, request_timeout=UPLOAD_TIMEOUT)


async def send_post(
    bot: Bot, chat_id: int, text: str, files: list[Path], *, silent: bool, preview: LinkPreviewOptions,
) -> None:
    """Photos and videos with the text as their caption, or followed by it if the text is too long for a caption."""
    if not files:
        await send_html(bot, chat_id, text, disable_notification=silent, link_preview_options=preview)
        return
    caption = text if len(_plain(text)) <= CAPTION_LIMIT else None
    try:
        await _send_media(bot, chat_id, files, caption, silent)
    except (TelegramBadRequest, TelegramNetworkError) as e:  # a bad file, or an upload that was too large or slow
        if caption and "parse entities" in str(e):
            await _send_media(bot, chat_id, files, _plain(text), silent, parse_mode=None)
            return
        log.warning("Telegram refused the media for %s: %s", chat_id, e)  # the news still goes out
        await send_html(bot, chat_id, text, disable_notification=silent, link_preview_options=preview)
        return
    if caption is None:
        await send_html(bot, chat_id, text, disable_notification=silent, link_preview_options=preview)


async def process(bot: Bot, tg: TelegramReader | None) -> None:
    if monotonic() < _ai_paused_until:
        return
    async with Session() as s:
        # Fresh news first; a rescan for a new channel must not make it wait behind dozens of older items.
        ids = (await s.scalars(
            select(Post.id).where(Post.status == "new").order_by(Post.destination_id != 0, Post.id.desc()).limit(20)
        )).all()
    for post_id in ids:
        await rewrite_post(bot, post_id, tg, check_age=True)
        if monotonic() < _ai_paused_until:
            return


async def _channel_posts(bot: Bot, tg: TelegramReader | None, chat_id: int) -> list[str]:
    """Latest posts of a destination channel, including those written by hand. Only public channels can be read."""
    if tg is None:
        return []
    cached = _channel_cache.get(chat_id)
    if cached and monotonic() - cached[0] < CHANNEL_CACHE_SECONDS:
        return cached[1]
    try:
        chat = await bot.get_chat(chat_id)
        posts = await tg.recent(chat.username, KNOWN_POSTS) if chat.username else []
    except Exception as e:  # comparing is an extra, a failure here must not stop the news
        log.warning("Can't read destination %s: %s", chat_id, e)
        posts = []
    _channel_cache[chat_id] = monotonic(), posts
    return posts


async def _known_posts(s, bot: Bot, tg: TelegramReader | None, post: Post) -> list[str]:
    """What a post is compared with: posts of the project, also those not published yet, and its channels.
    A post for one channel is compared with that channel only: the others are exactly why it may be missing there."""
    query = select(Post.text).where(
        Post.project_id == post.project_id, Post.status.in_(("pending", "scheduled", "publishing", "published")),
        Post.text != "",
    )
    if post.destination_id:
        query = query.where(Post.destination_id == post.destination_id)
    own = (await s.scalars(query.order_by(Post.id.desc()).limit(KNOWN_POSTS))).all()
    known = [html.unescape(re.sub(r"<[^>]+>", "", text)).strip() for text in own]
    for dest in post.targets:
        known += await _channel_posts(bot, tg, dest.chat_id)
    return list(dict.fromkeys(known))


async def rewrite_post(bot: Bot, post_id: int, tg: TelegramReader | None = None, check_age: bool = False) -> None:
    global _ai_paused_until
    async with Session() as s:
        post = await s.get(Post, post_id)
        project = post.project
        # The source may have left the project while the post waited.
        max_age = (await source_ages(s, project)).get(post.item.source_id, project.max_age_hours)
        if check_age and is_stale(post.item.published_at, max_age):  # waited too long for a key or a free AI slot
            post.status, post.error = "skipped", "вже неактуально"
            post_event(s, post, "skip", f"застаріло: чекало довше {max_age} год")
            await s.commit()
            return
        provider = provider_of(project.model)
        key_enc = project.key_enc(provider)
        if not key_enc:
            post.status = "no_key"
            post_event(s, post, "take", "чекає на API-ключ")
            await s.commit()
            return
        try:
            post.text = await rewrite(
                decrypt(key_enc), project.model, project.template, post.item.text, post.item.url,
                post.item.published_at, await _known_posts(s, bot, tg, post),
            )
        except TemporaryError:
            _ai_paused_until = monotonic() + AI_PAUSE_SECONDS
            if post.error != TEMPORARY_ERROR:  # retried every cycle, one line in the journal is enough
                post.error = TEMPORARY_ERROR
                post_event(s, post, "error", TEMPORARY_ERROR)
                await s.commit()
            return  # stays "new", retried next cycle
        except RewriteSkipped as e:
            post.status, post.error = "skipped", str(e)
            post_event(s, post, "skip", f"ШІ: {e}")
            await s.commit()
            return
        except RewriteRefused:
            post.status, post.error = "error", "модель відмовилась переписувати"
            post_event(s, post, "error", post.error)
            await s.commit()
            return
        except RewriteFailed as e:
            post.status, post.error = "error", str(e)[:300]
            post_event(s, post, "error", post.error)
            await s.commit()
            return
        except KeyInvalid:
            post_event(s, post, "error", f"Ключ {PROVIDERS[provider]} не працює, новини чекають на новий")
            project.set_key_enc(provider, None)
            await s.execute(
                update(Post).where(Post.project_id == project.id, Post.status == "new").values(status="no_key")
            )
            await s.commit()
            await notify(bot, project.owner_id,
                         f"🔑 Ключ {PROVIDERS[provider]} у проєкті «{html.escape(project.name)}» не працює, "
                         "я його вимкнув. Додай новий у панелі або командою /key, і черга новин продовжиться.")
            return

        post.error = None
        # Before the status changes: once scheduled, the post may go out at any moment.
        if failed := await media.fetch(post.item, tg):
            post_event(s, post, "error", f"не вдалося завантажити медіафайлів: {failed} (завеликі або недоступні), "
                                         "пост буде без них")
        if project.auto_publish:
            post.status, post.publish_at = "scheduled", await next_slot(s, project)
            post_event(s, post, "ready", f"переписано, у черзі: {fmt(post.publish_at)}")
        else:
            post.status = "pending"
            post_event(s, post, "ready", "переписано, чекає на модерацію")
        await s.commit()

    if post.status == "pending":
        await send_for_review(bot, post_id)


async def send_for_review(bot: Bot, post_id: int) -> None:
    async with Session() as s:
        post = await s.get(Post, post_id)
    header = f"📰 <b>{html.escape(post.project.name)}</b>"
    if post.item.published_at:
        header += f" · {fmt(post.item.published_at)}"
    if post.destination_id:
        header += " · лише в " + html.escape(", ".join(d.title for d in post.targets))
    if post.item.author:
        header += f" · від читача: {html.escape(post.item.author)}"
    if post.item.url:
        header += f' · <a href="{html.escape(post.item.url, quote=True)}">оригінал</a>'
    if files := media.files(post.item_id):  # shown apart: a caption has no room for the header and long posts
        try:
            await _send_media(bot, post.project.owner_id, files, None, False)
        except TelegramAPIError as e:
            log.warning("Can't show media of post %s: %s", post.id, e)
    await notify(bot, post.project.owner_id, f"{header}\n\n{post.text}", reply_markup=review_kb(post.id),
                 link_preview_options=_preview(post))


async def schedule_post(post_id: int, when: datetime | None = None) -> datetime:
    """Queue a post for publishing at `when`, or at the project's next free slot."""
    async with Session() as s:
        post = await s.get(Post, post_id)
        post.publish_at = when or await next_slot(s, post.project)
        post.status = "scheduled"
        post_event(s, post, "ready", f"заплановано: {fmt(post.publish_at)}")
        await s.commit()
        return post.publish_at


async def publish_due(bot: Bot) -> None:
    async with Session() as s:
        ids = (await s.scalars(
            select(Post.id).where(Post.status == "scheduled", Post.publish_at <= utcnow()).order_by(Post.publish_at)
        )).all()
    for post_id in ids:
        if await claim(post_id, "scheduled"):
            await publish(bot, post_id)


async def claim(post_id: int, status: str, target: str = "publishing") -> bool:
    """Takes a post for a long action. The update is atomic, so of any number of callers only one gets True."""
    async with Session() as s:
        result = await s.execute(update(Post).where(Post.id == post_id, Post.status == status).values(status=target))
        await s.commit()
    return result.rowcount == 1


def start_publish(bot: Bot, post_id: int) -> None:
    """Runs in the background: an upload may take minutes. The result goes to the journal, failures to the chat too."""
    task = asyncio.create_task(publish(bot, post_id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def release_interrupted() -> None:
    """A post left "publishing" by a restart may have reached the channel already, so only a human may repeat it."""
    async with Session() as s:
        await s.execute(
            update(Post).where(Post.status == "publishing").values(status="pending", error=INTERRUPTED_ERROR)
        )
        await s.execute(update(Post).where(Post.status == "rewriting").values(status="pending"))
        await s.commit()


async def publish(bot: Bot, post_id: int) -> None:
    """Send a claimed post to its channels. A failed post returns to moderation with the reason."""
    async with Session() as s:  # closed before sending: a slow upload must not hold a database connection
        post = await s.get(Post, post_id)
    if post is None:  # the project was deleted
        return
    project, targets = post.project, post.targets

    errors = []
    for dest in targets:
        try:
            await send_post(
                bot, dest.chat_id, post.text, media.files(post.item_id), silent=project.silent,
                preview=_preview(post),
            )
        except TelegramAPIError as e:
            errors.append(f"{dest.title}: {e.message}")
        except Exception as e:  # nobody awaits a background publish, the post must not stay "publishing"
            log.exception("Can't publish post %s to %s", post_id, dest.chat_id)
            errors.append(f"{dest.title}: {e}")

    async with Session() as s:
        post = await s.get(Post, post_id)
        if post is None:
            return
        if post.destination_id and not targets:  # the channel was removed while the post waited
            post.status, post.error = "skipped", "канал вилучено з проєкту"
            post_event(s, post, "skip", post.error)
            await s.commit()
            return
        if not targets:
            post.status, post.error = "pending", "немає каналів для публікації"
            post_event(s, post, "error", post.error)
            errors = ["У проєкті немає каналів для публікації. Додай канал у панелі або командою /channel."]
        elif len(errors) == len(targets):
            post.status, post.error = "pending", "; ".join(errors)
            post_event(s, post, "error", f"не вдалося опублікувати: {post.error}")
        else:
            post.status, post.published_at, post.error = "published", utcnow(), "; ".join(errors) or None
            post_event(s, post, "publish", f"опубліковано, але не всюди: {post.error}" if errors else "опубліковано")
        await s.commit()

    if errors:
        await notify(bot, project.owner_id,
                     f"⚠️ «{html.escape(project.name)}»: не вдалося опублікувати\n" + html.escape("\n".join(errors)))


async def notify(bot: Bot, user_id: int, text: str, **kwargs) -> None:
    try:
        await send_html(bot, user_id, text, **kwargs)
    except TelegramAPIError as e:  # user blocked the bot etc.
        log.warning("Can't message user %s: %s", user_id, e)


async def requeue_no_key(project_id: int) -> None:
    async with Session() as s:
        await s.execute(
            update(Post).where(Post.project_id == project_id, Post.status == "no_key").values(status="new")
        )
        await s.commit()


async def project_stats(project_id: int) -> dict[str, int]:
    async with Session() as s:
        rows = (await s.execute(
            select(Post.status, func.count()).where(Post.project_id == project_id).group_by(Post.status)
        )).all()
    return dict(rows)
