import shutil

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models import Base, Post

engine = create_async_engine(settings.database_url)
Session = async_sessionmaker(engine, expire_on_commit=False)


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_add_missing_columns)
        await conn.run_sync(_widen_posts_unique)


def _add_missing_columns(conn) -> None:
    """Minimal migration: add columns introduced after the table was created."""
    inspector = inspect(conn)
    for table in Base.metadata.sorted_tables:
        existing = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing:
                continue
            ddl = f"ALTER TABLE {table.name} ADD COLUMN {column.name} {column.type.compile(conn.dialect)}"
            default = column.default.arg if column.default is not None and column.default.is_scalar else None
            if isinstance(default, bool):
                ddl += f" DEFAULT {int(default)}"
            elif isinstance(default, int):
                ddl += f" DEFAULT {default}"
            conn.execute(text(ddl))


def _widen_posts_unique(conn) -> None:
    """One news item may now have a post per channel. SQLite can't change a constraint, so the table is rebuilt."""
    if conn.dialect.name != "sqlite":
        return
    inspector = inspect(conn)
    if ["project_id", "item_id"] not in [u["column_names"] for u in inspector.get_unique_constraints("posts")]:
        return
    path = conn.engine.url.database
    shutil.copy2(path, f"{path}.before-channel-posts")
    for index in inspector.get_indexes("posts"):
        conn.execute(text(f'DROP INDEX "{index["name"]}"'))
    conn.execute(text("ALTER TABLE posts RENAME TO posts_old"))
    Post.__table__.create(conn)
    columns = ", ".join(c.name for c in Post.__table__.columns)
    conn.execute(text(f"INSERT INTO posts ({columns}) SELECT {columns} FROM posts_old"))
    conn.execute(text("DROP TABLE posts_old"))
