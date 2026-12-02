@echo off
setlocal DisableDelayedExpansion
if not exist "%~dp0.venv\Scripts\python.exe" (
    >&2 echo Image Orderer is not installed. Run the setup command first.
    exit /b 2
)
"%~dp0.venv\Scripts\python.exe" -E -s -B -X utf8 "%~dp0app\scripts\workflow_v34.py" %*
exit /b %errorlevel%
