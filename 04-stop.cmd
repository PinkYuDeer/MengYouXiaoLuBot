@echo off
chcp 65001 >nul
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\stop_collector.ps1"
set "RESULT=%ERRORLEVEL%"
echo.
pause
exit /b %RESULT%
