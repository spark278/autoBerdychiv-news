from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from app.config import settings
from app.db import Session
from app.models import User


class AccessMiddleware(BaseMiddleware):
    """Registers every user and lets only allowed ones through (except /start, which redeems invites)."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        tg_user = event.from_user
        if tg_user is None:
            return None
        async with Session() as s:
            user = await s.get(User, tg_user.id)
            if user is None:
                user = User(id=tg_user.id, username=tg_user.username, is_allowed=settings.access_mode == "open")
                s.add(user)
            if tg_user.id in settings.admins:
                user.is_allowed = True
            await s.commit()
        data["user"] = user

        if user.is_allowed:
            return await handler(event, data)
        if isinstance(event, Message) and (event.text or "").startswith("/start"):
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            await event.answer("🔒 Немає доступу", show_alert=True)
        else:
            await event.answer("🔒 Бот працює за запрошеннями. Попроси посилання в адміністратора.")
        return None
