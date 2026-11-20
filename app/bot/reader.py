"""The public bot for readers. It shares the process and the database with the main bot, nothing else:
its own dispatcher can't reach the panel, the keys or the commands of the main bot, and it doesn't need an invite.

The owner of the project works in this same bot. Whatever a reader sends comes to the owner here as a card:
the owner can edit it, answer the reader, or move it on to moderation in the main bot. The AI doesn't touch it
before that, because it may hold a fake or personal data.
"""
import asyncio
import html
import logging
from dataclasses import dataclass
from time import monotonic
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import BaseFilter, Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove, TelegramObject
from aiogram.utils.keyboard import ReplyKeyboardBuilder
from sqlalchemy import delete, select

from app.bot.keyboards import IncomingCB, answered_kb, incoming_kb
from app.config import settings
from app.db import Session
from app.models import BlockedReader, Item, Post, Project, ReaderCard, Source
from app.pipeline import media
from app.pipeline.events import add_event, post_event
from app.pipeline.processor import _send_media, claim, notify, send_for_review, send_html
from app.pipeline.scheduling import utcnow
from app.sources import text_hash

log = logging.getLogger(__name__)

SEND_NEWS = "📰 Надіслати новину"
CONTACT = "💬 Зв'язок"
ADVERT = "📢 Реклама"
NEWS = "Новина"
TOPICS = {CONTACT: "Зв'язок", ADVERT: "Реклама"}
MAX_FILE_BYTES = 20 * 1024 * 1024  # a bot can't download more
ALBUM_WAIT = 2  # seconds: Telegram delivers an album as separate messages
RATE_LIMIT = 10
RATE_WINDOW = 3600
TEXT_LIMIT = 3500
INBOX_LIMIT = 20
ABOUT = "Бот зворотного зв'язку каналу «Автомобільний Бердичів»: новини, питання, реклама."
DESCRIPTION = """Офіційний бот зворотного зв'язку каналу «Автомобільний Бердичів».

Призначення:
• повідомлення про ДТП, затори й перекриття
• питання до редакції
• реклама та співпраця

Анонімність гарантовано: твоє ім'я та акаунт ніколи не з'являються в публікаціях і не передаються стороннім. Їх бачить лише адміністратор.

Кожне повідомлення перевіряється, публікація не гарантована."""

router = Router()
router.message.filter(F.chat.type == "private")
owner = Router()
public = Router()
router.include_routers(owner, public)  # the owner's handlers go first: the owner is no reader here
_albums: dict[str, tuple[str, list[Message]]] = {}
_sent: dict[int, list[float]] = {}
_tasks: set[asyncio.Task] = set()


class Reader(StatesGroup):
    message = State()


class Owner(StatesGroup):
    edit = State()
    answer = State()


