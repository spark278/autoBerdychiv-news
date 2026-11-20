import asyncio
import html
import re
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import feedparser
import httpx
import trafilatura

from app.config import settings
from app.sources import RawItem

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NewsBot/1.0)"}
FIRST_FETCH = 3  # entries without a date: on the very first fetch take only the latest few, not the whole archive
MAX_PER_FETCH = 20
_ALT_LINK_RE = re.compile(r"<link[^>]+type=[\"']application/(?:rss|atom)\+xml[\"'][^>]*>", re.IGNORECASE)
_HREF_RE = re.compile(r"href=[\"']([^\"']+)")
_OG_IMAGE_RE = re.compile(r"<meta[^>]+(?:property|name)=[\"'](?:og:image|twitter:image)[\"'][^>]*>", re.IGNORECASE)
_CONTENT_RE = re.compile(r"content=[\"']([^\"']+)", re.IGNORECASE)
_IMG_RE = re.compile(r"<img[^>]+src=[\"']([^\"']+)", re.IGNORECASE)
_VIDEO_RE = re.compile(r"<(?:video|source)[^>]+src=[\"']([^\"']+)", re.IGNORECASE)
MAX_MEDIA = 10  # the size of a Telegram album
# Sites without RSS: a section page that lists its articles, e.g. https://site/blog/ with links to https://site/blog/<slug>/.
_LINK_OR_TIME_RE = re.compile(r"<a[^>]+href=[\"']([^\"'#]+)[\"']|<time[^>]+datetime=[\"']([^\"']+)[\"']", re.IGNORECASE)
_NOT_ARTICLE_RE = re.compile(r"/(?:page/\d+|feed|category|tag|author)(?:/|$)", re.IGNORECASE)
_TITLE_RE = re.compile(r"<title[^>]*>([^<]+)", re.IGNORECASE)
MIN_PAGE_LINKS = 3  # fewer article links: probably not a list of articles


async def _get(url: str) -> httpx.Response:
    async with httpx.AsyncClient(headers=HEADERS, timeout=20, follow_redirects=True) as client:
        response = await client.get(url)
        response.raise_for_status()
        return response


async def resolve_feed(url: str) -> tuple[str, str]:
    """Find an RSS/Atom feed for a site or feed url. Returns (feed_url, title)."""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    try:
        response = await _get(url)
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (401, 403, 429):
            raise ValueError("сайт блокує автоматичний доступ; спробуй його Telegram-канал") from e
        raise ValueError(f"сайт відповів помилкою {e.response.status_code}") from e
    except httpx.HTTPError as e:
        raise ValueError("сайт недоступний") from e
    feed = feedparser.parse(response.content)
    if feed.entries:
        return str(response.url), feed.feed.get("title", url)

    candidates = []
    for tag in _ALT_LINK_RE.findall(response.text):
        if m := _HREF_RE.search(tag):
            candidates.append(urljoin(str(response.url), html.unescape(m.group(1))))
    candidates.append(urljoin(str(response.url), "/feed/"))  # WordPress default

    for candidate in candidates:
        try:
            r = await _get(candidate)
        except httpx.HTTPError:
            continue
        feed = feedparser.parse(r.content)
        if feed.entries:
            return str(r.url), feed.feed.get("title", url)

    # No feed, or one without these articles: read the page itself as a list of articles.
    if len(_page_links(response.text, str(response.url))) >= MIN_PAGE_LINKS:
        title = _TITLE_RE.search(response.text)
        return str(response.url), _strip_html(title.group(1)) if title else url
    raise ValueError("на сайті не знайдено RSS чи списку статей; спробуй посилання на розділ новин")


def _strip_html(value: str) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", value))
    return re.sub(r"\s+", " ", text).strip()


async def _article(url: str) -> tuple[str | None, str | None]:
    """The article's text and its main picture."""
    try:
        response = await _get(url)
    except httpx.HTTPError:
        return None, None
    text = await asyncio.to_thread(trafilatura.extract, response.text, url=url)
    tag = _OG_IMAGE_RE.search(response.text)
    content = _CONTENT_RE.search(tag.group()) if tag else None
    return text, urljoin(url, html.unescape(content.group(1))) if content else None


def _parse_time(value: str) -> datetime | None:
    """An ISO time from the page -> naive UTC; a time without a zone is taken as local."""
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ZoneInfo(settings.timezone))
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


def _page_links(page: str, page_url: str) -> list[tuple[str, datetime | None]]:
    """Article links of a section page, newest first as the page shows them, each with the first
    <time datetime> that follows it before the next article."""
    base = urlsplit(page_url)
    prefix = base.path if base.path.endswith("/") else base.path.rsplit("/", 1)[0] + "/"
    if prefix == "/":
        return []  # on a home page every link looks like an article
    found: dict[str, datetime | None] = {}
    last = None
    for m in _LINK_OR_TIME_RE.finditer(page):
        if m.group(2):
            if last and found[last] is None:
                found[last] = _parse_time(html.unescape(m.group(2)))
            continue
        link = urlsplit(urljoin(page_url, html.unescape(m.group(1))))
        if (
            link.netloc == base.netloc and not link.query and link.path.startswith(prefix)
            and link.path.rstrip("/") != prefix.rstrip("/") and not _NOT_ARTICLE_RE.search(link.path[len(prefix) - 1:])
        ):
            last = link._replace(scheme=base.scheme, fragment="").geturl()
            found.setdefault(last, None)
    return list(found.items())


