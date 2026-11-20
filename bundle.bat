@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
".venv\Scripts\python.exe" deploy\make_bundle.py
echo.
echo Upload deploy\newsbot.zip to the server and run setup.sh (see deploy\DEPLOY.md).
pause
