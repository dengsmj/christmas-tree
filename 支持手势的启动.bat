@echo off
cd /d "%~dp0"
title Xmas Tree - local server

where node >nul 2>nul
if errorlevel 1 goto trypython

echo Starting local server on http://127.0.0.1:8765 ...
start "" http://127.0.0.1:8765/
node server.mjs
pause
exit /b 0

:trypython
where python >nul 2>nul
if errorlevel 1 goto nopython

echo Node.js not found, falling back to Python http.server ...
start "" http://127.0.0.1:8765/
python -m http.server 8765 --bind 127.0.0.1
exit /b 0

:nopython
echo.
echo Neither Node.js nor Python was found.
echo Install Node.js from https://nodejs.org and run this file again.
echo.
pause
exit /b 1