async def _page_article(url: str) -> tuple[str, datetime | None, str | None]:
    """A page article's title with text, its date and main picture."""
    response = await _get(url)
    doc = await asyncio.to_thread(trafilatura.bare_extraction, response.text, url=url, with_metadata=True)
    doc = doc.as_dict() if doc is not None and not isinstance(doc, dict) else doc or {}
    title = doc.get("title") or ""
    if (site := doc.get("sitename")) and title.endswith(site):  # "Article - Site name"
        title = title[: -len(site)].rstrip(" -–—|")
    tag = _OG_IMAGE_RE.search(response.text)
    content = _CONTENT_RE.search(tag.group()) if tag else None
    image = urljoin(url, html.unescape(content.group(1))) if content else None
    published = _parse_time(doc["date"]) if doc.get("date") else None
    return f"{title}\n\n{doc.get('text') or ''}".strip(), published, image


async def _fetch_page(page: str, page_url: str, known_ids: set[str], first: bool, since: datetime) -> list[RawItem]:
    items = []
    links = _page_links(page, page_url)[:MAX_PER_FETCH]
    for index, (link, published) in reversed(list(enumerate(links))):  # oldest first
        if link in known_ids:
            continue
        if (published < since) if published else (first and index >= FIRST_FETCH):
            items.append(RawItem(external_id=link, url=link, text="", published_at=published))
            continue
        try:
            text, article_date, image = await _page_article(link)
        except httpx.HTTPError:
            continue  # try again next time
        published = published or article_date
        if published and published < since:
            text = ""  # the article itself says it's old
        items.append(RawItem(external_id=link, url=link, text=text, published_at=published, media=[image] if image else []))
    return items


def _feed_media(entry) -> list[str]:
    """Photo and video urls a feed gives for an entry: media tags, enclosures and tags inside the summary.
    Videos go first: a thumbnail next to its own video would only repeat it."""
    tagged = [m for m in entry.get("media_content", []) if m.get("url")]
    is_video = lambda m: str(m.get("medium")) == "video" or str(m.get("type", "")).startswith("video/")  # noqa: E731
    videos = [m["url"] for m in tagged if is_video(m)]
    videos += [e.get("href") for e in entry.get("enclosures", []) if str(e.get("type", "")).startswith("video/")]
    videos += _VIDEO_RE.findall(entry.get("summary", ""))
    found = videos + [m["url"] for m in tagged if not is_video(m)]
    if not videos:
        found += [m.get("url") for m in entry.get("media_thumbnail", [])]
    found += [e.get("href") for e in entry.get("enclosures", []) if str(e.get("type", "")).startswith("image/")]
    found += _IMG_RE.findall(entry.get("summary", ""))
    urls = [html.unescape(url) for url in found if url and url.startswith(("http://", "https://"))]
    return list(dict.fromkeys(urls))[:MAX_MEDIA]


def _published(entry) -> datetime | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")  # feedparser normalizes them to UTC
    return datetime(*parsed[:6]) if parsed else None


async def fetch(feed_url: str, known_ids: set[str], first: bool, since: datetime) -> list[RawItem]:
    """New feed entries. Those published before `since` are remembered as seen without loading the article."""
    response = await _get(feed_url)
    feed = feedparser.parse(response.content)
    if not feed.entries and "html" in response.headers.get("content-type", ""):
        return await _fetch_page(response.text, str(response.url), known_ids, first, since)
    entries = feed.entries[:MAX_PER_FETCH]

    items = []
    for index, entry in reversed(list(enumerate(entries))):  # oldest first
        entry_id = entry.get("id") or entry.get("link")
        if not entry_id or entry_id in known_ids:
            continue
        link = entry.get("link", "")
        published = _published(entry)
        if (published < since) if published else (first and index >= FIRST_FETCH):
            # Too old, or back catalogue without dates: remember it as seen (empty text = no post), don't publish it.
            items.append(RawItem(external_id=entry_id, url=link, text="", published_at=published))
            continue
        summary = _strip_html(entry.get("summary", ""))
        files = _feed_media(entry)
        # Feeds often carry only a teaser, so pull the article itself when the summary is short or has no media.
        article, image = await _article(link) if link and (len(summary) < 500 or not files) else (None, None)
        body = (article if len(summary) < 500 else None) or summary
        text = f"{entry.get('title', '')}\n\n{body}".strip()
        if image and not files:
            files = [image]
        items.append(RawItem(external_id=entry_id, url=link, text=text, published_at=published, media=files))
    return items
