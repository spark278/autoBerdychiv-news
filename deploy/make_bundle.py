"""Packs the bot for the server: python deploy/make_bundle.py -> deploy/newsbot.zip

Includes .env and data/ (database, Telegram session) so the server starts with the same state.
The archive contains secrets: upload it only to your own server and don't share it.
"""
import socket
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "deploy" / "newsbot.zip"
API_PORT = 8765
SKIP_DIRS = {".venv", "__pycache__", ".git", "archive", "backups", "cloudflare"}  # cloudflare: deployed separately
SKIP_SUFFIXES = {".zip", ".pyc", ".bat", ".log"}


def bot_is_running() -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", API_PORT)) == 0


def main() -> None:
    if bot_is_running():
        sys.exit("Бот працює. Закрий його вікно і запусти ще раз: копія бази з працюючого бота може бути неповною.")
    count = 0
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(ROOT.rglob("*")):
            rel = path.relative_to(ROOT)
            if path.is_dir() or SKIP_DIRS & set(rel.parts) or SKIP_SUFFIXES & set(path.suffixes):  # also bot.log.1
                continue
            if path.name.endswith("-journal") or ".before-" in path.name:  # old local database copies
                continue
            data = path.read_bytes()
            if path.suffix in {".sh", ".service", ".timer"}:
                data = data.replace(b"\r\n", b"\n")  # Linux scripts must have LF line endings
            if rel.as_posix() == ".env":
                data = data.removeprefix(b"\xef\xbb\xbf")  # Windows editors may add a BOM
            z.writestr(rel.as_posix(), data)  # forward slashes, so Linux unpacks folders correctly
            count += 1
    print(f"{OUT} ({count} файлів, {OUT.stat().st_size // 1024} КБ)")


if __name__ == "__main__":
    main()
