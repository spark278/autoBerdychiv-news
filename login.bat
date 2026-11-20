@echo off
chcp 65001 >nul
title autoBerdychiv-news: вхід сервісного акаунта
cd /d "%~dp0"
set PYTHONUTF8=1

echo Вхід сервісного Telegram-акаунта для читання каналів.
echo Знадобиться номер телефону в міжнародному форматі з кодом країни (+48..., +1..., +380...) і код, який прийде в Telegram.
echo.
".venv\Scripts\python.exe" -m app.login
echo.
pause
