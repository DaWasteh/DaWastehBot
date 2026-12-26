@echo off
setlocal
set "PYTHONUTF8=1"

REM Wechsle in den Ordner dieser BAT-Datei.
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [FEHLER] .venv wurde nicht gefunden.
    echo Bitte erst installieren/anlegen, z.B.:
    echo   python -m venv .venv
    echo   .venv\Scripts\activate
    echo   pip install -r requirements.txt
    pause
    exit /b 1
)

".venv\Scripts\python.exe" pandabot.py
pause