class BlockMiddleware(BaseMiddleware):
    """A blocked reader gets no answer, so a spammer can't tell what has happened."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        async with Session() as s:
            if event.from_user is None or await s.get(BlockedReader, event.from_user.id):
                return None
        return await handler(event, data)


router.message.outer_middleware(BlockMiddleware())


class IsOwner(BaseFilter):
    async def __call__(self, event: TelegramObject) -> bool:
        project = await _project()
        return project is not None and event.from_user.id == project.owner_id


owner.message.filter(IsOwner())
owner.callback_query.filter(IsOwner())


@dataclass
class Attachment:
    file_id: str
    size: int
    suffix: str


def _attachment(message: Message) -> Attachment | None:
    if message.photo:
        return Attachment(message.photo[-1].file_id, message.photo[-1].file_size or 0, ".jpg")
    if message.video:
        suffix = ".mov" if message.video.mime_type == "video/quicktime" else ".mp4"
        return Attachment(message.video.file_id, message.video.file_size or 0, suffix)
    return None


def _label(message: Message) -> str:
    """Seen by the owner only, never published."""
    sender = message.from_user
    contact = f"@{sender.username}" if sender.username else f"без @username, id {sender.id}"
    return f"{sender.full_name} ({contact})"


def _too_many(user_id: int) -> bool:
    now = monotonic()
    recent = [moment for moment in _sent.get(user_id, []) if now - moment < RATE_WINDOW]
    full = len(recent) >= RATE_LIMIT
    _sent[user_id] = recent if full else [*recent, now]
    return full


def menu_kb() -> ReplyKeyboardMarkup:
    kb = ReplyKeyboardBuilder()
    kb.button(text=SEND_NEWS)
    kb.button(text=CONTACT)
    kb.button(text=ADVERT)
    kb.adjust(1, 2)
    return kb.as_markup(resize_keyboard=True)


async def set_profile(bot: Bot) -> None:
    """The text a person sees before pressing Start. Only a cosmetic: a failure here must not stop the bot."""
    try:
        await bot.set_my_description(DESCRIPTION)
        await bot.set_my_short_description(ABOUT)
    except TelegramAPIError as e:
        log.warning("Can't set the description of the reader bot: %s", e)


async def _project() -> Project | None:
    async with Session() as s:
        project = await s.get(Project, settings.reader_project_id)
    if project is None:
        log.error("READER_PROJECT_ID %s: no such project", settings.reader_project_id)
    return project


async def _send_card(bot: Bot, post_id: int, with_media: bool = True) -> bool:
    """False: the owner can't get it here, most likely they haven't pressed Start in this bot yet."""
    async with Session() as s:
        post = await s.get(Post, post_id)
    chat_id = post.project.owner_id
    header = f"📩 <b>{html.escape(post.item.source.title, quote=False)}</b> · {html.escape(post.item.author, quote=False)}"
    try:
        if with_media and (files := media.files(post.item_id)):
            await _send_media(bot, chat_id, files, None, False)
        card = await send_html(bot, chat_id, f"{header}\n\n{post.text}", reply_markup=incoming_kb(post.id))
    except TelegramAPIError as e:
        log.warning("Can't show reader post %s: %s", post_id, e)
        return False
    async with Session() as s:
        s.add(ReaderCard(message_id=card.message_id, post_id=post_id))
        await s.commit()
    return True


async def _store_item(project: Project, messages: list[Message], text: str, topic: str) -> Item:
    first, ref = messages[0], f"project:{project.id}:{topic}"
    async with Session() as s:
        source = await s.scalar(select(Source).where(Source.kind == "reader", Source.ref == ref))
        if source is None:  # linked to no project, so the collector never reads it
            source = Source(kind="reader", ref=ref, title=topic, cursor="reader")
            s.add(source)
            await s.flush()
        item = Item(
            source_id=source.id, external_id=f"{first.chat.id}:{first.message_id}", text=text,
            text_hash=text_hash(text), published_at=utcnow(), media="[]", author=_label(first)[:256],
            author_id=first.from_user.id,
        )
        s.add(item)
        await s.commit()
        return item


async def _download(bot: Bot, item_id: int, attachments: list[Attachment]) -> int:
    """Returns how many files were not saved: the news goes on without them."""
    folder = media.MEDIA_DIR / str(item_id)
    folder.mkdir(parents=True, exist_ok=True)
    failed = 0
    for index, attachment in enumerate(attachments):
        try:
            await bot.download(attachment.file_id, destination=folder / f"{index}{attachment.suffix}")
        except (TelegramAPIError, OSError) as e:
            log.warning("Can't download a file of reader item %s: %s", item_id, e)
            failed += 1
    return failed


async def _submit(messages: list[Message], bot: Bot, admin_bot: Bot, topic: str) -> None:
    first = messages[0]
    attachments = [found for message in messages if (found := _attachment(message))]
    fitting = [found for found in attachments if found.size <= MAX_FILE_BYTES]
    text = next((message.text or message.caption for message in messages if message.text or message.caption), "")
    text = text[:TEXT_LIMIT]
    if not text and not fitting:
        await first.answer("Файл завеликий: бот приймає відео до 20 МБ. Стисни його або опиши подію текстом.")
        return
    if _too_many(first.from_user.id):
        await first.answer("Забагато повідомлень за годину. Спробуй трохи пізніше.")
        return
    project = await _project()
    if project is None:
        await first.answer("Зараз бот не може прийняти повідомлення. Спробуй пізніше.")
        return

    item = await _store_item(project, messages, text, topic)
    failed = await _download(bot, item.id, fitting)  # before the post appears: the owner must see the files
    async with Session() as s:
        post = Post(project_id=project.id, item_id=item.id, text=html.escape(text, quote=False), status="incoming")
        s.add(post)
        add_event(s, "take", "від читача: чекає на перевірку", project.id, text or "Фото або відео", topic)
        await s.commit()
    if not await _send_card(bot, post.id):
        await notify(admin_bot, project.owner_id, "⚠️ Читач написав у бота для читачів, але я не можу показати це "
                                                  "там. Відкрий того бота й натисни Start: повідомлення з'явиться.")

    note = "✅ Дякуємо! Ми отримали твоє повідомлення й перевіримо його."
    if failed or len(fitting) < len(attachments):
        note += "\nЧастину файлів не вдалося прийняти: відео має бути до 20 МБ."
    await first.answer(note, reply_markup=menu_kb())


async def _submit_album(group: str, bot: Bot, admin_bot: Bot) -> None:
    await asyncio.sleep(ALBUM_WAIT)
    topic, messages = _albums.pop(group)
    try:
        await _submit(sorted(messages, key=lambda message: message.message_id), bot, admin_bot, topic)
    except Exception:  # nobody awaits this task
        log.exception("Can't accept album %s", group)


async def _receive(message: Message, bot: Bot, admin_bot: Bot, topic: str) -> None:
    if not message.media_group_id:
        await _submit([message], bot, admin_bot, topic)
        return
    _, group = _albums.setdefault(message.media_group_id, (topic, []))
    group.append(message)
    if len(group) == 1:
        task = asyncio.create_task(_submit_album(message.media_group_id, bot, admin_bot))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)


# ---------- the owner ----------

async def _answer_reader(message: Message, bot: Bot, post_id: int) -> None:
    """A copy, not a forward: the reader sees the bot, not the owner's account."""
    async with Session() as s:
        post = await s.get(Post, post_id)
    if post is None:
        await message.reply("Цього повідомлення вже немає.")
        return
    try:
        await bot.copy_message(post.item.author_id, message.chat.id, message.message_id)
    except TelegramForbiddenError:
        await message.reply("Не доставлено: читач заблокував бота.")
    except TelegramAPIError as e:
        await message.reply(f"Не вдалося надіслати: {html.escape(e.message, quote=False)}")
    else:
        await message.reply("✅ Надіслано читачеві.")


