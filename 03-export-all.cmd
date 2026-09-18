@echo off
chcp 65001 >nul
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\export_points_excel.ps1" -Trust
set "RESULT=%ERRORLEVEL%"
echo.
if not "%RESULT%"=="0" echo Export failed. Read the message above.
if "%RESULT%"=="0" echo Export complete. Open the outputs\points folder.
pause
exit /b %RESULT%
