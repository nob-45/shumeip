@echo off
cd /d %~dp0
if not exist node_modules (
  echo Installing dependencies...
  call npm.cmd install --no-audit --no-fund
)
echo.
echo Starting Smart Home dev server...
echo Open http://127.0.0.1:5173 in your browser.
echo.
call npm.cmd run dev
pause
