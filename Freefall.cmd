@echo off
rem Starts the Freefall tray app. Creates or completes .venv next to this file when needed (needs uv).
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"
.venv\Scripts\python.exe -c "import comtypes, pystray, sounddevice" >nul 2>nul
if errorlevel 1 (
  where uv >nul 2>nul || (echo uv is required: winget install astral-sh.uv & pause & exit /b 1)
  if not exist .venv\Scripts\python.exe uv venv --python 3.12 .venv || (pause & exit /b 1)
  uv pip install --python .venv\Scripts\python.exe -e ".[voice,tray]" || (pause & exit /b 1)
)
start "" .venv\Scripts\pythonw.exe -m freefall.tray_win
