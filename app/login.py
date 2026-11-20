"""One-time login of the service Telegram account: python -m app.login"""
import asyncio

from telethon import TelegramClient

from app.config import settings


async def main() -> None:
    if not (settings.tg_api_id and settings.tg_api_hash):
        raise SystemExit("Заповни TG_API_ID і TG_API_HASH у .env (https://my.telegram.org)")
    client = TelegramClient(settings.tg_session_path, settings.tg_api_id, settings.tg_api_hash)
    await client.start()  # asks for the phone number and login code in the console
    me = await client.get_me()
    print(f"Готово, увійшли як {me.first_name} (@{me.username}). Сесію збережено в data/reader.session")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
