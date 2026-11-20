# model id -> (provider, label shown in the bot)
MODELS = {
    "gemini-3.8-flash": ("gemini", "Gemini 3.8 Flash · безкоштовно"),
    "gemini-3.5-flash-lite": ("gemini", "Gemini 3.5 Flash-Lite · безкоштовно"),
    "claude-opus-5-5": ("anthropic", "Claude Opus 5.5 · якісніше"),
    "claude-haiku-5-5": ("anthropic", "Claude Haiku 5.5 · дешевше"),
}
DEFAULT_MODEL = "gemini-3.8-flash"
PROVIDERS = {"anthropic": "Claude (Anthropic)", "gemini": "Gemini (Google)"}
# Models that accept the server-side refusal fallback (`fallbacks: "default"`).
FALLBACK_MODELS = {"claude-opus-5-5"}


def provider_of(model: str) -> str:
    return MODELS.get(model, ("anthropic", ""))[0]


def model_label(model: str) -> str:
    return MODELS.get(model, ("", model))[1]


MAX_PROJECTS_PER_USER = 5
MAX_SOURCES_PER_PROJECT = 30
MAX_DESTINATIONS_PER_PROJECT = 5
MAX_REPORTS_PER_PROJECT = 10
MIN_ITEM_LENGTH = 40

# Schedule presets the bot cycles through
INTERVAL_OPTIONS = [0, 15, 30, 60, 120]  # minutes between posts
WINDOW_OPTIONS = [(0, 24), (8, 22), (9, 21), (7, 23)]  # local hours when posting is allowed
AGE_OPTIONS = [6, 12, 24, 48, 72]  # how many hours after publication a news item still counts as current
DEFAULT_MAX_AGE = 24
REPORT_REPEATS = {"daily": "щодня", "weekdays": "у будні", "weekends": "у вихідні", "once": "один раз"}

DEFAULT_TEMPLATE = """Структура поста:
- заголовок: одне доречне емодзі і коротка фраза жирним (<b>...</b>)
- 1–2 короткі абзаци з суттю: хто, що, де, коли
- якщо є важливі деталі (дати, цифри, умови, адреси), виділи їх списком з «•»
- наприкінці посилання на першоджерело: 🔗 <a href="ПОСИЛАННЯ">Джерело</a>
- 2–3 хештеги в останньому рядку

Стиль: нейтральний, без клікбейту, зрозумілою мовою.
Довжина: до 900 символів."""
