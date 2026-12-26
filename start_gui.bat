@echo off
setlocal
set "PYTHONUTF8=1"

REM Wechsle in den Ordner dieser BAT-Datei.
cd /d "%~dp0"

REM Bevorzuge die Projekt-.venv (enthaelt Bot + GUI + Overlay + Recherche).
set "VENVDIR=.venv"
if not exist "%VENVDIR%\Scripts\python.exe" set "VENVDIR=.venv-gui"
set "PYTHON=%VENVDIR%\Scripts\python.exe"
set "PYTHONW=%VENVDIR%\Scripts\pythonw.exe"
if not exist "%PYTHON%" (
    echo [INFO] Keine Projekt-venv gefunden, nutze System-Python.
    set "PYTHON=python"
    set "PYTHONW=pythonw"
)

"%PYTHON%" -c "import sv_ttk, aiohttp, httpx, bs4" >nul 2>&1
if errorlevel 1 (
    echo [INFO] Installiere fehlende GUI- und Bot-Abhaengigkeiten ...
    "%PYTHON%" -m pip install -r requirements.txt -r requirements-gui.txt
    if errorlevel 1 (
        echo [FEHLER] Abhaengigkeiten konnten nicht installiert werden.
        pause
        exit /b 1
    )
)

REM GUI ohne Konsolenfenster starten (pythonw); Fallback auf python.exe.
if /i not "%PYTHONW%"=="pythonw" if not exist "%PYTHONW%" set "PYTHONW=%PYTHON%"
start "DaWastehBot GUI" "%PYTHONW%" pandabot_gui.py
exit /b 0
