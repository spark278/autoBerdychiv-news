"""The chat with the bot: only what the panel can't do. Everything else lives in the panel (app/web)."""
import html
import secrets

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from app.bot import keyboards as kbs
from app.bot.keyboards import PickCB, PostCB
from app.config import settings
from app.crypto import encrypt
from app.db import Session
from app.defaults import MAX_DESTINATIONS_PER_PROJECT, PROVIDERS, provider_of
from app.models import Destination, Invite, Post, Project, User
from app.pipeline.backfill import start_rescan
from app.pipeline.events import post_event
from app.pipeline.processor import claim, requeue_no_key, start_publish
from app.services import ActionError, connect_destination, identify_key
from app.sources import parse_telegram
from app.sources.telegram import TelegramReader

router = Router()


class Form(StatesGroup):
    destination = State()
    api_key = State()


# ---------- helpers ----------

async def own_project(s, pid: int, user_id: int) -> Project | None:
    project = await s.get(Project, pid)
    return project if project and project.owner_id == user_id else None


async def own_post(s, post_id: int, user_id: int) -> Post | None:
    post = await s.get(Post, post_id)
    return post if post and post.project.owner_id == user_id else None


async def show_home(message: Message, user: User) -> None:
    lines = [
        "👋 <b>Новинний автопостер</b>",
        "",
        "Проєкти, джерела, розклад, черга й журнал тепер у панелі.",
        "Сюди я надсилаю нові пости на модерацію і попередження про помилки.",
        "",
        "/channel — підключити канал, зокрема приватний",
        "/key — додати API-ключ прямо в чаті",
    ]
    if user.id in settings.admins:
        lines.append("/invite — запросити користувача")
    if not settings.web_url:
        lines[2] = "Панель запрацює, коли в .env буде вказано WEB_URL."
    await message.answer("\n".join(lines), reply_markup=kbs.panel_kb())


async def pick_project(message: Message, user: User, state: FSMContext, act: str) -> None:
    await state.clear()
    async with Session() as s:
        projects = (await s.scalars(select(Project).where(Project.owner_id == user.id).order_by(Project.id))).all()
    if not projects:
        await message.answer("Спершу створи проєкт у панелі.", reply_markup=kbs.panel_kb())
    elif len(projects) == 1:
        await START_ACTION[act](message, projects[0], state)
    else:
        await message.answer("Для якого проєкту?", reply_markup=kbs.pick_project_kb(projects, act))


# ---------- start / access ----------

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, user: User, state: FSMContext) -> None:
    await state.clear()
    if not user.is_allowed:
        code = (command.args or "").strip()
        async with Session() as s:
            invite = await s.get(Invite, code) if code else None
            if invite is None or invite.used_by is not None:
                await message.answer("🔒 Бот працює за запрошеннями. Попроси посилання в адміністратора.")
                return
            invite.used_by = user.id
            (await s.get(User, user.id)).is_allowed = True
            await s.commit()
        await message.answer("✅ Запрошення прийнято, ласкаво просимо!")
    await show_home(message, user)


@router.message(Command("invite"))
async def cmd_invite(message: Message, user: User, bot: Bot) -> None:
    if user.id not in settings.admins:
        return
    code = secrets.token_urlsafe(9)
    async with Session() as s:
        s.add(Invite(code=code, created_by=user.id))
        await s.commit()
    me = await bot.me()
    await message.answer(f"🎟 Одноразове запрошення:\nhttps://t.me/{me.username}?start={code}")


@router.message(Command("panel"))
async def cmd_panel(message: Message) -> None:
    if not settings.web_url:
        await message.answer("Панель ще не налаштована: потрібна публічна HTTPS-адреса (WEB_URL).")
        return
    await message.answer("Панель керування:", reply_markup=kbs.panel_kb())


@router.message(Command("cancel"))
@router.message(Command("menu"))
async def cmd_menu(message: Message, user: User, state: FSMContext) -> None:
    await state.clear()
    await show_home(message, user)


# ---------- channel, also a private one: the panel can only find channels by @username ----------

@router.message(Command("channel"))
async def cmd_channel(message: Message, user: User, state: FSMContext) -> None:
    await pick_project(message, user, state, "channel")


async def start_channel(message: Message, project: Project, state: FSMContext) -> None:
    await state.set_state(Form.destination)
    await state.update_data(pid=project.id)
    me = await message.bot.me()
    await message.answer(
        f"Канал для проєкту «{html.escape(project.name)}»:\n\n"
        f"1️⃣ Додай @{me.username} в адміністратори каналу з правом публікувати повідомлення.\n"
        "2️⃣ Перешли сюди будь-який пост із цього каналу <b>або</b> надішли його @username.\n\n"
        "Для приватного каналу підходить лише пересилання.\n/cancel — скасувати")


