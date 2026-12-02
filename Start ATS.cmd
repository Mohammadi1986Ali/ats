@echo off
setlocal
cd /d "%~dp0"

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-ats.ps1"
set "ATS_EXIT=%ERRORLEVEL%"
if not "%ATS_EXIT%"=="0" (
  echo.
  echo ATS did not start. Read the error above.
  pause
)
exit /b %ATS_EXIT%
