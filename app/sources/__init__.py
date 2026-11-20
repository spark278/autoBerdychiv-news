import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime

_TG_RE = re.compile(
    r"^(?:@|(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?)([A-Za-z][A-Za-z0-9_]{3,31})/?$", re.IGNORECASE
)


@dataclass
class RawItem:
    external_id: str
    url: str
    text: str
    published_at: datetime | None = None  # naive UTC; None if the source doesn't say
    media: list[str] = field(default_factory=list)  # Telegram message ids with photos and videos, or file urls


def parse_telegram(line: str) -> str | None:
    """'@name', 't.me/name', 'https://t.me/s/name' -> 'name'."""
    m = _TG_RE.match(line.strip())
    return m.group(1).lower() if m else None


def text_hash(text: str) -> str:
    """Hash of the normalized beginning of a text, to catch the same news reposted by several sources."""
    normalized = re.sub(r"\W+", "", text.lower())[:500]
    return hashlib.sha1(normalized.encode()).hexdigest()


def matches_keywords(keywords: str, text: str) -> bool:
    """'бердичів, житомир, -реклама': at least one plain word must occur, no '-' word may occur."""
    words = [w.strip().lower() for w in keywords.split(",") if w.strip()]
    include = [w for w in words if not w.startswith("-")]
    exclude = [w[1:] for w in words if w.startswith("-")]
    low = text.lower()
    if any(w in low for w in exclude):
        return False
    return not include or any(w in low for w in include)
