@echo off
setlocal DisableDelayedExpansion
if /i "%~1"=="--no-browser" (
    if not exist "%~dp0.venv\Scripts\python.exe" (
        >&2 echo Image Orderer is not installed. Run the setup command first.
        exit /b 2
    )
    "%~dp0.venv\Scripts\python.exe" -E -s -B -X utf8 "%~dp0app\scripts\launch_v34.py" --no-browser
    exit /b
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0start.ps1"
exit /b %errorlevel%