@owner.message(CommandStart())
async def owner_start(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await message.answer(
        "Тут приходить усе, що пишуть читачі. Щоб відповісти, відповідай на картку або натисни «Відповісти».",
        reply_markup=ReplyKeyboardRemove(),
    )
    async with Session() as s:
        ids = (await s.scalars(
            select(Post.id).where(Post.project_id == settings.reader_project_id, Post.status == "incoming")
            .order_by(Post.id).limit(INBOX_LIMIT)
        )).all()
    for post_id in ids:
        await _send_card(bot, post_id)


@owner.message(Command("cancel"))
async def owner_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Скасовано.")


@owner.message(Command("unblock"))
async def owner_unblock(message: Message, command: CommandObject) -> None:
    if not (command.args or "").strip().isdecimal():
        await message.answer("Формат: /unblock ID")
        return
    async with Session() as s:
        await s.execute(delete(BlockedReader).where(BlockedReader.id == int(command.args)))
        await s.commit()
    await message.answer("✅ Читача розблоковано.")


@owner.callback_query(IncomingCB.filter(F.act == "send"))
async def owner_send(cb: CallbackQuery, callback_data: IncomingCB, admin_bot: Bot) -> None:
    if not await claim(callback_data.id, "incoming", "pending"):
        await cb.answer("Цей пост уже оброблено")
        return
    async with Session() as s:
        post_event(s, await s.get(Post, callback_data.id), "ready", "від читача: передано на модерацію")
        await s.commit()
    await cb.message.edit_reply_markup(reply_markup=answered_kb(callback_data.id))
    await cb.answer("Передано на модерацію в основний бот")
    await send_for_review(admin_bot, callback_data.id)


@owner.callback_query(IncomingCB.filter(F.act == "skip"))
async def owner_skip(cb: CallbackQuery, callback_data: IncomingCB) -> None:
    async with Session() as s:
        post = await s.get(Post, callback_data.id)
        if post is None or post.status != "incoming":
            await cb.answer("Цей пост уже оброблено")
            return
        post.status = "skipped"
        post_event(s, post, "skip", "пропущено вручну")
        await s.commit()
    await cb.message.edit_reply_markup(reply_markup=answered_kb(callback_data.id))
    await cb.answer("Пропущено")


@owner.callback_query(IncomingCB.filter(F.act == "edit"))
async def owner_edit(cb: CallbackQuery, callback_data: IncomingCB, state: FSMContext) -> None:
    async with Session() as s:
        post = await s.get(Post, callback_data.id)
    if post is None or post.status != "incoming":
        await cb.answer("Цей пост уже оброблено")
        return
    await state.set_state(Owner.edit)
    await state.update_data(post_id=post.id, card_id=cb.message.message_id)
    await cb.answer()
    await cb.message.answer("✏️ Надішли новий текст поста. Фото й відео залишаться.\n/cancel — скасувати")


@owner.callback_query(IncomingCB.filter(F.act == "answer"))
async def owner_answer(cb: CallbackQuery, callback_data: IncomingCB, state: FSMContext) -> None:
    await state.set_state(Owner.answer)
    await state.update_data(post_id=callback_data.id)
    await cb.answer()
    await cb.message.answer("💬 Напиши відповідь: читач отримає її від бота, без твого імені.\n/cancel — скасувати")


@owner.callback_query(IncomingCB.filter(F.act == "block"))
async def owner_block(cb: CallbackQuery, callback_data: IncomingCB) -> None:
    async with Session() as s:
        post = await s.get(Post, callback_data.id)
        if post is None:
            await cb.answer("Цього повідомлення вже немає")
            return
        reader_id = post.item.author_id
        await s.merge(BlockedReader(id=reader_id))
        await s.commit()
    await cb.answer("Заблоковано")
    await cb.message.reply(f"🚫 Читача заблоковано, він більше нічого не надішле. Розблокувати: /unblock {reader_id}")


@owner.message(Owner.edit, F.text)
async def owner_new_text(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    await state.clear()
    async with Session() as s:
        post = await s.get(Post, data["post_id"])
        if post is None or post.status != "incoming":
            await message.answer("Цей пост уже оброблено.")
            return
        post.text, post.item.text = message.html_text, message.text  # the AI, if asked later, rewrites the edited text
        await s.commit()
    try:
        await bot.edit_message_reply_markup(  # the old card holds the old text, only the new one may go further
            chat_id=message.chat.id, message_id=data["card_id"], reply_markup=answered_kb(post.id),
        )
    except TelegramAPIError as e:
        log.warning("Can't update the card of post %s: %s", post.id, e)
    await _send_card(bot, post.id, with_media=False)


@owner.message(Owner.answer)
async def owner_answer_text(message: Message, state: FSMContext, bot: Bot) -> None:
    post_id = (await state.get_data())["post_id"]
    await state.clear()
    await _answer_reader(message, bot, post_id)


@owner.message(F.reply_to_message)
async def owner_reply(message: Message, bot: Bot) -> None:
    async with Session() as s:
        card = await s.get(ReaderCard, message.reply_to_message.message_id)
    if card is None:
        await message.answer("Відповідай на картку з текстом читача, а не на це повідомлення.")
        return
    await _answer_reader(message, bot, card.post_id)


@owner.message()
async def owner_hint(message: Message) -> None:
    await message.answer("Щоб відповісти читачеві, відповідай на його картку або натисни «Відповісти» під нею.")


# ---------- readers ----------

@public.message(CommandStart())
@public.message(F.text.startswith("/"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "👋 Тут можна написати редакції каналу.\n\n"
        "Бачив ДТП, затор чи перекриття? Просто надішли сюди текст, фото або відео до 20 МБ. "
        "Ми перевіряємо кожне повідомлення перед публікацією, а твоє ім'я в пості не з'явиться.",
        reply_markup=menu_kb(),
    )


@public.message(F.text == SEND_NEWS)
async def ask_news(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Напиши, що й де сталося, і додай фото чи відео, якщо є.")


@public.message(F.text.in_(TOPICS))
async def ask_message(message: Message, state: FSMContext) -> None:
    await state.set_state(Reader.message)
    await state.update_data(topic=TOPICS[message.text])
    await message.answer("Напиши повідомлення. Можна додати фото чи відео.")


@public.message(Reader.message, F.text | F.photo | F.video)
async def on_message(message: Message, state: FSMContext, bot: Bot, admin_bot: Bot) -> None:
    topic = (await state.get_data())["topic"]
    await state.clear()
    await _receive(message, bot, admin_bot, topic)


@public.message(StateFilter(None), F.text | F.photo | F.video)
async def on_news(message: Message, bot: Bot, admin_bot: Bot) -> None:
    await _receive(message, bot, admin_bot, NEWS)


@public.message()
async def fallback(message: Message) -> None:
    await message.answer("Бот приймає текст, фото й відео.", reply_markup=menu_kb())
