@echo off
setlocal
cd /d "%~dp0ai" || exit /b 1
powershell.exe -NoProfile -Command "try { $page=Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 -MaximumRedirection 0 'http://127.0.0.1:8797/'; if($page.Content.Contains('Factory Lab') -and $page.Content.Contains('/milg-widget.js')) { exit 0 } } catch {} exit 1"
if not errorlevel 1 (
  start "" "http://127.0.0.1:8797/"
  exit /b 0
)
echo MILG Factory Lab - Keep this window open. Press Ctrl+C to stop.
python -B -X utf8 -u -m mlng_ai.factory_lab --open
if errorlevel 1 pause
