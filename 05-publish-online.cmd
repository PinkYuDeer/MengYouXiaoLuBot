@echo off
chcp 65001 >nul
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\publish_points_online.ps1" -Trust -LocalOnly
set "RESULT=%ERRORLEVEL%"
echo.
if not "%RESULT%"=="0" echo Publish failed. Read the message above.
if "%RESULT%"=="0" echo Local test export complete. No online document was uploaded.
pause
exit /b %RESULT%
