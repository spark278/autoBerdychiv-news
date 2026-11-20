"""Daily database backup, run by newsbot-backup.timer: python deploy/backup.py

Uses SQLite's online backup, so the bot keeps running. Keeps the last KEEP copies in backups/.
"""
import gzip
import shutil
import sqlite3
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "news.db"
OUT = ROOT / "backups"
KEEP = 14


def main() -> None:
    OUT.mkdir(exist_ok=True)
    plain = OUT / f"news-{date.today()}.db"
    source = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    target = sqlite3.connect(plain)
    with target:
        source.backup(target)
    source.close()
    target.close()

    packed = plain.with_suffix(".db.gz")
    with plain.open("rb") as src, gzip.open(packed, "wb") as dst:
        shutil.copyfileobj(src, dst)
    plain.unlink()
    packed.chmod(0o600)

    for old in sorted(OUT.glob("news-*.db.gz"))[:-KEEP]:
        old.unlink()
    print(f"{packed} ({packed.stat().st_size // 1024} КБ)")


if __name__ == "__main__":
    main()
