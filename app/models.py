from datetime import date, datetime, timezone

from sqlalchemy import (
    BigInteger, Boolean, Column, Date, DateTime, Float, ForeignKey, Integer, String, Table, Text, UniqueConstraint, func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.defaults import DEFAULT_MAX_AGE, DEFAULT_MODEL, DEFAULT_TEMPLATE


class Base(DeclarativeBase):
    pass


project_sources = Table(
    "project_sources",
    Base.metadata,
    Column("project_id", ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
    Column("source_id", ForeignKey("sources.id", ondelete="CASCADE"), primary_key=True),
    Column("max_age_hours", Integer),  # None: the project's limit applies
)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)  # Telegram user id
    username: Mapped[str | None] = mapped_column(String(64))
    is_allowed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Invite(Base):
    __tablename__ = "invites"

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    created_by: Mapped[int] = mapped_column(BigInteger)
    used_by: Mapped[int | None] = mapped_column(BigInteger)


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    template: Mapped[str] = mapped_column(Text, default=DEFAULT_TEMPLATE)
    model: Mapped[str] = mapped_column(String(64), default=DEFAULT_MODEL)
    auto_publish: Mapped[bool] = mapped_column(Boolean, default=False)
    keywords: Mapped[str] = mapped_column(Text, default="")
    api_key_enc: Mapped[str | None] = mapped_column(Text)  # Anthropic
    gemini_key_enc: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # Publishing schedule
    post_interval: Mapped[int] = mapped_column(Integer, default=0)  # min minutes between posts, 0 = no limit
    window_start: Mapped[int] = mapped_column(Integer, default=0)  # local hour
    window_end: Mapped[int] = mapped_column(Integer, default=24)
    silent: Mapped[bool] = mapped_column(Boolean, default=False)  # publish without notification sound
    link_preview: Mapped[bool] = mapped_column(Boolean, default=True)
    max_age_hours: Mapped[int] = mapped_column(Integer, default=DEFAULT_MAX_AGE)  # older news is not taken

    sources: Mapped[list["Source"]] = relationship(secondary=project_sources, lazy="selectin")
    destinations: Mapped[list["Destination"]] = relationship(cascade="all, delete-orphan", lazy="selectin")

    def key_enc(self, provider: str) -> str | None:
        return self.gemini_key_enc if provider == "gemini" else self.api_key_enc

    def set_key_enc(self, provider: str, value: str | None) -> None:
        if provider == "gemini":
            self.gemini_key_enc = value
        else:
            self.api_key_enc = value


class Source(Base):
    """A news source shared by every project subscribed to it, so it is fetched once."""
    __tablename__ = "sources"
    __table_args__ = (UniqueConstraint("kind", "ref"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # telegram | rss | report | reader
    ref: Mapped[str] = mapped_column(String(512))  # channel username or feed url
    title: Mapped[str] = mapped_column(String(256), default="")
    cursor: Mapped[str | None] = mapped_column(String(64))  # last seen message id; None = never fetched
    error: Mapped[str | None] = mapped_column(Text)
    last_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Destination(Base):
    __tablename__ = "destinations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    title: Mapped[str] = mapped_column(String(256))
    # Regular posts reach the channel from this moment on. None: added before this was tracked, set by the first rescan.
    connected_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    )


class Item(Base):
    """A raw piece of news as it came from a source."""
    __tablename__ = "items"
    __table_args__ = (UniqueConstraint("source_id", "external_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    external_id: Mapped[str] = mapped_column(String(512))
    url: Mapped[str] = mapped_column(String(1024), default="")
    text: Mapped[str] = mapped_column(Text)
    text_hash: Mapped[str] = mapped_column(String(40), index=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime)  # naive UTC, when the source published it
    media: Mapped[str | None] = mapped_column(Text)  # JSON list, see RawItem.media
    author: Mapped[str | None] = mapped_column(String(256))  # who sent it, for news from readers
    author_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    source: Mapped[Source] = relationship(lazy="selectin")


class Post(Base):
    """An item rewritten for one project.

    status: new -> pending (waiting for moderation) -> scheduled -> publishing -> published | skipped | error
            no_key: waiting until the project owner sets an API key
            publishing: being sent right now; a failure returns the post to pending
            rewriting: rewritten again at the moderator's request, then back to pending
            incoming: sent by a reader, the owner decides in the bot for readers whether it goes to pending
    Datetimes are naive UTC (SQLite drops tzinfo).
    """
    __tablename__ = "posts"
    __table_args__ = (UniqueConstraint("project_id", "item_id", "destination_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"))
    destination_id: Mapped[int] = mapped_column(Integer, default=0)  # 0 = every channel of the project
    text: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="new", index=True)
    error: Mapped[str | None] = mapped_column(Text)
    publish_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    project: Mapped[Project] = relationship(lazy="selectin")
    item: Mapped[Item] = relationship(lazy="selectin")

    @property
    def targets(self) -> list[Destination]:
        if not self.destination_id:
            return list(self.project.destinations)
        return [d for d in self.project.destinations if d.id == self.destination_id]


class BlockedReader(Base):
    __tablename__ = "blocked_readers"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)  # Telegram user id


class ReaderCard(Base):
    """Which post a card in the owner's chat stands for, so that a reply to the card finds the reader."""
    __tablename__ = "reader_cards"

    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    post_id: Mapped[int] = mapped_column(Integer)


class FuelPrice(Base):
    """The average price of a fuel on the day of a price table: no site gives the oblast's changes, so they are ours."""
    __tablename__ = "fuel_prices"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    fuel: Mapped[str] = mapped_column(String(16), primary_key=True)
    price: Mapped[float] = mapped_column(Float)


class Report(Base):
    """A post made on a schedule from data at an address: an API or a page, read at that moment.

    repeat: daily | weekdays | weekends | once (on run_date). Dates and the hour are local time.
    parsers: ready-made parsers, separated by commas, then `instruction` is the post's text with placeholders.
    None: an AI writes the post from the data at `url`, by `instruction`.
    """
    __tablename__ = "reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    url: Mapped[str] = mapped_column(String(1024))
    instruction: Mapped[str] = mapped_column(Text)
    parsers: Mapped[str | None] = mapped_column("parser", Text)  # the column predates reports with several parsers
    repeat: Mapped[str] = mapped_column(String(16), default="daily")
    run_date: Mapped[date | None] = mapped_column(Date)
    hour: Mapped[int] = mapped_column(Integer, default=9)
    minute: Mapped[int] = mapped_column(Integer, default=0)
    review: Mapped[bool] = mapped_column(Boolean, default=True)  # moderation first, or straight to the channels
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_on: Mapped[date | None] = mapped_column(Date)  # keeps a report to one run a day

    @property
    def parser_keys(self) -> list[str]:
        return self.parsers.split(",") if self.parsers else []


class Event(Base):
    """A line of the journal: what happened to a news item and why.

    kind: take (accepted) | ready (rewritten, scheduled) | skip | publish | error
    Datetimes are naive UTC. project_id is None for problems of a source shared between projects.
    """
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None), index=True,
    )
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)
    reason: Mapped[str] = mapped_column(String(512))
    title: Mapped[str] = mapped_column(String(256), default="")
    source: Mapped[str] = mapped_column(String(256), default="")
    url: Mapped[str] = mapped_column(String(1024), default="")