@router.message(Form.destination)
async def on_destination(
    message: Message, user: User, state: FSMContext, bot: Bot, tg: TelegramReader | None,
) -> None:
    pid = (await state.get_data())["pid"]
    origin = message.forward_origin
    if origin is not None and origin.type == "channel":
        target = origin.chat.id
    elif message.text and (username := parse_telegram(message.text)):
        target = f"@{username}"
    else:
        await message.answer("Перешли пост із каналу або надішли його @username.")
        return
    try:
        chat = await connect_destination(bot, target, user.id)
    except ActionError as e:
        await message.answer(str(e))
        return

    async with Session() as s:
        p = await own_project(s, pid, user.id)
        if p is None:
            return
        if any(d.chat_id == chat.id for d in p.destinations):
            await message.answer("↩️ Цей канал вже підключено.")
        elif len(p.destinations) >= MAX_DESTINATIONS_PER_PROJECT:
            await message.answer(f"⛔ Максимум {MAX_DESTINATIONS_PER_PROJECT} каналів на проєкт.")
        else:
            destination = Destination(chat_id=chat.id, title=chat.title or str(chat.id))
            p.destinations.append(destination)
            await s.commit()
            start_rescan(pid, destination.id, tg)
            await message.answer(f"✅ Підключено: {html.escape(destination.title)}\n"
                                 "🔎 Знову перевіряю джерела: актуальні новини, яких немає в цьому каналі, "
                                 "надійдуть протягом кількох хвилин.")
    await state.clear()


# ---------- API key: here the message with the key is deleted and never passes through the web tunnel ----------

@router.message(Command("key"))
async def cmd_key(message: Message, user: User, state: FSMContext) -> None:
    await pick_project(message, user, state, "key")


async def start_key(message: Message, project: Project, state: FSMContext) -> None:
    await state.set_state(Form.api_key)
    await state.update_data(pid=project.id)
    await message.answer(
        f"🔑 Ключі проєкту «{html.escape(project.name)}»\n\n"
        f"🔵 Gemini: {'✅ є' if project.gemini_key_enc else '❌ немає'}\n"
        f"🟣 Claude: {'✅ є' if project.api_key_enc else '❌ немає'}\n\n"
        "Надішли ключ, і я сам визначу, чий він:\n"
        "• <b>Gemini (безкоштовно)</b>: aistudio.google.com → Get API key\n"
        "• <b>Claude</b>: console.anthropic.com → API Keys (платно)\n\n"
        "Повідомлення з ключем я одразу видалю, а ключ збережу зашифрованим.\n/cancel — скасувати")


@router.message(Form.api_key, F.text)
async def on_api_key(message: Message, user: User, state: FSMContext) -> None:
    pid = (await state.get_data())["pid"]
    key = message.text.strip()
    try:
        await message.delete()
    except TelegramAPIError:
        pass
    status = await message.answer("⏳ Перевіряю ключ...")

    provider, valid = await identify_key(key)
    if provider is None or valid is False:
        await status.edit_text("❌ Цей ключ не приймає ні Google, ні Anthropic. Перевір його і надішли ще раз, "
                               "або /cancel.")
        return

    async with Session() as s:
        p = await own_project(s, pid, user.id)
        if p is None:
            return
        p.set_key_enc(provider, encrypt(key))
        model_provider = provider_of(p.model)
        await s.commit()
    await requeue_no_key(pid)
    await state.clear()
    note = "" if valid else "\n(Зараз не вдалося з'єднатися з провайдером, ключ перевірю під час першого запиту.)"
    if model_provider != provider:
        note += f"\n\nℹ️ Зараз у проєкті обрана модель іншого провайдера. Перемкни її в панелі, " \
                f"щоб використовувати {PROVIDERS[provider]}."
    await status.edit_text(f"🔐 Ключ {PROVIDERS[provider]} збережено зашифрованим." + note)


START_ACTION = {"channel": start_channel, "key": start_key}


@router.callback_query(PickCB.filter())
async def cb_pick(cb: CallbackQuery, callback_data: PickCB, user: User, state: FSMContext) -> None:
    async with Session() as s:
        project = await own_project(s, callback_data.pid, user.id)
    await cb.answer()
    if project is not None:
        await cb.message.edit_reply_markup(reply_markup=None)
        await START_ACTION[callback_data.act](cb.message, project, state)


# ---------- moderation: the quick decision right from the notification ----------

@router.callback_query(PostCB.filter(F.act == "pub"))
async def cb_publish(cb: CallbackQuery, callback_data: PostCB, user: User, bot: Bot) -> None:
    async with Session() as s:
        post = await own_post(s, callback_data.id, user.id)
    if post is None or not await claim(post.id, "pending"):
        await cb.answer("Цей пост уже оброблено")
        return
    start_publish(bot, post.id)
    await cb.message.edit_reply_markup(reply_markup=None)
    await cb.answer("⏳ Надсилаю в канал")
    await cb.message.reply("✅ Опубліковано")


@router.callback_query(PostCB.filter(F.act == "skip"))
async def cb_skip(cb: CallbackQuery, callback_data: PostCB, user: User) -> None:
    async with Session() as s:
        post = await own_post(s, callback_data.id, user.id)
        if post and post.status == "pending":
            post.status = "skipped"
            post_event(s, post, "skip", "пропущено вручну")
            await s.commit()
    await cb.message.delete()
    await cb.answer("Пропущено")


@router.callback_query()
async def cb_outdated(cb: CallbackQuery) -> None:
    """Buttons of the old chat menu still sit in the history."""
    await cb.answer("Ця дія тепер у панелі. Натисни кнопку «Панель» біля поля введення.", show_alert=True)


@router.message(StateFilter(None))
async def fallback(message: Message, user: User) -> None:
    await show_home(message, user)
