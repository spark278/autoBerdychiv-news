@echo off
chcp 65001 >nul
title autoBerdychiv-news
cd /d "%~dp0"
set PYTHONUTF8=1

if not exist ".venv\Scripts\python.exe" (
    echo Перший запуск: встановлюю залежності...
    python -m venv .venv || goto :fail
    ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || goto :fail
)

if not exist ".env" (
    echo Немає файлу .env. Скопіюй .env.example у .env і заповни його.
    goto :fail
)
findstr /r /c:"^BOT_TOKEN=..*" .env >nul || (
    echo У .env не заповнено BOT_TOKEN. Візьми токен у @BotFather.
    goto :fail
)
findstr /r /c:"^ADMIN_IDS=..*" .env >nul || (
    echo У .env не заповнено ADMIN_IDS. Свій ID можна дізнатися в @userinfobot.
    goto :fail
)

:loop
echo.
echo Бот запускається. Щоб зупинити, закрий це вікно або натисни Ctrl+C.
echo.
".venv\Scripts\python.exe" -m app.main
echo.
echo Бот зупинився (код %errorlevel%). Перезапуск через 10 секунд...
timeout /t 10
goto loop

:fail
echo.
pause
exit /b 1
