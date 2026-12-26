@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Run START.cmd once before CHECK.cmd
  goto fail
)
if /i "%~1"=="both" (
  call npm ci --prefix interop --ignore-scripts
  if errorlevel 1 goto fail
  set "CHECK_JS=1"
)
.venv\Scripts\python.exe verify.py
if errorlevel 1 goto fail
pause
exit /b 0
:fail
pause
exit /b 1
