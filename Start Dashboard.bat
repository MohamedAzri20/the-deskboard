@echo off
title The DeskBoard
cd /d "%~dp0"
rem .installed-v4 is created after the current requirements are installed
if not exist ".installed-v4" (
    echo Installing packages - one time only...
    python -m pip install -r requirements.txt || (echo. & echo Install failed. Is Python installed? Run: winget install Python.Python.3.12 & pause & exit /b 1)
    echo done> .installed-v4
)
python "%~dp0server.py"
pause
