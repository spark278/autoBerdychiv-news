from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore")

    bot_token: str
    admin_ids: str = ""
    access_mode: str = "invite"  # open | invite
    fernet_key: str

    tg_api_id: int | None = None
    tg_api_hash: str | None = None

    telegram_interval: int = 60  # Telegram channels: being first matters most here
    fetch_interval: int = 300  # sites and RSS: they publish rarely and each new article costs a full download
    timezone: str = "Europe/Kyiv"
    database_url: str = f"sqlite+aiosqlite:///{(DATA_DIR / 'news.db').as_posix()}"
    api_port: int = 8765
    web_url: str = ""  # public HTTPS address of the web panel; Telegram opens a Mini App only from such an address
    reader_bot_token: str = ""  # the public bot for readers; empty = it doesn't run
    reader_project_id: int = 1  # the project whose moderation receives what readers send

    @property
    def admins(self) -> set[int]:
        return {int(x) for x in self.admin_ids.replace(" ", "").split(",") if x}

    @property
    def tg_session_path(self) -> str:
        return str(DATA_DIR / "reader")


settings = Settings()
