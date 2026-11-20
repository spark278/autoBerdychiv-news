from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.config import settings


class PickCB(CallbackData, prefix="pick"):
    """A project chosen for a chat-only action."""
    act: str  # key | channel
    pid: int


class PostCB(CallbackData, prefix="post"):
    act: str  # pub | skip
    id: int


class IncomingCB(CallbackData, prefix="in"):
    """A card in the bot for readers."""
    act: str  # send | edit | skip | answer | block
    id: int  # post


def panel_kb() -> InlineKeyboardMarkup | None:
    if not settings.web_url:
        return None
    kb = InlineKeyboardBuilder()
    kb.button(text="🖥 Відкрити панель", web_app=WebAppInfo(url=settings.web_url))
    return kb.as_markup()


def pick_project_kb(projects, act: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for p in projects:
        kb.button(text=p.name, callback_data=PickCB(act=act, pid=p.id))
    kb.adjust(1)
    return kb.as_markup()


def answered_kb(post_id: int) -> InlineKeyboardMarkup:
    """A card that needs no decision any more: the talk with the reader can still go on."""
    kb = InlineKeyboardBuilder()
    kb.button(text="💬 Відповісти", callback_data=IncomingCB(act="answer", id=post_id))
    kb.button(text="🚫 Заблокувати", callback_data=IncomingCB(act="block", id=post_id))
    kb.adjust(2)
    return kb.as_markup()


def incoming_kb(post_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="📤 На модерацію", callback_data=IncomingCB(act="send", id=post_id))
    kb.button(text="✏️ Редагувати", callback_data=IncomingCB(act="edit", id=post_id))
    kb.button(text="❌ Пропустити", callback_data=IncomingCB(act="skip", id=post_id))
    kb.button(text="💬 Відповісти", callback_data=IncomingCB(act="answer", id=post_id))
    kb.button(text="🚫 Заблокувати", callback_data=IncomingCB(act="block", id=post_id))
    kb.adjust(2, 2, 1)
    return kb.as_markup()


def review_kb(post_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Опублікувати", callback_data=PostCB(act="pub", id=post_id))
    kb.button(text="❌ Пропустити", callback_data=PostCB(act="skip", id=post_id))
    if settings.web_url:
        kb.button(text="🖥 Редагувати в панелі", web_app=WebAppInfo(url=settings.web_url))
    kb.adjust(2, 1)
    return kb.as_markup()
